"""成效報告：PoC 要回答「有沒有用、穩不穩、花多少」，用同一批對話紀錄算出來，並對照事先訂好的驗收門檻。

門檻放在設定（settings/poc），先訂再看結果；樣本太少或含模擬流量時不判定達標與否，照實標示。
"""
import csv
import html
import io
import json

from .store import now

MIN_SAMPLE = 30
PLAN_MIN = 20  # 模型規劃：至少嘗試這麼多題才下「採用率」的結論
TARGETS = [  # 代號、名稱、方向、預設門檻、單位
    ("answer_rate", "回答率", ">=", 80, "%"), ("handoff_rate", "轉真人率", "<=", 20, "%"), ("satisfaction", "滿意度（按讚占比）", ">=", 80, "%"),
    ("fcr", "線上一次解決率", ">=", 80, "%"), ("eval_pass", "題庫通過率", ">=", 85, "%"), ("p95_latency_ms", "回覆時間（95% 的對話在這之內）", "<=", 5000, "毫秒"), ("review_backlog", "待審回覆", "<=", 30, "則"),
]
# 線上一次解決率（自訂定義）：一段對話（同一個工作階段）裡每一則都答得出來、沒有轉真人、沒有被按 👎，就算在線上一次解決。
# 量不到「客戶之後有沒有再打電話」，所以偏樂觀；正式上線後應改接客服系統，以「N 天內沒有就同一件事再聯絡」為準。
# 同業參考：星展台灣 i 客服導入生成式 AI 後約八成需求線上解決（星展銀行新聞稿 2026/9/22）。
FCR_PEER = {"value": 80, "text": "同業參考：星展台灣 i 客服約八成需求線上解決", "source": "https://www.dbs.com/newsroom/20260922_TW_DBS_digibot_customer_experience"}
SCOPES = {"all": "全部對話", "real": "只看實際對話", "sim": "只看模擬流量"}
# 業務成效（主管看的第二排）：推薦與主動提醒帶來多少件「完成」（申辦、完成登錄、預約…，由 App 回報、記在 reco_funnel）。
# 期間與「多少人看到才判定」沿用推薦成效的設定（settings/poc.funnel 的 days、min_shown）；門檻放 settings/poc.targets，示意值。
BIZ = [("reco_done", "推薦帶來的完成", ">=", 30, "人"), ("reco_rate", "推薦轉換率（完成／看到）", ">=", 1, "%"), ("nudge_open", "主動提醒點開率", ">=", 15, "%")]
NOT_BIZ_ACTS = ("mute_nudges", "unmute_nudges")  # 客戶設定偏好不算業務成果


def targets(cfg):
    doc = (cfg.get("settings") or {}).get("poc") or {}
    return {k: (doc.get("targets") or {}).get(k, d) for k, _, _, d, _ in TARGETS + BIZ}


def check_targets(doc):
    ab = doc.get("ab")  # 灰度發布的判定門檻（見 fp/rollout.py）
    if ab is not None:
        if not isinstance(ab, dict):
            return "灰度設定格式不對"
        for k, lo, hi, label in (("min_per_arm", 10, 1000000, "每組至少幾位客戶"), ("conv_min_per_arm", 5, 100000, "每組至少幾則對話"), ("min_harm_pp", 0, 100, "至少差幾個百分點才算變差")):
            v = ab.get(k)
            if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi):
                return f"「{label}」要是 {lo}～{hi} 的整數"
        if "auto_stop" in ab and not isinstance(ab["auto_stop"], bool):
            return "「新版變差自動退回」只能是 是／否"
    t = doc.get("targets")
    if not isinstance(t, dict):
        return "缺少 targets"
    for k, name, _, _, unit in TARGETS + BIZ:
        v = t.get(k)
        if v is None and (k == "fcr" or k in dict((b[0], 1) for b in BIZ)):  # 舊版設定沒有這一項：沿用預設門檻
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0 or (unit == "%" and v > 100):
            return f"「{name}」要是合理的數字"
    return None


def _where(scope, a=""):
    return {"all": "", "real": f" AND {a}simulated=0", "sim": f" AND {a}simulated=1"}[scope]


