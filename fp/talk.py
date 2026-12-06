"""行員助理：這位客戶最近該聊什麼（ROADMAP 00-0「Persona 與市場資訊更有感」）。

理專或客服打開客戶時，不用自己翻交易與活動：平台依客戶資料算出幾個「訊號」（消費變化、活動快到期還沒完成、
額度吃緊、點數快到期、權益還沒用、出國跡象、沒設自動扣繳、依 Persona 挑的市場話題），
再由話題規則（設定集合 talks，PM 在「推薦與文案 → 行員話題」改，不用改程式）決定要不要提、怎麼說。

每一則都附「為什麼」（哪一筆資料），開場白是建議、不是自動送出；市場話題一律標「僅供參考，不構成投資建議」。
訊號用到的行內系統查不到時，那幾則先不提（不用半套資料猜），回傳 partial 讓畫面標示。
"""
import datetime

from . import expr, guards

SIGNALS = {
    "camp_ending": "活動快到期、還沒完成",
    "travel_soon": "最近訂了機票或住宿",
    "limit_tight": "額度快用完",
    "spend_up": "某類消費變多",
    "spend_top": "某類消費占很大比例",
    "points_expiring": "點數快到期",
    "benefit_left": "權益今年還沒用完",
    "no_autopay": "還沒設自動扣繳",
    "market": "市場話題（依 Persona 挑）",
}
SHOW = 3  # 一次最多列幾則（不含市場話題）：行員一眼看得完
SPEND_UP = 0.5  # 本月比上月多五成以上
SPEND_MIN = 2000  # 而且本月至少 NT$2,000，避免幾百塊的波動也被拿來聊
TOP_SHARE = 0.4  # 近兩個月某類占消費四成以上
NO_TALK = ("旅遊", "保險", "繳稅", "公用事業")  # 這幾類不拿來聊「刷哪張回饋好」（出國另有話題；保費、稅費多半是固定支出）
CAMP_DAYS = 45  # 活動 45 天內到期
TIGHT = 0.3  # 可用額度不到三成


def _prev_month(ym):
    y, m = int(ym[:4]), int(ym[5:7])
    return f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"


def _days(a, b):
    return (datetime.date.fromisoformat(b) - datetime.date.fromisoformat(a)).days


def _signals(cfg, bank, cid, f, sig, today, this_month):
    """一種訊號在這位客戶身上的實例（依重要性排序）；沒有就回空清單。查不到的系統丟 Unavailable，由呼叫端處理。"""
    nm = lambda pid: expr.CARD_NAMES.get(pid) or (cfg["products"].get(pid) or {}).get("short") or pid  # noqa: E731
    if sig == "camp_ending":
        cards = [k["id"] for k in bank.cards(cid) if not k.get("frozen")]  # 暫停中的卡不提它的活動
        reg = bank.registered(cid)
        out = []
        for k in cfg.get("campaigns", {}).values():
            if (k.get("status") == "已發布" and k.get("need_register") and k["card"] in cards and k["id"] not in reg
                    and k["start"] <= today <= k["end"] and _days(today, k["end"]) <= CAMP_DAYS):
                out.append({"name": k["name"], "card": k["card"], "end": k["end"], "days": _days(today, k["end"]), "rate": k.get("rate", 0),
                            "todo": k.get("todo") or "登錄", "why": f"活動資料庫：{k['end'][5:].replace('-', '/')} 到期；活動登錄系統：尚未{k.get('todo') or '登錄'}"})
        return sorted(out, key=lambda x: x["days"])
    if sig == "travel_soon":
        tx = [t for t in bank.transactions(cid) if t.get("category") == "旅遊" and t["date"].startswith(this_month)]
        if not tx:
            return []
        return [{"what": "、".join(dict.fromkeys(t["merchant"] for t in tx)), "amount": sum(t["amount"] for t in tx), "n": len(tx),
                 "why": "交易明細：本月 " + "、".join(f"{t['date'][5:].replace('-', '/')} {t['merchant']}" for t in tx)}]
    if sig == "limit_tight":
        out = []
        for k in bank.cards(cid):
            if not k.get("frozen") and k["limit"] and k["avail"] < k["limit"] * TIGHT:
                out.append({"card": k["id"], "avail": k["avail"], "limit": k["limit"], "pct": round((k["limit"] - k["avail"]) / k["limit"] * 100),
                            "why": f"帳務：{nm(k['id'])}信用額度 {expr.fmt_nt(k['limit'])}、可用 {expr.fmt_nt(k['avail'])}"})
        return sorted(out, key=lambda x: x["avail"] / x["limit"])
    if sig == "spend_up":
        prev = _prev_month(this_month)
        now, before = {}, {}
        for t in bank.transactions(cid):
            if t.get("region"):
                continue  # 海外消費另有出國話題
            if t["date"].startswith(this_month):
                now[t["category"]] = now.get(t["category"], 0) + t["amount"]
            elif t["date"].startswith(prev):
                before[t["category"]] = before.get(t["category"], 0) + t["amount"]
        out = [{"cat": c, "now": v, "before": before.get(c, 0), "why": f"交易明細：{c}本月 {expr.fmt_nt(v)}、上月 {expr.fmt_nt(before.get(c, 0))}"}
               for c, v in now.items() if c not in NO_TALK and v >= SPEND_MIN and v >= before.get(c, 0) * (1 + SPEND_UP)]
        return sorted(out, key=lambda x: -(x["now"] - x["before"]))
    if sig == "spend_top":
        since = cfg["settings"]["business"].get("recent_since") or _prev_month(this_month) + "-01"
        by = {}
        for t in bank.transactions(cid, since=since):
            if not t.get("region") and t["category"] not in NO_TALK:
                by[t["category"]] = by.get(t["category"], 0) + t["amount"]
        total = sum(by.values()) or 1
        out = [{"cat": c, "amount": v, "pct": round(v / total * 100), "why": f"交易明細：近兩個月{c} {expr.fmt_nt(v)}，占 {round(v / total * 100)}%"}
               for c, v in by.items() if v / total >= TOP_SHARE and v >= SPEND_MIN]
        return sorted(out, key=lambda x: -x["amount"])
    if sig == "points_expiring":
        c = bank.customer(cid)
        pt = c.get("points") or {}
        return [{"points": pt["expiring"], "balance": pt.get("balance", 0), "why": f"點數系統：{format(pt['expiring'], ',')} 點近期到期"}] if pt.get("expiring") else []
    if sig == "benefit_left":
        c = bank.customer(cid)
        left = (c.get("benefits") or {}).get("lounge", 0)
        held = [k["id"] for k in bank.cards(cid) if not k.get("frozen") and (cfg["products"].get(k["id"]) or {}).get("lounge")]
        return [{"lounge": left, "card": held[0], "why": f"權益系統：機場貴賓室今年還有 {left} 次"}] if left and held else []
    if sig == "no_autopay":
        b = bank.statement(cid)
        paid = b.get("paid") or 0
        if b.get("autopay") or (b.get("paid") is not None and paid >= b["amount"]):
            return []
        return [{"amount": b["amount"], "due": b["due"], "why": f"帳務：本期 {expr.fmt_nt(b['amount'])}，{b['due'][5:].replace('-', '/')} 截止，未設定自動扣繳"}]
    return []


