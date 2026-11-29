"""主動式 Agent：客戶還沒開口，發生事件時由「主動提醒規則」決定要不要先提醒、帶他去辦。

流程：事件（刷機票、帳單出帳、額度用到八成…）→ 找出監聽這個事件的規則 → 規則條件 → 治理檢查
（高風險不推、行銷同意、夜間不推、每週上限、同一件事不重複）→ 送出或擋下，每一則都留紀錄與原因。
客戶點開提醒後，對話會帶著脈絡開始（規則裡的 ask 是代客戶問的第一句），由一般的 Agent 流程回答。

規則是設定（nudges 集合，走變更單）；事件在 PoC 由模擬產生，正式環境改接行內事件流（交易授權、帳務批次）。
"""
import datetime
import json

from . import expr, reco, rollout
from .connectors import MockBank
from .store import now

EVENTS = {  # 事件種類：代號 → 白話名稱（模擬事件按鈕與規則表單共用）
    "travel_booking": "刷了機票",
    "bill_issued": "帳單出帳",
    "limit_high": "刷卡後額度用到八成",
    "points_expiring": "點數快到期",
    "suspicious_txn": "疑似異常交易",
}
DEFAULTS = {"id": "nudge", "weekly_cap": 3, "quiet_start": 21, "quiet_end": 8, "dedupe_days": 7}


def settings(cfg):
    return dict(DEFAULTS, **(cfg.get("settings", {}).get("nudge") or {}))


def _add_days(d, n):
    return (datetime.date.fromisoformat(d) + datetime.timedelta(days=n)).isoformat()


def sample_event(cfg, cid, kind, hour=10):
    """依模擬客戶的資料產生一個合理的事件（正式環境由行內事件流送進來）。"""
    bank = MockBank(cfg)
    c = bank.customer(cid)
    today = cfg["settings"]["business"]["today"]
    e = {"type": kind, "name": EVENTS.get(kind, kind), "date": today, "hour": int(hour)}
    if kind == "travel_booking":
        e.update(merchant="長榮航空", amount=32000, region="JP", place="日本", travel_date=_add_days(today, 4))  # 這週末出發
    elif kind == "bill_issued":
        b = c["bill"]
        e.update(card=b["card"], amount=b["amount"], due=b["due"])
    elif kind == "limit_high":
        cards = sorted(bank.cards(cid), key=lambda k: -(k["used"] / k["limit"]))
        k = cards[0]
        used = k["used"] + 8000  # 剛刷了一筆 NT$8,000
        e.update(card=k["id"], amount=8000, merchant="Uniqlo", ratio=round(used / k["limit"], 2), pct=round(used / k["limit"] * 100), avail=max(0, k["limit"] - used))
    elif kind == "points_expiring":
        p = c.get("points") or {}
        e.update(points=p.get("expiring", 0), expire=today[:8] + "28" if today[8:] < "28" else _add_days(today, 20))
    elif kind == "suspicious_txn":
        e.update(merchant="不明海外網站", amount=25000, card=bank.cards(cid)[0]["id"])
    return e


def _sent(store, cid, since, rule_id=None):
    sql, args = "SELECT COUNT(*) n FROM nudges_sent WHERE customer_id=? AND status IN ('已送出','已點開') AND at>=?", [cid, since]
    if rule_id:
        sql += " AND rule_id=?"
        args.append(rule_id)
    return store.q(sql, args)[0]["n"]