def _nearest(store, where, n, q=0.95):
    """第 q 百分位（最近序位，和原本「排序後取 int(n×q)−1」同一個定義）：只拿一個值，不把整欄讀進來。"""
    if not n:
        return None
    r = store.q(f"SELECT latency_ms v FROM conversations WHERE 1=1{where} ORDER BY latency_ms LIMIT 1 OFFSET ?", (max(0, int(n * q) - 1),))
    return r[0]["v"] if r else None


def build(store, cfg, scope="all"):
    """全部用 SQL 彙總（GROUP BY／SUM），不把整張對話表與事件表讀進來（審查 V9）：
    10 萬則對話時從約 1 秒、每次佔住資料庫鎖整段時間，改成幾個短查詢，看報告時客戶發問不用排隊。"""
    scope = scope if scope in SCOPES else "all"
    w, wc = _where(scope), _where(scope, "c.")
    MEAS = "usage_kind IN ('rule','model')"
    a = store.q(f"""SELECT COUNT(*) n, COALESCE(SUM(ok),0) ok, COALESCE(SUM(handoff),0) ho, COALESCE(SUM(simulated),0) sim,
        COALESCE(SUM(CASE WHEN review_status='待審' THEN 1 ELSE 0 END),0) rv,
        COALESCE(SUM(CASE WHEN guards IN ('','[]') THEN 0 ELSE 1 END),0) gh,
        COALESCE(SUM(CASE WHEN skills IS NULL OR skills='' THEN 1 ELSE 0 END),0) fb,
        COALESCE(SUM(CASE WHEN {MEAS} THEN 1 ELSE 0 END),0) meas, COALESCE(SUM(CASE WHEN {MEAS} THEN tokens ELSE 0 END),0) tok,
        COALESCE(SUM(CASE WHEN {MEAS} THEN cost ELSE 0 END),0) cost, COALESCE(SUM(CASE WHEN {MEAS} THEN latency_ms ELSE 0 END),0) lat_sum,
        COALESCE(SUM(CASE WHEN usage_kind='model' THEN 1 ELSE 0 END),0) wm
        FROM conversations WHERE 1=1{w}""")[0]
    tot = store.q("SELECT COUNT(*) n, COALESCE(SUM(simulated),0) sim FROM conversations")[0]
    sim_n = tot["sim"]
    n = a["n"]
    pct = lambda k, d=None: round(k / (n if d is None else d) * 100, 1) if (n if d is None else d) else 0
    first = store.q(f"SELECT at FROM conversations WHERE 1=1{w} ORDER BY id LIMIT 1")
    last = store.q(f"SELECT at FROM conversations WHERE 1=1{w} ORDER BY id DESC LIMIT 1")
    up = down = clicked = 0
    downs = set()
    plans = []
    shown = store.q(f"SELECT COUNT(*) n FROM events e JOIN conversations c ON c.id=e.conv_id WHERE e.type='reco_shown'{wc}")[0]["n"]
    for e in store.q(f"SELECT e.conv_id, e.type, e.data FROM events e JOIN conversations c ON c.id=e.conv_id "
                     f"WHERE e.type IN ('feedback','cta_click','planner'){wc} ORDER BY e.id"):
        d = json.loads(e["data"] or "{}")
        if e["type"] == "feedback":
            up += d.get("value") == "up"
            down += d.get("value") == "down"
            if d.get("value") == "down":
                downs.add(e["conv_id"])
        elif e["type"] == "cta_click" and d.get("offer"):
            clicked += 1
        elif e["type"] == "planner":
            plans.append(d)
    n_meas, n_model = a["meas"], a["wm"]
    p95_model = _nearest(store, w + " AND usage_kind='model'", n_model)  # 回覆時間的門檻是給「接上模型」訂的：只看真的呼叫模型的對話
    p95_all = _nearest(store, w + f" AND {MEAS}", n_meas)  # 舊版資料庫的用量與時間是估算值（est），不算進來
    ev = store.q("SELECT passed,total,at FROM evalruns ORDER BY id DESC LIMIT 1")
    ch_names = {c["id"]: c["name"] for c in cfg["channels"].values()}
    sk_names = {s["id"]: s["name"] for s in cfg["skills"].values()}
    by_ch, by_sk, by_day = {}, {}, {}
    for r in store.q(f"SELECT channel, COUNT(*) n, SUM(ok) ok, SUM(handoff) ho FROM conversations WHERE 1=1{w} GROUP BY channel ORDER BY MIN(id)"):
        by_ch[r["channel"]] = {"name": ch_names.get(r["channel"], r["channel"]), "n": r["n"], "ok": r["ok"], "handoff": r["ho"]}
    for r in store.q(f"SELECT skills, COUNT(*) n, SUM(ok) ok FROM conversations WHERE 1=1{w} GROUP BY skills ORDER BY MIN(id)"):
        for sk in filter(None, (r["skills"] or "").split("、")):
            k = by_sk.setdefault(sk, {"name": sk_names.get(sk, sk), "n": 0, "ok": 0})
            k["n"] += r["n"]
            k["ok"] += r["ok"]
    for r in store.q(f"SELECT substr(at,1,10) d, COUNT(*) n FROM conversations WHERE 1=1{w} GROUP BY d"):
        by_day[r["d"]] = r["n"]
    cost = round(a["cost"], 2)
    # 線上一次解決：同一段對話每一則都答得出來、沒有轉真人、沒有被按 👎
    sx = store.q(f"SELECT COUNT(*) n, COALESCE(SUM(good),0) g FROM (SELECT session_id, (MIN(ok)=1 AND MAX(handoff)=0) good FROM conversations WHERE 1=1{w} GROUP BY session_id)")[0]
    n_sess, good = sx["n"], sx["g"]
    dl = sorted(downs)
    down_sess = set()
    for i in range(0, len(dl), 500):
        chunk = dl[i:i + 500]
        down_sess |= {r["session_id"] for r in store.q(f"SELECT DISTINCT session_id FROM conversations WHERE id IN ({','.join('?' * len(chunk))})", chunk)}
    if down_sess:
        sl = list(down_sess)
        for i in range(0, len(sl), 500):
            chunk = sl[i:i + 500]
            nulls = None in chunk
            chunk = [x for x in chunk if x is not None]
            cond = " OR ".join(filter(None, [f"session_id IN ({','.join('?' * len(chunk))})" if chunk else "", "session_id IS NULL" if nulls else ""]))
            good -= store.q(f"SELECT COUNT(*) n FROM (SELECT session_id FROM conversations WHERE ({cond}){w} GROUP BY session_id HAVING MIN(ok)=1 AND MAX(handoff)=0)", chunk)[0]["n"]
    val = {"answer_rate": pct(a["ok"]), "handoff_rate": pct(a["ho"]),
           "satisfaction": pct(up, up + down) if up + down else None, "eval_pass": round(ev[0]["passed"] / ev[0]["total"] * 100, 1) if ev and ev[0]["total"] else None,
           "p95_latency_ms": p95_model, "review_backlog": a["rv"],
           "fcr": pct(good, n_sess) if n_sess else None}
    tg, real_n = targets(cfg), n - a["sim"]
    checks = []
    for k, name, op, _, unit in TARGETS:
        v, goal = val[k], tg[k]
        if k == "p95_latency_ms" and n and not n_model:
            state, why = "未使用模型", f"期間內的對話都沒有呼叫模型（規則草稿實測 p95 {p95_all or 0:,} 毫秒），不能代表接上模型後的回覆時間，不判定"
        elif k == "p95_latency_ms" and n_model and n_model < MIN_SAMPLE:
            state, why = "樣本不足", f"只有 {n_model} 則對話有呼叫模型，至少 {MIN_SAMPLE} 則才判定"
        elif v is None:
            state, why = "尚無資料", {"satisfaction": "還沒有人按讚或倒讚", "eval_pass": "還沒有執行評測"}.get(k, "沒有對話")
        elif k == "fcr" and n_sess < MIN_SAMPLE:
            state, why = "樣本不足", f"只有 {n_sess} 段對話，至少 {MIN_SAMPLE} 段才判定"
        elif k not in ("eval_pass",) and n < MIN_SAMPLE:
            state, why = "樣本不足", f"只有 {n} 則對話，至少 {MIN_SAMPLE} 則才判定"
        elif k == "satisfaction" and up + down < 10:
            state, why = "樣本不足", f"只有 {up + down} 筆評價，至少 10 筆才判定"
        elif k != "eval_pass" and real_n < n:  # 含模擬流量：數字只示範「算得出來」，達到門檻也不算成果
            state, why = "僅示範", "含模擬流量，" + ("數字達到門檻也不算成果" if (v >= goal if op == ">=" else v <= goal) else "數字未達門檻") + "；改看「只看實際對話」"
        else:
            state, why = ("達標" if (v >= goal if op == ">=" else v <= goal) else "未達標"), ""
        if k == "fcr":
            why = "；".join(filter(None, [why, f"{n_sess} 段對話；{FCR_PEER['text']}（定義不同，僅供參考）"]))
        checks.append({"id": k, "name": name, "op": "不低於" if op == ">=" else "不高於", "goal": goal, "unit": unit, "value": v, "state": state, "why": why})
    bz = biz(store, cfg, scope)
    api = store.q("SELECT client_id, SUM(calls) calls, SUM(errors) errors, SUM(limited) limited FROM api_usage GROUP BY client_id")
    names = {c["id"]: c["name"] for c in (cfg.get("api_clients") or {}).values()}
    return {
        "at": now(), "scope": scope, "scope_name": SCOPES[scope], "scopes": SCOPES, "n": n, "real": real_n, "simulated": n - real_n, "all_simulated": sim_n, "all": tot["n"],
        "period": [first[0]["at"][:10], last[0]["at"][:10]] if n else [], "values": val, "checks": checks, "min_sample": MIN_SAMPLE,
        "caveat": (("這份報告含 " + str(n - real_n) + " 則模擬流量，數字只能說明「系統算得出這些指標」，不能當成 PoC 的成果。" if n - real_n else "") if n else "還沒有對話紀錄。")
                  + (("業務成效含模擬客戶（推薦成效或主動提醒的模擬流量），只示範算得出來。") if scope != "real" and bz["simulated"] else ""),
        "feedback": {"up": up, "down": down}, "sessions": n_sess, "fcr_peer": FCR_PEER, "reco": {"shown": shown, "clicked": clicked, "ctr": pct(clicked, shown)},
        "usage": {"avg_latency_ms": round(a["lat_sum"] / n_meas) if n_meas else 0, "tokens": a["tok"], "cost": cost, "cost_per_conv": round(cost / n_meas, 3) if n_meas else 0,
                  "with_model": n_model, "estimated_old": n - n_meas,
                  "guard_hits": a["gh"], "fallback_rate": pct(a["fb"])},
        "by_channel": [dict(d, answer_rate=round(d["ok"] / d["n"] * 100, 1), handoff_rate=round(d["handoff"] / d["n"] * 100, 1)) for d in by_ch.values()],
        "by_skill": [dict(d, answer_rate=round(d["ok"] / d["n"] * 100, 1)) for d in sorted(by_sk.values(), key=lambda d: -d["n"])[:12]],
        "by_day": [{"day": k, "n": v} for k, v in sorted(by_day.items())][-31:],
        "api": [{"name": names.get(a["client_id"], a["client_id"]), "calls": a["calls"] or 0, "errors": a["errors"] or 0, "limited": a["limited"] or 0} for a in api],
        "planner": _plan_stats(plans, n),
        "biz": bz,
        "backlog": {"kb_gaps": store.q("SELECT COUNT(*) n FROM kb_gaps WHERE status='待處理'")[0]["n"], "unmatched": store.q("SELECT COUNT(*) n FROM unmatched")[0]["n"],
                    "changes": store.q("SELECT COUNT(*) n FROM changes WHERE status='待覆核'")[0]["n"]},
        "cost_note": "只算真的呼叫模型的用量（沒有接模型的對話是 0）；回覆時間是實測值。" + (f"另有 {n - n_meas} 則是舊版留下的對話，當時的用量與時間是估算值，沒有算進來。" if n - n_meas else ""),
    }


