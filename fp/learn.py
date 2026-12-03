"""持續優化：從客戶實際問的問題學習，自己提出改善建議。

兩個迴圈（一邊判斷該做什麼，一邊確認做對了沒）：
  外迴圈｜接收訊號、決定何時派工：接收事件（聽不懂的詞、知識缺口、👎）→ 整理背景（出現幾次、幾段對話、有哪些問法）→ 評估／等待。
          背景足夠才派工；不夠的留在「還在累積」，畫面看得到還差多少。
  內迴圈｜分派工作、驗證結果：重現（把舊問題重問一次，確認現在真的答不出來）→ 實作（提出改法）→ 獨立驗證（重問＋題庫，
          不是由提出改法的模型自己說了算）→ 沒過就換一個改法再試（最多三次）→ 驗證通過才帶著證據回報。
每件建議的 evidence.trail 記下這兩圈各走了哪幾步，審核的人看得到它是怎麼來的。

為了不把人淹沒，審核量有三道限制：
1. 出現次數不到門檻的不成為建議；模型判斷「不是銀行概念」的直接略過，不送審。
2. 低風險、信心高、回放有效果、題庫沒退步的建議自動套用，事後可以一鍵撤回。
3. 其餘的依影響力排序，每週只把前幾件（review_cap）放到待審清單，其餘排隊。

有連上模型時由模型判斷新詞屬於哪個概念、替知識缺口命名；沒有模型時用對照表與字面相似度。
模型只提出「建議」，是否生效由上面的驗證與人決定；模型不會自己寫知識內容。
"""
import json
import threading
import time

from . import diagnose, evals, governance, knowledge, llm, runtime
from .store import now

AI = {"id": "ai", "name": "AI 學習", "role": "system", "role_name": "系統"}
DEFAULTS = {"id": "learning", "enabled": True, "auto_apply": True, "auto_min_count": 3, "min_count": 2, "review_cap": 10, "every_n": 20}
KINDS = {"glossary": "詞庫", "note": "知識", "reply": "回覆品質"}
PENDING, AUTO, ACCEPTED, REJECTED, REVERTED, STALE, SKIPPED = "待審", "自動套用", "已採用", "不採用", "已撤回", "已失效", "略過"
LOCK = threading.Lock()
STATE = {"running": False}


def settings(cfg):
    return dict(DEFAULTS, **(cfg.get("settings", {}).get("learning") or {}))


def _week_start():
    t = time.localtime()
    return time.strftime("%Y-%m-%d 00:00:00", time.localtime(time.time() - t.tm_wday * 86400))


def _grams(s):
    s = "".join(ch for ch in s.lower() if ch.isalnum())
    return {s[i:i + 2] for i in range(len(s) - 1)} or {s}


def _sim(a, b):
    ga, gb = _grams(a), _grams(b)
    return len(ga & gb) / max(1, len(ga | gb))


def _plain(reply):
    try:
        return "".join(b.get("text", "") for b in json.loads(reply or "{}").get("blocks", [])).replace("**", "")
    except (ValueError, AttributeError):
        return str(reply or "")


def _row(r):
    r["payload"], r["evidence"] = json.loads(r["payload"] or "{}"), json.loads(r["evidence"] or "{}")
    r["kind_name"] = KINDS.get(r["kind"], r["kind"])
    return r


def get(store, sid):
    rows = store.q("SELECT * FROM suggestions WHERE id=?", (int(sid),))
    if not rows:
        raise governance.Invalid("建議不存在")
    return _row(rows[0])


# ---------------------------------------------------------------- 新詞屬於哪個概念

def _by_rule(cfg, term):
    """沒有模型時：先查對照表，再看字面是否包含既有說法。回傳 (概念代號, 信心, 理由)。"""
    hint = cfg.get("settings", {}).get("semantic", {}).get("hints", {}).get(term)
    if hint in cfg.get("glossary", {}):
        return hint, "高", "對照表"
    best = None
    for g in cfg.get("glossary", {}).values():
        for s in g.get("synonyms", []):
            if len(s) >= 2 and (s.lower() in term.lower() or term.lower() in s.lower()):
                if not best or len(s) > best[1]:
                    best = (g["id"], len(s), s)
    if best:
        return best[0], "中", f"字面接近既有說法「{best[2]}」"
    return None, "低", "找不到接近的概念"