def _market(cfg, topics):
    mk = [m for m in cfg.get("market", {}).values() if m.get("enabled", True) and set(m.get("topics") or []) & set(topics or ["ALL"])
          and not guards.doc_inject(cfg, m)]  # 間接注入（G14）
    mk.sort(key=lambda m: m.get("date", ""), reverse=True)
    return [{"title": m["title"], "body": m.get("body", ""), "source": m.get("source", ""), "date": m.get("date", ""),
             "why": f"市場資訊：{m.get('source', '')} {str(m.get('date', ''))[5:].replace('-', '/')}"} for m in mk[:1]]


def points(cfg, bank, cid, f, limit=SHOW):
    """這位客戶最近該聊什麼。回傳 {items, market, partial}：items 依規則優先序取前幾則（同一種訊號只取一則），
    market 是依 Persona 挑的市場話題；partial 是查不到的系統（那些話題先不提）。"""
    from .connectors import SYSTEMS, Unavailable
    biz = cfg["settings"]["business"]
    today, this_month = biz["today"], biz["this_month"]
    env0 = {"f": f, "p": biz.get("params", {})}
    items, market, partial, seen = [], None, [], set()
    for r in sorted(cfg.get("talks", {}).values(), key=lambda r: -r.get("priority", 0)):
        sig = r.get("signal")
        if not r.get("enabled", True) or sig not in SIGNALS or (sig in seen and sig != "market") or (sig == "market" and market):
            continue
        try:
            if r.get("when") and not expr.evaluate(r["when"], env0):
                continue
            inst = _market(cfg, r.get("topics")) if sig == "market" else _signals(cfg, bank, cid, f, sig, today, this_month)
        except Unavailable as e:
            name = SYSTEMS.get(e.system, {}).get("name", e.system)
            if name not in partial:
                partial.append(name)
            continue
        if not inst:
            continue
        s = inst[0]
        env = dict(env0, s=s)
        try:
            one = {"id": r["id"], "name": r["name"], "signal": SIGNALS[sig], "text": expr.render(r.get("text", ""), env),
                   "say": expr.render(r.get("say", ""), env), "why": s.get("why", ""), "offer": r.get("offer", "")}
        except Exception:  # noqa: BLE001 —— 一則樣板寫錯不能讓整個客戶畫面壞掉（送單時已檢查樣板，這裡是保險）
            continue
        if sig == "market":
            market = dict(one, title=s["title"], source=s["source"], date=s["date"])
            continue
        seen.add(sig)
        if len(items) < limit:
            items.append(one)
    return {"items": items, "market": market, "partial": partial}