def biz(store, cfg, scope="all"):
    """業務成效：推薦看到 → 完成（以人數計、點擊後歸因期內才算推薦帶來）、各種完成（申辦、登錄…）推薦帶來與其他管道、
    主動提醒送出與點開、提醒點開後完成同一則推薦內容的人數、AI 代客戶辦理完成的件數。樣本不足或含模擬一律照標，不顯示成達標。"""
    from . import funnel
    fs = funnel.settings(cfg)
    days, min_n, win = int(fs["days"]), int(fs["min_shown"]), int(fs["window_days"])
    since = funnel._ago(days)
    w = _where(scope)
    st = {r["stage"]: (r["n"], r["s"]) for r in store.q(
        f"SELECT stage, COUNT(DISTINCT customer_id) n, COUNT(DISTINCT CASE WHEN simulated=1 THEN customer_id END) s FROM reco_funnel WHERE at>=? AND rule<>''{w} GROUP BY stage", (since,))}
    shown, click, done = (st.get(k, (0, 0))[0] for k in funnel.STAGES)
    sim_f = max([v[1] for v in st.values()] + [0])
    offers = cfg.get("offers") or {}
    goals = {}
    for r in store.q(f"SELECT offer, rule<>'' byreco, COUNT(DISTINCT customer_id) n FROM reco_funnel WHERE at>=? AND stage='convert'{w} GROUP BY offer, byreco", (since,)):
        g = goals.setdefault(funnel.goal(offers.get(r["offer"])), {"reco": 0, "other": 0})
        g["reco" if r["byreco"] else "other"] += r["n"]
    nb = {r["status"]: (r["n"], r["s"] or 0) for r in store.q(f"SELECT status, COUNT(*) n, SUM(simulated) s FROM nudges_sent WHERE at>=?{w} GROUP BY status", (since,))}
    sent = nb.get("已送出", (0, 0))[0] + nb.get("已點開", (0, 0))[0]
    opened = nb.get("已點開", (0, 0))[0]
    sim_n = sum(v[1] for k, v in nb.items() if k in ("已送出", "已點開"))
    # 提醒帶來的完成：客戶點開某則提醒後 N 天內，完成了那條提醒規則綁的推薦內容（例如活動快結束 → 完成登錄）
    rule_offer = {k: x.get("offer") for k, x in (cfg.get("nudges") or {}).items() if x.get("offer")}
    opens = {}
    for r in store.q(f"SELECT customer_id, rule_id, opened_at FROM nudges_sent WHERE status='已點開' AND opened_at>=?{w}", (funnel._ago(days + win),)):
        if rule_offer.get(r["rule_id"]):
            opens.setdefault((r["customer_id"], rule_offer[r["rule_id"]]), []).append(r["opened_at"])
    nudge_done = set()
    if opens:
        for r in store.q(f"SELECT customer_id, offer, at FROM reco_funnel WHERE stage='convert' AND at>=?{w}", (since,)):
            ts = opens.get((r["customer_id"], r["offer"]))
            if ts and any(t <= r["at"] and t >= _minus(r["at"], win) for t in ts):
                nudge_done.add((r["customer_id"], r["offer"]))
    wc = {"all": "", "real": " AND COALESCE(v.simulated,0)=0", "sim": " AND v.simulated=1"}[scope]
    acts = store.q(f"SELECT c.action name, COUNT(*) n FROM consents c LEFT JOIN conversations v ON v.id=c.conv_id WHERE c.at>=? AND c.result='完成' "
                   f"AND c.tool NOT IN ({','.join('?' * len(NOT_BIZ_ACTS))}){wc} GROUP BY c.action ORDER BY n DESC", (since,) + NOT_BIZ_ACTS)
    tg = targets(cfg)
    val = {"reco_done": done, "reco_rate": round(done / shown * 100, 2) if shown else None, "nudge_open": round(opened / sent * 100, 1) if sent else None}
    checks = []
    for k, name, op, _, unit in BIZ:
        v, goal = val[k], tg[k]
        base, sim = (sent, sim_n) if k == "nudge_open" else (shown, sim_f)
        if v is None or not base:
            state, why = "尚無資料", "這段期間沒有送出提醒" if k == "nudge_open" else "這段期間沒有推薦被看到"
        elif base < min_n:
            state, why = "樣本不足", f"只有 {base:,} {'則提醒' if k == 'nudge_open' else '位客戶看到推薦'}，至少 {min_n} 才判定"
        elif sim:
            state, why = "僅示範", "含模擬流量，" + ("數字達到門檻也不算成果" if v >= goal else "數字未達門檻") + "；改看「只看實際對話」"
        else:
            state, why = ("達標" if v >= goal else "未達標"), ""
        checks.append({"id": k, "name": name, "op": "不低於", "goal": goal, "unit": unit, "value": v, "state": state, "why": why})
    return {"days": days, "window_days": win, "checks": checks, "funnel": {"shown": shown, "click": click, "done": done},
            "goals": [{"goal": g, "reco": v["reco"], "other": v["other"]} for g, v in sorted(goals.items(), key=lambda e: -sum(e[1].values()))],
            "nudge": {"sent": sent, "opened": opened, "done": len(nudge_done)}, "actions": acts, "simulated": bool(sim_f or sim_n),
            "how": f"最近 {days} 天、以人數計：點擊推薦後 {win} 天內完成才算推薦帶來的；提醒點開後 {win} 天內完成同一則推薦內容才算提醒帶來的。完成由 App 回報（申辦送出、完成登錄、預約）。"}


