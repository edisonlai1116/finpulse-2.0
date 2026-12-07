"""主動式 Agent：客戶還沒開口，發生事件時由「主動提醒規則」決定要不要先提醒、帶他去辦。

流程：事件（刷機票、帳單出帳、額度用到八成…）→ 找出監聽這個事件的規則 → 規則條件 → 治理檢查
（高風險不推、行銷同意、夜間不推、每週上限、同一件事不重複）→ 送出或擋下，每一則都留紀錄與原因。
客戶點開提醒後，對話會帶著脈絡開始（規則裡的 ask 是代客戶問的第一句），由一般的 Agent 流程回答。

規則是設定（nudges 集合，走變更單）；事件在 PoC 由模擬產生，正式環境改接行內事件流（交易授權、帳務批次）。
"""
import datetime
import json
import re

from . import expr, reco, rollout
from .connectors import MockBank
from .store import now

EVENTS = {  # 事件種類：代號 → 白話名稱（模擬事件按鈕與規則表單共用）
    "travel_booking": "刷了機票",
    "bill_issued": "帳單出帳",
    "limit_high": "刷卡後額度用到八成",
    "points_expiring": "點數快到期",
    "suspicious_txn": "疑似異常交易",
    "campaign_ending": "活動快結束、還沒完成任務",
    "benefit_unused": "權益今年還沒用完",
    "due_soon": "繳款截止前 3 天",
}
DUE_DAYS = 3  # 「繳款截止前 3 天」：正式環境由帳務批次在截止日前 3 天送事件
# 客戶可以說「不要再提醒這類事」的類別（跨對話記住，cust_prefs 表）。疑似異常交易等安全事項不在這裡：本來就不由主動提醒推送，也不能被關掉
TOPICS = {  # 只放行銷性質的提醒；繳款截止前、額度等服務通知（規則標 service_only）為了避免逾期與刷卡被拒，客戶說不要也照常送
    "campaign": ("活動與加碼", ("travel_booking", "campaign_ending")),
    "bill": ("帳單分期建議", ("bill_issued",)),
    "points": ("點數", ("points_expiring",)),
    "benefit": ("權益", ("benefit_unused",)),
}
TOPIC_WORDS = {  # 客戶怎麼說這一類（「不要再提醒活動」）
    "campaign": ("活動", "加碼", "優惠", "任務", "登錄"),
    "bill": ("帳單", "分期"),
    "points": ("點數", "紅利"),
    "benefit": ("權益", "貴賓室"),
}
SERVICE_WORDS = ("繳款", "繳費", "卡費", "截止", "額度", "扣繳")  # 說到這些：服務通知照常送，要講清楚（「不要再提醒繳款」）
TXN_WORDS = ("刷卡通知", "消費通知", "交易通知", "簡訊通知", "刷卡簡訊", "消費簡訊", "刷卡的通知", "消費的通知")  # 交易安全通知不在這裡設定
ALL_WORDS = ("全部", "所有", "任何", "都不要", "通通", "一律", "什麼都", "以後都", "都別", "都不用")
NEG_WORDS = ("不要", "別", "不用", "不想", "不需要", "停", "關", "取消", "好煩", "太多")
ON_RE = re.compile(r"(恢復|重新|打開|開啟|再開|繼續)[^，。,！!？?]{0,4}(提醒|推播|通知)|(提醒|推播|通知)[^，。,！!？?]{0,3}(恢復|打開|開啟)")
PREF_KEY = "mute:"  # cust_prefs.key：mute:bill＝客戶說過不要再提醒帳單與繳款


def topic_of(event_type):
    return next((k for k, (_, evs) in TOPICS.items() if event_type in evs), "")


def muted(store, cid):
    """這位客戶目前說過不要再提醒的類別：{topic: {name, at, via}}。"""
    out = {}
    for r in store.q("SELECT key, value, at, via FROM cust_prefs WHERE customer_id=? AND key LIKE 'mute:%'", (cid,)):
        t = r["key"][len(PREF_KEY):]
        if r["value"] == "1" and t in TOPICS:
            out[t] = {"name": TOPICS[t][0], "at": r["at"], "via": r["via"]}
    return out


def set_mute(store, cid, topics, on, via="", conv_id=None):
    """記下（on=True）或取消（on=False）客戶的「不要再提醒」；同一類只留最新一筆（改回來時留著時間，看得到客戶什麼時候恢復）。"""
    for t in topics:
        if t not in TOPICS:
            continue
        store.x("INSERT OR REPLACE INTO cust_prefs(customer_id, key, value, at, via, conv_id) VALUES(?,?,?,?,?,?)",
                (cid, PREF_KEY + t, "1" if on else "0", now(), via, conv_id))
    return muted(store, cid)


