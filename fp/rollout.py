"""分批上線（灰度發布）與 A/B：新文案先給一部分客戶試用，看數字再決定全面上線或改回原版。

數百萬客戶不能一次全換。每一項是設定庫 rollouts 集合裡的一份文件，和其他設定一樣走變更單：
  {id, name, coll: "offers"|"nudges"|"skills", target: "O6", patch: {"copy": {"簡潔": "..."}}, percent: 10, status: "灰度中"|"已全量"|"已退回", note}
  （情境回覆：patch 是 {"reply": [...]}，和原本的回覆逐句同長度，只能改每一句的文字；條件、按鈕、順序不變，
    核准過的推薦文案與合規說明（kind offer／note）不在試用範圍，高風險情境不開放）
  （status 是資料值；畫面上顯示成「試用中／已全面上線／已改回原版」）

  - 分組：依「代號＋客戶編號」雜湊，同一位客戶永遠看到同一版；比例只能往上調，往上調只會把人加進新版。
  - 只給某一群客戶（audience：客群／Persona 代號，選填）：不符合的客戶照看原版、不記曝光、不算進比較；兩組都只從符合的人裡分，
    所以比較仍然公平。符合與否由客戶資料即時算（reco.features，和推薦、話題同一套 Persona 規則），試用期間不能改對象。
    全面上線時新版給所有客戶（文案沒有分客群的版本），畫面會講清楚。
  - 執行期 apply(cfg, cid)：把這位客戶該看到的新版疊在設定副本上，只複製被改到的那個集合，其他集合原樣共用（不影響檢索快取）。
    patch 裡的字典欄位（例如 copy 的各種語氣）逐項覆蓋：只改「親切」版，「簡潔」版仍是目前核准的那一版。
  - 試用期間鎖住：目標設定的對客文字與這項的新版內容都不能改（要改就先結束、另開一項），全面上線時不會蓋掉別人的修正。
  - 紀錄：ab_log 記「看到」與「點擊」，組別以客戶「第一次看到時」的組別為準，點擊沿用；沒看到過的點擊不算。
    對話只算「看過這則內容之後」的（ab_conv），沒看過的人不會稀釋比較。兩組都出現過的客戶不計入。
  - 比較：點擊率用兩組比例檢定（95%）並給信賴區間；服務指標（轉真人、不滿意、答不出來）用單邊檢定，
    三項一起看要做多重比較校正，還要差到「最小有意義差距」（settings/poc.ab.min_harm_pp）才算變差。
  - 自動防護：新版讓服務明顯變差就自動改回原版。會反覆檢查，所以門檻更嚴（z ≥ 3.5、每組至少 100 則對話），並留稽核。
  - 全面上線：核准後把新版內容寫回原本的設定（同一張變更單，見 governance._apply）；改回原版：低風險、立即生效。

正式環境：分組規則不變（雜湊在 App 閘道或平台都可以算），看到與點擊由 App 經 /v1/events 送進來。
"""
import hashlib
import json
import math
import re
import sys
import threading

from . import expr
from .store import now

STATUSES = ("灰度中", "已全量", "已退回")
SHOW = {"灰度中": "試用中", "已全量": "已全面上線", "已退回": "已改回原版"}
TARGETS = {  # 可以分批上線的設定種類 → 可以換的欄位（只換對客文字，條件與規則不在範圍內）
    "offers": {"name": "推薦文案", "fields": ("copy", "cta")},
    "nudges": {"name": "主動提醒文案", "fields": ("copy", "ask", "cta")},
    "skills": {"name": "情境回覆", "fields": ("reply",)},  # 比的是「線上一次解決率」與轉真人，不是點擊率
}
FIXED_KINDS = ("offer", "note")  # 核准過的推薦文案、合規說明：不交給試用改寫
ARMS = {"B": "新版", "A": "原版"}
DEFAULT_AB = {"min_per_arm": 100, "conv_min_per_arm": 30, "min_harm_pp": 3, "auto_stop": True}
GUARD_USER = {"id": "system", "name": "分批上線自動防護", "role": "data", "role_name": "系統", "approve": [], "review": False, "admin": False, "readonly": False, "front_only": False}
Z95 = 1.96      # 雙邊 95%
Z_SAFE = 2.13   # 單邊 95%，三項服務指標一起看（0.05／3）
Z_STOP = 3.5    # 自動改回：會反覆檢查，門檻更嚴（tools/ab_guard_check.py 驗證：兩版相同時 2 萬則對話內誤觸發約 3%）
STOP_MIN_CONV = 100  # 自動改回至少每組要有這麼多則對話（太早看最容易誤判）


def active(cfg):
    return [r for r in (cfg.get("rollouts") or {}).values() if r.get("status") == "灰度中"]


def arm(r, cid):
    """B＝新版。雜湊落在 0–9999，小於比例×100 的進新版：比例只會把更多人「加進」新版。"""
    h = int(hashlib.sha256(f"{r['id']}|{cid}".encode("utf-8")).hexdigest()[:8], 16) % 10000
    return "B" if h < float(r.get("percent", 0)) * 100 else "A"


AUD_MAX = 5           # 一項最多選幾個客群／Persona
_AUD = {}             # (客戶編號, Persona 規則指紋) -> (時間, 這位客戶的客群與 Persona 代號)；最多 AUD_CACHE 位，超過整份清掉
AUD_CACHE = 200000
AUD_TTL = 3600        # 秒：Persona 依消費變動（例如本月刷了機票），一小時內同一位客戶不重算
_AUD_LOCK = threading.Lock()


def audience_options(cfg):
    """可以選的對象：啟用中的客群（segment）與行為 Persona。回傳 [{id, name, kind, desc}]。"""
    ps = sorted((p for p in (cfg.get("personas") or {}).values() if p.get("enabled", True)), key=lambda p: (p.get("kind") != "segment", p.get("order", 99)))
    return [{"id": p["id"], "name": p.get("name", p["id"]), "kind": "客群" if p.get("kind") == "segment" else "Persona", "desc": p.get("desc", "")} for p in ps]