def _by_model(provider, cfg, term, sample):
    """請模型從既有概念裡選一個。只能選清單內的代號；選不出來回 none。"""
    lines = [f"{g['id']}｜{g['name']}｜{g.get('kind', '')}｜例：{'、'.join(g.get('synonyms', [])[:4])}" for g in cfg.get("glossary", {}).values()]
    system = ("你是銀行對話服務的語意層維護助手。客戶說了一個詞庫沒有的詞，請判斷它是不是下列某個概念的另一種說法。"
              "只能從清單選代號；不是銀行相關概念、或不確定，就選 none。"
              '只輸出一行 JSON：{"concept":"<代號或 none>","confidence":<0 到 1>,"reason":"<20 字內>"}')
    user = "候選概念：\n" + "\n".join(lines) + f"\n\n新詞：{term}\n客戶原句：{sample}"
    data, _ = llm.ask_json(provider, system, user)
    cid = str(data.get("concept") or "none").strip()
    try:
        conf = float(data.get("confidence") or 0)
    except (TypeError, ValueError):
        conf = 0.0
    reason = str(data.get("reason") or "")[:40]
    if cid not in cfg.get("glossary", {}):
        return None, ("高" if conf >= 0.6 else "低"), reason or "模型判斷不屬於任何既有概念"
    return cid, ("高" if conf >= 0.75 else "中" if conf >= 0.5 else "低"), reason or "模型判斷"


def _with_synonym(cfg, concept, term):
    g = cfg["glossary"][concept]
    cand = dict(cfg)
    cand["glossary"] = dict(cfg["glossary"])
    cand["glossary"][concept] = dict(g, synonyms=list(g["synonyms"]) + [term])
    return cand


def _t(loop, step, text, ok=True):
    return {"loop": loop, "step": step, "text": text, "ok": bool(ok)}


def _alternatives(cfg, term, exclude):
    """第一個想法驗證沒過時，還可以試哪些概念：字面有重疊的，重疊越長越前面。"""
    found = {}
    for g in cfg.get("glossary", {}).values():
        if g["id"] == exclude:
            continue
        for syn in g.get("synonyms", []):
            if len(syn) >= 2 and (syn.lower() in term.lower() or term.lower() in syn.lower()) and len(syn) > found.get(g["id"], (0, ""))[0]:
                found[g["id"]] = (len(syn), syn)
    return [(gid, "中", f"字面接近既有說法「{v[1]}」") for gid, v in sorted(found.items(), key=lambda kv: -kv[1][0])][:2]


def _clusters(cfg, gaps):
    """把問法相近的知識缺口併成一件。回傳 (分群, 去虛詞函式)。"""
    stop = sorted(cfg.get("settings", {}).get("semantic", {}).get("stopwords", []), key=len, reverse=True)

    def core(q):  # 去掉「請問、多少、的」這類虛詞再比，才不會因為問法不同被當成兩件事
        for w in stop + ["現在", "目前", "請問"]:
            if len(w) >= 2 or w in "的了嗎呢吧喔啊？?，,。！":
                q = q.replace(w, "")
        return q or "?"
    clusters = []
    for gp in gaps:
        for c in clusters:
            if _sim(core(gp["question"]), core(c[0]["question"])) >= 0.34:
                c.append(gp)
                break
        else:
            clusters.append([gp])
    return clusters, core


def _samples(store, term, sample, limit=8):
    rows = store.q("SELECT customer_id, text, channel FROM conversations WHERE text LIKE ? ORDER BY id DESC LIMIT 60", (f"%{term}%",))
    out, seen = [], set()
    for r in [{"customer_id": "C001", "text": sample, "channel": "cust"}] + rows:
        if r["text"] and r["text"] not in seen:
            seen.add(r["text"])
            out.append(r)
    return out[:limit]


def _replay(store, cfg, cand, samples):
    """把過去含這個詞的問題重問一次，比較套用前後的回答。"""
    changed, worse, failing, example = 0, 0, 0, None
    for s in samples:
        cid = s["customer_id"] if s["customer_id"] in cfg.get("mock_customers", {}) or str(s["customer_id"]).startswith("S") else "C001"
        try:
            a = runtime.turn(store, cid, s["text"], channel=s["channel"] or "cust", cfg=cfg, log=False, session={})
            b = runtime.turn(store, cid, s["text"], channel=s["channel"] or "cust", cfg=cand, log=False, session={})
        except Exception:
            continue
        ra, rb = runtime.reply_text(a), runtime.reply_text(b)
        failing += not a["meta"]["ok"]
        if a["meta"]["ok"] and not b["meta"]["ok"]:
            worse += 1
        if ra != rb:
            changed += 1
            if not example:
                example = {"customer": cid, "channel": s["channel"] or "cust", "question": s["text"], "before": ra[:220], "after": rb[:220], "skills": b["meta"]["skills"]}
    return {"tried": len(samples), "changed": changed, "worse": worse, "failing": failing, "example": example}