def _minus(at, days):
    import datetime
    try:
        return (datetime.datetime.strptime(at[:19], "%Y-%m-%d %H:%M:%S") - datetime.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""


def _plan_stats(plans, n):
    """模型規劃模式：多少題交給模型、採用幾題、沒採用的原因、等待時間（p95）與 tokens。不設驗收門檻，只有樣本夠才寫結論。"""
    t = len(plans)
    used = [p for p in plans if p.get("used")]
    ms = sorted(p.get("ms", 0) for p in plans if not p.get("error"))
    why = {}
    for p in plans:
        if not p.get("used"):
            k = p.get("why") or "其他"
            k = k.split("（")[0]
            why[k] = why.get(k, 0) + 1
    out = {"tried": t, "used": len(used), "errors": sum(1 for p in plans if p.get("error")), "trigger_rate": round(t / n * 100, 1) if n else 0,
           "adoption": round(len(used) / t * 100, 1) if t else None, "p95_ms": ms[max(0, int(len(ms) * 0.95) - 1)] if ms else None,
           "avg_tokens": round(sum(p.get("tokens", 0) for p in used) / len(used)) if used else 0, "avg_steps": round(sum(p.get("steps", 0) for p in used) / len(used), 1) if used else 0,
           "reasons": sorted(([k, v] for k, v in why.items()), key=lambda x: -x[1])[:5], "min": PLAN_MIN,
           "retried": sum(1 for p in plans if p.get("retried")), "retry_ok": sum(1 for p in plans if p.get("retry_ok"))}  # 第一次被退回、讓模型改一次的題數與改好的題數
    out["state"] = "尚無資料" if not t else ("樣本不足" if t < PLAN_MIN else "可判讀")
    return out


def _fmt(c):
    return "—" if c["value"] is None else f"{c['value']:,}{'%' if c['unit'] == '%' else ' ' + c['unit']}"


def _plan_line(p):
    if not p["tried"]:
        return "這段期間沒有交給模型規劃的題目（沒接模型，或沒有需要安排步驟的問題）。"
    s = f"交給模型 {p['tried']} 題（占 {p['trigger_rate']}%），採用 {p['used']} 題"
    if p["adoption"] is not None:
        s += f"（{p['adoption']}%）"
    s += (f"（其中 {p['retry_ok']} 題是第一次被退回、讓模型改一次後才採用；改了仍不行 {p['retried'] - p['retry_ok']} 題）" if p.get("retried") else "")
    s += f"、模型失敗 {p['errors']} 題；等待時間 p95 {p['p95_ms'] or 0:,} 毫秒；採用的平均 {p['avg_tokens']:,} tokens、查 {p['avg_steps']} 次。"
    if p["reasons"]:
        s += "沒採用的原因：" + "、".join(f"{k} {v}" for k, v in p["reasons"]) + "。"
    if p["state"] == "樣本不足":
        s += f"（不到 {p['min']} 題，先不下結論）"
    return s


def to_csv(d):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["FinPulse Agent Platform 成效報告", d["at"], d["scope_name"], f"{d['n']} 則對話（實際 {d['real']}、模擬 {d['simulated']}）"])
    if d["caveat"]:
        w.writerow([d["caveat"]])
    w.writerow([])
    w.writerow(["驗收指標", "門檻", "目前", "結果", "說明"])
    for c in d["checks"]:
        w.writerow([c["name"], f"{c['op']} {c['goal']}{'%' if c['unit'] == '%' else ' ' + c['unit']}", _fmt(c), c["state"], c["why"]])
    b = d.get("biz")
    if b:
        w.writerow([])
        w.writerow([f"業務成效（最近 {b['days']} 天）", "門檻", "目前", "結果", "說明"])
        for c in b["checks"]:
            w.writerow([c["name"], f"{c['op']} {c['goal']}{'%' if c['unit'] == '%' else ' ' + c['unit']}", _fmt(c), c["state"], c["why"]])
        for g in b["goals"]:
            w.writerow([g["goal"], "推薦帶來", g["reco"], "其他管道（含主動提醒）", g["other"]])
        w.writerow(["主動提醒", "送出", b["nudge"]["sent"], "點開", b["nudge"]["opened"], "點開後完成", b["nudge"]["done"]])
        for a in b["actions"]:
            w.writerow(["AI 代客戶辦理", a["name"], a["n"]])
        w.writerow([b["how"]])
    w.writerow([])
    w.writerow(["通路", "對話數", "回答率%", "轉真人率%"])
    for r in d["by_channel"]:
        w.writerow([r["name"], r["n"], r["answer_rate"], r["handoff_rate"]])
    w.writerow([])
    w.writerow(["情境", "次數", "回答率%"])
    for r in d["by_skill"]:
        w.writerow([r["name"], r["n"], r["answer_rate"]])
    w.writerow([])
    w.writerow(["日期", "對話數"])
    for r in d["by_day"]:
        w.writerow([r["day"], r["n"]])
    w.writerow([])
    u = d["usage"]
    w.writerow(["模型規劃模式", _plan_line(d["planner"])])
    w.writerow([])
    w.writerow(["平均回覆毫秒", u["avg_latency_ms"], "token", u["tokens"], "成本 NT$", u["cost"], "每則成本", u["cost_per_conv"], d["cost_note"]])
    return ("﻿" + buf.getvalue()).encode("utf-8")


