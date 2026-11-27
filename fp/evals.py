"""評測：固定題目＋預期結果。

三個用途：
  1. 隨時重跑，確認改資料、規則、模型之後沒有改壞
  2. 核准變更前的「影響評估」：把變更套在副本上跑一次，列出哪些題目的結果會變
  3. 回覆審核發現的問題可以加進題庫，之後不會再犯
"""
import json

from . import governance, runtime
from .store import now


def run_one(store, cfg, t):
    session, res = {}, None
    for text in t["turns"]:
        res = runtime.turn(store, t["customer"], text, channel=t.get("channel", "cust"), cfg=cfg, log=False, session=session)
    reply = runtime.reply_text(res)
    missing_skill = [s for s in t.get("expect_skills", []) if s not in res["meta"]["skills"]]
    missing = [e for e in t.get("expect_contains", []) if e not in reply]
    forbidden = [e for e in t.get("expect_not", []) if e in reply]
    why = []
    if missing_skill:
        why.append("情境未命中：" + "、".join(missing_skill))
    if missing:
        why.append("答案缺少「" + "、".join(missing) + "」")
    if forbidden:
        why.append("答案不應出現「" + "、".join(forbidden) + "」")
    return {"id": t["id"], "customer": t["customer"], "question": " → ".join(t["turns"]), "ok": not why, "why": "；".join(why), "reply": reply,
            "skills": res["meta"]["skills"]}


def run(store, cfg=None, user=None, save=True):
    cfg = cfg or store.snapshot()
    rows = [run_one(store, cfg, t) for t in cfg.get("tests", {}).values()]
    out = {"passed": sum(r["ok"] for r in rows), "total": len(rows), "rows": rows, "at": now()}
    if save:
        store.x("INSERT INTO evalruns(at,by,passed,total,rows) VALUES(?,?,?,?,?)",
                (out["at"], (user or {}).get("name", "system"), out["passed"], out["total"], json.dumps(rows, ensure_ascii=False)))
        if user:
            store.audit(user, "執行評測", f"{out['passed']}／{out['total']} 通過")
    return out


def last(store):
    rows = store.q("SELECT * FROM evalruns ORDER BY id DESC LIMIT 1")
    if not rows:
        return None
    r = rows[0]
    r["rows"] = json.loads(r["rows"])
    return r


def impact(store, change_id):
    """核准前影響評估：比較變更前後，哪些題目的通過與否或答案內容會變。"""
    ch = governance.get_change(store, change_id)
    base = run(store, save=False)
    cand = run(store, cfg=governance.candidate_cfg(store, ch), save=False)
    changed = []
    for b, c in zip(base["rows"], cand["rows"]):
        if b["reply"] != c["reply"] or b["ok"] != c["ok"]:
            changed.append({"id": b["id"], "question": b["question"], "before_ok": b["ok"], "after_ok": c["ok"],
                            "before": b["reply"], "after": c["reply"], "why": c["why"]})
    return {"change_id": change_id, "before_passed": base["passed"], "after_passed": cand["passed"], "total": base["total"],
            "changed": changed, "regressions": sum(1 for c in changed if c["before_ok"] and not c["after_ok"])}
