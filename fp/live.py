"""即時看板：把最近的對話整理成「現在發生了什麼」——每一則經過哪些資料、哪個 Agent 回答、治理怎麼判、最後怎麼收尾。

全部從對話紀錄與執行軌跡算出來；總數走預先彙總的計數器（fp/rollup.py，由對話紀錄導出、可整份重算）；畫面每幾秒來問一次，只拿比 since 新的部分。
"""
import json
import re
import time

# 執行軌跡裡的資料來源，歸成看板左側的三個節點（語意層另外算）
SRC_GROUPS = (("acct", "客戶與帳務", re.compile("帳務|發卡|客戶|T24|交易|權益系統")), ("kb", "知識庫", re.compile("知識")),
              ("prod", "商品與活動", re.compile("")))
EXITS = (("reply", "回覆客戶"), ("redirect", "導流既有功能"), ("human", "轉真人"), ("review", "送人工審核"))
OUTCOME = {"系統查不到": ("warn", "reply"), "已回覆": ("ok", "reply"), "導流": ("ok", "redirect"), "加註": ("warn", "reply"), "轉真人": ("warn", "human"), "攔下": ("bad", "human"), "答不出": ("bad", "reply")}
BLOCK = ("攔下", "拒絕處理", "不送出")
CORE_DOWN = "不回答、不猜數字"  # runtime：行內系統查不到時寫進護欄紀錄的字


_BIZ = {}  # 推薦帶來的完成：資料表沒有新紀錄（最大編號沒變、同一天）就沿用上次算的，看板輪詢不重複數


def biz(store, cfg):
    """看板首屏的業務成效：最近 N 天（沿用推薦成效的設定）推薦被看到幾人、推薦帶來的完成幾人、完成了什麼。以人數計、含模擬照標。"""
    from . import funnel
    fs = funnel.settings(cfg)
    days = int(fs["days"])
    since = funnel._ago(days)
    top = store.q("SELECT MAX(id) m FROM reco_funnel")[0]["m"] or 0
    key = (id(store), top, since[:10], days)
    hit = _BIZ.get(id(store))
    # 沒有新紀錄就沿用；資料多到一次要算超過 0.05 秒時（正式環境客戶一直在看推薦、表一直在長），15 秒內算過也沿用，看板輪詢不會每次重數
    if hit and (hit[0] == key or (hit[0][2:] == key[2:] and hit[3] > 0.05 and time.time() - hit[2] < 15)):
        return hit[1]
    t0 = time.time()
    st = {r["stage"]: r for r in store.q("SELECT stage, COUNT(DISTINCT customer_id) n, MAX(simulated) s FROM reco_funnel WHERE at>=? AND rule<>'' GROUP BY stage", (since,))}
    shown, done = (st.get(k, {"n": 0})["n"] for k in ("shown", "convert"))
    offers = cfg.get("offers") or {}
    goals = {}
    for r in store.q("SELECT offer, COUNT(DISTINCT customer_id) n FROM reco_funnel WHERE at>=? AND rule<>'' AND stage='convert' GROUP BY offer", (since,)):
        g = funnel.goal(offers.get(r["offer"]))
        goals[g] = goals.get(g, 0) + r["n"]
    sim = any(r["s"] for r in st.values())
    # 首屏也照標（和成效報告同一套判斷）：含模擬＝示範資料、看到的人不夠＝樣本不足，不能讀成成果
    state = "" if not shown else "樣本不足" if shown < int(fs["min_shown"]) else "示範資料" if sim else ""
    out = {"days": days, "shown": shown, "done": done, "rate": round(done / shown * 100, 1) if shown else None, "sim": sim, "state": state,
           "min_shown": int(fs["min_shown"]), "goals": [{"goal": g, "n": n} for g, n in sorted(goals.items(), key=lambda e: -e[1])][:3]}
    _BIZ[id(store)] = (key, out, time.time(), time.time() - t0)
    return out


def _group(source):
    return next(k for k, _, rx in SRC_GROUPS if rx.search(source))