def _biz_html(b, q, cls):
    if not b:
        return ""
    rows = "".join(f"<tr><td>{q(c['name'])}</td><td>{q(c['op'])} {c['goal']}{'%' if c['unit'] == '%' else ' ' + q(c['unit'])}</td><td><b>{q(_fmt(c))}</b></td>"
                   f"<td><span class='s {cls[c['state']]}'>{q(c['state'])}</span></td><td>{q(c['why'])}</td></tr>" for c in b["checks"])
    goals = "、".join(f"{q(g['goal'])}：推薦帶來 {g['reco']} 人、其他管道（含主動提醒）{g['other']} 人" for g in b["goals"]) or "這段期間還沒有完成紀錄"
    acts = "、".join(f"{q(a['name'])} {a['n']} 件" for a in b["actions"]) or "沒有"
    nd = b["nudge"]
    return (f"<h2>業務成效（最近 {b['days']} 天）</h2><table><tr><th>指標</th><th>門檻</th><th>目前</th><th>結果</th><th>說明</th></tr>{rows}</table>"
            f"<div>{goals}。主動提醒送出 {nd['sent']} 則、點開 {nd['opened']} 則，點開後完成 {nd['done']} 人。AI 代客戶辦理完成：{acts}。</div><div class='m'>{q(b['how'])}</div>")