def mute_summary(store, cfg):
    """「推薦與文案 → 主動提醒」：各類別有多少位客戶說過不要再提醒，分母是收到過這類提醒的人（PM 看得到哪一類最惹人煩）。
    demo：說不要的全是示範客戶（PoC 只有示範客戶能按同意），畫面要標示範資料、不能當成果。"""
    rows = store.q("SELECT key, customer_id FROM cust_prefs WHERE key LIKE 'mute:%' AND value='1'")
    by, demo = {}, set(cfg.get("mock_customers") or {})
    for r in rows:
        by.setdefault(r["key"][len(PREF_KEY):], set()).add(r["customer_id"])
    ev_of = {k: x.get("event") for k, x in (cfg.get("nudges") or {}).items()}
    got = {}
    for r in store.q("SELECT DISTINCT rule_id, customer_id FROM nudges_sent WHERE status IN ('已送出','已點開')"):
        got.setdefault(topic_of(ev_of.get(r["rule_id"], "")), set()).add(r["customer_id"])
    out = [{"topic": k, "name": v[0], "n": len(by.get(k, ())), "got": len(got.get(k, ()))} for k, v in TOPICS.items()]
    allc = set().union(*by.values()) if by else set()
    return {"items": out, "demo": bool(allc) and allc <= demo}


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
    elif kind in ("campaign_ending", "benefit_unused"):
        # 和行員話題同一套算法（fp/talk.py）：持有、沒暫停的卡，活動還沒完成／權益還有剩；沒有就送一個「沒有符合」的事件，規則照樣判斷給人看
        from . import talk
        sig = "camp_ending" if kind == "campaign_ending" else "benefit_left"
        got = talk._signals(cfg, bank, cid, reco.features(cfg, bank, cid), sig, today, cfg["settings"]["business"]["this_month"])
        if kind == "campaign_ending":
            k = got[0] if got else {}
            camp = next((c for c in cfg.get("campaigns", {}).values() if c.get("name") == k.get("name")), {})
            e.update(campaign=camp.get("id", ""), title=k.get("name", ""), card=k.get("card", ""), end=k.get("end", ""), days=k.get("days", 999),
                     rate=k.get("rate", 0), cap=k.get("cap", 0), scope=k.get("scope", ""), todo=k.get("todo", ""))
        else:
            k = got[0] if got else {}
            e.update(card=k.get("card", ""), lounge=k.get("lounge", 0))
    elif kind == "due_soon":
        b = bank.statement(cid)
        due = b["due"]
        e.update(card=b["card"], amount=b["amount"], due=due, autopay=bool(b.get("autopay")), paid=b.get("paid") or 0,
                 paid_known=b.get("paid") is not None, days=DUE_DAYS, date=_add_days(due, -DUE_DAYS))
    return e


def _sent(store, cid, since, rule_ids=None):
    sql, args = "SELECT COUNT(*) n FROM nudges_sent WHERE customer_id=? AND status IN ('已送出','已點開') AND at>=?", [cid, since]
    if rule_ids:
        sql += " AND rule_id IN (" + ",".join("?" * len(rule_ids)) + ")"
        args += list(rule_ids)
    return store.q(sql, args)[0]["n"]


def _same(cfg, r):
    """「同一件事」：同一條規則，或推同一則內容的規則（例如刷機票與活動快結束都在講同一檔海外加碼，7 天內只講一次）。"""
    return sorted({r["id"]} | ({k for k, x in cfg.get("nudges", {}).items() if x.get("offer") == r["offer"]} if r.get("offer") else set()))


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
    mutes = muted(store, cid)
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
        topic = topic_of(event["type"])
        off = None if r.get("service_only") else mutes.get(topic)  # 服務通知（繳款截止前、額度）客戶說不要也照常送
        checks = [
            ("風險等級", r.get("risk") != "高", "高風險事項不由主動提醒處理，交給專責單位與真人"),
            ("客戶說過不要", not off, f"客戶 {off['at'][5:10].replace('-', '/')} 說過不要再提醒「{off['name']}」這類事" if off else ""),
            ("行銷同意", f["consent"] or r.get("service_only"), "客戶未同意接收行銷訊息"),
            ("夜間不推", not quiet, f"{st['quiet_start']}:00–{st['quiet_end']}:00 不推播"),
            ("同一件事不重複", _sent(store, cid, dedupe_since, _same(cfg, r)) == 0, f"{st['dedupe_days']} 天內已提醒過同一件事"),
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
        d = per.setdefault(r["rule_id"], {"id": r["rule_id"], "rule": names.get(r["rule_id"], r["rule_id"]), "已送出": 0, "已點開": 0, "被擋下": 0})
        d[r["status"]] = d.get(r["status"], 0) + r["n"]
    recent = store.q("SELECT id,at,customer_id,rule_id,event,status,reason,text FROM nudges_sent ORDER BY id DESC LIMIT ?", (limit,))
    for r in recent:
        r["event"] = json.loads(r["event"])
        r["rule"] = names.get(r["rule_id"], r["rule_id"])
    sent = by.get("已送出", 0) + by.get("已點開", 0)
    return {"sent": sent, "opened": by.get("已點開", 0), "blocked": by.get("被擋下", 0), "open_rate": round(by.get("已點開", 0) / sent * 100, 1) if sent else 0,
            "by_rule": list(per.values()), "recent": recent, "settings": settings(cfg), "events": EVENTS, "muted": mute_summary(store, cfg)}