def outcome(c, guards):
    g = " ".join(guards)
    if any(k in g for k in BLOCK):
        return "攔下"
    if CORE_DOWN in g:  # 行內系統查不到：照實說查不到、給轉專員（不猜數字）
        return "系統查不到"
    if c["handoff"]:
        return "轉真人"
    if "導向" in g or "轉客服" in g:
        return "導流"
    if not c["ok"]:
        return "答不出"
    return "加註" if guards else "已回覆"


def _short(t, n=60):
    t = re.sub(r"\*\*|__|`", "", str(t or "")).replace("\n", " ").strip()
    return t if len(t) <= n else t[:n - 1] + "…"


def _strip(t, out):
    """一則對話在看板下方色帶的五格：理解、資料、推薦、護欄、結果。g＝順利、y＝留意、r＝擋下或失敗、n＝沒用到"""
    u = t.get("understand", {})
    reco = t.get("reco", {})
    return [
        "y" if t.get("unknown") else ("g" if u.get("hits") else "n"),
        "g" if t.get("accesses") else "n",
        "g" if reco.get("picked") else ("y" if reco.get("excluded") else "n"),
        "r" if out == "攔下" else ("y" if t.get("guards") else "g"),
        {"ok": "g", "warn": "y", "bad": "r"}[OUTCOME[out][0]],
    ]


def _row(c, cfg, tr):
    guards = json.loads(c["guards"] or "[]")
    out = outcome(c, guards)
    t = (tr or {}).get("trace", {})
    reco = t.get("reco", {})
    skills = {s["id"]: s["name"] for s in cfg["skills"].values()}
    note = ""
    if out == "答不出":
        note = "沒聽過的說法：" + "、".join(t["unknown"][:2]) if t.get("unknown") else "知識庫找不到可引用的內容"
    elif out in ("攔下", "轉真人", "導流", "加註") and guards:
        note = guards[0].split(" → ")[-1] if out != "攔下" else guards[0]
    elif t.get("agent_handoff"):  # 多 Agent 交接：同一段對話換了 Agent 接手
        h = t["agent_handoff"]
        note = f"由{h['from']}交接" + ("・沿用" + "、".join(f"{k} {v}" for k, v in h["carried"].items()) if h.get("carried") else "")
    elif reco.get("excluded"):
        x = reco["excluded"][0]
        note = f"不推「{x['offer']}」：{x['reason']}"
    elif reco.get("picked"):
        note = f"推薦「{reco['picked']['offer']}」"
    return {"id": c["id"], "at": c["at"][11:19], "text": _short(c["text"], 40), "channel": cfg["channels"].get(c["channel"], {}).get("name", c["channel"]),
            "agent": c["agents"] or "Host", "skill": "、".join(skills.get(s, s) for s in filter(None, c["skills"].split("、"))) or "—",
            "out": out, "tone": OUTCOME[out][0], "note": _short(note, 46), "strip": _strip(t, out), "ok": c["ok"], "handoff": c["handoff"],
            "excluded": len(reco.get("excluded") or []), "sim": c["simulated"]}