def _eval_delta(base, cand):
    reg = [c["id"] for b, c in zip(base["rows"], cand["rows"]) if b["ok"] and not c["ok"]]
    gain = [c["id"] for b, c in zip(base["rows"], cand["rows"]) if not b["ok"] and c["ok"]]
    return {"total": base["total"], "before": base["passed"], "after": cand["passed"], "regressions": reg, "gains": gain}


# ---------------------------------------------------------------- 套用／撤回

def _change(store, coll, doc_id, after, note, decided_by):
    """AI 提出、人或驗證機制核可的變更：照樣留變更單、版本與稽核。"""
    cfg = store.snapshot()
    before = cfg.get(coll, {}).get(doc_id)
    if after is not None:
        governance.validate(cfg, coll, after)
    title, detail = governance.describe(cfg, coll, before, after)
    cid = store.x("INSERT INTO changes(coll,doc_id,op,before,after,risk,title,detail,by,at,status,decided_by,decided_at,note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (coll, doc_id, "delete" if after is None else ("create" if before is None else "update"), json.dumps(before, ensure_ascii=False),
                   json.dumps(after, ensure_ascii=False), governance.risk_of(cfg, coll, before, after), title, detail, AI["id"], now(), "已生效", decided_by, now(), note))
    if after is None:
        store.delete(coll, doc_id)
    else:
        store.put(coll, doc_id, after, AI["name"], f"變更單 #{cid}（{note}）")
    return cid, title


def _apply_glossary(store, s, concept, decided_by, how):
    cfg = store.snapshot()
    term = s["payload"]["term"]
    g = cfg["glossary"].get(concept)
    if not g:
        raise governance.Invalid("概念不存在")
    made = {"concept": concept, "concept_name": g["name"]}
    if term not in g["synonyms"]:
        made["change_id"], _ = _change(store, "glossary", concept, dict(g, synonyms=g["synonyms"] + [term]), f"AI 學習建議 #{s['id']}：把「{term}」歸入〈{g['name']}〉・{how}", decided_by)
    ex = (s["evidence"].get("replay") or {}).get("example")
    cfg = store.snapshot()
    if ex and ex.get("skills") and not any(ex["question"] in t.get("turns", []) for t in cfg.get("tests", {}).values()):
        tid = f"l{s['id']:03d}"
        _change(store, "tests", tid, {"id": tid, "customer": ex["customer"], "turns": [ex["question"]], "expect_skills": ex["skills"], "channel": ex["channel"],
                                      "origin": f"AI 學習建議 #{s['id']}"}, f"AI 學習建議 #{s['id']}：把這個問法加進題庫，之後改動時自動檢查", decided_by)
        made["test_id"] = tid
    store.x("DELETE FROM unmatched WHERE term=?", (term,))
    return made


def _finish(store, s, status, who, made=None, note=""):
    payload = dict(s["payload"], **(made or {}))
    store.x("UPDATE suggestions SET status=?, decided_by=?, decided_at=?, payload=?, note=? WHERE id=?",
            (status, who, now(), json.dumps(payload, ensure_ascii=False), note, s["id"]))


def _may(store, user, coll):
    cfg = store.snapshot()
    if user["role"] not in governance.policy(cfg, coll)["editors"] and user["role"] != "manager":
        raise governance.Forbidden(f"{user['role_name']}不能處理「{governance.policy(cfg, coll)['name']}」的建議")


def accept(store, user, sid, concept=None):
    s = get(store, sid)
    if s["status"] != PENDING:
        raise governance.Invalid(f"這個建議已經是「{s['status']}」")
    made = {}
    if s["kind"] == "glossary":
        _may(store, user, "glossary")
        concept = concept or s["payload"].get("concept")
        if not concept:
            raise governance.Invalid("請先選擇要歸入的概念")
        made = _apply_glossary(store, s, concept, user["id"], f"{user['name']}採用")
    elif s["kind"] == "note":
        _may(store, user, "notes")
        d = s["payload"]["draft"]
        cfg = store.snapshot()
        title, n = d["title"], 2
        while any(x["title"] == title for x in cfg.get("notes", {}).values()):
            title, n = f"{d['title']}（{n}）", n + 1
        nid = f"gap-{s['id']:03d}"
        made["change_id"], _ = _change(store, "notes", nid, dict(d, id=nid, title=title, owner=user["name"]), f"AI 學習建議 #{s['id']}：依客戶問法建立草稿，待補內容", user["id"])
        made["note_id"] = nid
        for q in s["payload"]["questions"]:
            store.x("UPDATE kb_gaps SET status='已建草稿' WHERE question=?", (q,))
    else:
        _may(store, user, "tests")
    _finish(store, s, ACCEPTED, user["name"], made)
    store.audit(user, "採用 AI 優化建議", s["title"], f"建議 #{s['id']}")
    return get(store, sid)