def fire(store, cfg, cid, event, simulated=True):
    """一個事件進來：逐條規則判斷，回傳每條規則的決定（送出／擋下／不適用）與原因。"""
    cfg, arms = rollout.apply(cfg, cid)  # 推播文案也可以灰度：這位客戶分到新版就用新版文案
    st = settings(cfg)
    bank = MockBank(cfg)
    f = reco.features(cfg, bank, cid)
    funcs = reco._funcs(cfg, bank, cid, cfg["settings"]["business"]["today"])
    now_s = now()
    week_ago = (datetime.datetime.strptime(now_s, "%Y-%m-%d %H:%M:%S") - datetime.timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    rules = sorted((r for r in cfg.get("nudges", {}).values() if r.get("event") == event["type"]), key=lambda r: -r.get("priority", 0))
    out, sent_one = [], False
    for r in rules:
        env = {"e": event, "f": f, "p": cfg["settings"]["business"]["params"]}
        checks = []
        if r.get("status") != "已上架":
            out.append({"rule": r["id"], "name": r["name"], "status": "不適用", "reason": "規則未上架", "checks": []})
            continue
        try:
            for k, src in (r.get("let") or {}).items():
                env[k] = expr.evaluate(src, env, funcs)
            ok = bool(expr.evaluate(r.get("when") or "True", env, funcs))
        except expr.ExprError as ex:
            out.append({"rule": r["id"], "name": r["name"], "status": "不適用", "reason": f"條件寫法有誤：{ex}", "checks": []})
            continue
        if not ok:
            out.append({"rule": r["id"], "name": r["name"], "status": "不適用", "reason": r.get("desc") and f"不符合條件：{r['desc']}" or "不符合條件", "checks": []})
            continue
        # 治理檢查：依序全部列出，第一個沒過的就是擋下的原因
        hour = int(event.get("hour", 10))
        quiet = hour >= st["quiet_start"] or hour < st["quiet_end"]
        dedupe_since = (datetime.datetime.strptime(now_s, "%Y-%m-%d %H:%M:%S") - datetime.timedelta(days=st["dedupe_days"])).strftime("%Y-%m-%d %H:%M:%S")
        checks = [
            ("風險等級", r.get("risk") != "高", "高風險事項不由主動提醒處理，交給專責單位與真人"),
            ("行銷同意", f["consent"] or r.get("service_only"), "客戶未同意接收行銷訊息"),
            ("夜間不推", not quiet, f"{st['quiet_start']}:00–{st['quiet_end']}:00 不推播"),
            ("同一件事不重複", _sent(store, cid, dedupe_since, r["id"]) == 0, f"{st['dedupe_days']} 天內已提醒過同一件事"),
            ("每週上限", _sent(store, cid, week_ago) < st["weekly_cap"], f"本週已提醒 {st['weekly_cap']} 次"),
            ("一次一則", not sent_one, "同一個事件只推最優先的一則"),
        ]
        fail = next((c for c in checks if not c[1]), None)
        trail = [{"check": c[0], "ok": bool(c[1])} for c in checks]
        if fail:
            nid = store.x("INSERT INTO nudges_sent(at,customer_id,rule_id,event,status,reason,text,ask,cta,simulated) VALUES(?,?,?,?,?,?,?,?,?,?)",
                          (now_s, cid, r["id"], json.dumps(event, ensure_ascii=False), "被擋下", f"{fail[0]}：{fail[2]}", "", "", "", int(simulated)))
            out.append({"rule": r["id"], "name": r["name"], "status": "被擋下", "reason": f"{fail[0]}：{fail[2]}", "checks": trail, "id": nid})
            continue
        env["name"] = f.get("name") or ""
        tone = f.get("tone", "簡潔")
        copy = (r.get("copy") or {}).get(tone) or next(iter((r.get("copy") or {}).values()), "")
        try:
            text = expr.render(copy, env, funcs)
            ask = expr.render(r.get("ask", ""), env, funcs)
        except expr.ExprError as ex:
            out.append({"rule": r["id"], "name": r["name"], "status": "不適用", "reason": f"文案寫法有誤：{ex}", "checks": trail})
            continue
        nid = store.x("INSERT INTO nudges_sent(at,customer_id,rule_id,event,status,reason,text,ask,cta,simulated) VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (now_s, cid, r["id"], json.dumps(event, ensure_ascii=False), "已送出", "", text, ask, r.get("cta", "看看怎麼辦"), int(simulated)))
        sent_one = True
        if arms:
            rollout.log(store, cfg, cid, "nudges", r["id"], "shown", simulated=simulated)
        out.append({"rule": r["id"], "name": r["name"], "status": "已送出", "reason": "", "checks": trail, "id": nid, "text": text, "ask": ask, "cta": r.get("cta", "")})
    if not rules:
        out.append({"rule": "", "name": "", "status": "不適用", "reason": "沒有規則監聽這個事件", "checks": []})
    return {"event": event, "results": out}


def inbox(store, cid, limit=10):
    rows = store.q("SELECT id,at,rule_id,event,status,text,ask,cta,opened_at FROM nudges_sent WHERE customer_id=? AND status IN ('已送出','已點開') ORDER BY id DESC LIMIT ?", (cid, limit))
    for r in rows:
        r["event"] = json.loads(r["event"])
    return rows


def open_(store, nid, cid=None):
    r = store.q("SELECT * FROM nudges_sent WHERE id=?", (nid,))
    if not r or (cid and r[0]["customer_id"] != cid):
        return None
    if r[0]["status"] == "已送出":
        store.x("UPDATE nudges_sent SET status='已點開', opened_at=? WHERE id=?", (now(), nid))
        rollout.log(store, store.snapshot(), r[0]["customer_id"], "nudges", r[0]["rule_id"], "click", simulated=r[0]["simulated"])
    return dict(r[0], status="已點開")


def stats(store, cfg, limit=30):
    by = {r["status"]: r["n"] for r in store.q("SELECT status, COUNT(*) n FROM nudges_sent GROUP BY status")}
    names = {k: v["name"] for k, v in cfg.get("nudges", {}).items()}
    per = {}
    for r in store.q("SELECT rule_id, status, COUNT(*) n FROM nudges_sent GROUP BY rule_id, status"):
        d = per.setdefault(r["rule_id"], {"rule": names.get(r["rule_id"], r["rule_id"]), "已送出": 0, "已點開": 0, "被擋下": 0})
        d[r["status"]] = d.get(r["status"], 0) + r["n"]
    recent = store.q("SELECT id,at,customer_id,rule_id,event,status,reason,text FROM nudges_sent ORDER BY id DESC LIMIT ?", (limit,))
    for r in recent:
        r["event"] = json.loads(r["event"])
        r["rule"] = names.get(r["rule_id"], r["rule_id"])
    sent = by.get("已送出", 0) + by.get("已點開", 0)
    return {"sent": sent, "opened": by.get("已點開", 0), "blocked": by.get("被擋下", 0), "open_rate": round(by.get("已點開", 0) / sent * 100, 1) if sent else 0,
            "by_rule": list(per.values()), "recent": recent, "settings": settings(cfg), "events": EVENTS}