def focus(store, cfg, conv_id):
    """單一則對話攤開成看板中間那一段：節點亮哪些、逐步說了什麼。"""
    rows = store.q("SELECT * FROM conversations WHERE id=?", (conv_id,))
    if not rows:
        return None
    c = rows[0]
    tr = store.q("SELECT spans FROM traces WHERE conv_id=?", (conv_id,))
    tr = json.loads(tr[0]["spans"]) if tr else {}
    t = tr.get("trace", {})
    guards = json.loads(c["guards"] or "[]")
    out = outcome(c, guards)
    reply = json.loads(c["reply"] or "{}")
    u, route, reco = t.get("understand", {}), t.get("route", {}), t.get("reco", {})
    chan = cfg["channels"].get(c["channel"], {}).get("name", c["channel"])
    steps = [{"who": "客戶", "k": "cust", "sub": chan, "text": c["text"]}]
    hits = u.get("hits") or []
    if hits or t.get("unknown"):
        said = "、".join(f"「{h['said']}」→ {h['name']}" for h in hits[:3]) if hits else ""
        unk = "還沒聽過的說法：" + "、".join(t["unknown"][:3]) if t.get("unknown") else ""
        steps.append({"who": "語意層", "k": "sem", "sub": "詞庫・客戶本體", "text": "；".join(filter(None, ["聽懂 " + said if said else "", unk]))})
    sk = route.get("skills") or []
    if sk:
        h = t.get("agent_handoff")
        hx = (f"（由{h['from']}交接" + ("，帶過去：" + "、".join(f"{k} {v}" for k, v in h["carried"].items()) if h.get("carried") else "") + "）") if h else ""
        steps.append({"who": "路由", "k": "sys", "sub": "Host", "text": "交給 " + "、".join(route.get("agents") or []) + hx + "・" + "、".join(f"{s['name']}（{s['risk']}風險）" for s in sk[:2])})
    for a in (t.get("accesses") or [])[:2]:
        steps.append({"who": "資料", "k": "sys", "sub": a["source"], "text": _short(f"{a['what']} → {a['result']}", 56)})
    texts = [b.get("text") for b in reply.get("blocks", []) if b.get("text") and b.get("kind") not in ("offer",)]
    first = next((t for t in texts if not re.fullmatch(r".{0,8}您好[，,]?", t.strip())), "")  # 跳過開頭的稱呼
    if first:
        steps.append({"who": c["agents"] or "Host", "k": "agent", "sub": "回覆草稿", "text": _short(first, 70)})
    if reco.get("picked") or reco.get("excluded"):
        bits = []
        if reco.get("picked"):
            bits.append(f"推「{reco['picked']['offer']}」：{reco['picked']['why']}")
        for x in (reco.get("excluded") or [])[:1]:
            bits.append(f"不推「{x['offer']}」：{x['reason']}")
        steps.append({"who": "推薦", "k": "sys", "sub": "下一個最佳行動", "text": _short("；".join(bits), 72)})
    tone = OUTCOME[out][0]
    steps.append({"who": "治理", "k": "gov", "sub": "護欄・審核", "tone": tone,
                  "text": _short("；".join(guards), 80) if guards else "輸入、輸出檢查都通過" + ("，抽樣送人工審核" if c["review_status"] == "待審" else "")})
    used = sorted({_group(a["source"]) for a in t.get("accesses") or []} | ({"sem"} if hits else set()))
    exits = [OUTCOME[out][1]] + (["review"] if c["review_status"] == "待審" else [])
    return {"id": c["id"], "at": c["at"], "channel": chan, "customer": c["customer_id"], "text": c["text"], "agent": c["agents"] or "Host",
            "out": out, "tone": tone, "verdict": {"已回覆": "通過", "導流": "導流", "加註": "加註後通過", "轉真人": "轉真人", "攔下": "攔下", "答不出": "答不出"}[out],
            "used": used, "exits": exits, "latency_ms": c["latency_ms"], "usage_kind": c["usage_kind"], "steps": steps, "sim": c["simulated"]}


def _flat(v, pre=""):
    if isinstance(v, dict):
        out = {}
        for k, x in v.items():
            out.update(_flat(x, f"{pre}{k}."))
        return out
    return {pre.rstrip("."): v}


def _diff(before, after, n=6):
    """設定變更的前後差異，寫成 - / + 行（像版本控制的差異），只取前幾行。"""
    try:
        b, a = _flat(json.loads(before or "{}")), _flat(json.loads(after or "{}"))
    except ValueError:
        return []
    lines = []
    for k in sorted(set(b) | set(a), key=lambda k: (k not in a, k)):
        if k in ("version", "updated_at") or b.get(k) == a.get(k):
            continue
        x, y = b.get(k), a.get(k)
        if isinstance(x, list) and isinstance(y, list):
            for i in [i for i in x if i not in y][:2]:
                lines.append(("-", f"{k}: {_short(json.dumps(i, ensure_ascii=False), 40)}"))
            for i in [i for i in y if i not in x][:2]:
                lines.append(("+", f"{k}: {_short(json.dumps(i, ensure_ascii=False), 40)}"))
            continue
        if k in b:
            lines.append(("-", f"{k}: {_short(json.dumps(x, ensure_ascii=False), 40)}"))
        if k in a:
            lines.append(("+", f"{k}: {_short(json.dumps(y, ensure_ascii=False), 40)}"))
    return lines[:n]


