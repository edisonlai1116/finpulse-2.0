"""即時看板：把最近的對話整理成「現在發生了什麼」——每一則經過哪些資料、哪個 Agent 回答、治理怎麼判、最後怎麼收尾。

全部從對話紀錄與執行軌跡算出來，不另外存東西；畫面每幾秒來問一次，只拿比 since 新的部分。
"""
import json
import re

# 執行軌跡裡的資料來源，歸成看板左側的三個節點（語意層另外算）
SRC_GROUPS = (("acct", "客戶與帳務", re.compile("帳務|發卡|客戶|T24|交易|權益系統")), ("kb", "知識庫", re.compile("知識")),
              ("prod", "商品與活動", re.compile("")))
EXITS = (("reply", "回覆客戶"), ("redirect", "導流既有功能"), ("human", "轉真人"), ("review", "送人工審核"))
OUTCOME = {"系統查不到": ("warn", "reply"), "已回覆": ("ok", "reply"), "導流": ("ok", "redirect"), "加註": ("warn", "reply"), "轉真人": ("warn", "human"), "攔下": ("bad", "human"), "答不出": ("bad", "reply")}
BLOCK = ("攔下", "拒絕處理", "不送出")
CORE_DOWN = "不回答、不猜數字"  # runtime：行內系統查不到時寫進護欄紀錄的字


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
        steps.append({"who": "路由", "k": "sys", "sub": "Host", "text": "交給 " + "、".join(route.get("agents") or []) + "・" + "、".join(f"{s['name']}（{s['risk']}風險）" for s in sk[:2])})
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
    agg = store.q("SELECT COUNT(*) n, COALESCE(SUM(ok),0) ok, COALESCE(SUM(handoff),0) ho, COALESCE(MAX(id),0) top, COALESCE(SUM(simulated),0) sim FROM conversations")[0]
    flagged = store.q("SELECT guards FROM conversations WHERE guards!='[]'")
    blocked = sum(1 for r in flagged if any(k in r["guards"] for k in BLOCK))
    kpi = {"n": agg["n"], "sim": agg["sim"], "answer_rate": round(agg["ok"] / agg["n"] * 100, 1) if agg["n"] else 0, "handoff": agg["ho"],
           "guarded": len(flagged), "blocked": blocked, "pending_reviews": store.q("SELECT COUNT(*) n FROM conversations WHERE review_status='待審'")[0]["n"]}
    nb = {r["status"]: r["n"] for r in store.q("SELECT status, COUNT(*) n FROM nudges_sent GROUP BY status")}
    # 沒答的拆開看：正確擋下的攻擊、平台還不認得的詞（AI 學習會處理）、真的答不出來（審查 R13：首屏數字要講得清楚）
    miss = {"blocked": 0, "fraud": 0, "badout": 0, "unknown": 0, "nokb": 0, "core": 0}
    for r in store.q("SELECT guards, review_reason FROM conversations WHERE ok=0"):
        if "回覆含禁用詞" in r["guards"]:  # 我們自己的回覆出錯被攔下：不算「擋下攻擊」
            miss["badout"] += 1
        elif CORE_DOWN in r["guards"]:  # 行內系統查不到（逾時、斷線）：不是知識缺口，是系統可用性
            miss["core"] += 1
        elif "先提醒、轉真人" in r["guards"]:  # 詐騙話術：提醒並轉真人是正確處理
            miss["fraud"] += 1
        elif any(k in r["guards"] for k in BLOCK):
            miss["blocked"] += 1
        elif "有對不到的詞" in (r["review_reason"] or ""):
            miss["unknown"] += 1
        else:
            miss["nokb"] += 1
    kpi["miss"] = miss
    kpi.update(nudge_sent=nb.get("已送出", 0) + nb.get("已點開", 0), nudge_open=nb.get("已點開", 0), nudge_blocked=nb.get("被擋下", 0))
    res = {"top": agg["top"], "kpi": kpi}
    rows = store.q("SELECT * FROM conversations ORDER BY id DESC LIMIT ?", (n,))
    traces = {r["conv_id"]: json.loads(r["spans"]) for r in store.q(
        f"SELECT conv_id,spans FROM traces WHERE conv_id IN ({','.join('?' * len(rows))})", [r["id"] for r in rows])} if rows else {}
    recent = [_row(c, cfg, traces.get(c["id"])) for c in rows]
    kpi["excluded"] = store.q("""SELECT COUNT(*) n FROM traces WHERE spans LIKE '%"excluded": [{%'""")[0]["n"]
    if since and since >= agg["top"]:
        return res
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