def reject(store, user, sid, note=""):
    s = get(store, sid)
    if s["status"] != PENDING:
        raise governance.Invalid(f"這個建議已經是「{s['status']}」")
    _may(store, user, {"glossary": "glossary", "note": "notes"}.get(s["kind"], "tests"))
    if s["kind"] == "glossary":
        store.x("DELETE FROM unmatched WHERE term=?", (s["payload"]["term"],))
    if s["kind"] == "note":
        for q in s["payload"]["questions"]:
            store.x("UPDATE kb_gaps SET status='不處理' WHERE question=?", (q,))
    _finish(store, s, REJECTED, user["name"], note=note)
    store.audit(user, "不採用 AI 優化建議", s["title"], f"建議 #{s['id']}；之後不再提出同一件")
    return get(store, sid)


def revert(store, user, sid):
    """撤回一筆自動套用（或已採用）的詞庫建議：拿掉那個說法與連帶加入的題目，之後不再提出。"""
    s = get(store, sid)
    if s["kind"] != "glossary" or s["status"] not in (AUTO, ACCEPTED):
        raise governance.Invalid("只有已套用的詞庫建議可以撤回")
    _may(store, user, "glossary")
    cfg = store.snapshot()
    p = s["payload"]
    g = cfg["glossary"].get(p.get("concept"))
    if g and p["term"] in g["synonyms"]:
        _change(store, "glossary", g["id"], dict(g, synonyms=[x for x in g["synonyms"] if x != p["term"]]), f"撤回 AI 學習建議 #{s['id']}", user["id"])
    if p.get("test_id") and p["test_id"] in store.snapshot().get("tests", {}):
        _change(store, "tests", p["test_id"], None, f"撤回 AI 學習建議 #{s['id']}", user["id"])
    _finish(store, s, REVERTED, user["name"])
    store.audit(user, "撤回 AI 優化建議", s["title"], f"建議 #{s['id']}")
    return get(store, sid)


# ---------------------------------------------------------------- 一輪學習