def board(store, cfg, since=0, n=40, poc=None):
    """看板要的全部東西。since＝畫面上最新那則的編號；沒有新對話時只回數字，畫面就不必重畫。"""
    from . import rollup  # 預先彙總的計數器（審查 V9：不再每次輪詢都把整張對話表與軌跡讀一遍）
    r = rollup.read(store)
    total, ok = rollup.get(r, "c.n"), rollup.get(r, "c.ok")
    agg = {"top": r["top"]}
    kpi = {"n": total, "sim": r["sim"], "answer_rate": round(ok / total * 100, 1) if total else 0, "handoff": rollup.get(r, "c.ho"),
           "guarded": rollup.get(r, "c.guarded"), "agent_handoffs": rollup.get(r, "c.ah"), "carried": rollup.get(r, "c.carry"), "blocked": rollup.get(r, "c.blocked"), "pending_reviews": r["pending_reviews"]}
    nb = {x["status"]: x["n"] for x in store.q("SELECT status, COUNT(*) n FROM nudges_sent GROUP BY status")}
    # 沒答的拆開看：正確擋下的攻擊、平台還不認得的詞（AI 學習會處理）、真的答不出來（審查 R13：首屏數字要講得清楚）
    miss = {k: rollup.get(r, "m." + k) for k in ("blocked", "fraud", "badout", "unknown", "nokb", "core")}
    kpi["miss"] = miss
    kpi.update(nudge_sent=nb.get("已送出", 0) + nb.get("已點開", 0), nudge_open=nb.get("已點開", 0), nudge_blocked=nb.get("被擋下", 0))
    res = {"top": agg["top"], "kpi": kpi}
    if r.get("catching_up"):  # 升級或還原後還在背景補算：數字只算到一部分，畫面標「補算中」
        kpi["catching_up"] = r["catching_up"]
    kpi["excluded"] = rollup.get(r, "c.excl")
    kpi["reco"] = biz(store, cfg)  # 推薦帶來的完成（主管最想看的業務數字，放首屏；細節在成效報告與推薦成效）
    if since and since >= agg["top"]:  # 沒有新對話：只回數字（最常見的輪詢），不讀對話與軌跡
        return res
    rows = store.q("SELECT * FROM conversations ORDER BY id DESC LIMIT ?", (n,))
    traces = {t["conv_id"]: json.loads(t["spans"]) for t in store.q(
        f"SELECT conv_id,spans FROM traces WHERE conv_id IN ({','.join('?' * len(rows))})", [c["id"] for c in rows])} if rows else {}
    recent = [_row(c, cfg, traces.get(c["id"])) for c in rows]
    res["recent"] = recent
    res["new"] = [focus(store, cfg, r["id"]) for r in recent if r["id"] > since][:5][::-1] if since else ([focus(store, cfg, recent[0]["id"])] if recent else [])
    # 答得出來率隨對話累積的走勢（最近 n 則）＋驗收門檻
    run, ok = [], 0
    for i, r in enumerate(reversed(recent), 1):
        ok += r["ok"]
        run.append({"id": r["id"], "v": round(ok / i * 100, 1), "mark": r["out"] in ("轉真人", "攔下", "答不出")})
    res["trend"] = {"points": run, "goal": (poc or {}).get("answer_rate")}
    res["lat_goal"] = (poc or {}).get("p95_latency_ms") or 5000
    ch = store.q("SELECT id,coll,title,risk,by,at,status,decided_by,decided_at,before,after FROM changes WHERE status IN ('已生效','已核准') ORDER BY id DESC LIMIT 3")
    who = lambda u: (cfg.get("users", {}).get(u) or {}).get("name", u or "")
    res["patches"] = [{"id": c["id"], "title": c["title"], "by": who(c["by"]),
                       "how": f"{who(c['decided_by'])} 核准" if c["status"] == "已核准" else f"{c['risk']}風險，直接生效",
                       "at": (c["decided_at"] or c["at"] or "")[5:16], "lines": _diff(c["before"], c["after"])} for c in ch]
    res["nodes"] = {"src": [{"id": "sem", "name": "語意層", "sub": "詞庫・客戶本體"}] + [{"id": k, "name": v, "sub": ""} for k, v, _ in SRC_GROUPS],
                    "exits": [{"id": k, "name": v} for k, v in EXITS],
                    "agents": [a["name"] for a in cfg["agents"].values() if a["status"] == "已上架"]}
    return res
