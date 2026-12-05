"""語意向量檢索（選用）：與關鍵字檢索並用，補「客戶換個說法就找不到」的洞。

- 沒有設定向量模型時完全不啟用，檢索行為與原本相同。
- 向量模型走同一個模型端點的 /embeddings（公司 LiteLLM、OpenAI 相容端點、Azure OpenAI、地端模型都可以）。
- 索引存在 kb_vectors 表：每個「筆記小節」一筆。筆記有變動時只重算變動的小節。
- 只靠向量找到的段落（關鍵字沒把握）一定要再經過對話模型確認「這段能回答這個問題」才會使用，
  所以向量檢索只在有對話模型的即時對話裡啟用。
"""
import hashlib
import math
import threading
import time
from array import array

from . import knowledge, llm
from .store import now

class SqliteVectors:
    """向量的存放處。現在量小（幾十到幾千段），直接放 SQLite、查詢時全部比一遍（等於向量庫的 FLAT 索引，召回 100%）。

    小節數到十萬以上才需要專門的向量庫；屆時實作同樣這四個方法（rows／upsert／delete／count）接上
    pgvector 或 Milvus 即可，上面的建索引與檢索流程不用改。
    """

    def __init__(self, store):
        self.store = store

    def meta(self):
        return {(r["note_id"], r["heading"]): r for r in self.store.q("SELECT note_id, heading, hash, model FROM kb_vectors")}

    def rows(self, model):
        return self.store.q("SELECT note_id, heading, vec FROM kb_vectors WHERE model=?", (model,))

    def upsert(self, key, digest, model, vec):
        self.store.x("INSERT OR REPLACE INTO kb_vectors(note_id,heading,hash,model,dim,vec,at) VALUES(?,?,?,?,?,?,?)",
                     (key[0], key[1], digest, model, len(vec), vec.tobytes(), now()))

    def delete(self, key):
        self.store.x("DELETE FROM kb_vectors WHERE note_id=? AND heading=?", key)

    def count(self, model):
        return self.store.q("SELECT COUNT(*) AS n FROM kb_vectors WHERE model=?", (model,))[0]["n"]


BACKEND = SqliteVectors  # 換向量庫時改這裡
LOCK = threading.Lock()
STATE = {"running": False, "error": "", "at": ""}
_CACHE = {}  # (模型, 問題) → 向量；避免同一回合重複呼叫


def provider():
    """可以用來算向量的端點：有金鑰的端點或地端模型。免費線上模型不提供向量。"""
    m = (llm.CONN.state.get("embed") or {}).get("model")
    if not m:
        return None, ""
    p = llm.CONN.resolve()
    return (p, m) if p and p.source in ("cloud", "local") else (None, m)


def _chunks(cfg):
    out = {}
    for n in cfg.get("notes", {}).values():
        if n.get("status") != "已發布":
            continue
        for head, body in knowledge.sections(n):
            if knowledge._injected(cfg, n, head, body):  # 夾帶給 AI 的指令的段落不進向量索引
                continue
            text = f"{n['title']}｜{head}\n" + "\n".join(body)
            out[(n["id"], head)] = (text[:2000], hashlib.sha1(text.encode("utf-8")).hexdigest())
    return out


def _norm(v):
    s = math.sqrt(sum(x * x for x in v)) or 1.0
    return array("f", [x / s for x in v])


def sync(store):
    """讓索引與目前已發布的筆記一致：新增或改過的小節重算，已下架的刪掉。回傳摘要。"""
    p, model = provider()
    if not p:
        return {"enabled": False}
    with LOCK:
        STATE.update(running=True, error="")
        try:
            want, vs = _chunks(store.snapshot()), BACKEND(store)
            have = vs.meta()
            for key in set(have) - set(want):
                vs.delete(key)
            todo = [k for k, (_, h) in want.items() if k not in have or have[k]["hash"] != h or have[k]["model"] != model]
            for i in range(0, len(todo), 16):
                batch = todo[i:i + 16]
                vecs = p.embed([want[k][0] for k in batch], model)
                for k, v in zip(batch, vecs):
                    vs.upsert(k, want[k][1], model, _norm(v))
            STATE["at"] = now()
            return {"enabled": True, "total": len(want), "updated": len(todo), "removed": len(set(have) - set(want))}
        except llm.LLMError as e:
            STATE["error"] = str(e)[:200]
            raise
        finally:
            STATE["running"] = False


def sync_async(store):
    if not provider()[0] or STATE["running"]:
        return False

    def work():
        try:
            sync(store)
        except Exception as e:  # 背景工作失敗不影響對話；錯誤留在狀態裡給畫面看
            STATE["error"] = str(e)[:200]
    threading.Thread(target=work, daemon=True).start()
    return True


def lookup(store, cfg, text, channel="cust", k=10):
    """回傳 {"min": 門檻, "hits": [{note_id, heading, score}]}；沒啟用或失敗時回傳 None（退回只用關鍵字）。"""
    p, model = provider()
    if not p or not text:
        return None
    rows = BACKEND(store).rows(model)
    if not rows:
        return None
    try:
        key = (model, text)
        if key not in _CACHE:
            if len(_CACHE) > 200:
                _CACHE.clear()
            _CACHE[key] = _norm(p.embed([text], model)[0])
        q = _CACHE[key]
    except llm.LLMError as e:
        STATE["error"] = str(e)[:200]
        return None
    today, hits = cfg["settings"]["business"]["today"], []
    for r in rows:
        n = cfg.get("notes", {}).get(r["note_id"])
        if not n or not knowledge.usable(n, today, channel):
            continue
        v = array("f")
        v.frombytes(r["vec"])
        if len(v) == len(q):
            hits.append({"note_id": r["note_id"], "heading": r["heading"], "score": round(sum(a * b for a, b in zip(q, v)), 4)})
    hits.sort(key=lambda h: -h["score"])
    return {"min": float((llm.CONN.state.get("embed") or {}).get("min") or 0.5), "hits": hits[:k]}


def status(store):
    p, model = provider()
    n = BACKEND(store).count(model) if model else 0
    total = len(_chunks(store.snapshot()))
    return {"model": model, "enabled": bool(p), "ready": bool(p) and n > 0, "indexed": n, "total": total, "running": STATE["running"], "error": STATE["error"], "at": STATE["at"],
            "min": float((llm.CONN.state.get("embed") or {}).get("min") or 0.5),
            "why_off": "" if p else ("尚未設定向量模型" if not model else "需要有金鑰的端點或地端模型（免費線上模型不提供向量）")}
