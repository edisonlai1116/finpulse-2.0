"""行員助理：這位客戶最近該聊什麼（ROADMAP 00-0「Persona 與市場資訊更有感」）。

理專或客服打開客戶時，不用自己翻交易與活動：平台依客戶資料算出幾個「訊號」（消費變化、活動快到期還沒完成、
額度吃緊、點數快到期、權益還沒用、出國跡象、沒設自動扣繳、依 Persona 挑的市場話題），
再由話題規則（設定集合 talks，PM 在「推薦與文案 → 個人化話題」改，不用改程式）決定要不要提、怎麼說。

每一則都附「為什麼」（哪一筆資料），開場白是建議、不是自動送出；市場話題一律標「僅供參考，不構成投資建議」。
訊號用到的行內系統查不到時，那幾則先不提（不用半套資料猜），回傳 partial 讓畫面標示。

客戶 App 首頁「為您整理」（像 Erica 的 Insights）用同一套訊號與規則：規則填了「客戶 App 看到的說法」（cust）才給客戶看，
空白＝只給行員。客戶版另外守三件事：行銷性質的（活動、出國、點數、權益、消費整理、市場）要有行銷同意；
客戶說過「不要再提醒這類事」（cust_prefs，和主動提醒同一份）就不顯示；點了只是幫客戶把「點了要問的話」（ask）問助理，不直接辦任何事。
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
    "pickup_left": "機場接送今年還沒用",
    "fee_waive": "年費還沒免、做一件事就能免",
    "market": "市場話題（依 Persona 挑）",
}
PTS_UNIT, PTS_NT = 1000, 50  # 點數換刷卡金比例（官網〈紅利商品兌換〉checked 2026-11-29；和點數情境的回覆文字一致）
# 每種訊號查得到哪些資料（樣板與條件裡的 s.…）：送單時照這份檢查，打錯欄位不會變成空白（獨立審查 2026-12-07）
FIELDS = {
    "camp_ending": {"name": "活動名稱", "card": "卡片", "end": "到期日", "days": "剩幾天", "rate": "最高回饋 %", "cap": "加碼每期上限", "scope": "適用範圍", "todo": "要做的事"},
    "travel_soon": {"what": "訂了什麼", "amount": "金額", "n": "幾筆", "dest": "目的地（從訂單看得出來才有，例如日本）"},
    "limit_tight": {"card": "卡片", "avail": "可用額度", "limit": "信用額度", "pct": "已用 %"},
    "spend_up": {"cat": "消費類別", "now": "本月", "before": "上月"},
    "spend_top": {"cat": "消費類別", "amount": "金額", "pct": "占比 %"},
    "points_expiring": {"points": "快到期點數", "balance": "總點數", "worth": "快到期點數換成刷卡金約值（例如 NT$100；不到 1,000 點是空的）"},
    "benefit_left": {"lounge": "貴賓室剩幾次", "card": "卡片"},
    "no_autopay": {"amount": "本期應繳", "due": "截止日"},
    "pickup_left": {"left": "今年剩幾次", "card": "卡片"},
    "fee_waive": {"card": "卡片", "fee": "年費", "how": "怎麼免（例如：改成電子帳單、收年費前再刷 3 次）", "fee_ym": "收年費月份（照消費算時才有）", "way": "ebill＝改電子帳單、spend＝再刷幾次或多少錢"},
    "market": {"title": "標題", "lead": "摘要第一句", "source": "來源", "date": "日期"},
}
# 條件與樣板可用的客戶特徵（f.…），對應 reco.features
F_KEYS = ("name", "tone", "consent", "aum", "rm", "has_rm", "fx_account", "salary", "years", "tier", "has", "cards", "by", "total", "share",
          "last_jp", "travel_soon", "big_txn", "bill_amt", "overseas_spend", "benefits", "segment", "personas")
SHOW = 3  # 一次最多列幾則（不含市場話題）：行員一眼看得完
SPEND_UP = 0.5  # 本月比上月多五成以上
SPEND_MIN = 2000  # 而且本月至少 NT$2,000，避免幾百塊的波動也被拿來聊
TOP_SHARE = 0.4  # 近兩個月某類占消費四成以上
NO_TALK = ("旅遊", "保險", "繳稅", "公用事業")  # 這幾類不拿來聊「刷哪張回饋好」（出國另有話題；保費、稅費多半是固定支出）
CAMP_DAYS = 45  # 活動 45 天內到期
TIGHT = 0.3  # 可用額度不到三成
CUST_SHOW = 2  # 客戶 App 首頁一次最多幾則（不含市場資訊）：手機一屏看得完
# 客戶版：每種訊號歸主動提醒的哪一類（客戶說過不要再提醒這類事就不顯示，fp/proactive.py TOPICS）
CUST_TOPIC = {"camp_ending": "campaign", "travel_soon": "campaign", "points_expiring": "points", "benefit_left": "benefit", "spend_up": "campaign", "spend_top": "campaign",
              "pickup_left": "benefit", "fee_waive": "benefit"}
FEE_SOON = 120  # 年費 120 天內要收、照消費還沒達標才提「再刷幾次」（太早提客戶也記不住）
CUST_SERVICE = ("limit_tight", "no_autopay")  # 客戶自己的額度與繳款：服務資訊，不需要行銷同意、也不能被「不要再提醒」關掉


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
                scope = (cfg["settings"]["business"].get("regions", {}).get(k["region"], "") + "實體消費") if k.get("region") else ""
                out.append({"name": k["name"], "card": k["card"], "end": k["end"], "days": _days(today, k["end"]), "rate": k.get("rate", 0),
                            "cap": k.get("cap", 0), "scope": scope,
                            "todo": k.get("todo") or "登錄", "why": f"活動資料庫：{k['end'][5:].replace('-', '/')} 到期；活動登錄系統：尚未{k.get('todo') or '登錄'}"})
        return sorted(out, key=lambda x: x["days"])
    if sig == "travel_soon":
        tx = [t for t in bank.transactions(cid) if t.get("category") == "旅遊" and t["date"].startswith(this_month)]
        if not tx:
            return []
        what = "、".join(dict.fromkeys(t["merchant"] for t in tx))
        from . import semantic
        code = semantic.understand(cfg, what).get("region")  # 訂單看得出目的地（「Agoda 東京住宿」→ 日本）才帶；只看得出「國外」不算
        dest = biz_region(cfg, code)
        return [{"what": what, "amount": sum(t["amount"] for t in tx), "n": len(tx), "dest": dest, "_region": code if dest else "",
                 "why": "交易明細：本月 " + "、".join(f"{t['date'][5:].replace('-', '/')} {t['merchant']}" for t in tx) + (f"（看得出目的地：{dest}）" if dest else "")}]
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
               for c, v in now.items() if c not in NO_TALK and v >= SPEND_MIN and before.get(c, 0) > 0 and v >= before[c] * (1 + SPEND_UP)]
        return sorted(out, key=lambda x: -(x["now"] - x["before"]))
    if sig == "spend_top":
        since = cfg["settings"]["business"].get("recent_since") or _prev_month(this_month) + "-01"
        by = {}
        for t in bank.transactions(cid, since=since):
            if not t.get("region") and t["category"] not in NO_TALK:
                by[t["category"]] = by.get(t["category"], 0) + t["amount"]
        total = sum(by.values()) or 1
        out = [{"cat": c, "amount": v, "pct": round(v / total * 100), "why": f"交易明細：近兩個月國內一般消費（不含海外與旅遊）{expr.fmt_nt(total)}，其中{c} {expr.fmt_nt(v)}"}
               for c, v in by.items() if v / total >= TOP_SHARE and v >= SPEND_MIN]
        return sorted(out, key=lambda x: -x["amount"])
    if sig == "points_expiring":
        c = bank.customer(cid)
        pt = c.get("points") or {}
        ok = pt.get("expiring") and pt["expiring"] <= pt.get("balance", 0)  # 資料不一致（到期比總點數多）就不提，免得行員講錯
        worth = (pt["expiring"] // PTS_UNIT) * PTS_NT if ok else 0  # 官網〈紅利商品兌換〉：每 1,000 點換 NT$50 刷卡金
        return [{"points": pt["expiring"], "balance": pt.get("balance", 0), "worth": ("NT$" + format(worth, ",")) if worth else "",
                 "why": f"點數系統：{format(pt['expiring'], ',')} 點近期到期"}] if ok else []
    if sig == "benefit_left":
        c = bank.customer(cid)
        left = (c.get("benefits") or {}).get("lounge", 0)
        held = [k["id"] for k in bank.cards(cid) if not k.get("frozen") and (cfg["products"].get(k["id"]) or {}).get("lounge")]
        return [{"lounge": left, "card": held[0], "why": f"權益系統：機場貴賓室今年還有 {left} 次"}] if left and held else []
    if sig == "pickup_left":  # 機場接送：持有的卡有這項權益、權益系統顯示今年還有次數（次數由權益系統依資格算好）
        held = [k["id"] for k in bank.cards(cid) if not k.get("frozen") and (cfg["products"].get(k["id"]) or {}).get("pickup")]
        if not held:
            return []
        left = (bank.benefits(cid) or {}).get("pickup", 0)
        return [{"left": left, "card": held[0], "why": f"權益系統：機場接送今年還有 {left} 次"}] if left else []
    if sig == "fee_waive":  # 年費：已免（電子帳單、已達標）不提；沒設電子帳單而這張卡電子帳單就免 → 提改電子帳單；年費快收了、照消費還差 → 提再刷幾次
        cards = [k for k in bank.cards(cid) if not k.get("frozen") and (cfg["products"].get(k["id"]) or {}).get("fee")]
        if not cards:
            return []
        ebill = bool(bank.customer(cid).get("ebill"))
        by = {b["card"]: b for b in (bank.fee_progress(cid) or {}).get("by_card") or []}
        out = []
        for k in cards:
            p = cfg["products"][k["id"]]
            if ebill and p.get("fee_ebill"):
                continue
            b, need_t, need_a = by.get(k["id"]), int(p.get("fee_times") or 0), int(p.get("fee_spend") or 0)
            if b and (need_t or need_a):
                met = (need_t and b["times"] >= need_t) or (need_a and b["amount"] >= need_a)
                if met:
                    continue
                days = _days(today, b["fee_month"] + "-01")
                if 0 <= days <= FEE_SOON:
                    ym = f"{b['fee_month'][:4]} 年 {int(b['fee_month'][5:7])} 月"
                    how = f"{ym}收年費前再刷 {need_t - b['times']} 次" if need_t else f"{ym}收年費前再消費 {expr.fmt_nt(need_a - b['amount'])}"
                    out.append({"card": k["id"], "fee": p["fee"], "how": how, "fee_ym": ym, "way": "spend", "_days": days,
                                "why": f"權益系統：收年費前 12 個月已刷 {b['times']} 次、{expr.fmt_nt(b['amount'])}；商品資料庫：{p.get('fee_note', '')}"})
                    continue
            if not ebill and p.get("fee_ebill"):
                out.append({"card": k["id"], "fee": p["fee"], "how": "改成電子或行動帳單（取消紙本）", "fee_ym": "", "way": "ebill", "_days": 9999,
                            "why": f"客戶主檔：沒有設定電子帳單；商品資料庫：{p.get('fee_note', '')}"})
        return sorted(out, key=lambda x: x["_days"])
    if sig == "no_autopay":
        b = bank.statement(cid)
        paid = b.get("paid") or 0
        if b.get("autopay") or b["amount"] <= 0 or (b.get("paid") is not None and paid >= b["amount"]):
            return []
        return [{"amount": b["amount"], "due": b["due"], "why": f"帳務：本期 {expr.fmt_nt(b['amount'])}，{b['due'][5:].replace('-', '/')} 截止，未設定自動扣繳"}]
    return []


def biz_region(cfg, code):
    """地區代號 → 白話名稱；「海外」這種沒指定國家的不算目的地。"""
    return "" if not code or code == "OV" else cfg["settings"]["business"].get("regions", {}).get(code, "")


def _market(cfg, topics, dest=""):
    """市場話題：主題 DEST＝客戶最近訂的旅遊目的地（訂了東京住宿就先挑日本的內容），挑不到再看其他主題。"""
    def pick(ts):
        got = [m for m in cfg.get("market", {}).values() if m.get("enabled", True) and set(m.get("topics") or []) & set(ts)
               and not guards.doc_inject(cfg, m)]  # 間接注入（G14）
        return sorted(got, key=lambda m: m.get("date", ""), reverse=True)
    topics = list(topics or ["ALL"])
    mk = (pick([dest]) if dest and "DEST" in topics else []) or pick([t for t in topics if t != "DEST"] or ["ALL"])
    return [{"title": m["title"], "body": m.get("body", ""), "lead": (m.get("body", "").split("。")[0] + "。") if m.get("body") else m["title"],
             "source": m.get("source", ""), "date": m.get("date", ""),
             "why": f"市場資訊：{m.get('source', '')} {str(m.get('date', ''))[5:].replace('-', '/')}"} for m in mk[:1]]


def points(cfg, bank, cid, f, limit=SHOW, app=False, muted=(), skip_offer="", skip_text=""):
    """這位客戶最近該聊什麼。回傳 {items, market, partial}：items 依規則優先序取前幾則（同一種訊號只取一則），
    market 是依 Persona 挑的市場話題；partial 是查不到的系統（那些話題先不提）。
    app=True：客戶 App 首頁「為您整理」——只取填了客戶說法（cust）的規則，text 換成客戶說法、附點了要問的話（ask）；
    行銷性質的要有行銷同意，muted（客戶說過不要再提醒的類別）不顯示；skip_offer＝首頁上方已經在推的那則推薦，相關話題不再講一次；skip_text＝那則推薦的文字，裡面已經講到的消費類別不再講一次。"""
    from .connectors import SYSTEMS, Unavailable
    biz = cfg["settings"]["business"]
    today, this_month = biz["today"], biz["this_month"]
    env0 = {"f": f, "p": biz.get("params", {})}
    items, market, partial, seen, cats, dest = [], None, [], set(), set(), None
    for r in sorted(cfg.get("talks", {}).values(), key=lambda r: -r.get("priority", 0)):
        sig = r.get("signal")
        if not r.get("enabled", True) or sig not in SIGNALS or (sig in seen and sig != "market") or (sig == "market" and market):
            continue
        if app and skip_offer and r.get("offer") == skip_offer:
            continue
        if app and (not str(r.get("cust") or "").strip() or (sig not in CUST_SERVICE and (not f.get("consent") or CUST_TOPIC.get(sig, "campaign") in muted))):
            continue
        try:
            if r.get("when") and sig in ("market",) and not expr.evaluate(r["when"], env0):
                continue
            if sig == "market" and "DEST" in (r.get("topics") or []) and dest is None:
                try:  # 依目的地挑市場話題：要先知道客戶最近訂的旅遊目的地；查不到交易就當沒有目的地，照其他主題挑
                    dest = ((_signals(cfg, bank, cid, f, "travel_soon", today, this_month) or [{}])[0]).get("_region", "")
                except Unavailable:
                    dest = ""
            inst = _market(cfg, r.get("topics"), dest or "") if sig == "market" else _signals(cfg, bank, cid, f, sig, today, this_month)
        except Unavailable as e:
            name = SYSTEMS.get(e.system, {}).get("name", e.system)
            if name not in partial:
                partial.append(name)
            continue
        except Exception:  # noqa: BLE001 —— 條件寫錯（送單時已試算擋下，這裡是保險）：這則不提，不讓整個畫面壞掉
            continue
        # 條件可以用 s（這個訊號查到的資料，例如 s.points >= 1000）；同一個消費類別不重複講兩則
        inst = [x for x in inst if not (x.get("cat") and (x["cat"] in cats or (app and x["cat"] in skip_text))) and (not r.get("when") or sig == "market" or _ok(r["when"], dict(env0, s=x)))]
        if not inst:
            continue
        s = inst[0]
        env = dict(env0, s=s)
        try:
            one = {"id": r["id"], "name": r["name"], "signal": SIGNALS[sig], "text": expr.render(r.get("cust" if app else "text", ""), env),
                   "say": "" if app else expr.render(r.get("say", ""), env), "why": s.get("why", ""), "offer": r.get("offer", "")}
            if app:
                one["ask"] = expr.render(r.get("ask", ""), env).strip() if str(r.get("ask") or "").strip() else ""
        except Exception:  # noqa: BLE001 —— 一則樣板寫錯不能讓整個客戶畫面壞掉（送單時已檢查樣板，這裡是保險）
            continue
        if s.get("cat"):
            cats.add(s["cat"])
        if sig == "market":
            market = dict(one, title=s["title"], source=s["source"], date=s["date"])
            continue
        seen.add(sig)
        if len(items) < limit:
            items.append(one)
    return {"items": items, "market": market, "partial": partial}


def _ok(src, env):
    try:
        return bool(expr.evaluate(src, env))
    except Exception:  # noqa: BLE001
        return False


def check(cfg, rule):
    """送單前檢查一則話題規則：樣板與條件只能用這個訊號查得到的 s.… 和客戶特徵 f.…，大括號要成對；
    再拿示範客戶試算一次，條件算不出來（型別不對）或樣板出現空白就退回。回傳錯誤說明（白話），沒問題回 ""。"""
    import re
    from .connectors import MockBank
    from . import reco
    sig = rule.get("signal")
    ok_s = FIELDS.get(sig, {})
    for k, label in (("text", "行員看到的重點"), ("say", "建議開場白"), ("cust", "客戶 App 看到的說法"), ("ask", "客戶點了會問助理的話"), ("when", "另外的條件")):
        src = str(rule.get(k) or "")
        if k != "when" and src.count("{") != src.count("}"):
            return f"「{label}」的大括號沒有成對"
        bad = [x for x in re.findall(r"\bs\.(\w+)", src) if x not in ok_s]
        if bad:
            return f"「{label}」用到這個訊號沒有的資料 s.{bad[0]}；可用：" + "、".join(f"s.{a}（{b}）" for a, b in ok_s.items())
        badf = [x for x in re.findall(r"\bf\.(\w+)", src) if x not in F_KEYS]
        if badf:
            return f"「{label}」用到不認得的客戶特徵 f.{badf[0]}；可用：" + "、".join("f." + x for x in F_KEYS)
    one = dict(cfg, talks={rule.get("id") or "_new": dict(rule, enabled=True, priority=999)})
    for cid in list(cfg.get("mock_customers") or {})[:3]:
        bank = MockBank(cfg, drill=False)
        try:
            f = reco.features(cfg, bank, cid)
            if rule.get("when"):
                env = {"f": f, "p": cfg["settings"]["business"].get("params", {})}
                insts = [None] if sig == "market" else (_signals(cfg, bank, cid, f, sig, cfg["settings"]["business"]["today"], cfg["settings"]["business"]["this_month"]) or [None])
                for x in insts:
                    if expr.evaluate(rule["when"], dict(env, s=x or {k: 0 for k in ok_s})) is None:  # 型別不合（文字和數字比大小）時算不出結果
                        raise ValueError("when")
            got = points(one, bank, cid, f, limit=1)
            app = points(one, bank, cid, dict(f, consent=True), limit=1, app=True) if str(rule.get("cust") or "").strip() else {"items": [], "market": None}
        except Exception:  # noqa: BLE001
            return f"條件在示範客戶 {cid} 身上算不出來，請檢查寫法（例如文字不能和數字比大小）"
        for x in got["items"] + ([got["market"]] if got["market"] else []) + app["items"] + ([app["market"]] if app["market"] else []):
            if re.search(r"「」|到 ，|  |：。|（）|去刷|訂了，", x["text"] + x["say"] + x.get("ask", "")):
                return f"試算示範客戶 {cid} 時樣板出現空白：「{x.get('ask') or x['say'] or x['text']}」"
    if str(rule.get("ask") or "").strip() and not str(rule.get("cust") or "").strip():
        return "填了「客戶點了會問助理的話」，也要填「客戶 App 看到的說法」（空白＝只給行員看）"
    return ""


_SEEN = set()  # 同一位客戶同一天同一則只算一次「看到」（只在記憶體，不存客戶代號；多台各自算，會略多）


def log(store, rules, act, sim, cid=""):
    """客戶 App「為您整理」：看到（shown）或點了（tap）。只記規則代號，不記客戶代號與內容；後台預覽、示範標模擬。"""
    import json
    from .store import now
    day = now()[:10]
    if len(_SEEN) > 200000:
        _SEEN.clear()
    for rid in rules:
        if act != "tap" and cid:
            if (cid, rid, day, bool(sim)) in _SEEN:
                continue
            _SEEN.add((cid, rid, day, bool(sim)))
        store.x("INSERT INTO events(at,conv_id,type,data) VALUES(?,?,?,?)",
                (now(), None, "insight", json.dumps({"rule": str(rid)[:20], "act": "tap" if act == "tap" else "shown", "sim": bool(sim)}, ensure_ascii=False)))


def stats(store):
    """每則話題規則在客戶 App 被看到幾次、被點幾次（實際與模擬分開）。資料量小：同樣內容的事件 GROUP BY 起來只有幾十列。"""
    import json
    out = {}
    for r in store.q("SELECT data, COUNT(*) AS n FROM events WHERE type='insight' GROUP BY data"):
        try:
            d = json.loads(r["data"] or "{}")
        except ValueError:
            continue
        one = out.setdefault(d.get("rule", ""), {"shown": 0, "tap": 0, "sim_shown": 0, "sim_tap": 0})
        one[("sim_" if d.get("sim") else "") + ("tap" if d.get("act") == "tap" else "shown")] += r["n"]
    for one in out.values():
        one["rate"] = round(one["tap"] / one["shown"] * 100) if one["shown"] else None
    return out


def app_view(got):
    """給 App 畫面的精簡格式：只有要顯示的字與點了要問的話，不帶依據、規則條件。"""
    out = [{"id": x["id"], "text": x["text"], "ask": x.get("ask", ""), "kind": "tip"} for x in got.get("items", [])]
    m = got.get("market")
    if m:
        out.append({"id": m["id"], "text": m["text"], "ask": m.get("ask", ""), "kind": "market", "source": m.get("source", ""), "date": m.get("date", "")})
    return out