def _upsert(store, existing, kind, key, title, payload, evidence, score, confidence, source, status):
    js = (json.dumps(payload, ensure_ascii=False), json.dumps(evidence, ensure_ascii=False))
    if key in existing:
        store.x("UPDATE suggestions SET title=?, payload=?, evidence=?, score=?, confidence=?, source=?, status=?, at=? WHERE id=?",
                (title, js[0], js[1], score, confidence, source, status, now(), existing[key]["id"]))
        return existing[key]["id"]
    return store.x("INSERT INTO suggestions(kind,key,title,payload,evidence,score,confidence,source,status,at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (kind, key, title, js[0], js[1], score, confidence, source, status, now()))


def run(store, by=None, use_model=True):
    """跑一輪：讀訊號 → 產生或更新建議 → 驗證 → 自動套用符合條件的。回傳這一輪的摘要。"""
    with LOCK:
        STATE["running"] = True
        try:
            return _run(store, by, use_model)
        finally:
            STATE["running"] = False


def _run(store, by, use_model):
    cfg = store.snapshot()
    st = settings(cfg)
    provider = llm.CONN.resolve() if use_model else None
    if provider and provider.source == "free":  # 匿名免費額度很少，留給對話用；學習改用規則比對
        provider = None
    existing = {r["key"]: _row(r) for r in store.q("SELECT * FROM suggestions")}
    out = {"new": 0, "auto": 0, "skipped": 0, "model": f"{provider.label} {provider.model}" if provider else "", "model_calls": 0, "model_errors": 0}
    base_eval = {}

    def base():
        if "v" not in base_eval:
            base_eval["v"] = evals.run(store, cfg=store.snapshot(), save=False)
        return base_eval["v"]

    # 1. 詞庫：客戶用了詞庫沒有的詞
    unmatched = {r["term"]: r for r in store.q("SELECT * FROM unmatched ORDER BY count DESC, at DESC LIMIT 60")}
    for key, s in existing.items():
        if s["kind"] == "glossary" and s["status"] == PENDING and s["payload"]["term"] not in unmatched:
            store.x("UPDATE suggestions SET status=? WHERE id=?", (STALE, s["id"]))  # 已經有人手動歸入或忽略
    for term, u in unmatched.items():
        key, ex = f"glossary:{term}", existing.get(f"glossary:{term}")
        if ex and (ex["status"] not in (PENDING, STALE) or ex["evidence"].get("count") == u["count"] and ex["status"] == PENDING):
            continue
        if u["count"] < st["min_count"]:
            continue
        cfg = store.snapshot()
        concept, conf, reason, source = None, "低", "", "規則比對"
        if provider and out["model_calls"] < 20:
            out["model_calls"] += 1
            try:
                concept, conf, reason = _by_model(provider, cfg, term, u["sample"])
                source = "模型判斷"
            except llm.LLMError as e:
                out["model_errors"] += 1
                out["model_error"] = str(e)[:160]
        if source == "規則比對":
            concept, conf, reason = _by_rule(cfg, term)
        evidence = {"count": u["count"], "sample": u["sample"], "reason": reason}
        if not concept:
            if source == "模型判斷" and conf == "高":  # 模型有把握這不是銀行概念：不送審
                _upsert(store, existing, "glossary", key, f"「{term}」不是銀行概念，略過", {"term": term}, evidence, 0, conf, source, SKIPPED)
                out["skipped"] += 1
                continue
            if u["count"] < max(3, st["min_count"]):
                continue
            evidence["trail"] = [_t("外", "接收事件", f"對話裡出現詞庫沒有的詞「{term}」"), _t("外", "整理背景", f"出現 {u['count']} 次；{source}：{reason or '找不到接近的概念'}"),
                                 _t("外", "派工", "背景足夠，交給內迴圈"), _t("內", "實作", "找不到可以歸入的概念，沒有改法可以驗證", False), _t("內", "回報", "請人指定概念；指定後會照樣重問與跑題庫")]
            sid = _upsert(store, existing, "glossary", key, f"「{term}」出現 {u['count']} 次，還不知道歸到哪個概念", {"term": term}, evidence, u["count"] * 0.5, "低", source, PENDING)
            out["new"] += 0 if ex else 1
            continue
        samples = _samples(store, term, u["sample"])
        talks = store.q("SELECT COUNT(DISTINCT session_id) AS n FROM conversations WHERE text LIKE ?", (f"%{term}%",))[0]["n"]
        trail = [_t("外", "接收事件", f"對話裡出現詞庫沒有的詞「{term}」"),
                 _t("外", "整理背景", f"出現 {u['count']} 次、來自 {max(1, talks)} 段對話，共 {len(samples)} 種問法；{source}：{reason or '—'}"),
                 _t("外", "派工", f"背景足夠（門檻 {st['min_count']} 次），交給內迴圈")]
        tries = ([(concept, conf, reason)] + _alternatives(cfg, term, concept))[:3]
        attempts, picked = [], None
        for n_try, (c_id, c_conf, c_why) in enumerate(tries):
            cand = _with_synonym(cfg, c_id, term)
            rp = _replay(store, cfg, cand, samples)
            ev = _eval_delta(base(), evals.run(store, cfg=cand, save=False))
            c_safe = not ev["regressions"] and not rp["worse"]
            good, c_name = c_safe and rp["changed"] > 0, cfg["glossary"][c_id]["name"]
            if n_try == 0:
                trail.append(_t("內", "重現", f"把 {rp['tried']} 種舊問法重問一次：{rp['failing']} 種現在答不出來", rp["failing"] > 0))
            attempts.append({"concept": c_id, "name": c_name, "changed": rp["changed"], "tried": rp["tried"], "worse": rp["worse"], "regressions": ev["regressions"], "ok": good})
            trail.append(_t("內", f"實作與驗證（第 {n_try + 1} 次）", f"試著歸入〈{c_name}〉：{rp['changed']}／{rp['tried']} 種回答改變" + (f"、{rp['worse']} 種變差" if rp["worse"] else "")
                            + f"；題庫 {ev['before']} → {ev['after']}／{ev['total']}" + (f"，退步 {'、'.join(ev['regressions'])}" if ev["regressions"] else "")
                            + ("。通過" if good else "。沒過，換一個概念再試" if n_try + 1 < len(tries) else "。沒過"), good))
            if picked is None or good:
                picked = (c_id, c_conf, c_why, rp, ev, c_safe, n_try)
            if good:
                break
        concept, conf, c_why, evidence["replay"], evidence["eval"], safe, used = picked
        if used:  # 第一個想法沒過、換了概念才通過：一律請人確認，不自動套用
            conf, evidence["reason"] = ("中" if conf == "高" else conf), c_why
        g = cfg["glossary"][concept]
        evidence["attempts"] = attempts
        auto = st["auto_apply"] and conf == "高" and u["count"] >= st["auto_min_count"] and safe and evidence["replay"]["changed"] > 0 and not used
        if not safe:
            conf = "低"
        score = u["count"] * (1 + evidence["replay"]["changed"]) * {"高": 1.5, "中": 1, "低": 0.6}[conf]
        trail.append(_t("內", "回報", "驗證通過、信心高：自動套用，事後可撤回" if auto else "帶著套用前後的回答與題庫結果，送人審核" + ("（驗證沒過，信心降為低）" if not safe else "（換過概念才通過，請人確認）" if used else "")))
        evidence["trail"] = trail
        sid = _upsert(store, existing, "glossary", key, f"把「{term}」歸入〈{g['name']}〉", {"term": term, "concept": concept, "concept_name": g["name"]}, evidence, score, conf, source, PENDING)
        out["new"] += 0 if ex else 1
        if auto:
            s = get(store, sid)
            _finish(store, s, AUTO, AI["name"], _apply_glossary(store, s, concept, "ai", "回放與題庫通過，自動套用"))
            store.audit(AI, "AI 學習自動套用", s["title"], f"建議 #{sid}；出現 {u['count']} 次；回放 {evidence['replay']['changed']}／{evidence['replay']['tried']} 則回答改變；題庫 {evidence['eval']['after']}／{evidence['eval']['total']}")
            out["auto"] += 1
            base_eval.clear()

    # 2. 知識：客戶問了、知識庫沒有的問題。把相近的問法併成一件，建議開一篇草稿（內容由業務補）
    cfg = store.snapshot()
    for g in store.q("SELECT question FROM kb_gaps WHERE status='待處理'"):  # 已經補好（有情境接手或知識庫查得到）的缺口自動結案
        if diagnose.answerable(cfg, g["question"]):
            store.x("UPDATE kb_gaps SET status='已補充' WHERE question=?", (g["question"],))
            out["resolved"] = out.get("resolved", 0) + 1
    gaps = store.q("SELECT * FROM kb_gaps WHERE status='待處理' ORDER BY count DESC, at DESC LIMIT 80")
    clusters, core = _clusters(cfg, gaps)
    for c in clusters:
        total, rep = sum(x["count"] for x in c), c[0]["question"]
        key = f"note:{rep}"
        ex = existing.get(key)
        if ex and (ex["status"] != PENDING or ex["evidence"].get("count") == total):
            continue
        if total < st["min_count"]:
            continue
        try:  # 內迴圈・重現：現在再查一次，知識庫已經答得出來就不用派工
            solved = bool(knowledge.search(cfg, rep).get("found"))
        except Exception:
            solved = False
        if solved:
            if ex and ex["status"] == PENDING:
                store.x("UPDATE suggestions SET status=? WHERE id=?", (STALE, ex["id"]))
            out["resolved"] = out.get("resolved", 0) + 1
            continue
        title, related, source = (core(rep) if len(core(rep)) >= 3 else rep.strip("？?。！! "))[:22], c[0]["nearest"], "規則比對"
        if provider and out["model_calls"] < 20:
            out["model_calls"] += 1
            try:
                data, _ = llm.ask_json(provider, "你是銀行知識庫的編輯助手。客戶問了下面這些問題，知識庫目前沒有答案。請替這一組問題取一個 14 字以內的筆記標題（名詞，不要問句）。"
                                       '不要回答問題本身。只輸出一行 JSON：{"title":"<標題>"}', "\n".join(f"- {x['question']}" for x in c[:8]))
                if str(data.get("title") or "").strip():
                    title, source = str(data["title"]).strip()[:22], "模型判斷"
            except llm.LLMError as e:
                out["model_errors"] += 1
                out["model_error"] = str(e)[:160]
        qs = [x["question"] for x in c]
        try:  # 拆成六個環節，告訴 PM 要補哪裡、要請業務確認什麼（因人而異的問題只寫筆記答不出來）
            dg = diagnose.diagnose(cfg, rep)
            dg = {"kind": dg["kind"], "topic": dg["topic"], "summary": dg["summary"], "asks": dg["asks"],
                  "steps": [{k: x[k] for k in ("what", "where", "page", "who", "state", "state_name", "have", "todo")} for x in dg["steps"] if x["state"] in ("need", "check")]}
        except Exception:
            dg = None
        text = (f"# {title}\n\n> 這篇是 AI 依客戶實際的問法建立的草稿。**內容要由業務補上**，填好來源與查核日期、送出覆核後才會被引用。\n\n"
                "## 客戶實際的問法\n\n" + "\n".join(f"- {x['question']}（{x['count']} 次）" for x in c[:12]) +
                (f"\n\n## 目前最接近的內容\n\n{related}" if related else "") + "\n\n## 回答\n\n（待補）\n")
        draft = {"title": title, "type": "常見問題", "aliases": [], "tags": ["AI 草稿"], "status": "草稿", "audience": "對客", "owner": "", "source": "", "source_level": "", "checked": "",
                 "valid_from": "", "valid_to": "", "text": text}
        _upsert(store, existing, "note", key, f"知識缺口：「{title}」有 {len(c)} 種問法、共 {total} 次，知識庫沒有答案", {"draft": draft, "questions": qs},
                {"count": total, "sample": rep, "questions": [{"q": x["question"], "n": x["count"]} for x in c[:6]], "related": related, "reason": "相近的問法已合併成一件", "diagnosis": dg,
                 "trail": [_t("外", "接收事件", "客戶問了知識庫沒有答案的問題"), _t("外", "整理背景", f"相近的問法併成一件：{len(c)} 種問法、共 {total} 次" + (f"；最接近的內容是「{related}」" if related else "")),
                           _t("外", "派工", f"背景足夠（門檻 {st['min_count']} 次），交給內迴圈"), _t("內", "重現", "現在再查一次知識庫：仍然沒有答案"),
                           _t("內", "診斷", dg["summary"] if dg else "拆解要補的環節失敗，只整理問法"), _t("內", "實作", "把問法整理成一篇草稿；答案留白，AI 不寫知識內容"), _t("內", "回報", "知識內容不能由 AI 自己驗證：交給業務補上內容並走覆核")]},
                total * 1.2, "中", source, PENDING)
        out["new"] += 0 if ex else 1

    # 3. 回覆品質：同一個情境被按了好幾次 👎
    downs = {}
    for e in store.q("SELECT e.conv_id, c.text, c.reply, c.skills FROM events e JOIN conversations c ON c.id=e.conv_id WHERE e.type='feedback' AND e.data LIKE '%down%' ORDER BY e.id DESC LIMIT 200"):
        skills = [x for x in (e["skills"] or "").split("、") if x]
        for sk in skills[:1] or ["（沒有命中情境）"]:
            downs.setdefault(sk, {})[e["conv_id"]] = e
    for sk, convs in downs.items():
        n, key = len(convs), f"reply:{sk}"
        ex = existing.get(key)
        if n < max(3, st["min_count"]) or ex and (ex["status"] == PENDING and ex["evidence"].get("count") == n or ex["status"] != PENDING and ex["evidence"].get("count", 0) + 3 > n):
            continue
        name = cfg.get("skills", {}).get(sk, {}).get("name", sk)
        rows = list(convs.values())[:4]
        what = "沒有對應情境的問題" if sk.startswith("（") else f"情境〈{name}〉的回覆"
        if ex and ex["status"] != PENDING:
            store.x("UPDATE suggestions SET status=? WHERE id=?", (PENDING, ex["id"]))
        _upsert(store, existing, "reply", key, f"{what}被按了 {n} 次 👎，建議檢視", {"skill": sk},
                {"count": n, "sample": rows[0]["text"], "questions": [{"q": r["text"], "a": _plain(r["reply"])[:120]} for r in rows], "reason": "客戶回饋",
                 "trail": [_t("外", "接收事件", "客戶按了 👎"), _t("外", "整理背景", f"{what}累計 {n} 次，整理出 {len(rows)} 則對話"), _t("外", "派工", "背景足夠（至少 3 次）"),
                           _t("內", "回報", "AI 不改回覆內容：請人到回覆審核檢視")]}, n * 0.8, "中", "客戶回饋", PENDING)
        out["new"] += 0 if ex else 1

    last = store.q("SELECT MAX(id) AS m FROM conversations")[0]["m"] or 0
    store.x("INSERT INTO learn_runs(at,by,conv_max,summary) VALUES(?,?,?,?)", (now(), (by or AI)["name"], last, json.dumps(out, ensure_ascii=False)))
    if by:
        store.audit(by, "執行 AI 學習", "", f"新建議 {out['new']} 件、自動套用 {out['auto']} 件、略過 {out['skipped']} 件" + (f"；模型 {out['model']}" if out["model"] else "；未使用模型"))
    return out


def run_async(store):
    if STATE["running"]:
        return False

    def work():
        try:
            run(store)
        except Exception as e:  # 背景工作失敗不影響對話
            STATE["error"] = str(e)[:200]
    threading.Thread(target=work, daemon=True).start()
    return True


def maybe_run_async(store):
    """每累積 every_n 則新對話，就在背景跑一輪。"""
    st = settings(store.snapshot())
    if not st["enabled"] or STATE["running"]:
        return False
    last = store.q("SELECT conv_max FROM learn_runs ORDER BY id DESC LIMIT 1")
    cur = store.q("SELECT MAX(id) AS m FROM conversations")[0]["m"] or 0
    if cur - (last[0]["conv_max"] if last else 0) >= st["every_n"]:
        return run_async(store)
    return False


# ---------------------------------------------------------------- 給畫面

def waiting(store, cfg, st, rows):
    """外迴圈的「評估／等待」：收到訊號、但背景還不夠，所以還沒派工的事。回傳 (清單, 訊號總數)。"""
    keys, out, total = {r["key"] for r in rows}, [], 0
    for u in store.q("SELECT term,count,sample FROM unmatched ORDER BY count DESC, at DESC"):
        total += 1
        need = st["min_count"] if u["count"] < st["min_count"] else max(3, st["min_count"])
        if f"glossary:{u['term']}" not in keys and u["count"] < need:
            out.append({"kind": "詞庫", "what": f"「{u['term']}」", "have": u["count"], "need": need, "sample": u["sample"]})
    for c in _clusters(cfg, store.q("SELECT * FROM kb_gaps WHERE status='待處理' ORDER BY count DESC, at DESC LIMIT 80"))[0]:
        total += 1
        n = sum(x["count"] for x in c)
        if f"note:{c[0]['question']}" not in keys and n < st["min_count"]:
            out.append({"kind": "知識", "what": c[0]["question"], "have": n, "need": st["min_count"], "sample": ""})
    downs = {}
    for e in store.q("SELECT e.conv_id, c.skills FROM events e JOIN conversations c ON c.id=e.conv_id WHERE e.type='feedback' AND e.data LIKE '%down%' ORDER BY e.id DESC LIMIT 200"):
        downs.setdefault(([x for x in (e["skills"] or "").split("、") if x] or ["（沒有命中情境）"])[0], set()).add(e["conv_id"])
    for sk, convs in downs.items():
        total += 1
        need = max(3, st["min_count"])
        if f"reply:{sk}" not in keys and len(convs) < need:
            out.append({"kind": "回覆品質", "what": cfg.get("skills", {}).get(sk, {}).get("name", sk) + " 的 👎", "have": len(convs), "need": need, "sample": ""})
    return sorted(out, key=lambda w: w["have"] - w["need"], reverse=True), total


def overview(store):
    cfg = store.snapshot()
    st = settings(cfg)
    rows = [_row(r) for r in store.q("SELECT * FROM suggestions ORDER BY score DESC, id DESC")]
    wait, signals = waiting(store, cfg, st, rows)
    week = _week_start()
    pending = [r for r in rows if r["status"] == PENDING]
    reviewed = [r for r in rows if r["status"] in (ACCEPTED, REJECTED) and (r["decided_at"] or "") >= week]
    quota = max(0, int(st["review_cap"]) - len(reviewed))
    auto = sorted([r for r in rows if r["status"] == AUTO], key=lambda r: r["decided_at"] or "", reverse=True)
    done = sorted([r for r in rows if r["status"] in (ACCEPTED, REJECTED, REVERTED)], key=lambda r: r["decided_at"] or "", reverse=True)
    runs = store.q("SELECT * FROM learn_runs ORDER BY id DESC LIMIT 1")
    last = dict(runs[0], summary=json.loads(runs[0]["summary"])) if runs else None
    applied = [r for r in rows if r["status"] in (AUTO, ACCEPTED) and r["kind"] == "glossary"]
    work = [r for r in rows if r["status"] not in (SKIPPED, STALE)]
    return {"waiting": wait[:12], "waiting_total": len(wait),
            "loop": {"signals": signals, "waiting": len(wait), "dispatched": len(work), "retried": sum(1 for r in work if len(r["evidence"].get("attempts") or []) > 1),
                     "verified": sum(1 for r in work if any(a.get("ok") for a in r["evidence"].get("attempts") or [])), "auto": len(auto), "pending": len(pending)},
            "settings": st, "queue": pending[:quota], "backlog": max(0, len(pending) - quota), "pending": len(pending), "reviewed_this_week": len(reviewed),
            "auto": auto[:20], "auto_this_week": sum(1 for r in auto if (r["decided_at"] or "") >= week), "done": done[:15],
            "skipped": sum(1 for r in rows if r["status"] == SKIPPED), "last_run": last, "running": STATE["running"],
            "fixed": sum((r["evidence"].get("replay") or {}).get("changed", 0) for r in applied), "applied": len(applied),
            "concepts": [{"id": g["id"], "name": g["name"], "kind": g.get("kind", "")} for g in cfg.get("glossary", {}).values()],
            "signals": {"unmatched": store.q("SELECT COUNT(*) AS n FROM unmatched")[0]["n"], "gaps": store.q("SELECT COUNT(*) AS n FROM kb_gaps WHERE status='待處理'")[0]["n"]}}


def pending_count(store):
    """導覽列的待審件數＝overview()["queue"] 的長度，但只數兩個數字（每換一頁都會問，不能讀全部訊號）。"""
    st = settings(store.snapshot())
    pend = store.q("SELECT COUNT(*) n FROM suggestions WHERE status=?", (PENDING,))[0]["n"]
    done = store.q("SELECT COUNT(*) n FROM suggestions WHERE status IN (?,?) AND decided_at >= ?", (ACCEPTED, REJECTED, _week_start()))[0]["n"]
    return min(pend, max(0, int(st["review_cap"]) - done))