def audience_names(cfg, r):
    names = {p["id"]: p.get("name", p["id"]) for p in (cfg.get("personas") or {}).values()}
    return [names.get(x, x) for x in (r.get("audience") or [])]


def _tags(cfg, cid):
    """這位客戶的客群與 Persona（代號）。客戶主檔或發卡系統查不到就回 None（不知道是不是對象：照看原版）。"""
    import time

    from . import connectors, reco
    fp = hashlib.sha256(json.dumps([(p.get("id"), p.get("when"), p.get("enabled", True), p.get("kind"), p.get("order")) for p in (cfg.get("personas") or {}).values()],
                                   ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:12]
    key, t = (cid, fp), time.time()
    hit = _AUD.get(key)
    if hit and t - hit[0] < AUD_TTL:
        return hit[1]
    try:
        f = reco.features(cfg, connectors.bank(cfg, drill=False), cid)
    except Exception:  # noqa: BLE001 —— 查不到（斷線、查無此客戶）：不算對象
        return None
    by_name = {p.get("name"): p["id"] for p in (cfg.get("personas") or {}).values()}
    tags = frozenset(by_name[n] for n in [f.get("segment")] + list(f.get("personas") or []) if n in by_name)
    with _AUD_LOCK:
        if len(_AUD) >= AUD_CACHE:
            _AUD.clear()
        _AUD[key] = (t, tags)
    return tags


def eligible(cfg, r, cid):
    """這位客戶是不是這項試用的對象（沒設對象＝所有客戶都是）。"""
    aud = r.get("audience") or []
    if not aud:
        return True
    tags = _tags(cfg, cid)
    return bool(tags and tags & set(aud))


def assign(cfg, r, cid):
    """這位客戶在這項試用分在哪一組：'B' 新版、'A' 原版、None 不是對象（看原版、不記錄）。"""
    return arm(r, cid) if eligible(cfg, r, cid) else None


def audience_size(cfg, r):
    """模擬母體裡符合對象的人數比例（名單試算的索引還沒建好回 None）。只給畫面估「大約多少客戶會進試用」。"""
    from . import population
    aud = r.get("audience") or []
    if not aud:
        return None
    names = {p["id"]: p.get("name") for p in (cfg.get("personas") or {}).values()}
    segs = [names[x] for x in aud if x in names and (cfg["personas"][x].get("kind") == "segment")]
    pers = [names[x] for x in aud if x in names and cfg["personas"][x].get("kind") != "segment"]
    tot = population._q("SELECT COUNT(*) n FROM population WHERE personas IS NOT NULL")
    if not tot or not tot[0]["n"]:
        return None
    cond = " OR ".join(["segment=?"] * len(segs) + ["('、' || personas || '、') LIKE ?"] * len(pers)) or "0"
    hit = population._q(f"SELECT COUNT(*) n FROM population WHERE personas IS NOT NULL AND ({cond})", tuple(segs) + tuple(f"%、{n}、%" for n in pers))
    return {"share": round(hit[0]["n"] / tot[0]["n"] * 100, 1) if hit else 0, "n": hit[0]["n"] if hit else 0, "total": tot[0]["n"]}


def _merge(cur, patch):
    out = dict(cur)
    for k, v in (patch or {}).items():
        out[k] = dict(cur.get(k) or {}, **v) if isinstance(v, dict) and isinstance(cur.get(k), dict) else v
    return out


def merged(cfg, r):
    cur = (cfg.get(r["coll"]) or {}).get(r["target"])
    return None if cur is None else _merge(cur, r.get("patch"))


def changed(cfg, r):
    """新版實際改了哪些地方：[(欄位, 語氣或空字串, 原版, 新版)]。"""
    cur = (cfg.get(r["coll"]) or {}).get(r["target"]) or {}
    out = []
    for k, v in (r.get("patch") or {}).items():
        if isinstance(v, dict) and isinstance(cur.get(k), dict):
            out += [(k, t, cur[k].get(t), x) for t, x in v.items() if cur[k].get(t) != x]
        elif k == "reply" and isinstance(v, list) and isinstance(cur.get(k), list):  # 情境回覆：逐句列出改了哪幾句
            old = cur[k]
            out += [(k, f"第 {i + 1} 句", (old[i] or {}).get("text") if i < len(old) else None, (it or {}).get("text"))
                    for i, it in enumerate(v) if isinstance(it, dict) and (i >= len(old) or (old[i] or {}).get("text") != it.get("text"))]
        elif cur.get(k) != v:
            out.append((k, "", cur.get(k), v))
    return out


def apply(cfg, cid):
    """回傳 (這位客戶看到的設定, {代號: 'A' 或 'B'})。沒有進行中的就原樣回傳。"""
    act = active(cfg)
    if not act:
        return cfg, {}
    arms, out = {}, None
    for r in act:
        a = assign(cfg, r, cid)
        if a is None:
            continue  # 不是這項試用的對象：看原版、不分組
        arms[r["id"]] = a
        if a != "B":
            continue
        doc = merged(cfg, r)
        if doc is None:
            continue
        if out is None:
            out = dict(cfg)
        if out[r["coll"]] is cfg[r["coll"]]:
            out[r["coll"]] = dict(cfg[r["coll"]])
        out[r["coll"]][r["target"]] = doc
    return (out or cfg), arms


def tag(arms):
    """存在對話紀錄的分組標記（給人看、除錯用；統計用 ab_conv）：,G1:B,G2:A,"""
    return ("," + ",".join(f"{k}:{v}" for k, v in sorted(arms.items())) + ",") if arms else ""


def _first_arm(store, rid, cid):
    """這位客戶第一次看到時分在哪一組；看過兩組（比例調整過）或沒看過回 None。"""
    r = store.q("SELECT MIN(arm) a, MAX(arm) b FROM ab_log WHERE exp=? AND customer_id=? AND kind='shown'", (rid, cid))
    return r[0]["a"] if r and r[0]["a"] and r[0]["a"] == r[0]["b"] else None


def log(store, cfg, cid, coll, target, kind, conv_id=None, simulated=False):
    """某則內容被看到（shown）或被點擊（click）。只記有分批上線在跑的那幾則；點擊一定要先看過，組別沿用看到時的。"""
    n = 0
    for r in active(cfg):
        if r["coll"] != coll or r["target"] != target:
            continue
        a = assign(cfg, r, cid) if kind == "shown" else _first_arm(store, r["id"], cid)
        if a is None:
            continue
        store.x("INSERT INTO ab_log(at,exp,arm,customer_id,kind,conv_id,simulated) VALUES(?,?,?,?,?,?,?)",
                (now(), r["id"], a, cid, kind, conv_id, int(bool(simulated))))
        n += 1
    return n


def tag_conv(store, cfg, cid, conv_id):
    """這則對話算進哪幾項的比較：只算客戶「已經看過那則內容」之後的對話。"""
    for r in active(cfg):
        a = _first_arm(store, r["id"], cid)
        if a:
            store.x("INSERT INTO ab_conv(conv_id,exp,arm) VALUES(?,?,?)", (conv_id, r["id"], a))


def offer_id(cfg, name_or_id):
    offers = cfg.get("offers") or {}
    if name_or_id in offers:
        return name_or_id
    return next((o["id"] for o in offers.values() if o.get("name") == name_or_id), None)


def locked(cfg, coll, doc_id, body):
    """目標設定的對客文字在試用期間不能改（governance.validate 呼叫）。回傳錯誤訊息或 None。"""
    cur = (cfg.get(coll) or {}).get(doc_id)
    for r in active(cfg):
        if r["coll"] == coll and r["target"] == doc_id and cur is not None:
            if [k for k in TARGETS[coll]["fields"] if (body or {}).get(k) != cur.get(k)]:
                return f"「{r['name']}」正在分批上線，這則的{'回覆文字' if coll == 'skills' else '文案'}先不能改；請先全面上線或改回原版，再修改"
    return None


# ---------------------------------------------------------------- 驗證（governance.validate 呼叫）

def check(cfg, body):
    """回傳錯誤訊息或 None。新版內容要能通過原本那種設定的驗證（禁用詞、樣板寫法），由呼叫端再驗一次合併後的文件。"""
    for k in ("name", "coll", "target", "patch", "status"):
        if body.get(k) in (None, "", {}, []):
            return f"缺少必要欄位「{k}」"
    if body["coll"] not in TARGETS:
        return "目前只能分批上線：" + "、".join(t["name"] for t in TARGETS.values())
    if body["target"] not in (cfg.get(body["coll"]) or {}):
        return f"找不到要試用的對象 {body['target']}"
    if body["status"] not in STATUSES:
        return "狀態只能是：" + "、".join(STATUSES)
    old = (cfg.get("rollouts") or {}).get(body["id"])
    if old and old.get("status") != "灰度中":
        return f"這項{SHOW.get(old.get('status'), old.get('status'))}，不能再改；要再試新文案請另開一項"
    if old is None and body["status"] != "灰度中":
        return "新的一項要從「試用中」開始"
    p = body.get("percent")
    if isinstance(p, bool) or not isinstance(p, (int, float)) or not 1 <= p <= 99:
        return "新版比例要是 1～99 的數字（要給所有人請用「全面上線」）"
    if old:
        if p < old.get("percent", 0):
            return "比例只能往上調：往下調會讓已經看到新版的客戶換回原版。要停止請按「改回原版」"
        if body["patch"] != old.get("patch") or body["coll"] != old["coll"] or body["target"] != old["target"]:
            return "試用中不能改新版內容或對象（兩組的數字會混在一起）；請改回原版後另開一項"
    aud = body.get("audience")
    if aud not in (None, []):
        if not isinstance(aud, list) or not all(isinstance(x, str) for x in aud):
            return "對象格式不對（要是客群或 Persona 的代號清單）"
        if len(aud) > AUD_MAX:
            return f"對象最多選 {AUD_MAX} 個客群或 Persona"
        ok = {p["id"] for p in audience_options(cfg)}
        bad = [x for x in aud if x not in ok]
        if bad:
            return "找不到這些客群或 Persona（或已停用）：" + "、".join(bad)
    if old and (old.get("audience") or []) != (aud or []):
        return "試用中不能改對象（兩組的數字會混在一起）；請改回原版後另開一項"
    if body.get("stopped") is not None and not isinstance(body["stopped"], str):
        return "自動改回原因格式不對"
    if not isinstance(body["patch"], dict):
        return "新版內容格式不對"
    extra = [k for k in body["patch"] if k not in TARGETS[body["coll"]]["fields"]]
    if extra:
        return "分批上線只能換對客文字，不能改：" + "、".join(extra)
    cur = cfg[body["coll"]][body["target"]]
    if body["coll"] == "skills":
        bad = _reply_check(cur, body["patch"].get("reply"))
        if bad:
            return bad
    for k, v in body["patch"].items():
        if isinstance(v, dict):
            if not isinstance(cur.get(k), dict):
                return f"「{k}」格式不對"
            bad = [t for t in v if t not in cur[k]]
            if bad:
                return "沒有這種語氣：" + "、".join(bad)
    if body["status"] == "灰度中":
        dup = [r["name"] for r in active(cfg) if r["id"] != body["id"] and r["coll"] == body["coll"] and r["target"] == body["target"]]
        if dup:
            return f"同一則內容已經在分批上線（{dup[0]}），先全面上線或改回原版再開新的"
        if not changed(cfg, body):
            return "新版內容和目前的一樣"
    return None


def _reply_check(cur, new):
    """情境回覆的新版：逐句對照原版，只有文字可以不同（條件、按鈕、護欄、順序一樣），推薦文案與合規說明不能改。"""
    if cur.get("risk") == "高":
        return "高風險情境（盜刷、遺失、客訴…）的回覆不開放分批試用：這類回覆要所有客戶一致，改了直接走變更單"
    old = cur.get("reply") or []
    if not isinstance(new, list) or len(new) != len(old):
        return "情境回覆只能改每一句的文字，句數與順序要和原版一樣"
    for i, (a, b) in enumerate(zip(old, new)):
        if not isinstance(b, dict):
            return f"第 {i + 1} 句格式不對"
        if {k: v for k, v in a.items() if k != "text"} != {k: v for k, v in b.items() if k != "text"}:
            return f"第 {i + 1} 句只能改文字：出現條件、按鈕、護欄不能在試用裡改（要改請走情境的變更單）"
        if a.get("kind") in FIXED_KINDS and a.get("text") != b.get("text"):
            return f"第 {i + 1} 句是核准過的{'推薦文案' if a.get('kind') == 'offer' else '合規說明'}，不在試用範圍"
        if a.get("text") and not str(b.get("text") or "").strip():
            return f"第 {i + 1} 句不能留空（不想要這句請走情境的變更單）"
        if a.get("text") != b.get("text"):
            bad = _template_issue(a, old, str(b.get("text") or ""))
            if bad:
                return f"第 {i + 1} 句{bad}"
    return None


_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
_REF = re.compile(r"\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")


def _refs(text):
    """樣板 { } 裡用到的資料（b.min、o.camp.rate…），引號裡的字不算。"""
    out = set()
    for m in expr._SLOT.finditer(text or ""):
        out |= set(_REF.findall(re.sub(r"\|\s*\w+\s*$", "", _QUOTED.sub("''", m.group(1)))))
    return out


def _template_issue(item, old, text):
    """新說法的樣板寫法：{ } 要成對，只能用原本這則回覆已經用到的資料（不能憑空多一個查不到的欄位，客戶會看到空白）。"""
    if "{" in expr._SLOT.sub("", text) or "}" in expr._SLOT.sub("", text):
        return "的 { } 沒有成對（{ } 裡是查到的資料，要整組保留，例如 {b.min|nt}）"
    have = set()
    for it in old:
        for k in ("text", "action", "guard"):
            have |= _refs(it.get(k))
        for k in ("when", "each"):
            have |= set(_REF.findall(_QUOTED.sub("", str(it.get(k) or ""))))
    extra = sorted(r for r in _refs(text) if r not in have and not any(h.startswith(r + ".") for h in have))
    if extra:
        return "用到原本回覆沒有的資料：" + "、".join("{" + x + "}" for x in extra) + "（試用只能換說法，要多帶資料請走情境的變更單）"
    return None


def reply_idx(cfg, r):
    """情境回覆的試用改了哪幾句（以目前上線的原版比）：客戶真的看到這幾句之一，才算「看到新說法」。"""
    old = ((cfg.get("skills") or {}).get(r.get("target")) or {}).get("reply") or []
    new = (r.get("patch") or {}).get("reply") or []
    return {i for i, (a, b) in enumerate(zip(old, new)) if isinstance(b, dict) and a.get("text") != b.get("text")}


PREVIEW_CIDS = ("C001", "C002", "C003")  # 三位示範客戶（林先生、陳小姐、王先生）


def preview(store, cfg, r, cids=PREVIEW_CIDS):
    """新版回覆先試答：用這個情境的範例問法，讓示範客戶各問一次，原版與新版並排（設定副本，不寫對話紀錄）。
    回報改過的句子有沒有出現、新版回答有沒有出錯或沒代換的 { }。"""
    from . import connectors, runtime
    sk = cfg["skills"][r["target"]]
    q = (sk.get("examples") or [sk["name"]])[0]
    doc = merged(cfg, r)
    new = dict(cfg, skills=dict(cfg["skills"], **{r["target"]: doc}))
    idx = reply_idx(cfg, r)
    out = []
    for cid in cids:
        try:
            name = connectors.MockBank(cfg).customer(cid).get("name", cid)
        except Exception:  # noqa: BLE001
            name = cid
        row = {"customer": cid, "name": name, "question": q}
        try:
            a = runtime.turn(store, cid, q, cfg=cfg, log=False, rollout=False)
            b = runtime.turn(store, cid, q, cfg=new, log=False, rollout=False)
            row.update(before=runtime.reply_text(a), after=runtime.reply_text(b),
                       answered=r["target"] in b["meta"]["skills"])
            row["shows_change"] = row["answered"] and row["before"] != row["after"]
            row["broken"] = bool(re.search(r"[{}]", row["after"])) and not re.search(r"[{}]", row["before"])
        except Exception as e:  # noqa: BLE001 —— 試答失敗就照實說，不讓送單頁壞掉
            row.update(before="", after="", answered=False, shows_change=False, broken=True, error=type(e).__name__)
        out.append(row)
    return {"question": q, "rows": out, "changed": sorted(i + 1 for i in idx),
            "shown": sum(1 for x in out if x["shows_change"]), "broken": [x["name"] for x in out if x.get("broken")]}


# ---------------------------------------------------------------- 比較

def _z(x1, n1, x2, n2):
    """兩組比例檢定的 z 值（新版 − 原版）。"""
    if not n1 or not n2:
        return 0.0
    x1, x2 = min(x1, n1), min(x2, n2)
    p = (x1 + x2) / (n1 + n2)
    if not 0 < p < 1:
        return 0.0
    se = math.sqrt(p * (1 - p) * (1 / n1 + 1 / n2))
    return 0.0 if se == 0 else (x1 / n1 - x2 / n2) / se


def _pct(a, b):
    return round(a / b * 100, 1) if b else None


def ab_settings(cfg):
    doc = ((cfg.get("settings") or {}).get("poc") or {}).get("ab") or {}
    return {k: doc.get(k, v) for k, v in DEFAULT_AB.items()}


def _counts(store, rid):
    """依客戶第一次看到時的組別：看過幾位、點過幾位、其中模擬幾位；兩組都看過的另計（不比較）。"""
    rows = store.q("""SELECT f.a arm, f.a = f.b same, COUNT(*) shown, SUM(f.sim) sim,
                        SUM(CASE WHEN EXISTS(SELECT 1 FROM ab_log c WHERE c.exp=? AND c.customer_id=f.customer_id AND c.kind='click' AND c.arm=f.a) THEN 1 ELSE 0 END) clicked
                      FROM (SELECT customer_id, MIN(arm) a, MAX(arm) b, MAX(simulated) sim FROM ab_log WHERE exp=? AND kind='shown' GROUP BY customer_id) f
                      GROUP BY f.a, f.a = f.b""", (rid, rid))
    out, mixed = {"A": {"shown": 0, "clicked": 0, "sim": 0}, "B": {"shown": 0, "clicked": 0, "sim": 0}}, 0
    for r in rows:
        if not r["same"]:
            mixed += r["shown"]
        elif r["arm"] in out:
            out[r["arm"]] = {"shown": r["shown"], "clicked": r["clicked"] or 0, "sim": r["sim"] or 0}
    return out, mixed


def _skill_sessions(store, rid):
    """情境回覆：每位客戶（只算一直在同一組的）「用到這則回覆」的那幾段對話 → {session_id: (組別, 第一次用到的對話編號)}。"""
    rows = store.q("""SELECT l.arm, l.customer_id, l.conv_id, c.session_id FROM ab_log l JOIN conversations c ON c.id = l.conv_id
                      WHERE l.exp=? AND l.kind='shown'""", (rid,))
    arms_of = {}
    for x in rows:
        arms_of.setdefault(x["customer_id"], set()).add(x["arm"])
    out = {}
    for x in rows:
        if len(arms_of[x["customer_id"]]) != 1:
            continue
        cur = out.get(x["session_id"])
        if cur is None or x["conv_id"] < cur[1]:
            out[x["session_id"]] = (x["arm"], x["conv_id"])
    return out


def _effect(st, xb, nb, xa, na, label, unit):
    """主要指標（推薦、提醒＝點擊率；情境回覆＝線上一次解決率）：雙邊 95%，附信賴區間與「以目前人數測得出的最小差距」。"""
    if min(nb, na) < st["min_per_arm"]:
        return {"state": "樣本不足", "text": f"每組至少 {st['min_per_arm']:,} {unit}才比較（目前新版 {nb:,}、原版 {na:,}）"}
    p1, p2 = xb / nb, xa / na
    z, diff = _z(xb, nb, xa, na), (p1 - p2) * 100
    se = math.sqrt(p1 * (1 - p1) / nb + p2 * (1 - p2) / na) * 100
    lo, hi = round(diff - Z95 * se, 1), round(diff + Z95 * se, 1)
    pp = (xb + xa) / (nb + na)
    mde = round(2.8 * math.sqrt(max(pp * (1 - pp), 1e-9) * (1 / nb + 1 / na)) * 100, 1)  # 80% 檢定力
    side = lambda v: f"{'低' if v < 0 else '高'} {abs(v)}"
    rng = f"新版{label}比原版{side(lo)} 到{side(hi)} 個百分點之間（95% 信賴區間）"
    if abs(z) >= Z95:
        return {"state": "新版較好" if z > 0 else "新版較差", "z": round(z, 2), "diff": round(diff, 1), "ci": [lo, hi], "mde": mde,
                "text": f"新版{label}{'高' if z > 0 else '低'} {abs(round(diff, 1))} 個百分點，差異在統計上站得住；{rng}"}
    return {"state": "還分不出來", "z": round(z, 2), "diff": round(diff, 1), "ci": [lo, hi], "mde": mde,
            "text": f"目前相差 {round(diff, 1):+} 個百分點，可能只是隨機波動：{rng}。以現在的人數，要差到約 {mde} 個百分點才測得出來"}


def stats(store, cfg, r):
    st = ab_settings(cfg)
    cnt, mixed = _counts(store, r["id"])
    skill = r.get("coll") == "skills"
    arms = {a: dict(cnt[a], arm=a, name=ARMS[a], conv=0, ok=0, handoff=0, down=0, sessions=0, resolved=0, done=0) for a in ("B", "A")}
    if r.get("coll") == "offers":  # 看過之後完成推薦目標（申辦、登錄…，App 回報、記在 reco_funnel）：依第一次看到時的組別
        for x in store.q("""SELECT f.a arm, COUNT(*) n FROM (SELECT customer_id, MIN(arm) a, MAX(arm) b, MIN(at) t FROM ab_log WHERE exp=? AND kind='shown' GROUP BY customer_id) f
                            WHERE f.a = f.b AND EXISTS(SELECT 1 FROM reco_funnel x WHERE x.customer_id=f.customer_id AND x.offer=? AND x.stage='convert' AND x.at>=f.t) GROUP BY f.a""",
                         (r["id"], r["target"])):
            if x["arm"] in arms:
                arms[x["arm"]]["done"] = x["n"]
    conv = store.q("SELECT x.arm, c.id, c.session_id, c.ok, c.handoff, c.simulated FROM ab_conv x JOIN conversations c ON c.id = x.conv_id WHERE x.exp=?", (r["id"],))
    if skill:  # 情境回覆：只看「用到這則回覆」的那段對話（從那一則起到對話結束），別的時候來問別的事不算
        ses = _skill_sessions(store, r["id"])
        conv = [c for c in conv if c["session_id"] in ses and ses[c["session_id"]][0] == c["arm"] and c["id"] >= ses[c["session_id"]][1]]
    down = set()
    for e in store.q("SELECT e.conv_id, e.data FROM events e JOIN ab_conv x ON x.conv_id = e.conv_id WHERE x.exp=? AND e.type='feedback'", (r["id"],)):
        try:
            if (json.loads(e["data"] or "{}") or {}).get("value") == "down":
                down.add(e["conv_id"])
        except (ValueError, AttributeError):
            pass
    sess = {}
    for c in conv:
        d = arms.get(c["arm"])
        if d is None:
            continue
        d["conv"] += 1
        d["ok"] += c["ok"]
        d["handoff"] += c["handoff"]
        d["down"] += c["id"] in down
        d["sim"] += c["simulated"] if not skill else 0  # 情境回覆的模擬與否以「用到這則回覆」那一則為準（已算在看過的客戶裡）
        key = (c["arm"], c["session_id"])
        sess[key] = sess.get(key, True) and bool(c["ok"]) and not c["handoff"] and c["id"] not in down
    for a, d in arms.items():
        d["sessions"] = sum(1 for k in sess if k[0] == a)
        d["resolved"] = sum(1 for k, v in sess.items() if k[0] == a and v)
        d.update(done_rate=_pct(d["done"], d["shown"]), ctr=_pct(d["clicked"], d["shown"]), answer_rate=_pct(d["ok"], d["conv"]), handoff_rate=_pct(d["handoff"], d["conv"]),
                 down_rate=_pct(d["down"], d["conv"]), fcr=_pct(d["resolved"], d["sessions"]))
    b, a = arms["B"], arms["A"]
    if skill:
        effect = _effect(st, b["resolved"], b["sessions"], a["resolved"], a["sessions"], "線上一次解決率", "段用到這則回覆的對話")
    else:
        effect = _effect(st, b["clicked"], b["shown"], a["clicked"], a["shown"], "點擊率", "位客戶看過")
    label = "線上一次解決率" if skill else "點擊率"
    # 服務：新版有沒有讓服務變差（單邊、三項校正，而且要差到最小有意義差距）
    safety = []
    for k, name, sign in (("handoff", "轉真人率", 1), ("down", "不滿意比例", 1), ("ok", "回答率", -1)):
        if min(b["conv"], a["conv"]) < st["conv_min_per_arm"]:
            safety.append({"name": name, "state": "樣本不足", "text": f"每組至少 {st['conv_min_per_arm']} 則對話才判斷（目前新版 {b['conv']}、原版 {a['conv']}）"})
            continue
        z = _z(b[k], b["conv"], a[k], a["conv"]) * sign
        gap = (b[k] / b["conv"] - a[k] / a["conv"]) * 100 * sign
        bad = z >= Z_SAFE and gap >= st["min_harm_pp"]
        safety.append({"name": name, "state": "變差" if bad else "沒有變差", "z": round(z, 2), "gap": round(gap, 1), "stop": bool(bad and z >= Z_STOP and min(b["conv"], a["conv"]) >= max(STOP_MIN_CONV, st["conv_min_per_arm"])),
                       "text": f"新版 {_pct(b[k], b['conv'])}%、原版 {_pct(a[k], a['conv'])}%"})
    worse = [s["name"] for s in safety if s["state"] == "變差"]
    enough = effect["state"] != "樣本不足" and all(s["state"] != "樣本不足" for s in safety)
    if worse:
        advice = {"level": "bad", "text": f"建議改回原版：新版的{'、'.join(worse)}明顯變差"}
    elif not enough:
        advice = {"level": "wait", "text": "繼續觀察：樣本還不夠，先不下結論"}
    elif effect["state"] == "新版較好":
        advice = {"level": "ok", "text": "新版較好、服務沒有變差：可以擴大比例或全面上線"}
    elif effect["state"] == "新版較差":
        advice = {"level": "bad", "text": f"建議改回原版：新版{label}較低"}
    else:
        advice = {"level": "wait", "text": "服務沒有變差，但還分不出哪一版較好：可以擴大比例累積樣本；要全面上線請依品牌與合規考量判斷"}
    sim = b["sim"] + a["sim"]
    if skill:
        caveat = "含模擬流量：模擬時兩組各抽相同人數，客戶問的是真的、收到的回覆也是真的，但之後有沒有轉真人、按倒讚是依假設產生的（示範時可能另外假設新版比較少），只用來驗證分流與統計方法，不能當成回覆成效。" if sim else ""
    else:
        caveat = "含模擬流量：看到、點擊與對話是模擬產生的（示範時可能另外假設新版點擊機率較高），只用來驗證分流與統計方法，不能當成文案成效。" if sim else ""
    per10k = None
    if skill and effect["state"] != "樣本不足" and b["conv"] and a["conv"]:  # 換成業務語言：每 1 萬段用到這則回覆的對話，轉真人多或少幾通
        per10k = round((a["handoff"] / a["sessions"] - b["handoff"] / b["sessions"]) * 10000) if a["sessions"] and b["sessions"] else None
    balanced = bool(skill and sim and b["shown"] == a["shown"])
    return {"arms": [b, a], "effect": effect, "safety": safety, "advice": advice, "settings": st, "simulated": sim, "mixed": mixed, "metric": label, "caveat": caveat,
            "handoff_per_10k": per10k, "balanced": balanced}


def guard(store, cfg=None):
    """自動防護：試用中的新版讓服務明顯變差（轉真人、不滿意、答不出來）就直接改回原版。
    只看服務指標：點擊率較低只「建議改回」，由人決定。改回走一般的變更單（低風險、立即生效），稽核寫明觸發的數字。"""
    from . import governance
    cfg = cfg or store.snapshot()
    if not ab_settings(cfg)["auto_stop"]:
        return []
    done = []
    for r in active(cfg):
        st = stats(store, cfg, r)
        hit = [x for x in st["safety"] if x.get("stop")]
        if not hit:
            continue
        why = "新版的" + "、".join(x["name"] for x in hit) + "明顯變差（" + "；".join(f"{x['name']} {x['text']}" for x in hit) + "）"
        ch = governance.submit(store, GUARD_USER, "rollouts", r["id"], dict(r, status="已退回", stopped=why), note="自動防護：" + why)
        store.audit(GUARD_USER, "分批上線自動改回原版", r["name"], why)
        done.append({"id": r["id"], "name": r["name"], "why": why, "change": ch["id"]})
        cfg = store.snapshot()
    return done


_TICK = {"n": 0, "running": False}


def maybe_guard(store, every=20):
    """每累積幾則對話，在背景檢查一次（不讓客戶等統計）。"""
    _TICK["n"] += 1
    if _TICK["n"] % every or _TICK["running"] or not active(store.snapshot()):
        return False

    def run():
        try:
            guard(store)
        except Exception as e:  # 防護失敗不影響對話；記下來，下次再檢查
            sys.stderr.write(f"分批上線自動防護失敗：{e}\n")
        finally:
            _TICK["running"] = False
    _TICK["running"] = True
    threading.Thread(target=run, daemon=True).start()
    return True


def overview(store, cfg):
    rows = sorted((cfg.get("rollouts") or {}).values(), key=lambda r: (r.get("status") != "灰度中", r["id"]))
    out = []
    for r in rows:
        tgt = (cfg.get(r["coll"]) or {}).get(r["target"]) or {}
        pend = store.q("SELECT id, title FROM changes WHERE coll='rollouts' AND doc_id=? AND status='待覆核' ORDER BY id DESC LIMIT 1", (r["id"],))
        try:
            st = stats(store, cfg, r)
        except Exception as e:  # 一項算不出來不要拖垮整頁（仍然可以改回原版）
            st = {"error": f"這一項的數字暫時算不出來：{e}"}
        if r.get("status") == "灰度中":
            diff = [{"field": f, "tone": t, "old": o, "new": n} for f, t, o, n in changed(cfg, r)]
        elif r.get("coll") == "skills":  # 已結束的情境回覆：和試用前的原版逐句比（改回原版＝現在的設定；全面上線＝版本紀錄裡上一版）
            diff = _ended_reply_diff(store, cfg, r)
        else:  # 已結束：原版已經不是現在的設定，只列新版內容（原版在版本紀錄）
            diff = [{"field": k, "tone": t, "old": None, "new": x} for k, v in (r.get("patch") or {}).items() for t, x in (v.items() if isinstance(v, dict) else [("", v)])]
        out.append({"doc": r, "audience": audience_names(cfg, r), "audience_size": audience_size(cfg, r) if r.get("audience") and r.get("status") == "灰度中" else None,
                    "status_name": SHOW.get(r.get("status"), r.get("status")), "target_name": tgt.get("name", r["target"]),
                    "kind_name": TARGETS.get(r["coll"], {}).get("name", r["coll"]), "changed": diff, "stats": st, "pending": pend[0] if pend else None})
    waiting = []
    for c in store.q("SELECT id, title, after FROM changes WHERE coll='rollouts' AND op='create' AND status='待覆核' ORDER BY id DESC"):  # 送出但還沒核准的
        a = json.loads(c["after"] or "{}") or {}
        waiting.append({"id": c["id"], "title": c["title"], "target": f"{a.get('coll')}/{a.get('target')}"})
    return {"items": out, "waiting": waiting, "targets": {k: v["name"] for k, v in TARGETS.items()}, "settings": ab_settings(cfg), "next_id": next_id(store, cfg),
            "audiences": audience_options(cfg)}


def _ended_reply_diff(store, cfg, r):
    new = (r.get("patch") or {}).get("reply") or []
    base = ((cfg.get("skills") or {}).get(r["target"]) or {}).get("reply") or []
    if r.get("status") == "已全量" or base == new:
        for v in store.versions("skills", r["target"]):  # 新到舊：第一個和新版不一樣的就是試用前的原版
            rep = (v.get("body") or {}).get("reply") or []
            if rep != new and len(rep) == len(new):
                base = rep
                break
    out = [{"field": "reply", "tone": f"第 {i + 1} 句", "old": (base[i] or {}).get("text") if i < len(base) else None, "new": (it or {}).get("text")}
           for i, it in enumerate(new) if isinstance(it, dict) and (i >= len(base) or (base[i] or {}).get("text") != it.get("text"))]
    return out


def next_id(store, cfg):
    ids = list(cfg.get("rollouts") or {}) + [str(c["doc_id"]) for c in store.q("SELECT doc_id FROM changes WHERE coll='rollouts'")]
    return "G" + str(max([int(k[1:]) for k in ids if k[1:].isdigit()] + [0]) + 1)


# ---------------------------------------------------------------- 示範用：模擬客戶來訪

SIM_EXTRA = ("我要找真人客服", "這筆不是我刷的", "信用卡可以付管理費嗎")  # 模擬發問裡會轉真人或答不出的題目


def simulate(store, cfg, r, n=3000, seed=11, click_rate=0.08, lift=0.0, chat_rate=0.06, max_chats=300):
    """模擬 n 位「會看到這則內容」的客戶來訪：看到 → 有些人點 → 有些人接著問問題（看服務有沒有變差）。
    lift 是示範用的假設（新版點擊機率多幾個百分點），預設 0：兩組相同。
    接著發問的人數與該組人數成比例（約 6%，每組至少夠判斷的筆數）；兩組問的題目組成相同（含少數會轉真人、答不出的題目），
    所以轉真人率、回答率、不滿意比例會有實際數字，而且除了 lift 之外沒有刻意製造差異。"""
    import random
    import time

    from . import population, runtime
    rnd = random.Random(f"{seed}|{r['id']}|{store.q('SELECT COUNT(*) n FROM ab_log WHERE exp=?', (r['id'],))[0]['n']}")
    if r["coll"] == "skills":
        return _simulate_skill(store, cfg, r, rnd, lift)
    picked, rule_of = [], {}
    if r["coll"] == "offers":
        name = cfg["offers"][r["target"]]["name"]
        pool = [x["id"] for x in population._q("SELECT id FROM population WHERE offer=?", (name,))]  # 名單試算的索引：先找可能的人，再逐一確認
        rnd.shuffle(pool)
        tries, seen, t0 = 0, set(), time.time()
        while len(picked) < n and tries < n * 30 and time.time() - t0 < 8:  # 名單索引還沒建好時改用隨機找，最多花 8 秒
            cid = pool[tries] if tries < len(pool) else population.cid_of(rnd.randint(1, population.N))
            tries += 1
            if cid in seen:
                continue
            seen.add(cid)
            if not eligible(cfg, r, cid):
                continue  # 只給某一群客戶：不是對象的不會看到新版，也不算進比較
            top = runtime.home(store, cid, cfg=cfg, insights=False)["top"]
            if top and top["offer_id"] == r["target"]:
                picked.append(cid)
                rule_of[cid] = top["rule_id"]
    else:
        picked = [c for c in dict.fromkeys(population.cid_of(rnd.randint(1, population.N)) for _ in range(n * (4 if r.get("audience") else 1)))
                  if eligible(cfg, r, c)][:n]  # 主動提醒：模擬「事件已發生、提醒已送出」（只給某一群客戶時只挑對象）
    rows, by_arm, done = [], {"A": [], "B": []}, []
    for cid in picked:
        a = arm(r, cid)  # 和實際記錄一樣用現在的比例分組；比例調過而換組的客戶，統計時會被排除
        by_arm[a].append(cid)
        rows.append((now(), r["id"], a, cid, "shown", None, 1))
        fn = (now(), cid, r["target"], rule_of.get(cid, ""), "", "", "", ARMS[a])  # 推薦成效漏斗也記一份（看到 → 點擊 → 完成，標模擬）
        if r["coll"] == "offers":
            done.append(fn + ("shown", "home", None, 1))
        if rnd.random() < click_rate + (lift / 100 if a == "B" else 0):
            rows.append((now(), r["id"], a, cid, "click", None, 1))
            if r["coll"] == "offers":
                done.append(fn + ("click", "home", None, 1))
                if rnd.random() < 0.25:  # 點了之後有些人完成申辦（兩組機率相同，沒有另外假設新版比較會辦）
                    done.append(fn + ("convert", "app", None, 1))
    with store.lock:
        store.db.executemany("INSERT INTO ab_log(at,exp,arm,customer_id,kind,conv_id,simulated) VALUES(?,?,?,?,?,?,?)", rows)
        store.db.executemany("INSERT INTO reco_funnel(at,customer_id,offer,rule,seg,tags,tone,arm,stage,via,conv_id,simulated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", done)
        store.db.commit()
    chats = 0
    need = int(ab_settings(cfg)["conv_min_per_arm"]) + 5
    pool = list(population.QUESTIONS) * 3 + list(SIM_EXTRA)  # 約一成會轉真人、約 5% 知識庫答不出
    for a, people in by_arm.items():
        k = min(len(people), max_chats, max(need, round(len(people) * chat_rate)))
        off = rnd.randrange(len(pool))
        for j, cid in enumerate(rnd.sample(people, k)):
            res = runtime.turn(store, cid, pool[(j + off) % len(pool)], channel="cust", simulated=True, review=False)
            chats += 1
            if j % 4 == 0:  # 約四分之一的人按讚或倒讚：答不出或轉真人的多半倒讚，答得出的少數也會不滿意
                down = not res["meta"]["ok"] or (j // 4) % 8 == 3
                store.x("INSERT INTO events(at,conv_id,type,data) VALUES(?,?,?,?)", (now(), res["conv_id"], "feedback", '{"value": "' + ("down" if down else "up") + '"}'))
    return {"visitors": len(picked), "new": len(by_arm["B"]), "old": len(by_arm["A"]), "chats": chats, "lift": lift}


SKILL_BASE_UNRESOLVED = 0.3  # 模擬：用到這則回覆後，約三成客戶沒被解決（一半接著找真人、一半按倒讚）；兩組相同，只有 lift 是示範假設


def _simulate_skill(store, cfg, r, rnd, lift, per_arm=None, max_sec=20):
    """情境回覆：模擬客戶真的來問這個情境的問題（例句），收到的回覆是他那一組的真實回覆（經對話引擎、記錄曝光）；
    之後有沒有被解決是假設：約三成沒解決（一半說要找真人＝轉真人、一半按倒讚），lift＝新版少幾個百分點沒解決（示範用，預設 0）。
    兩組各抽相同人數（實際流量依比例分組；統計只比各組的比例，抽樣比例不影響比較），比例小的那組才湊得到夠判斷的樣本。"""
    import time

    from . import population, runtime
    sk = cfg["skills"][r["target"]]
    qs = [q for q in (sk.get("examples") or []) if q] or [sk["name"]]
    k = per_arm or max(400, int(ab_settings(cfg)["min_per_arm"]) + 50)  # 每組 400 段對話：一次解決率差 10 個百分點以上幾乎一定測得出來
    by_arm, tries, t0 = {"A": [], "B": []}, 0, time.time()
    seen = set()
    while min(len(v) for v in by_arm.values()) < k and tries < k * 60:
        cid = population.cid_of(rnd.randint(1, population.N))
        tries += 1
        a = assign(cfg, r, cid)
        if a is None or cid in seen or len(by_arm[a]) >= k:
            continue
        seen.add(cid)
        by_arm[a].append(cid)
    chats, hit = 0, {"A": 0, "B": 0}
    order = [(a, c) for i in range(k) for a in ("B", "A") for c in by_arm[a][i:i + 1]]  # 兩組交錯跑：時間到了兩組人數仍相近
    for a, cid in order:
        if time.time() - t0 > max_sec:
            break
        res = runtime.turn(store, cid, qs[rnd.randrange(len(qs))], channel="cust", simulated=True, review=False)
        chats += 1
        if not res["conv_id"] or not store.q("SELECT 1 FROM ab_log WHERE exp=? AND conv_id=? AND kind='shown' LIMIT 1", (r["id"], res["conv_id"])):
            continue  # 這位客戶的回答沒有出現改過的句子（例如那句只在特定情況才出現）：不算看到新說法
        hit[a] += 1
        if rnd.random() < SKILL_BASE_UNRESOLVED - (lift / 100 if a == "B" else 0):
            if rnd.random() < 0.5:
                runtime.turn(store, cid, "我要找真人客服", channel="cust", session_id=res["session_id"], simulated=True, review=False)
                chats += 1
            else:
                store.x("INSERT INTO events(at,conv_id,type,data) VALUES(?,?,?,?)", (now(), res["conv_id"], "feedback", '{"value": "down"}'))
    note = "" if hit["A"] + hit["B"] else f"模擬客戶問「{qs[0]}」時，改過的句子都沒有出現（那幾句只在特定情況才出現），所以沒有數字可比；可以改常出現的句子，或在情境加上會出現那句的範例問法"
    return {"visitors": hit["A"] + hit["B"], "new": hit["B"], "old": hit["A"], "chats": chats, "lift": lift, "balanced": True, "note": note}