def to_html(d, version, who):
    q = lambda s: html.escape(str(s if s is not None else ""))
    cls = {"達標": "ok", "未達標": "td", "樣本不足": "pt", "尚無資料": "og", "僅示範": "pt", "未使用模型": "og"}
    u = d["usage"]
    mx = max([r["n"] for r in d["by_day"]] or [1])
    return f"""<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8"><title>成效報告｜FinPulse Agent Platform</title><style>
body{{font-family:"Microsoft JhengHei","PingFang TC","Noto Sans CJK TC",sans-serif;color:#1F2937;margin:28px auto;max-width:980px;padding:0 20px;font-size:13px;line-height:1.6}}
h1{{color:#13294B;font-size:22px;margin:0}}h2{{color:#13294B;font-size:16px;border-left:4px solid #D4892A;padding-left:8px;margin:24px 0 8px}}
table{{border-collapse:collapse;width:100%}}th,td{{border:1px solid #E2E6EC;padding:5px 8px;text-align:left}}th{{background:#F6F7F9;color:#13294B}}
.s{{font-weight:800;border-radius:3px;padding:1px 7px}}.ok{{background:#E6F4EC;color:#1E7A4D}}.pt{{background:#FDF4E7;color:#A3621A}}.td{{background:#FBE9E7;color:#B5382B}}.og{{background:#EEF1F5;color:#4F5B6B}}
.m{{color:#6B7685}}.box{{background:#FDF4E7;border:1px solid #EBC88F;border-radius:6px;padding:8px 12px;margin:10px 0}}.bar{{display:inline-block;height:9px;background:#13294B;border-radius:2px;vertical-align:middle}}
@media print{{body{{margin:0;max-width:none}}tr{{break-inside:avoid}}}}</style></head><body>
<h1>成效報告</h1><div class="m">FinPulse Agent Platform v{q(version)}｜{q(d['scope_name'])}｜{q(' ～ '.join(d['period']))}｜{d['n']} 則對話（實際 {d['real']}、模擬 {d['simulated']}）｜產出 {q(d['at'])}｜{q(who)}</div>
{f'<div class="box">{q(d["caveat"])}</div>' if d['caveat'] else ''}
{_biz_html(d.get("biz"), q, cls)}
<h2>對話品質（驗收指標）</h2><table><tr><th>指標</th><th>門檻</th><th>目前</th><th>結果</th><th>說明</th></tr>{''.join(f"<tr><td>{q(c['name'])}</td><td>{q(c['op'])} {c['goal']}{'%' if c['unit'] == '%' else ' ' + q(c['unit'])}</td><td><b>{q(_fmt(c))}</b></td><td><span class='s {cls[c['state']]}'>{q(c['state'])}</span></td><td class='m'>{q(c['why'])}</td></tr>" for c in d['checks'])}</table>
<h2>各通路</h2><table><tr><th>通路</th><th>對話數</th><th>回答率</th><th>轉真人率</th></tr>{''.join(f"<tr><td>{q(r['name'])}</td><td>{r['n']}</td><td>{r['answer_rate']}%</td><td>{r['handoff_rate']}%</td></tr>" for r in d['by_channel'])}</table>
<h2>客戶問什麼</h2><table><tr><th>情境</th><th>次數</th><th>回答率</th></tr>{''.join(f"<tr><td>{q(r['name'])}</td><td>{r['n']}</td><td>{r['answer_rate']}%</td></tr>" for r in d['by_skill'])}</table>
<h2>每日對話量</h2><table>{''.join(f"<tr><td style='width:110px'>{q(r['day'])}</td><td><span class='bar' style='width:{max(2, round(r['n'] / mx * 420))}px'></span> {r['n']}</td></tr>" for r in d['by_day'])}</table>
<h2>用量與成本</h2><table><tr><th>平均回覆時間</th><th>token</th><th>成本</th><th>每則成本</th><th>觸發護欄</th><th>推薦曝光／點擊</th><th>評價 讚／倒讚</th></tr>
<tr><td>{u['avg_latency_ms']:,} 毫秒</td><td>{u['tokens']:,}</td><td>NT${u['cost']:,}</td><td>NT${u['cost_per_conv']}</td><td>{u['guard_hits']} 則</td><td>{d['reco']['shown']}／{d['reco']['clicked']}（{d['reco']['ctr']}%）</td><td>{d['feedback']['up']}／{d['feedback']['down']}</td></tr></table>
<div class="m">{q(d['cost_note'])}</div>
<h2>模型規劃模式</h2><div>{_plan_line(d['planner'])}</div>
<h2>待處理</h2><div>知識缺口 {d['backlog']['kb_gaps']} 題、沒聽懂的說法 {d['backlog']['unmatched']} 個、待覆核變更 {d['backlog']['changes']} 張。</div></body></html>""".encode("utf-8")
