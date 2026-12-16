"""工具：Agent 取得資料與計算的唯一途徑。

每個工具是一個函式，加上名稱、資料來源、權限等描述（介面刻意貼近 MCP）。
情境（Skill）只能組合這裡註冊、且在後台啟用並授權給該 Agent 的工具。
呼叫一律經過 call()：檢查權限、執行、把資料存取寫進執行軌跡。
"""
import json
import re
import time

from . import graph, guards, knowledge, expr, otel, reco

REGISTRY = {}


class ToolDenied(Exception):
    pass


def tool(id):
    def deco(fn):
        REGISTRY[id] = fn
        return fn
    return deco


# 情境可以設定「接手時沿用這段對話講過的」哪幾種脈絡（情境設定 carry，主線 8）：種類 → 白話名稱。
# 對到 Ctx 同名欄位；只帶客戶在這段對話自己講過的話，不帶客戶資料（客戶資料仍由各 Agent 經工具閘道依授權去查）。
CARRY_KINDS = {"region": "地區", "amount": "金額", "travel_date": "出發日"}


SPENT = re.compile(r"上個?月|上週|上禮拜|上次|昨天|前天|去年|之前|已經|刷了|花了|買了|付了|繳了|消費了|用了")


SPEND_SKILLS = {"limit", "overseas", "domestic", "pay_vs_fx"}  # 這些情境接到的金額是「要刷的錢」（「大概 5 萬」補答額度追問）


def carry_said(U, ctx, skills=()):
    """這一句客戶自己講了哪些可以沿用的脈絡。「額度調高到 10 萬」的 10 萬是想要的額度、不是要刷的金額，不沿用。
    skills：這一句由哪些情境回答（只補一句金額「大概 5 萬」接回額度時，那是這趟要刷的錢，之後問「刷卡還是換日圓」照它算）。"""
    said = {}
    if U.get("region"):
        said["region"] = U["region"]
    # 金額只記「要花多少」：同一句有講去哪裡、在哪刷，或本來就在談額度。帳單、分期、繳款的金額不沿用到別的情境（避免「分期 5,000」被當成要刷的錢）
    # 已經花掉的錢（「上個月在日本刷了 5 萬」）、問消費／回饋／帳單的金額也不是「要刷多少」（獨立審查）
    ids = set(U.get("ids") or [])
    spend = (U.get("region") or U.get("category") or "LIMIT" in ids or SPEND_SKILLS & set(skills)) and not (ids & {"SPEND", "REWARD", "BILL", "INSTALL", "POINTS"}) and not SPENT.search(ctx.text or "")
    if U.get("amount") and spend and not TARGET_LIMIT.search(ctx.text or ""):
        said["amount"] = U["amount"]
    if ctx.travel_date:
        said["travel_date"] = ctx.travel_date
    return said


def carry_show(cfg, kind, v):
    """沿用的脈絡在畫面、軌跡上怎麼寫（白話）。"""
    if kind == "region":
        return cfg["settings"]["business"]["regions"].get(v, v)
    if kind == "amount":
        return expr.fmt_nt(v)
    if kind == "travel_date":
        return expr.fmt_md(v)
    return str(v)


class Ctx:
    """單次對話回合的執行環境。"""

    def __init__(self, cfg, bank, cid, U, session, text, channel):
        biz = cfg["settings"]["business"]
        self.cfg, self.bank, self.cid, self.U, self.session = cfg, bank, cid, U, session
        self.text, self.channel, self.today = text, channel, biz["today"]
        self.region, self.category = U["region"], U["category"]
        self.amount, self.periods = U["amount"], U["periods"]
        self.travel_date = None
        self.tier_noted = set()  # 這一回合已講過「等級加碼任務還沒完成」的卡
        self.month = biz["last_month"]
        t = U["time"]
        if t and str(t).startswith("+"):
            self.travel_date = expr_add_days(self.today, int(t[1:]))
        elif t:
            self.month = t
        self.accesses = []
        self.skills = []
        self.fx_intent = False
        self.action_card = None  # 暫停／恢復卡片的對象（card_status 決定，代辦時照它辦）
        self.action_topic = ""  # 停掉／恢復哪幾類主動提醒（nudge_settings 決定，代辦時照它辦）
        self.store = None  # 平台自己的紀錄（主動提醒偏好）；只有 runtime 對話回合會帶，查行內資料一律走 bank
        self.degraded = []  # 這一回合有查不到、但改用不需要它的說法照常回答的系統（例如申辦時查不到持卡）：執行期記進軌跡

    def soft(self, system_default, fn, *a, **k):
        """輔助資料查不到時用預設值照常回答，並記下來（不能拿預設值當成事實講給客戶，回覆要另外說明查不到）。"""
        from .connectors import Unavailable
        try:
            return fn(*a, **k), False
        except Unavailable as e:
            if e.system not in self.degraded:
                self.degraded.append(e.system)
            return system_default, True

    def access(self, source, what, result):
        self.accesses.append({"source": source, "what": what, "result": result})


def expr_add_days(d, n):
    import datetime
    return (datetime.date.fromisoformat(d) + datetime.timedelta(days=n)).isoformat()


def call(ctx, agent, tool_id, args=None):
    """工具閘道：每次呼叫都檢查「工具啟用、Agent 已授權、通路允許」。"""
    t, n0 = time.perf_counter(), len(getattr(ctx, "accesses", None) or [])
    try:
        check(ctx, agent, tool_id)
        res = REGISTRY[tool_id](ctx, **(args or {}))
    except ToolDenied:
        otel.note("tool", t, tool=tool_id, agent=agent.get("id"), ok=False, status="denied", error="tool_denied")
        raise
    except Exception as e:
        otel.note("tool", t, tool=tool_id, agent=agent.get("id"), ok=False, status="error", error=type(e).__name__)
        raise
    srcs = list(dict.fromkeys(a["source"] for a in (getattr(ctx, "accesses", None) or [])[n0:]))
    otel.note("tool", t, tool=tool_id, agent=agent.get("id"), ok=True, sources=srcs)  # 監控用：每次經過閘道的呼叫（執行軌跡匯出成 execute_tool 節點）
    return res


def check(ctx, agent, tool_id):
    """只做閘道檢查、不執行；不通過丟 ToolDenied。"""
    meta = ctx.cfg.get("tools", {}).get(tool_id)
    if not meta or tool_id not in REGISTRY:
        raise ToolDenied(f"工具 {tool_id} 不存在")
    if not meta.get("enabled", True):
        raise ToolDenied(f"工具「{meta['title']}」已停用")
    if tool_id not in agent.get("tools", []):
        raise ToolDenied(f"{agent['name']} 未被授權使用工具「{meta['title']}」")
    if meta.get("channels") and ctx.channel not in meta["channels"]:
        raise ToolDenied(f"工具「{meta['title']}」不開放給此通路")


def _nm(ctx, pid):
    p = ctx.cfg["products"].get(pid, {})
    return p.get("short") or p.get("name") or str(pid)


def _tier_status(ctx, pid, log=True):
    """等級加碼與它的指定任務（商品欄位 tier_bonus、tier_task、tier_checks）。
    DAWHO 卡的大戶／大戶Plus 加碼要「完成指定任務」才有（官網），任務逐項用受限語言檢查客戶資料；沒有 tier_checks 的商品視為不需任務。"""
    p = ctx.cfg["products"][pid]
    tb = p.get("tier_bonus")
    if not tb:
        return {"add": 0, "tier": "", "cap": 0, "done": True, "marks": [], "missing": [], "action": "", "task": ""}
    c = ctx.bank.customer(ctx.cid)
    tier = c.get("tier", "大大")
    t = tb.get(tier) or {}
    out = {"add": t.get("add", 0), "tier": tier, "cap": t.get("cap", 0), "done": True, "marks": [], "missing": [], "action": "", "task": p.get("tier_task", "")}
    if out["add"] and p.get("tier_checks"):
        from .connectors import Unavailable
        env = {"c": c, "f": {"aum": sum((c.get("assets") or {}).values()), "tier": tier}}
        for ck in p["tier_checks"]:
            try:
                ok = bool(expr.evaluate(ck["when"], env))
            except Unavailable as e:  # 任務要看的資料（例如帳務的自動扣繳）查不到：不算完成、也不說「還差」，回覆照實說查不到
                if e.system not in ctx.degraded:
                    ctx.degraded.append(e.system)
                out["unknown"] = True
                out["marks"].append("？ " + ck["name"] + "（查不到）")
                continue
            out["marks"].append(("✓ " if ok else "✗ ") + ck["name"])
            if not ok:
                out["missing"].append(ck["name"])
                out["action"] = out["action"] or ck.get("action", "")
        out["done"] = not out["missing"] and not out.get("unknown")
        if log:
            ctx.access("帳務 T24", f"{_nm(ctx, pid)}{tier}加碼任務", "；".join(out["marks"]))
    return out


def _tier_add(ctx, pid):
    """依客戶等級的加碼（例如 DAWHO 卡依大戶等級加碼），指定任務沒完成就不算。回傳 (加碼%, 等級, 每期上限)。"""
    s = _tier_status(ctx, pid)
    return (s["add"], s["tier"], s["cap"]) if s["done"] else (0, "", 0)


def _rate_rows(ctx, cards, field):
    """持有卡的回饋率（含已達成的等級加碼），以及有等級加碼但指定任務還沒完成的卡（回覆要講「完成後才有」，不能算進回饋率）。"""
    rows, pending = [], []
    for k in cards:
        p = ctx.cfg["products"][k["id"]]
        base = p.get(field, p.get("domestic", 0))
        s = _tier_status(ctx, k["id"], log=False)  # 任務逐項進度由 list_campaigns 記；這裡只把「還沒完成」寫進回饋率那一行
        add = s["add"] if s["done"] else 0
        rows.append({"id": k["id"], "rate": round(base + add, 2), "base": base, "tier": s["tier"] if add else "", "cap": s["cap"] if add else 0})
        if s["add"] and not s["done"]:
            ctx.tier_noted.add(k["id"])  # 這一回合已在回饋率那一行講過「還沒完成」：list_campaigns 不再重記一次
            pending.append({"id": k["id"], "tier": s["tier"], "add": s["add"], "cap": s["cap"], "base": base, "rate_after": round(base + s["add"], 2),
                            "task": s["task"] or "完成指定任務", "missing": "、".join(s["missing"]), "action": s["action"], "unknown": bool(s.get("unknown"))})
    rows.sort(key=lambda r: -r["rate"])
    return rows, pending


def _pending_note(ctx, pending):
    return "".join(f"；{_nm(ctx, x['id'])}{x['tier']}加碼 +{x['add']}%（完成後 {x['rate_after']}%）尚未完成指定任務：還差{x['missing']}" for x in pending)


def _region_name(ctx, code):
    return ctx.cfg["settings"]["business"]["regions"].get(code or "OV", "海外")


# ---------------------------------------------------------------- 查詢型工具

@tool("get_cards")
def get_cards(ctx):
    """客戶持卡。show：這一句點名了哪幾張就只列那幾張（「幣倍卡能刷嗎」不用把每張都講一遍），沒點名就是全部。"""
    cards = ctx.bank.cards(ctx.cid)
    text = "、".join(_nm(ctx, k["id"]) for k in cards)
    ctx.access("發卡系統", "客戶持卡", text)
    named = set(named_cards(ctx.cfg, ctx.bank, ctx.cid, ctx.text))
    show = [k for k in cards if k["id"] in named] or cards
    p = None if named else _named_product(ctx)  # 點名的是客戶沒有的卡（「雙幣那張能刷嗎」但手上沒有幣倍卡）：要講清楚，不能拿手上的卡來答
    not_held = (p.get("short") or p["name"]) if p and p["id"] not in {k["id"] for k in cards} else ""
    return {"cards": cards, "ids": [k["id"] for k in cards], "text": text, "n_frozen": sum(1 for k in cards if k.get("frozen")),
            "show": show, "show_frozen": sum(1 for k in show if k.get("frozen")), "not_held": not_held}


@tool("get_statement")
def get_statement(ctx):
    b = ctx.bank.statement(ctx.cid)
    held = [k["id"] for k in ctx.bank.cards(ctx.cid)]
    names = [_nm(ctx, i) for i in held] or [_nm(ctx, b["card"])]
    # 同一位持卡人的各張卡合併一份帳單：持兩張以上時要講清楚是合併的金額，不能只講一張卡（審查 R1）
    b["cards"], b["n_cards"] = held, len(names)
    b["paid_known"] = b.get("paid") is not None  # 帳務系統的選填欄位：行內沒提供時不能當成 0（不能說「還沒繳」）
    b["paid"] = b.get("paid") or 0
    b["left"] = max(0, b["amount"] - b["paid"])
    b["label"] = ("您的" + "、".join(names) + "合併帳單") if len(names) > 1 else names[0]
    ctx.access("帳務 T24", "本期帳單", f"{'、'.join(names)} {expr.fmt_nt(b['amount'])}・{expr.fmt_md(b['due'])} 截止・自動扣繳{'已設定' if b['autopay'] else '未設定'}")
    return b


@tool("spend_summary")
def spend_summary(ctx):
    biz = ctx.cfg["settings"]["business"]
    month = ctx.month
    pname = "本月" if month == biz["this_month"] else "上月"
    tx = ctx.bank.transactions(ctx.cid, month=month)
    cat = ctx.category
    if cat:
        tx = [t for t in tx if t["category"] == cat]
    total = sum(t["amount"] for t in tx)
    key = "merchant" if cat else "category"
    by = {}
    for t in tx:
        by[t[key]] = by.get(t[key], 0) + t["amount"]
    top = sorted(by.items(), key=lambda e: -e[1])
    if cat:
        breakdown = "、".join(f"{k} 佔 {round(v / total * 100)}%" for k, v in top) if total else ""
    else:
        breakdown = "、".join(f"{k} {expr.fmt_nt(v)}" for k, v in top[:3])
    ctx.access("帳務 T24", f"{pname}{cat or ''}交易", f"{len(tx)} 筆，共 {expr.fmt_nt(total)}")
    return {"period": pname, "category": cat, "total": total, "count": len(tx), "breakdown": breakdown}


@tool("get_rewards")
def get_rewards(ctx):
    r = ctx.bank.rewards(ctx.cid)
    ctx.access("回饋系統", "本期回饋", f"{expr.fmt_nt(r['month'])}／上限 {expr.fmt_nt(r['cap'])}")
    return dict(r, left=max(0, r["cap"] - r["month"]), capped=r["month"] >= r["cap"])


# 點數情境：問到怎麼換、怎麼用才列兌換方式（只問「有幾點」只報餘額）；問官網兌換頁沒列的方式要照實說
POINTS_HOW_WORDS = ("換", "兌", "怎麼用", "可以用", "能用", "拿來", "使用", "怎麼辦", "浪費", "捐", "折抵", "抵")
POINTS_BAL_WORDS = ("幾點", "多少", "餘額", "剩", "到期", "期限")
POINTS_OTHER = (("里程", "里程"), ("哩程", "里程"), ("機票", "機票"), ("現金", "現金"))


def points_rate(cfg):
    """點數換刷卡金比例（settings/business.params 的 points_unit／points_nt；官網〈紅利商品兌換〉每 1,000 點 NT$50）。"""
    pr = ((cfg.get("settings") or {}).get("business") or {}).get("params") or {}
    unit, nt = int(pr.get("points_unit") or 1000), int(pr.get("points_nt") or 50)
    return max(1, unit), max(0, nt)


@tool("get_points")
def get_points(ctx):
    p = dict(ctx.bank.points(ctx.cid))
    ctx.access("點數系統", "點數餘額", f"{p['balance']:,} 點")
    unit, nt = points_rate(ctx.cfg)
    t = (ctx.text or "").replace("信用卡", "").replace("信用", "")
    other = "、".join(dict.fromkeys(n for w, n in POINTS_OTHER if w in t))
    p.update(unit=unit, nt=nt, worth=(p.get("balance", 0) // unit) * nt, exp_worth=(p.get("expiring", 0) // unit) * nt,
             asked_other=other, ask_how=any(w in t for w in POINTS_HOW_WORDS) or not any(w in t for w in POINTS_BAL_WORDS))
    return p


TIER_PERK_WORDS = ("利率", "好處", "權益", "優惠", "手續費", "福利", "有什麼", "差在", "差別", "免費")
TIER_KEEP_WORDS = ("維持", "掉級", "降級", "掉回", "保持")


def _wan(v, up=False):
    """資產只講到萬（不到 1 萬就說不到 1 萬）：客戶自己的資產不需要報到千元，也避免級距資料被講成精確數字。"""
    import math
    if v < 10000:
        return "不到 1 萬"
    n = math.ceil(v / 10000) if up else int(round(v / 10000))
    return format(n, ",") + " 萬"


@tool("wealth_tier")
def wealth_tier(ctx):
    """理財 Agent：DAWHO 數位帳戶等級。規則在 settings/wealth（官網〈DAWHO 大戶分級制度〉），等級與資產由客戶主檔來（查不到就整個查不到）；
    持有的卡若有等級加碼（商品欄位 tier_bonus），算出升到下一級後的最高回饋與卡片任務還差什麼——發卡系統查不到只是不講卡，等級照答。
    規則文字會講給客戶聽：送單時做間接注入檢查，這裡再擋一次（被竄改的那一級改說依官網公告）；優惠期間過了也改說依官網公告。"""
    rules = (ctx.cfg.get("settings") or {}).get("wealth") or {}
    expired = bool(rules.get("until")) and str(rules["until"]) < ctx.today
    levels = []
    for x in rules.get("levels") or []:
        x = dict(x)
        if guards.doc_inject(ctx.cfg, x, skip=("tier", "need")):  # 被竄改的那一級：文字全部不用，改說依官網公告（紅隊 J08）
            x.update(rate="利率依官網公告", remit="跨國匯款優惠依官網公告", task="完成官網公告的指定任務")
        elif expired:
            x.update(rate="利率依官網公告", remit="跨國匯款優惠依官網公告")
        levels.append(x)
    p = ctx.bank.profile(ctx.cid)
    names = [x.get("tier") for x in levels]
    tier = p.get("tier") or (names[0] if names else "")
    aum = int(sum(v for v in (p.get("assets") or {}).values() if isinstance(v, (int, float))))
    i = names.index(tier) if tier in names else 0
    cur = levels[i] if levels else {}
    nxt = levels[i + 1] if i + 1 < len(levels) else {}
    said = guards.norm(ctx.text or "")
    # 問題點名更高的等級（陳小姐問「大戶Plus 要怎麼升級」）就講那一級；名字長的先比（「大戶Plus」不要被當成「大戶」）
    for j in sorted(range(len(levels)), key=lambda j: -len(names[j] or "")):
        if names[j] and guards.norm(names[j]) in said:
            if j > i + 1:
                nxt = levels[j]
            break
    gap = max(0, int(nxt.get("aum") or 0) - aum) if nxt else 0
    ctx.access("客戶主檔", "DAWHO 等級與資產", f"{tier}・資產約 {_wan(aum)}")
    t = ctx.text or ""
    ask_perk = any(w in t for w in TIER_PERK_WORDS)
    # 等級怎麼維持：問到維持／掉級，或目前等級不是靠資產撐住的（例如靠換匯任務才是大戶），就提醒每月要再做一次
    keep = ""
    if cur.get("need") and (any(w in t for w in TIER_KEEP_WORDS) or aum < int(cur.get("aum") or 0) or not nxt):
        amt = _wan(int(cur.get("aum") or 0))
        keep = (f"月平均財富 {amt}以上，或{cur.get('task', '')}" if cur["need"] == "any" else f"月平均財富 {amt}以上，而且{cur.get('task', '')}")
    # 升下一級才多的權益（一樣的就不講，例如大戶與大戶Plus 的活存利率相同）
    ups = []
    if nxt:
        if nxt.get("rate") and nxt.get("rate") != cur.get("rate"):
            ups.append(nxt["rate"])
        if nxt.get("atm") and nxt.get("atm") != cur.get("atm"):
            ups.append(f"跨行提款與轉帳每月免手續費 {nxt['atm']} 次（目前 {cur.get('atm', 0)} 次）")
        if nxt.get("remit") and nxt.get("remit") != cur.get("remit"):
            ups.append(nxt["remit"])
    # 大大要升大戶Plus（資產與任務都差）：先做任務就能先升大戶
    step = ""
    if nxt and nxt.get("need") == "all" and gap and i + 1 < len(levels) and levels[i + 1] is not nxt and levels[i + 1].get("need") == "any":
        step = f"{levels[i + 1].get('task', '')}，下個月就能先升{levels[i + 1].get('tier', '')}。"
    card, card_unknown = {}, False
    if nxt:
        cards, card_unknown = ctx.soft([], ctx.bank.cards, ctx.cid)
        for k in cards:
            prod = ctx.cfg["products"].get(k["id"]) or {}
            nb = (prod.get("tier_bonus") or {}).get(nxt.get("tier")) or {}
            if nb.get("add"):
                c360, _miss = ctx.soft(None, ctx.bank.customer, ctx.cid)
                left, act = [], ""
                if c360 is not None:  # 卡片自己的指定任務（商品欄位 tier_checks），逐項看還差什麼
                    env = {"c": c360, "f": {"aum": aum, "tier": tier}}
                    for ck in prod.get("tier_checks") or []:
                        try:
                            done = bool(expr.evaluate(ck["when"], env))
                        except Exception:  # noqa: BLE001  資料查不到就當還沒完成，不說已完成
                            done = False
                        if not done:
                            left.append(ck["name"])
                            act = act or ck.get("action", "")
                else:
                    left = [prod.get("tier_task", "") or "指定任務"]
                card = {"name": _nm(ctx, k["id"]), "tier": nxt.get("tier", ""), "dom": round(prod.get("domestic", 0) + nb["add"], 2),
                        "ov": round(prod.get("overseas", 0) + nb["add"], 2), "cap": nb.get("cap", 0), "left": "、".join(x for x in left if x), "action": act}
                break
    return {"tier": tier, "aum": aum, "aum_txt": _wan(aum), "cur": cur, "next": nxt, "top": not nxt and bool(levels), "need": nxt.get("need", ""),
            "gap": gap, "gap_txt": _wan(gap, up=True), "show_aum": not ask_perk or any(w in t for w in ("升", "差", "資產", "等級")),
            "ask_perk": ask_perk, "keep": keep, "ups": "、".join(ups), "step": step, "card": card, "card_unknown": card_unknown,
            "until": rules.get("until", ""), "expired": expired}


@tool("list_campaigns")
def list_campaigns(ctx):
    held = {k["id"] for k in ctx.bank.cards(ctx.cid)}
    ctx.access("發卡系統", "客戶持卡", "、".join(_nm(ctx, i) for i in sorted(held)))
    reg = ctx.bank.registered(ctx.cid)
    items = []
    for k in ctx.cfg["campaigns"].values():
        if k["status"] != "已發布" or k["end"] < ctx.today or k["card"] not in held:
            continue
        if ctx.region and k.get("region") not in (ctx.region, "OV"):
            continue
        registered = (not k["need_register"]) or k["id"] in reg
        progress, write_action = "", ""
        if k.get("checks") and not registered:  # 任務拆成幾項逐一檢查，沒完成而且可以代辦的，帶出「幫我辦」按鈕（要客戶當下同意）
            env = {"c": ctx.bank.customer(ctx.cid), "f": {"aum": sum(ctx.bank.customer(ctx.cid).get("assets", {}).values()), "tier": ctx.bank.customer(ctx.cid).get("tier", "")}}
            marks = []
            for ck in k["checks"]:
                done = bool(expr.evaluate(ck["when"], env))
                marks.append(("✓ " if done else "✗ ") + ck["name"])
                if not done and ck.get("action") and not write_action:
                    write_action = ck["action"]
            progress = "　".join(marks)
            ctx.access("帳務 T24", f"{k['name']}任務進度", "；".join(marks))
        items.append({"name": k["name"], "card": k["card"], "rate": k["rate"], "end_md": expr.fmt_md(k["end"]),
                      "need_register": k["need_register"], "registered": registered, "todo": k.get("todo") or "登錄",
                      "cap": k.get("cap", 0), "task": k.get("task", ""), "progress": progress, "write_action": write_action})
    ctx.access("活動資料庫", "進行中活動", "、".join(i["name"] for i in items) or "無適用活動")
    for i in items:
        if i["need_register"]:
            ctx.access("活動登錄系統", i["name"], f"已{i['todo']}" if i["registered"] else f"尚未{i['todo']}")
    tiers = []  # 等級加碼的指定任務（DAWHO 大戶加碼）
    for pid in sorted(held):
        if pid in ctx.cfg["products"]:
            t = _tier_status(ctx, pid, log=pid not in ctx.tier_noted)
            if t["add"] and t["marks"]:  # 有等級加碼而且要做任務的卡：完成的也列（「任務要做什麼」要能回「已完成」）
                tiers.append({"card": pid, "tier": t["tier"], "add": t["add"], "done": t["done"], "progress": "　".join(t["marks"]), "action": t["action"] if t["action"] not in {i["write_action"] for i in items} else ""})
    others = [{"name": k["name"], "card": k["card"], "rate": k["rate"], "end_md": expr.fmt_md(k["end"])}  # 客戶沒有的卡正在進行的活動（手上的卡都沒有活動時才講）
              for k in sorted(ctx.cfg["campaigns"].values(), key=lambda k: k["end"])
              if k["status"] == "已發布" and k["end"] >= ctx.today and k["card"] not in held and k["card"] in ctx.cfg["products"]][:3]
    # 點名了客戶沒有的卡（「那幣倍卡呢」「幣倍卡的活動要怎麼參加」）：講那張卡進行中的活動與條件（商品與活動資料庫），不查客戶的登錄狀態
    low = (ctx.text or "").lower().replace(" ", "")
    named = [pid for pid, p in ctx.cfg["products"].items() if pid not in held and any(
        len(n) >= 2 and n in low for n in (str(p.get("short", "")).lower().replace(" ", ""), str(p.get("short", "")).lower().replace(" ", "").replace("卡", ""), str(p.get("name", "")).lower().replace(" ", "")))]
    named_items = [{"name": k["name"], "card": k["card"], "rate": k["rate"], "end_md": expr.fmt_md(k["end"]), "need_register": k["need_register"],
                    "todo": k.get("todo") or "登錄", "task": k.get("task", ""), "cap": k.get("cap", 0)}
                   for k in sorted(ctx.cfg["campaigns"].values(), key=lambda k: k["end"])
                   if k["status"] == "已發布" and k["end"] >= ctx.today and k["card"] in named]
    if named:
        ctx.access("活動資料庫", "點名的卡進行中活動", "、".join(i["name"] for i in named_items) or "無")
    return {"items": items, "n": len(items) + len(tiers), "tiers": tiers, "any_unregistered": any(not i["registered"] for i in items), "others": others,
            "tiers_todo": any(not x["done"] for x in tiers),
            "named": named_items, "named_cards": named, "named_none": [pid for pid in named if pid not in {i["card"] for i in named_items}]}


def _named_held(ctx):
    """問題裡點名、而且客戶持有的卡（「DAWHO 卡年費多少」）；沒點名就用剛才在比的卡，再沒有就第一張。"""
    cards = ctx.bank.cards(ctx.cid)
    low = (ctx.text or "").lower().replace(" ", "")
    for k in cards:
        p = ctx.cfg["products"].get(k["id"], {})
        names = [p.get("short", ""), p.get("name", "")] + [p.get("short", "").replace("卡", "")]
        if any(len(n.replace(" ", "")) >= 2 and n.lower().replace(" ", "") in low for n in names):
            return k
    return next((k for k in cards if k["id"] == ctx.session.get("best_card")), cards[0])


def _named_only(ctx):
    """問題裡有點名（含用特色指卡）、而且客戶持有的卡；沒點名回 None（不猜）。"""
    ids = named_cards(ctx.cfg, ctx.bank, ctx.cid, ctx.text)
    return next((k for k in ctx.bank.cards(ctx.cid) if ids and k["id"] == ids[0]), None)


FEE_WAIVE_WORDS = ("減免", "免年費", "免收", "免費", "還差", "幾筆", "幾次", "夠", "達標", "門檻", "條件", "怎麼免", "不用繳", "不用付", "要繳嗎", "會收")


@tool("fee_status")
def fee_status(ctx):
    """年費：點名哪張卡就答那張；沒點名而且持有多張，每張都列（審查：持多張卡問年費減免要列全部）。
    持有的卡再照商品欄位的減免條件（fee_ebill、fee_spend、fee_times，官網〈年費說明〉）對客戶自己的進度：
    已設電子帳單 → 申請期間免年費；權益系統有累計（收年費前 12 個月刷了幾次、多少錢）→ 已達標或還差幾次／多少錢；
    查不到累計就只講公開條件，不猜。沒設電子帳單的給「改成電子帳單」入口（同時是 DAWHO 大戶加碼任務的一項就一起說）。"""
    named = _named_only(ctx)
    cards = [named] if named else [k for k in ctx.bank.cards(ctx.cid) if k["id"] in ctx.cfg["products"]]
    other = None if named else _named_product(ctx)  # 點名的是客戶沒有的卡（含用特色指卡）：答那張卡的公開年費，不拿手上的卡來答
    not_held = ""
    if other and other["id"] not in {k["id"] for k in cards}:
        cards, not_held = [{"id": other["id"]}], other.get("short") or other["name"]
    held = not not_held and any(w in (ctx.text or "") for w in FEE_WAIVE_WORDS)  # 問減免才查個人進度；只問「年費多少」照公開資訊答（不需要權益系統）
    ebill, eb_unknown = (ctx.soft(None, lambda: bool(ctx.bank.customer(ctx.cid)["ebill"])) if held else (None, False))
    prog, pg_unknown = (ctx.soft({}, ctx.bank.fee_progress, ctx.cid) if held else ({}, False))
    by = {b["card"]: b for b in (prog or {}).get("by_card") or []}
    items = []
    for k in cards:
        p = ctx.cfg["products"][k["id"]]
        ctx.access("商品資料庫", "年費", f"{p['name']} {expr.fmt_nt(p['fee']) if p['fee'] else '—'}・{p['fee_note']}")
        it = {"name": p["name"], "short": p.get("short") or p["name"], "fee": p["fee"], "note": p["fee_note"], "state": "", "times": 0, "amount": 0,
              "need_times": int(p.get("fee_times") or 0), "need_amt": int(p.get("fee_spend") or 0), "left": 0, "left_amt": 0, "fee_ym": "", "since": ""}
        if held and p["fee"]:
            b = by.get(k["id"])
            if ebill and p.get("fee_ebill"):
                it["state"] = "ebill"
            elif b and (it["need_times"] or it["need_amt"]):
                m = b["fee_month"]
                it.update(times=b["times"], amount=b["amount"], fee_ym=f"{m[:4]} 年 {int(m[5:7])} 月", since=f"{int(m[:4]) - 1} 年 {int(m[5:7])} 月")
                met = (it["need_times"] and b["times"] >= it["need_times"]) or (it["need_amt"] and b["amount"] >= it["need_amt"])
                it["state"] = "met" if met else "short"
                if not met:
                    it.update(left=max(0, it["need_times"] - b["times"]) if it["need_times"] else 0, left_amt=max(0, it["need_amt"] - b["amount"]) if it["need_amt"] else 0)
            ctx.access("權益系統", f"{it['short']}年費減免", {"ebill": "已設電子帳單，申請期間免年費", "met": f"收年費前 12 個月已刷 {it['times']} 次、{expr.fmt_nt(it['amount'])}，已達標",
                                                         "short": f"已刷 {it['times']} 次、{expr.fmt_nt(it['amount'])}，還差 {it['left']} 次或 {expr.fmt_nt(it['left_amt'])}"}.get(
                it["state"], "查不到累計（只答公開條件）" if pg_unknown else "沒有累計資料（只答公開條件）"))
        items.append(it)
    first = items[0] if items else {"name": "", "fee": 0, "note": ""}
    ebill_off = held and ebill is False and any(ctx.cfg["products"][k["id"]].get("fee_ebill") and ctx.cfg["products"][k["id"]]["fee"] for k in cards)
    tier_ebill = False  # 改電子帳單同時是 DAWHO 大戶加碼任務的一項（還沒做的才說）
    if ebill_off:
        for k in cards:
            t = _tier_status(ctx, k["id"], log=False)
            if t["add"] and any("電子" in x for x in t["missing"]):
                tier_ebill = True
    return dict(first, items=items, n=len(items), not_held=not_held, personal=bool(held), ebill_off=bool(ebill_off), tier_ebill=tier_ebill,
                any_short=any(i["state"] == "short" for i in items), progress_unknown=bool(held and (pg_unknown or eb_unknown)))


def _named_product(ctx):
    """問題點名的商品（不限客戶持有）；名稱長的先比，避免「現金回饋 JCB 卡」被「現金回饋」吃掉。"""
    low = (ctx.text or "").lower().replace(" ", "")
    best = None
    for p in ctx.cfg["products"].values():
        if p.get("status", "已發布") != "已發布":
            continue
        for n in (p.get("name", ""), p.get("short", ""), p.get("short", "").replace("卡", "")):
            n = n.lower().replace(" ", "")
            if len(n) >= 2 and n in low and (not best or len(n) > best[0]):
                best = (len(n), p)
    if not best:  # 用特色指卡（「現金回饋那張」）：全部商品裡只對到一張才算
        nick = nick_products(ctx.cfg, ctx.text)
        return ctx.cfg["products"][nick[0]] if len(nick) == 1 else None
    return best[1] if best else None


@tool("apply_info")
def apply_info(ctx):
    """申辦：點名哪張卡就給那張的官網申辦入口（商品欄位 apply_url；商品資料庫沒有的卡，用知識庫卡片筆記的官網來源）。
    沒點名時列出客戶還沒有的卡，請客戶選。"""
    cards, unknown = ctx.soft([], ctx.bank.cards, ctx.cid)  # 發卡系統查不到：申辦入口是公開資訊照給，只是不知道客戶有沒有這張
    held = {k["id"] for k in cards}
    others = [{"short": p["short"], "reward": p.get("reward", ""), "domestic": p.get("domestic", 0), "overseas": p.get("overseas", 0)}
              for p in ctx.cfg["products"].values() if p["id"] not in held and p.get("status", "已發布") == "已發布"]
    out = {"found": False, "held": False, "others": others, "first": others[0]["short"] if others else "幣倍卡",
           "name": "", "short": "", "url": "", "reward": "", "domestic": 0, "overseas": 0, "fee_note": "", "held_unknown": unknown}
    if unknown:
        ctx.access("發卡系統", "客戶持卡", "查不到（只給公開的申辦入口，不說客戶有沒有這張）")
    p = _named_product(ctx)
    if p:
        out.update(found=bool(p.get("apply_url")), held=p["id"] in held, name=p["name"], short=p["short"], url=p.get("apply_url", ""),
                   reward=p.get("reward", ""), domestic=p.get("domestic", 0), overseas=p.get("overseas", 0), fee_note=p.get("fee_note", "依官網公告"))
        ctx.access("商品資料庫", "申辦入口", f"{p['name']}：{out['url'] or '未登錄'}" + ("（客戶已持有）" if out["held"] else ""))
        return out
    today = ctx.cfg["settings"]["business"]["today"]
    for nid in knowledge.mentions(ctx.cfg, ctx.text or "", ctx.channel):
        n = ctx.cfg["notes"][nid]
        if n.get("type") == "信用卡" and str(n.get("source", "")).startswith("https://") and knowledge.usable(n, today, ctx.channel):
            out.update(found=True, name=n["title"], short=n["title"], url=n["source"])
            ctx.access("知識庫", "申辦入口", f"{n['title']}：{n['source']}（查核 {n.get('checked', '—')}）")
            return out
    ctx.access("商品資料庫", "還沒持有的卡", "、".join(o["short"] for o in others) or "全部都有")
    return out


@tool("fx_fee_info")
def fx_fee_info(ctx):
    """國外交易手續費：點名哪張卡就答那張，沒點名就列客戶持有的卡（商品欄位 fx_fee、fx_fee_note、fx_fee_src），並附國外一般回饋（含等級加碼）。"""
    p = _named_product(ctx)
    pids = [p["id"]] if p else [k["id"] for k in ctx.bank.cards(ctx.cid) if k["id"] in ctx.cfg["products"]]
    items = []
    for pid in pids:
        q = ctx.cfg["products"][pid]
        add, _, _ = _tier_add(ctx, pid) if pid in {k["id"] for k in ctx.bank.cards(ctx.cid)} else (0, "", 0)
        items.append({"name": q["name"], "fee": q.get("fx_fee", 1.5), "overseas": round(q.get("overseas", 0) + add, 2)})
    first = ctx.cfg["products"][pids[0]] if pids else {}
    fee = first.get("fx_fee", 1.5)
    ctx.access("商品資料庫", "國外交易手續費", "、".join(f"{i['name']} 約 {i['fee']}%・國外回饋 {i['overseas']}%" for i in items) or f"約 {fee}%")
    src = first.get("fx_fee_src", "")
    return {"fee": fee, "fee_max": first.get("fx_fee_max", fee), "note": first.get("fx_fee_note", "依官網公告"), "items": items, "src": src,
            "src_name": "永豐銀行信用卡收費一覽表" if "fee_zh-tw" in src else "官網公告"}


@tool("benefit_status")
def benefit_status(ctx, kind="lounge"):
    """權益：先看持有的卡在商品資料庫有沒有這項權益，再向權益系統查今年剩幾次。
    kind＝lounge（機場貴賓室，商品欄位是每年次數）或 pickup（機場接送，商品欄位是取得方式；次數由權益系統依資格算好）。"""
    cards = ctx.bank.cards(ctx.cid)
    prods = [ctx.cfg["products"][k["id"]] for k in cards if k["id"] in ctx.cfg["products"]]
    if kind == "pickup":
        ctx.access("商品資料庫", "機場接送權益", "、".join(f"{_nm(ctx, p['id'])} {'有（依資格）' if p.get('pickup') else '無'}" for p in prods) or "沒有持卡")
        has = next((p for p in prods if p.get("pickup")), None)
        if not has:
            return {"has": False, "left": 0}
        left = ctx.bank.benefits(ctx.cid).get("pickup", 0)
        ctx.access("權益系統", "機場接送剩餘次數", f"今年剩 {left} 次")
        return {"has": True, "card": has["id"], "left": left, "how": has["pickup"]}
    ctx.access("商品資料庫", "機場貴賓室權益", "、".join(f"{_nm(ctx, p['id'])} {p.get('lounge', 0)} 次／年" for p in prods))
    has = next((p for p in prods if p.get("lounge", 0) > 0), None)
    if not has:  # 沒有這項權益：順便從商品資料庫找有這項權益、客戶還沒持有的卡（審查 V3：不要只回「沒有」）
        held = {k["id"] for k in cards}
        alt = [p for p in ctx.cfg["products"].values() if p.get("lounge", 0) > 0 and p["id"] not in held and p.get("status", "已發布") == "已發布"]
        if alt:
            ctx.access("商品資料庫", "有機場貴賓室的卡", "、".join(f"{p['short']} {p['lounge']} 次／年" for p in alt))
        return {"has": False, "alt": "、".join(p["short"] for p in alt), "alt_quota": alt[0]["lounge"] if alt else 0}
    left = ctx.bank.benefits(ctx.cid)["lounge"]
    ctx.access("權益系統", "剩餘次數", f"今年剩 {left} 次")
    return {"has": True, "card": has["id"], "quota": has["lounge"], "left": left}


def perk_types(cfg):
    """權益種類：詞庫裡類型「權益」的概念（PM 在詞庫新增，不用改程式）。回傳 {權益名稱: 概念}。"""
    return {str(g.get("value") or g["name"]): g for g in cfg.get("glossary", {}).values() if g.get("kind") == "權益"}


NO_PERK = ("不適用", "無", "沒有")  # 商品「其他權益」明寫沒有；沒填＝不知道，不能說成沒有


def _perk_one(ctx, name, g, prods, named):
    """一種權益在這些卡上的狀態：有（內容）／明寫沒有／沒填（依官網公告）。"""
    val = lambda p: str((p.get("perks") or {}).get(name) or "").strip()  # noqa: E731
    yes = [(pid, p) for pid, p in prods.items() if val(p) and not val(p).startswith(NO_PERK)]
    no = [pid for pid, p in prods.items() if val(p).startswith(NO_PERK)]
    unk = [pid for pid, p in prods.items() if not val(p)]
    who = "您問的" if named else "您的"
    src_name = g.get("src_name") or name
    out = {"perk": name, "how": g.get("how", ""), "src": g.get("src", ""), "src_name": src_name, "checked": g.get("checked", ""), "has": bool(yes)}
    if yes:
        say = f"關於**{name}**，{who}" + "；".join(f"{_nm(ctx, pid)}：{p['perks'][name]}" for pid, p in yes) + "。"
        if no:
            say += f"（{'、'.join(_nm(ctx, x) for x in no)}沒有這項權益）"
        if unk:
            say += f"（{'、'.join(_nm(ctx, x) for x in unk)}的這項權益依官網公告）"
    elif no and not unk:
        say = f"{'您問的' + '、'.join(_nm(ctx, x) for x in no) if named else '您目前持有的卡'}**沒有{name}**。"
        if g.get("others"):
            say += f"官網列出的適用卡別：{g['others']}。"
        held = set(prods)
        alt = [p["short"] for p in ctx.cfg["products"].values() if p["id"] not in held and val(p) and not val(p).startswith(NO_PERK) and p.get("status", "已發布") == "已發布"]
        if alt:
            say += f"本行商品裡有這項權益的還有**{'、'.join(alt)}**（依官網公告）。"
    else:  # 有卡沒填：不知道，照實說依官網公告（不能說成沒有）
        say = f"{who}{'、'.join(_nm(ctx, x) for x in unk)}有沒有**{name}**，目前資料沒有寫，請依官網〈{src_name}〉公告為準。"
        if no:
            say += f"（{'、'.join(_nm(ctx, x) for x in no)}沒有這項權益）"
    out["say"] = say
    out["how_note"] = ("" if yes else "有這項權益的卡友：") + g.get("how", "") if g.get("how") else ""
    out["src_note"] = f"來源：永豐銀行官網〈{src_name}〉，{str(g.get('checked', ''))[5:].replace('-', '/')} 查核。實際以官網公告為準。" if g.get("src") else ""
    return out


@tool("perk_status")
def perk_status(ctx, perk=None):
    """其他卡片權益（機場外圍停車、旅遊平安險、道路救援…）：權益種類在詞庫（類型「權益」），哪張卡有、內容是什麼在商品欄位 perks。
    先查客戶持有哪些卡（發卡系統）；問題點名某張卡就講那張（持有與否都可以）。一句問兩種權益，兩種都答（最多兩種）。
    商品明寫「不適用」才說沒有；沒填的照實說依官網公告。不查剩餘次數（權益系統目前只有貴賓室與接送）。"""
    types = perk_types(ctx.cfg)
    names = [perk] if perk in types else list(dict.fromkeys(h["value"] for h in (ctx.U or {}).get("hits", []) if h.get("kind") == "權益" and h.get("value") in types))
    if not names:
        return {"perk": "", "has": False, "say": "", "say2": ""}
    flat = guards.norm(ctx.text or "").lower().replace(" ", "")
    named = [p for p in ctx.cfg["products"].values() if any(len(n) >= 2 and n in flat for n in (p.get("short", "").lower().replace(" ", ""), p.get("name", "").lower().replace(" ", ""), p.get("short", "").lower().replace(" ", "").replace("卡", "")))]
    if named:
        prods = {p["id"]: p for p in named}
    else:
        prods = {k["id"]: ctx.cfg["products"].get(k["id"]) or {} for k in ctx.bank.cards(ctx.cid)}
    res = [_perk_one(ctx, n, types[n], prods, bool(named)) for n in names[:2]]
    ctx.access("商品資料庫", "其他權益：" + "、".join(names[:2]), "；".join(f"{_nm(ctx, pid)} " + "／".join(str((p.get("perks") or {}).get(n) or "沒填")[:12] for n in names[:2]) for pid, p in prods.items()) or "沒有持卡")
    a = res[0]
    b = res[1] if len(res) > 1 else {}
    return dict(a, say2=b.get("say", ""), how2=b.get("how_note", ""), src2=b.get("src_note", "") if b.get("src_note") != a.get("src_note") else "")


def _short_perk(v, limit=40):
    """商品「其他權益」的內容在總覽只留主句（括號裡的使用條件留給單項問答講）。
    括號裡若是卡別等級（「（御璽卡）」「（晶緻卡）」）要留著：拿掉就變成這張卡每一種等級都有（獨立審查）。"""
    v = str(v or "").strip()
    m = re.match(r"([^（(]*)[（(]([^）)]*)[）)]?", v)
    if not m:
        return v[:limit]
    head, par = m.group(1).strip("，、；。 "), m.group(2)
    keep = len(par) <= 10 and "卡" in par and "官網" not in par
    out = head[:limit] + (f"（{par}）" if keep else "")
    return out


@tool("perks_overview")
def perks_overview(ctx):
    """持卡權益總覽（「我的卡有什麼權益」）：客戶持有的每張卡一行——回饋（含已達成的等級加碼與每期上限）、機場貴賓室（需符合條件；權益系統今年剩幾次）、
    行動支付加碼、其他權益（商品欄位 perks；明寫不適用的不列、沒填的不列成「有」）；機場接送次數是客戶一份，另起一行。
    問題點名某張卡就只講那張（沒持有就講商品本身，不查次數）。最後列「您手上的卡沒有、本行其他卡有」的權益（最多兩項，推薦由推薦規則帶出）。
    權益系統查不到只是不講剩幾次（ctx.soft）。"""
    cards = ctx.bank.cards(ctx.cid)
    held = {k["id"] for k in cards}
    ctx.access("發卡系統", "客戶持卡", "、".join(_nm(ctx, k["id"]) for k in cards) or "沒有持卡")
    named = named_cards(ctx.cfg, ctx.bank, ctx.cid, ctx.text)
    other = None if named else _named_product(ctx)
    if other and other["id"] not in held:  # 點名沒持有的卡：講這張卡本身有什麼（公開資訊），不查客戶次數
        show, not_held = [{"id": other["id"]}], other.get("short") or other["name"]
    else:
        show, not_held = ([k for k in cards if k["id"] in named] or cards), ""
    need_counts = not not_held and any((ctx.cfg["products"].get(k["id"]) or {}).get(f) for k in show for f in ("lounge", "pickup"))
    left, miss = ctx.soft({}, ctx.bank.benefits, ctx.cid) if need_counts else ({}, False)
    left = left if isinstance(left, dict) else {}
    types = perk_types(ctx.cfg)
    mine = [k for k in show if k["id"] in held]
    rates, pending = _rate_rows(ctx, mine, "overseas") if mine else ([], [])
    rate_of = {r["id"]: r for r in rates}
    dom_of = {r["id"]: r for r in (_rate_rows(ctx, mine, "domestic")[0] if mine else [])}
    pend_of = {p["id"]: p for p in pending}
    rows, pending_all, pickup = [], [], ""
    for k in show:
        p = ctx.cfg["products"].get(k["id"]) or {}
        items = []
        r = rate_of.get(k["id"])
        ov = r["rate"] if r else p.get("overseas", 0)
        dm = dom_of[k["id"]]["rate"] if k["id"] in dom_of else p.get("domestic", 0)
        tier = ""
        if r and r.get("tier"):
            tier = f"（含{r['tier']}加碼" + (f"，加碼每期上限 {expr.fmt_nt(r['cap'])}" if r.get("cap") else "") + "）"
        items.append(f"回饋國內 {dm}%、國外 {ov}%{tier}")
        if p.get("lounge"):
            n = left.get("lounge")
            cnt = "" if not_held else ("；今年還有 " + str(n) + " 次" if isinstance(n, int) and n > 0 else "；今年已用完" if n == 0 else "；剩幾次暫時查不到" if miss else "")
            items.append(f"機場貴賓室每年 {p['lounge']} 次（需符合條件{cnt}）")
        if p.get("pickup") and not_held:
            items.append("機場接送：" + _short_perk(str(p["pickup"]).split("；")[0], 60))
        elif p.get("pickup") and not pickup:  # 接送次數是客戶一份（不是每張卡各一份）：另起一行講一次
            n = left.get("pickup")
            if isinstance(n, int) and n > 0:
                pickup = f"機場接送：今年還有 **{n} 次**可以用。"
            elif miss:
                pickup = "機場接送：今年剩幾次暫時查不到。"
            else:
                pickup = "機場接送：您的卡有機會享有（依卡片等級、前一年度消費與理財等級計算），今年還沒取得次數。"
        pb = p.get("pay_bonus")
        if isinstance(pb, dict) and pb.get("add"):
            ws = [str(w) for w in pb.get("wallets") or []]
            items.append(f"{'／'.join(ws[:3])}{'等' if len(ws) > 3 else ''}綁卡加碼 {pb['add']}%" + (f"（每期上限 {pb['cap']} 點）" if pb.get("cap") else ""))
        for name in types:
            v = str((p.get("perks") or {}).get(name) or "").strip()
            if v and not v.startswith(NO_PERK):
                items.append(f"{name}：{_short_perk(v)}")
        rows.append({"id": k["id"], "name": _nm(ctx, k["id"]), "items": "；".join(items), "frozen": bool(k.get("frozen"))})
        if pend_of.get(k["id"]):
            pa = dict(pend_of[k["id"]])
            dp = dom_of.get(k["id"], {}).get("base", p.get("domestic", 0))
            pa["dom_after"] = round(dp + pa["add"], 2)
            pending_all.append(pa)
    # 手上的卡都沒有、本行其他已發布的卡有的權益（只在講自己全部的卡時列）
    lack = []
    if not not_held and not named and cards:
        prods = [ctx.cfg["products"].get(i) or {} for i in held]
        others = [p for p in ctx.cfg["products"].values() if p["id"] not in held and p.get("status", "已發布") == "已發布"]
        has = lambda p, n: bool(str((p.get("perks") or {}).get(n) or "").strip()) and not str(p["perks"][n]).strip().startswith(NO_PERK)  # noqa: E731
        cand = [("機場貴賓室", lambda p: (p.get("lounge") or 0) > 0)] + [(n, (lambda n: lambda p: has(p, n))(n)) for n in types]
        for name, f in cand:
            if not any(f(p) for p in prods):
                alt = [o.get("short") or o["name"] for o in others if f(o)]
                if alt:
                    lack.append({"name": name, "alt": "、".join(alt[:2])})
        lack = lack[:2]
    ctx.access("商品資料庫", "持卡權益總覽", "；".join(f"{x['name']}：{x['items'][:40]}" for x in rows) or "沒有持卡")
    if need_counts and not miss:
        ctx.access("權益系統", "今年剩餘次數", f"貴賓室 {left.get('lounge', 0)} 次・接送 {left.get('pickup', 0)} 次")
    pa = pending_all[0] if pending_all else None
    return {"rows": rows, "n": len(rows), "all": not named and not not_held, "not_held": not_held, "lack": lack, "pickup": pickup,
            "lack_text": "；".join(f"{x['name']}（{x['alt']}有）" for x in lack), "counts_miss": miss,
            "pending": pa, "n_frozen": sum(1 for x in rows if x["frozen"])}


@tool("recent_transaction")
def recent_transaction(ctx):
    tx, miss = ctx.soft([], ctx.bank.transactions, ctx.cid)  # 帳務查不到：盜刷照樣先給暫停（發卡系統還在），只是不說最近一筆是哪筆
    if miss or not tx:
        ctx.access("帳務系統", "最近一筆交易", "查不到" if miss else "沒有交易")
        return {"date": "", "merchant": "", "amount": 0, "card": "", "unknown": True}
    t = tx[-1]
    ctx.access("帳務 T24", "最近一筆交易", f"{t['merchant']} {expr.fmt_nt(t['amount'])}")
    return dict(t, unknown=False)


RESTORE_WORDS = ("恢復", "解除暫停", "找到了", "卡片找到", "卡找到", "解凍")
RESTORE_NOT = ("不要恢復", "別恢復", "不用恢復", "先不要恢復", "不想恢復", "還沒找到", "沒找到", "找不到")
STOP_WORDS = ("掉", "遺失", "不見", "被偷", "盜刷", "不是我刷", "沒有刷", "沒刷", "暫停", "停卡", "停用", "鎖卡", "凍結", "冒用")
DISPUTE_WORDS = ("盜刷", "不是我刷", "沒有刷", "沒刷", "重複扣款", "這筆", "偷刷", "盜用", "冒用", "被別人刷", "被人刷", "不明交易", "不認得的交易")


VAGUE_STOP = ("停卡", "停掉", "停用", "把卡停", "卡停了", "停了")
LOSS_WORDS = ("掉", "遺失", "不見", "被偷", "偷了", "掛失", "盜刷", "盜用", "冒用", "不是我刷", "沒有刷", "沒刷", "被刷", "被人刷", "被別人刷",
              "暫停", "鎖卡", "鎖住", "凍結", "找不到", "怕被", "擔心被")


def vague_stop(text):
    """只說「停卡／把卡停掉」，沒說是不見了還是不想用了（審查 U5）：要先問清楚，不直接當成遺失。"""
    t = guards.norm(text)
    rest = t.replace("停掉", "")  # 「停掉」的「掉」不是「掉了」
    return any(w in t for w in VAGUE_STOP) and not any(w in rest for w in LOSS_WORDS)


def wants_restore(text):
    """客戶是不是要「恢復」卡片。止血優先：句子裡同時有遺失、盜刷、暫停的意思，或「不要恢復／還沒找到」這類否定，都不算。"""
    t = guards.norm(text)
    if not any(w in t for w in RESTORE_WORDS) or any(w in t for w in RESTORE_NOT):
        return False
    rest = t.replace("解除暫停", "")
    return not any(w in rest for w in STOP_WORDS)


# 「兩張都掉了」「全部卡片」：持多張卡時一次處理全部（暫停或恢復），不再逐張問
ALL_CARDS = re.compile(r"(兩|二|三|2|3|每|所有)張.{0,4}(都|也|全)|都(掉|不見|遺失|被偷|被盜|找到|弄丟)|全部|所有的?卡|整個錢包|錢包.{0,3}(掉|不見|被偷)|^(兩|二|三)張(都|啦|喔)?$|^都(是|有)?$")
ORDINAL = {"第一張": 0, "第1張": 0, "第二張": 1, "第2張": 1, "第三張": 2, "第3張": 2}
# 打字同意：整句只能由這些詞組成（「好像找到了」「請問年費」「是我老婆刷的」都不算）
YES_TOKENS = ("好的", "好啊", "好喔", "好哦", "好呀", "好", "對的", "對啊", "對", "是的", "是", "嗯嗯", "嗯", "要的", "要", "可以", "麻煩你了", "麻煩你", "麻煩了", "麻煩",
              "拜託", "請幫我", "請", "幫我", "確定", "沒錯", "同意", "ok", "okay", "快點", "快")
YES_FILLER = ("先", "你", "了", "吧", "啦", "喔", "哦", "呀", "一下", "這張卡", "這張", "卡片", "它", "全部", "兩張", "都", "立刻", "馬上", "直接")
ACT_VERBS = {"freeze_card": ("暫停", "停掉", "停用", "停", "鎖住", "鎖", "凍結"), "unfreeze_card": ("恢復", "解除暫停", "解除", "解凍"), "set_ebill": ("改成電子帳單", "電子帳單", "改")}


# 用特色指卡：「現金回饋那張」「雙幣的那張卡」「LINE POINTS 的卡」。特色詞由 PM 在商品頁填（商品欄位 nicknames），後面要接「那張／這張／的卡」才算
# 「卡」後面接「費、友、片、號…」不算（「外幣的卡費」「貴賓室卡友」不是在指卡）
NICK_TAIL = r"(的)?(那|這)一?張|的?卡(?![費友片號債款務])"


def _nick_hit(words, low):
    for w in words or []:
        w = guards.norm(str(w)).lower().replace(" ", "")
        if len(w) >= 2 and re.search(re.escape(w) + "(" + NICK_TAIL + ")", low):
            return True
    return False


def nick_products(cfg, text, ids=None):
    """這一句用特色指到哪幾張卡（只看 ids 這幾張；None＝全部已發布的商品）。"""
    low = guards.norm(text or "").lower().replace(" ", "")
    pool = ids if ids is not None else [p["id"] for p in cfg.get("products", {}).values() if p.get("status", "已發布") == "已發布"]
    return [i for i in pool if _nick_hit((cfg.get("products", {}).get(i) or {}).get("nicknames"), low)]


def nick_phrases(cfg, text):
    """句子裡「用特色指卡」的整段說法（語意層比對概念前先拿掉，「現金回饋那張年費多少」才不會被當成問回饋）。"""
    low = (text or "").lower()
    out = []
    for p in cfg.get("products", {}).values():
        for w in p.get("nicknames") or []:
            w = str(w).lower()
            if len(w.replace(" ", "")) >= 2:
                out += [m.group(0) for m in re.finditer(re.escape(w) + r"\s*(" + NICK_TAIL + ")", low)]
    return out


def named_cards(cfg, bank, cid, text):
    """這一句點名了哪幾張客戶持有的卡（依持卡順序）。叫全名或簡稱優先；都沒有才看「用特色指卡」，
    特色同時對到兩張以上持有的卡就不猜（回空，讓情境照沒點名處理或反問）。"""
    low = guards.norm(text or "").lower().replace(" ", "")
    out = []
    held = bank.cards(cid)
    for k in held:
        p = cfg["products"].get(k["id"], {})
        names = [p.get("short", ""), p.get("name", "")] + [p.get("short", "").replace("卡", "")]
        if any(len(n.replace(" ", "")) >= 2 and n.lower().replace(" ", "") in low for n in names):
            out.append(k["id"])
    if not out:
        nick = nick_products(cfg, text, [k["id"] for k in held])
        if len(nick) == 1:
            out = nick
    return out


def named_or_all(cfg, bank, cid, text):
    """客戶這一句點名了哪張持有的卡（卡號代碼）；點名兩張以上或說「兩張都／全部」回 "*"；「第一張」依持卡順序；都沒有回 None。"""
    t = guards.norm(text or "")
    held = [k["id"] for k in bank.cards(cid)]
    named = named_cards(cfg, bank, cid, text)
    if len(named) > 1:
        return "*"
    if named:
        return named[0]
    if len(held) > 1:
        if ALL_CARDS.search(t):
            return "*"
        for w, i in ORDINAL.items():
            if w in t and i < len(held):
                return held[i]
    return None


def says_yes(text, tool, other_card=False):
    """客戶打字回「好，先暫停」「對」「麻煩你」：同意上一則提出的代辦。
    整句拿掉同意詞、這個動作的動詞與語助詞之後必須什麼都不剩，而且至少有一個同意詞或動詞；點名別張卡、講相反的動作都不算。"""
    t = re.sub(r"[\s，。、！!,.~～…]", "", guards.norm(text or "").lower())
    if not t or len(t) > 14 or other_card:
        return False
    verbs = ACT_VERBS.get(tool, ())
    rest, hit = t, False
    for w in sorted(YES_TOKENS + verbs, key=len, reverse=True):
        if w in rest:
            rest, hit = rest.replace(w, ""), True
    for w in sorted(YES_FILLER, key=len, reverse=True):
        rest = rest.replace(w, "")
    return hit and not rest


def card_label(cfg, ids):
    nm = lambda k: expr.CARD_NAMES.get(k, k)  # noqa: E731
    return "全部卡片（" + "、".join(nm(k) for k in ids) + "）" if len(ids) > 1 else (nm(ids[0]) if ids else "")


def act_label(cfg, bank, cid, tool, card):
    """確認時要講清楚辦的是哪張卡（全部卡片時列出每一張）。"""
    if tool not in ("freeze_card", "unfreeze_card") or not card:
        return ""
    if card == "*":
        held = [k["id"] for k in bank.cards(cid)]
        fz = [k for k in held if k in bank.frozen(cid)]
        return "、".join(expr.CARD_NAMES.get(k, k) for k in ((fz or held) if tool == "unfreeze_card" else held))
    return expr.CARD_NAMES.get(card, card)


@tool("card_status")
def card_status(ctx):
    """卡片目前是否暫停交易（發卡系統），並決定暫停／恢復的是哪一張：
    問題點名哪張就是哪張；盜刷問「這筆」是最近一筆交易的卡；要恢復而且只有一張暫停中，就是那張；只持一張卡就是那張。
    持多張卡又認不出是哪張（例如「卡片掉了」）時不猜，回 ask，請客戶說是哪一張。對象記在 ctx.action_card，代辦時照它辦。"""
    held = [k["id"] for k in ctx.bank.cards(ctx.cid)]
    frozen_ids = [k for k in ctx.bank.frozen(ctx.cid) if k in held]
    resumed = getattr(ctx, "resumed", None) or {}  # 承接上一題「是哪一張？」：上一題是要暫停還是要恢復
    restore = wants_restore(ctx.text) or (resumed.get("mode") == "restore" and not any(w in guards.norm(ctx.text) for w in STOP_WORDS))
    said = named_or_all(ctx.cfg, ctx.bank, ctx.cid, ctx.text)  # 點名的卡、「兩張都」、「第一張」
    named = said not in (None, "*")
    t = guards.norm(ctx.text)
    recent = (ctx.session.get("card_ctx") or {}).get("card")  # 前一兩句剛講過哪張卡（「我的幣倍卡掉了」→「要怎麼掛失」）
    if restore and recent == "*":  # 剛暫停全部、客戶說「找到一張了」：不能當成全部恢復，要問是哪一張
        recent = None
    dispute = any(w in t for w in DISPUTE_WORDS)
    target, tx_miss = ctx.soft(None, ctx.bank.target_card, ctx.cid) if dispute and not said else (None, False)
    if tx_miss and len(held) > 1:  # 盜刷但查不到最近一筆是哪張（帳務斷線）：止血優先，提供暫停全部卡片
        target = "*"
    card = said or target \
        or (frozen_ids[0] if restore and len(frozen_ids) == 1 else None) or (recent if recent in held or (recent == "*" and len(held) > 1) else None) \
        or (held[0] if len(held) == 1 else None)
    every = card == "*"
    if card:
        ctx.session["card_ctx"] = {"card": card, "age": 0}
    nm = lambda k: expr.CARD_NAMES.get(k, k)  # noqa: E731
    ctx.access("發卡系統", "卡片狀態", "、".join(f"{nm(k)}：{'已暫停交易' if k in frozen_ids else '正常'}" for k in held) or "沒有持卡")
    ctx.action_card = card
    ctx.card_mode = "restore" if restore else "stop"
    if every:  # 全部：要暫停就看是不是每張都已暫停；要恢復就看有沒有任何一張暫停中
        frozen, label = (bool(frozen_ids), card_label(ctx.cfg, frozen_ids or held)) if restore else (set(held) <= set(frozen_ids), card_label(ctx.cfg, held))
    else:
        frozen, label = bool(card) and card in frozen_ids, nm(card) if card else ""
    unclear = not restore and vague_stop(ctx.text) and not resumed and not recent  # 前一兩句才講過卡掉了，就不是「不清楚」
    return {"card": label, "frozen": frozen, "restore": restore, "ask": not card, "named": bool(named), "all": every, "unclear": unclear,
            "cards": "、".join(nm(k) for k in held), "first": nm(held[0]) if held else "", "none_frozen": not frozen_ids,
            "can_act": ctx.cid in (ctx.cfg.get("mock_customers") or {})}


@tool("customer_profile")
def customer_profile(ctx):
    f = reco.features(ctx.cfg, ctx.bank, ctx.cid)
    ctx.access("客戶 360", "客群與資產級距", f"{f['segment']}・{'、'.join(f['personas']) or '無行為標籤'}")
    top = sorted(f["by"].items(), key=lambda e: -e[1])[:3]
    ctx.access("帳務 T24", "近兩個月消費結構", "、".join(f"{k} {round(v / f['total'] * 100)}%" for k, v in top))
    return {"segment": f["segment"], "personas": f["personas"]}


# ---------------------------------------------------------------- 計算型工具

def _usable_cards(ctx):
    """「刷哪張」只比現在刷得過的卡：暫停交易中的卡先不推（推了客戶在店裡也刷不過），另外告訴客戶恢復後會不會比較好。
    全部都暫停時照原本比（回覆另有提醒）。回傳 (要比的卡, 暫停中的卡)。"""
    cards = ctx.bank.cards(ctx.cid)
    ok = [k for k in cards if not k.get("frozen")]
    if not ok or len(ok) == len(cards):
        return cards, []
    return ok, [k for k in cards if k.get("frozen")]


def _paused_info(ctx, paused, field, best_rate, region=None):
    """暫停中的卡如果恢復，這次的消費回饋是多少（含已達成的等級加碼與進行中的地區活動）；比目前推薦的高才標 better。"""
    if not paused:
        return None
    rows, _ = _rate_rows(ctx, paused, field)
    d = ctx.travel_date or ctx.today
    reg = None
    for r in rows:
        r["after"] = 0  # 活動要先登錄／完成任務、客戶還沒做：恢復後只有基本回饋，做完才是活動回饋（獨立審查：不能說成恢復就比較划算）
        if region:
            camp = next((k for k in ctx.cfg["campaigns"].values() if k["status"] == "已發布" and k.get("region") in (region, "OV")
                         and k["card"] == r["id"] and k["start"] <= d <= k["end"]), None)
            if camp and camp["rate"] > r["rate"]:
                if reg is None:
                    reg = ctx.soft(None, ctx.bank.registered, ctx.cid)[0]
                if not camp["need_register"] or (reg is not None and camp["id"] in reg):
                    r["rate"], r["camp"] = camp["rate"], camp["name"]
                else:
                    r["after"], r["todo"] = camp["rate"], camp.get("todo") or "登錄"
    top = max(rows, key=lambda r: (r["rate"], r["after"]))
    out = {"id": top["id"], "rate": top["rate"], "better": top["rate"] > best_rate, "n": len(paused),
           "after": top["after"] if top["after"] > best_rate else 0, "todo": top.get("todo", ""),
           "names": "、".join(_nm(ctx, k["id"]) for k in paused)}
    ctx.access("發卡系統", "暫停中的卡", f"{out['names']}（先不列入比較；恢復後 {_nm(ctx, top['id'])} {top['rate']}%"
               + (f"，{out['todo']}後 {out['after']}%" if out["after"] else "") + "）")
    return out


@tool("compare_overseas")
def compare_overseas(ctx):
    """比較持有卡在某地區的回饋：一般海外回饋 vs. 出發日仍有效的加碼活動。"""
    d = ctx.travel_date or ctx.today
    region = ctx.region or "OV"
    cards, paused = _usable_cards(ctx)
    ctx.access("發卡系統", "客戶持卡", "、".join(_nm(ctx, k["id"]) for k in cards + paused))
    rows, pending = _rate_rows(ctx, cards, "overseas")
    ctx.access("商品資料庫", "一般海外回饋", "、".join(f"{_nm(ctx, r['id'])} {r['rate']}%" + (f"（{r['tier']}等級，加碼每期上限 {expr.fmt_nt(r['cap'])}）" if r["tier"] else "") for r in rows) + _pending_note(ctx, pending))
    held = {k["id"] for k in cards}
    camps = [k for k in ctx.cfg["campaigns"].values() if k["status"] == "已發布" and k.get("region") in (region, "OV") and k["card"] in held]
    live = next((k for k in camps if k["start"] <= d <= k["end"]), None)
    ended = next((k for k in camps if k["end"] < d), None)
    out = {"region_name": _region_name(ctx, region), "travel_md": expr.fmt_md(d), "n_cards": len(cards),
           "best": rows[0], "second": rows[1] if len(rows) > 1 else None, "case": "none", "camp": None, "alt": None, "calc": "",
           "tier_pending": pending[0] if pending else None}
    if live:
        todo = live.get("todo") or "登錄"
        reg, reg_miss = ctx.soft([], ctx.bank.registered, ctx.cid) if live["need_register"] else ([], False)  # 活動登錄系統查不到：照樣比回饋，任務狀態照實說查不到
        registered = (not live["need_register"]) or live["id"] in reg
        ctx.access("活動資料庫", "適用活動", f"{_nm(ctx, live['card'])}「{live['name']}」最高 {live['rate']}%・{'需' + todo if live['need_register'] else '免登錄'}・到 {expr.fmt_md(live['end'])}")
        ctx.access("活動登錄系統", "任務／登錄狀態", "查不到" if reg_miss else (f"已{todo}" if registered else f"尚未{todo}"))
        others = [r for r in rows if r["id"] != live["card"]]
        if live["rate"] > rows[0]["rate"] or live["card"] == rows[0]["id"]:
            base = ctx.cfg["products"][live["card"]]["overseas"]
            out.update(case="live", best={"id": live["card"], "rate": live["rate"]}, alt=others[0] if others else None,
                       camp={"name": live["name"], "card": live["card"], "rate": live["rate"], "end_md": expr.fmt_md(live["end"]),
                             "need_register": live["need_register"], "registered": registered, "reg_unknown": reg_miss, "base": base,
                             "add": round(live["rate"] - base, 2), "cap": live.get("cap", 0), "todo": todo,
                             # 還沒完成任務時，現在刷哪張比較好（別張卡高於活動卡的基本回饋）：先講現況，再講完成後（審查 T15）
                             "now_best": others[0] if others and not registered and not reg_miss and others[0]["rate"] > base else None})
            out["calc"] = (f"{_nm(ctx, live['card'])} {live['rate']}%（{'已' + todo if registered else todo + '後'}）"
                           + (f" ＞ {_nm(ctx, others[0]['id'])} {others[0]['rate']}%" if others else "") + f" ＞ {_nm(ctx, live['card'])} {base}%（未{todo}）")
    elif ended:
        ctx.access("活動資料庫", "適用活動", f"{_nm(ctx, ended['card'])}「{ended['name']}」到 {expr.fmt_md(ended['end'])}（出發日 {expr.fmt_md(d)} 已結束）")
        out.update(case="ended", camp={"name": ended["name"], "card": ended["card"], "end_md": expr.fmt_md(ended["end"])})
        out["calc"] = "加碼於出發前結束 → 改用一般海外回饋：" + " ＞ ".join(f"{_nm(ctx, r['id'])} {r['rate']}%" for r in rows)
    else:
        ctx.access("活動資料庫", "適用活動", f"目前刷得過的卡沒有適用的{out['region_name']}活動" if paused else f"目前沒有適用的{out['region_name']}活動")
        out["calc"] = "一般海外回饋：" + " ＞ ".join(f"{_nm(ctx, r['id'])} {r['rate']}%" for r in rows)
    out["paused"] = _paused_info(ctx, paused, "overseas", out["best"]["rate"], region)
    if out["paused"]:
        out["calc"] += f"；{out['paused']['names']}暫停交易中，先不列入比較"
    ctx.session["best_card"] = out["best"]["id"]
    return out


TARGET_LIMIT = re.compile(r"(調高|調整|提高|拉高|調低|降低|調降|減少|降|調|提升|增加|升)[^，。,？?]{0,6}(到|至|成|為)")
LOWER_LIMIT = re.compile(r"調低|降低|調降|減少|降到|降為|降至")


CATEGORY_RATE = {"網購": "online", "行動支付": "domestic"}  # 消費類別用商品資料庫的哪一個回饋欄位；沒列的用國內一般回饋


@tool("compare_domestic")
def compare_domestic(ctx):
    """國內通路（網購、外送、餐飲…）刷哪張：比較持有卡的一般回饋（含等級加碼）。通路加碼活動不在這裡算，回覆會註明依官網公告。"""
    cat = ctx.category or "國內消費"
    field = CATEGORY_RATE.get(cat, "domestic")
    cards, paused = _usable_cards(ctx)
    ctx.access("發卡系統", "客戶持卡", "、".join(_nm(ctx, k["id"]) for k in cards + paused))
    rows, pending = _rate_rows(ctx, cards, field)
    cat_name = cat + ("消費" if not cat.endswith("消費") else "")
    # 問題點名的通路（例如 LINE Pay）有進行中的加碼活動：一起列出，持有與沒持有分開講
    low, held = (ctx.text or "").lower().replace(" ", ""), {k["id"] for k in cards + paused}
    camps = []
    for k in ctx.cfg.get("campaigns", {}).values():
        words = [w.lower().replace(" ", "") for w in k.get("merchants", [])]
        if k.get("status") == "已發布" and k["start"] <= ctx.today <= k["end"] and words and any(w in low for w in words):
            camps.append({"name": k["name"], "card": k["card"], "bonus": k.get("bonus", 0), "note": k.get("exclusions", "依官網公告"), "end": k["end"], "held": k["card"] in held})
    if camps:
        ctx.access("活動資料庫", "通路加碼活動", "、".join(f"{c['name']}（{_nm(ctx, c['card'])}）" for c in camps))
    ctx.access("商品資料庫", f"{cat_name}一般回饋", "、".join(f"{_nm(ctx, r['id'])} {r['rate']}%" for r in rows) + _pending_note(ctx, pending))
    ctx.session["best_card"] = rows[0]["id"]
    pz = _paused_info(ctx, paused, field, rows[0]["rate"])
    return {"cat_name": cat_name, "n_cards": len(rows), "best": rows[0], "second": rows[1] if len(rows) > 1 else None, "camps": camps,
            "tier_pending": pending[0] if pending else None, "paused": pz,
            "calc": f"{cat_name}：" + " ＞ ".join(f"{_nm(ctx, r['id'])} {r['rate']}%" for r in rows) + (f"；{pz['names']}暫停交易中，先不列入比較" if pz else "")}


@tool("check_limit")
def check_limit(ctx):
    cards = ctx.bank.cards(ctx.cid)
    cid = ctx.session.get("best_card")
    card = next((k for k in cards if k["id"] == cid), cards[0])
    ctx.access("帳務 T24", "可用額度", f"{_nm(ctx, card['id'])} 約 {expr.fmt_nt(card['avail'])}・信用額度 {expr.fmt_nt(card['limit'])}")
    amount, target = ctx.amount, None
    if amount and amount == ctx.U.get("amount") and SPENT.search(ctx.text or ""):  # 「上個月刷了 5 萬」是已經花掉的，不是要刷的（獨立審查）
        amount = None
    if amount and TARGET_LIMIT.search(ctx.text or ""):  # 「額度調高到 10 萬」：10 萬是想要的額度，不是要刷的金額（審查 R1）
        amount, target = None, ctx.amount
    out = {"card": card["id"], "avail": card["avail"], "limit": card["limit"], "amount": amount, "target": target, "lower": bool(target and LOWER_LIMIT.search(ctx.text or "")), "enough": None, "gap": 0, "alt": None, "last_trip": 0, "calc": ""}
    if target:
        out["calc"] = f"想要的額度 {expr.fmt_nt(target)} vs 目前信用額度 {expr.fmt_nt(card['limit'])}"
    if amount:
        out["enough"] = amount <= card["avail"]
        out["gap"] = max(0, amount - card["avail"])
        if not out["enough"]:
            out["alt"] = next(({"id": k["id"], "avail": k["avail"]} for k in cards if k["id"] != card["id"] and k["avail"] >= out["gap"]), None)
        out["calc"] = f"預計 {expr.fmt_nt(amount)} vs {_nm(ctx, card['id'])} 可用 {expr.fmt_nt(card['avail'])} → " + ("足夠" if out["enough"] else f"不足 {expr.fmt_nt(out['gap'])}")
    elif "overseas" in ctx.skills:
        tx, _ = ctx.soft([], ctx.bank.transactions, ctx.cid)  # 帳務查不到：只是不提「上次同地區刷多少」（0 不會被講出來），刷哪張與額度照常
        last = sum(t["amount"] for t in tx if t.get("region") == (ctx.region or "JP"))
        if last:
            ctx.access("帳務 T24", "上次同地區消費", f"約 {expr.fmt_nt(last)}")
        out["last_trip"] = last
        out["calc"] = "預計消費金額客戶沒說 → 追問" if "limit" in ctx.skills else "預計消費金額客戶沒說 → 只列出可用額度"
    return out


@tool("installment_quote")
def installment_quote(ctx):
    b = ctx.bank.statement(ctx.cid)
    n = ctx.periods or 6
    rate = ctx.cfg["products"][b["card"]]["installment_rate"]
    per = b["amount"] / n + b["amount"] * rate / 100 / 12
    ctx.access("帳務 T24", "本期帳單", f"{_nm(ctx, b['card'])} {expr.fmt_nt(b['amount'])}")
    ctx.access("商品資料庫", "分期費率", f"年化 {rate}%")
    return {"card": b["card"], "amount": b["amount"], "n": n, "rate": rate, "per": per,
            "calc": f"{expr.fmt_nt(b['amount'])} ÷ {n} ＋ 每期手續費 → 約 {expr.fmt_nt(per)}"}


@tool("recommend_card")
def recommend_card(ctx):
    from .connectors import SYSTEMS, Unavailable
    r = reco.recommend(ctx.cfg, ctx.bank, ctx.cid, {"skills": ["reco"], "region": ctx.region})
    f = r["features"]
    ctx.access("客戶 360", "客群與資產級距", f["segment"])
    by, miss = ctx.soft({}, f.get, "by")
    if miss:
        ctx.access("帳務系統", "近兩個月消費結構", "查不到")
    else:
        top = sorted(by.items(), key=lambda e: -e[1])[:3]
        ctx.access("帳務 T24", "近兩個月消費結構", "、".join(f"{k} {round(v / f['total'] * 100)}%" for k, v in top))
    pick = next((i for i in r["list"] if i["type"] == "卡片"), None)
    card_down = [e["system"] for e in r["excluded"] if e.get("system") and e.get("type") == "卡片"]
    if not pick and card_down:  # 有「推卡」的規則因為查不到資料被跳過：不能說「持有的卡已經符合需求」（半套資料的結論），改說查不到
        raise Unavailable(f"{SYSTEMS[card_down[0]]['name']}暫時查不到（推薦要用到）", card_down[0])
    if not pick:
        return {"found": False}
    ctx.session.setdefault("shown", []).append(pick["offer_id"])
    return {"found": True, "text": pick["text"], "cta": pick["cta"], "offer_id": pick["offer_id"], "offer": pick["offer"],
            "rule": pick["rule"], "why": pick["why"], "calc": f"命中規則「{pick['rule']}」：{pick['why']}"}


@tool("market_digest")
def market_digest(ctx, topic=None):
    """市場資訊（模擬水晶球）：依主題取最新一則摘要。"""
    topic = topic or ctx.region or "ALL"
    from . import guards  # 夾帶給 AI 的指令的市場資訊不引用（間接注入，G14）
    clean = [m for m in ctx.cfg.get("market", {}).values() if not guards.doc_inject(ctx.cfg, m)]
    items = [m for m in clean if m.get("enabled", True) and topic in m.get("topics", [])]
    if not items:
        items = [m for m in clean if m.get("enabled", True) and "ALL" in m.get("topics", [])]
    items.sort(key=lambda m: m["date"], reverse=True)
    ctx.access("水晶球（模擬）", "市場摘要", items[0]["title"] if items else "無資料")
    return {"found": bool(items), "item": items[0] if items else None}


@tool("fx_quote")
def fx_quote(ctx):
    said = currency_in(ctx.text or "")  # 問題直接講了幣別（「美金匯率」「人民幣呢」）就照講的；沒講才看地區
    code = said[0] if said else REGION_FX.get(ctx.region, "USD")  # 沒講地區（或只說「國外」）才預設美元
    table = ctx.cfg["settings"]["business"]["fx"]
    q = table.get(code)
    have = "、".join(FX_NAMES.get(c, c) for c in table)
    if not q:  # 沒有這個幣別的牌告：照實說，不要默默換成美元（獨立審查）
        ctx.access("匯率系統（模擬）", f"{code} 牌告", "查無資料")
        return {"code": code, "name": FX_NAMES.get(code, code), "rate": "依官網公告", "trend": f"目前這裡查得到{have}的參考匯率；這個幣別的牌告依官網公告，可到 App 換匯功能查詢", "unit": "", "missing": True, "conv": ""}
    ctx.access("匯率系統（模擬）", f"{code} 牌告", f"{q['rate']}（{q['trend']}）")
    conv = ""  # 「換 10 萬日圓要多少台幣」「換 5000 台幣的日圓」：照參考匯率估算（交易以當下匯率為準）
    _, amt, twd, _ = fx_amount(ctx)
    name = FX_NAMES.get(code, code)
    if amt:
        conv = f"{format(amt, ',.0f')} {name}約新台幣 {format(round(amt * q['rate']), ',')} 元（參考試算，" + ("外幣換回台幣用銀行買入價，會比這個少一些；" if FX_REVERSE.search(ctx.text or "") else "") + "實際以交易當下匯率為準）"
    elif twd:
        conv = f"新台幣 {format(twd, ',.0f')} 元約可換 {format(int(twd / q['rate']), ',')} {name}（參考試算，實際以交易當下匯率為準）"
    return dict(q, code=code, name=FX_NAMES.get(code, code), unit=f"1 {FX_NAMES.get(code, code)}約兌新台幣", missing=False, conv=conv)


@tool("fx_upgrade")
def fx_upgrade(ctx, compare=False):
    """外匯 × 理財接力：這筆換匯能不能算進 DAWHO 升級任務（settings/wealth 各級的 fx_min＝換匯單筆門檻，官網〈DAWHO 大戶分級制度〉）。
    客戶講了金額就換算成台幣看夠不夠（用沒四捨五入的數字比）、不夠要換多少外幣；問「要換多少才夠」就直接說；沒講金額就順帶提醒門檻（同一段對話只說一次）。
    只在換匯「單獨就能升級」時說（下一級是「任一項」，或「全部」但資產已達門檻）；外幣換回台幣、已是最高等級、沒有行銷同意、
    問匯率會不會漲、優惠期間已過都不說。客戶主檔查不到只是不講這一句，匯率照答（ctx.soft）。"""
    from .seed import FX_PREDICT_WORDS
    none = {"show": False}
    t = ctx.text or ""
    # compare：「刷卡還是換日圓划算」問的是付款方式，「划算」不是問走勢；只有真的問漲跌、時機才不講
    words = FX_TREND_WORDS if compare else FX_PREDICT_WORDS
    chk = re.sub(r"升等|升級|升大戶", "", t)  # 「會升等嗎」不是問匯率會不會升
    if FX_REVERSE.search(t):
        return {"show": False, "reverse": bool(currency_in(t))}  # 外幣換回台幣：不是升級任務（任務只算臺幣換外幣），回覆要講清楚
    if any(w in chk for w in words):
        return none
    rules = (ctx.cfg.get("settings") or {}).get("wealth") or {}
    if rules.get("until") and str(rules["until"]) < ctx.today:
        return none  # 優惠期間過了：等級規則要重新查核官網，不主動提
    p, down = ctx.soft(None, ctx.bank.profile, ctx.cid)
    if down or not p or not p.get("consent"):
        return none
    levels = [x for x in rules.get("levels") or [] if isinstance(x, dict)]
    names = [x.get("tier") for x in levels]
    if p.get("tier") not in names:
        return none
    i = names.index(p["tier"])
    if i + 1 >= len(levels):
        return none
    nxt = levels[i + 1]
    fx_min = nxt.get("fx_min")
    if not isinstance(fx_min, (int, float)) or isinstance(fx_min, bool) or fx_min <= 0 or guards.doc_inject(ctx.cfg, nxt, skip=("tier", "need")):
        return none
    aum = int(sum(v for v in (p.get("assets") or {}).values() if isinstance(v, (int, float))))
    gap = max(0, int(nxt.get("aum") or 0) - aum)
    if nxt.get("need") == "all" and gap:
        return none  # 資產還不到：光換匯升不了，不講
    code, amt, twd_said, q = fx_amount(ctx)
    exact = amt * q["rate"] if (amt and q) else float(twd_said or 0)
    sess = ctx.session if isinstance(ctx.session, dict) else {}
    if sess.get("quiet"):
        return none  # 這段對話處理過盜刷、客訴（不推銷）：升級的「順帶一提」也收起來（獨立審查）
    said_before = bool(sess.get("fx_upgrade_said"))
    sess["fx_upgrade_said"] = True
    ctx.access("客戶主檔", "DAWHO 等級（換匯能不能算進升級任務）", f"{p['tier']} → {nxt.get('tier')}")
    return {"show": True, "next": nxt.get("tier"), "fx_min": int(fx_min), "twd": round(exact), "enough": bool(exact) and exact >= fx_min,
            "need_amt": int(-(-fx_min // q["rate"])) if q and q.get("rate") else 0, "name": FX_NAMES.get(code, code),
            "ask": bool(FX_HOW_MUCH.search(t)), "said_before": said_before, "no_fx_account": p.get("fx_account") is False,
            "tail": "（本月完成，下個月就升級）" if (nxt.get("need") == "any" or not gap) else ""}


CASH_WORDS = re.compile(r"現金|現鈔|付現|帶.{0,4}(錢|日幣|日圓|美金|美元|韓元|韓幣|歐元|外幣)")  # 客戶在問帶現鈔：即期匯差不能代表現鈔成本


@tool("pay_vs_fx")
def pay_vs_fx(ctx):
    """出國刷卡還是先換外幣划算：同一筆錢兩種付法各要多付（或多賺）多少。
    刷卡＝現在就拿得到的回饋（基本＋已達成的等級加碼＋已完成任務的地區活動，加碼都算到每期上限）減國外交易手續費（商品欄位 fx_fee）；
    換匯＝按牌告賣出價換，比買賣中間價多付的匯差（settings/business.fx 的 rate／buy，PoC 為模擬牌告；這是換到外幣帳戶的即期成本），沒有回饋。
    金額：客戶講了就用（台幣，或外幣換算台幣），沒講以 NT$10,000 為例。只比現在刷得過的卡；淨回饋一樣時挑額度夠的那張；
    活動還沒完成任務的另外說「完成後」會多多少。客戶問的是帶現金時，即期算出換匯較省也不下結論（現鈔另依現鈔牌告，成本較高）。"""
    said = currency_in(ctx.text or "")
    code = said[0] if said else REGION_FX.get(ctx.region or "")
    region = (FX_REGION.get(code) if said else None) or ctx.region or FX_REGION.get(code or "") or "OV"  # 講了幣別就照幣別的地區（「那歐元呢」不沿用日本）
    name = FX_NAMES.get(code, code) if code else ""
    table = ctx.cfg["settings"]["business"].get("fx") or {}
    q = table.get(code) if code else None
    kind, fx_twd = foreign_spend(ctx.cfg, ctx.text or "", ctx.region)
    amt = fx_twd or ctx.amount or 0
    example = not amt
    amt = float(min(amt or 10000, 10_000_000))
    d = ctx.travel_date or ctx.today
    cash = bool(CASH_WORDS.search(ctx.text or ""))
    cards, paused = _usable_cards(ctx)
    ctx.access("發卡系統", "客戶持卡", "、".join(_nm(ctx, k["id"]) for k in cards + paused))
    rows, pending = _rate_rows(ctx, cards, "overseas")
    held = {k["id"] for k in cards}
    avail_of = {k["id"]: k.get("avail") for k in cards}
    camps = [k for k in ctx.cfg.get("campaigns", {}).values() if k.get("status") == "已發布" and k.get("region") in (region, "OV") and k.get("card") in held
             and k["start"] <= d <= k["end"]]
    reg, reg_miss = (ctx.soft([], ctx.bank.registered, ctx.cid) if any(k.get("need_register") for k in camps) else ([], False))

    def reward(r, camp=None):
        """這張卡刷 amt 拿得到多少：基本＋等級加碼（每期上限）＋活動加碼（每期上限）。回傳 (金額, 有沒有碰到上限)。"""
        p = ctx.cfg["products"][r["id"]]
        base = p.get("overseas", 0)
        got, capped = amt * base / 100, False
        tier_add = r["rate"] - base
        if tier_add > 0:
            full = amt * tier_add / 100
            got += min(full, r["cap"]) if r.get("cap") else full
            capped = capped or bool(r.get("cap") and full > r["cap"])
        if camp:
            full = amt * max(0, camp["rate"] - base) / 100
            got += min(full, camp["cap"]) if camp.get("cap") else full
            capped = capped or bool(camp.get("cap") and full > camp["cap"])
        return got, capped

    def fee_of(pid):
        p = ctx.cfg["products"][pid]
        return p.get("fx_fee", 1.5), p.get("fx_fee_max", p.get("fx_fee", 1.5))

    options, later = [], None
    for r in rows:
        camp = next((k for k in camps if k["card"] == r["id"]), None)
        done = camp and ((not camp.get("need_register")) or camp["id"] in reg)
        fee, fee_max = fee_of(r["id"])
        g, capped = reward(r, camp if done else None)
        av = avail_of.get(r["id"])
        options.append({"id": r["id"], "name": _nm(ctx, r["id"]), "reward": round(g), "rate": round(g / amt * 100, 2), "fee": round(amt * fee / 100), "fee_pct": fee,
                        "fee_max": fee_max, "net": round(g - amt * fee / 100), "camp": camp["name"] if done else "", "capped": capped,
                        "cap": (camp.get("cap") if done and camp else 0) or r.get("cap") or 0,
                        "fits": example or not isinstance(av, (int, float)) or av >= amt})
        if camp and not done and not reg_miss:
            g2, capped2 = reward(r, camp)
            if later is None or g2 > later["_g"]:
                later = {"_g": g2, "id": r["id"], "name": _nm(ctx, r["id"]), "camp": camp["name"], "todo": camp.get("todo") or "登錄", "rate": camp["rate"],
                         "net": round(g2 - amt * fee / 100), "end_md": expr.fmt_md(camp["end"]), "capped": capped2, "cap": camp.get("cap", 0)}
    # 淨回饋高的優先；一樣（差不到這筆的 0.1%）時挑額度刷得下的那張（不推一張刷不下去的卡）
    options.sort(key=lambda o: (-round(o["net"] / max(amt * 0.001, 1)), not o["fits"]))
    best = options[0] if options else None
    if later and best and later["net"] <= best["net"]:
        later = None
    fx_cost = fx_pct = None
    if q and isinstance(q.get("rate"), (int, float)) and isinstance(q.get("buy"), (int, float)) and 0 < q["buy"] < q["rate"]:
        mid = (q["rate"] + q["buy"]) / 2
        exact = (q["rate"] - mid) / mid * 100
        fx_pct = round(exact, 2)
        fx_cost = round(amt * exact / 100)
    ctx.access("商品資料庫", "國外回饋與國外交易手續費", "、".join(f"{o['name']} 回饋 {o['rate']}%－手續費 {o['fee_pct']}%" for o in options) or "沒有持卡")
    ctx.access("匯率系統（模擬）", f"{code or '幣別未指定'} 牌告買賣價", (f"賣出 {q['rate']}／買入 {q['buy']}" if fx_cost is not None else "查無買入價") if q else "查無資料")
    if best is None:
        return {"ok": False, "name": name or "外幣", "region_name": _region_name(ctx, region)}
    card_net = best["net"]
    short = not best["fits"]
    if fx_cost is not None:
        winner = "card" if card_net > -fx_cost else ("fx" if card_net < -fx_cost else "tie")
    else:
        winner = "card" if card_net > 0 else "unknown"  # 匯差一定 ≥ 0：刷卡淨回饋是正的就一定比換匯省；不是就要看當下牌告
    if winner == "fx" and cash:
        winner = "fx_spot"  # 帶現鈔：即期匯差算出來換匯較省，現鈔成本較高，不下結論
    diff = abs(card_net + (fx_cost or 0))
    tp = pending[0] if pending else None
    calc = (f"以 {expr.fmt_nt(amt)} 計：刷{best['name']} 回饋 {expr.fmt_nt(best['reward'])}－手續費 {expr.fmt_nt(best['fee'])}＝{expr.fmt_nt(card_net)}"
            + (f"；換{name} 匯差 {expr.fmt_nt(fx_cost)}（{fx_pct}%）" if fx_cost is not None else "；換匯匯差查不到"))
    return {"ok": True, "code": code or "", "name": name or "外幣", "named": bool(code), "region_name": _region_name(ctx, region), "amt": round(amt), "example": example,
            "said_fx": kind is not None, "best": best, "n_cards": len(options), "later": later, "cash": cash,
            "fx_known": fx_cost is not None, "fx_cost": fx_cost or 0, "fx_pct": fx_pct or 0, "winner": winner, "diff": round(diff),
            "short": short, "avail": avail_of.get(best["id"]) if short else 0, "card_gain": card_net >= 0, "card_abs": abs(card_net),
            "reg_unknown": bool(reg_miss and camps), "no_region": region == "OV" and not code,
            "paused": "、".join(_nm(ctx, k["id"]) for k in paused),
            "tier_pending": dict(tp, region_name=_region_name(ctx, region)) if tp else None, "calc": calc}


FX_TREND_WORDS = __import__("fp.seed", fromlist=["x"]).PAY_TREND_WORDS  # 真的在問匯率走勢與時機的詞（比較付款方式時用；和情境回覆同一份）
FX_REVERSE = re.compile(r"換回|換成台幣|換成新台幣|換台幣|轉回台幣|兌回|賣出|賣掉|賣")  # 外幣換回台幣：不是升級任務（任務只算臺幣換外幣）
FX_HOW_MUCH = re.compile(r"換多少|多少才|才夠|還差|差多少|要多少.{0,3}才|夠不夠|可以升級|能升級|算進|算不算")
CN_DIGIT = {"零": 0, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_AMT = r"(?:\d[\d,]*(?:\.\d+)?|[零一二兩三四五六七八九十百千萬])(?:[\d,\.零一二兩三四五六七八九十百千萬]*)"


def cn_amount(tok):
    """「2萬5千」「2.5萬」「三萬」「一萬五千」「30,000」「5千」→ 數字；看不懂回 0。"""
    tok = (tok or "").replace(",", "")
    total = section = 0.0
    num, last_unit, single = None, 0, False
    for m in re.finditer(r"(\d+(?:\.\d+)?)|([零一二兩三四五六七八九])|([十百千萬])", tok):
        if m.group(1) is not None:
            num, single = float(m.group(1)), len(m.group(1)) == 1
        elif m.group(2) is not None:
            num, single = float(CN_DIGIT[m.group(2)]), True
        else:
            u = {"十": 10, "百": 100, "千": 1000, "萬": 10000}[m.group(3)]
            last_unit = u
            if u == 10000:
                total += (section + (num or 0)) * 10000 if (section or num) else 10000
                section, num = 0.0, None
            else:
                section += (num if num is not None else 1) * u
                num = None
    if num is not None and single and last_unit >= 100:  # 「3萬5」「一萬五」「一千五」：最後單獨一位數是下一位（3萬5＝35,000）
        num *= last_unit / 10
    return total + section + (num or 0)


REGION_FX = {"JP": "JPY", "KR": "KRW", "EU": "EUR", "US": "USD"}  # 地區預設的幣別（沒講幣別時）
FX_REGION = {v: k for k, v in REGION_FX.items()}


def fx_amount(ctx):
    """問題講的幣別與金額：(代碼, 外幣金額, 用台幣講的金額, 牌告)。「換2萬5千日圓」「日幣3萬」「三萬日圓」「換 5000 台幣的日圓」都認得。"""
    return fx_amount_of(ctx.cfg, ctx.text or "", ctx.region)


def fx_amount_of(cfg, text, region=None):
    """同 fx_amount，給還沒有 Ctx 的地方用（runtime 理解問題時：外幣金額不能當成刷卡的台幣金額）。"""
    t = re.sub(r"(\d)\s+([萬千百])", r"\1\2", text or "")
    said = currency_in(t)
    code = said[0] if said else REGION_FX.get(region, "USD")
    q = (((cfg.get("settings") or {}).get("business") or {}).get("fx") or {}).get(code)
    amt = twd = 0
    if said and q:
        w = re.escape(said[1])
        m = re.search("(" + _AMT + r")\s*" + w, t) or re.search(w + r"\s*(" + _AMT + ")", t)
        if m:
            amt = cn_amount(m.group(1))
        tm = re.search("(" + _AMT + r")\s*(?:元)?\s*(?:新?台幣|臺幣)", t)
        if tm and not amt:
            twd = cn_amount(tm.group(1))
    amt = amt if 0 < amt < 1e10 else 0
    twd = twd if 0 < twd < 1e10 else 0
    return code, amt, twd, q


FX_SPEND_BEFORE = re.compile(r"(刷|消費|花|付|買東西|購物)[^，。,？?換]{0,3}$")  # 外幣金額前面是「刷／花」：是要刷的錢（換算成台幣）；不是就是要換的錢


def foreign_spend(cfg, text, region=None):
    """問題裡的外幣金額是「要刷的錢」還是「要換的錢」：回傳 (種類, 換算台幣)。
    「在日本刷 3 萬日圓」→ ("spend", 6405)；「順便換 3 萬日圓」→ ("exchange", 6405)；沒有外幣金額 → (None, 0)。"""
    t = re.sub(r"(\d)\s+([萬千百])", r"\1\2", text or "")
    code, amt, _, q = fx_amount_of(cfg, t, region)
    if not amt:
        return None, 0
    said = currency_in(t)
    w = re.escape(said[1]) if said else ""
    m = re.search("(" + _AMT + r")\s*" + w, t) or re.search(w + r"\s*(" + _AMT + ")", t)
    before = t[:m.start()] if m else t
    twd = round(amt * q["rate"]) if q and isinstance(q.get("rate"), (int, float)) else 0
    return ("spend" if FX_SPEND_BEFORE.search(before) else "exchange"), twd


CURRENCY_WORDS = (("日圓", "JPY"), ("日幣", "JPY"), ("日元", "JPY"), ("韓元", "KRW"), ("韓幣", "KRW"), ("美元", "USD"), ("美金", "USD"), ("歐元", "EUR"),
                  ("人民幣", "CNY"), ("港幣", "HKD"), ("英鎊", "GBP"), ("澳幣", "AUD"), ("瑞士法郎", "CHF"), ("新加坡幣", "SGD"), ("泰銖", "THB"))


def currency_in(text):
    """問題裡第一個講到的幣別：(代碼, 原字)；沒有回 None。"""
    best = None
    for w, c in CURRENCY_WORDS:
        i = (text or "").find(w)
        if i >= 0 and (best is None or i < best[0]):
            best = (i, c, w)
    return (best[1], best[2]) if best else None


@tool("nudge_settings")
def nudge_settings(ctx):
    """客戶的主動提醒偏好（跨對話記住）：要停掉或恢復哪一類。說了是哪一類就照說的；沒說就看最近 7 天收到的那則提醒是哪一類；
    都沒有就請客戶說是哪一類，不猜。繳款截止前、額度這類服務通知不能停（照實說，並給設定自動扣繳的入口）；刷卡通知不在這裡設定。
    對象記在 ctx.action_topic，客戶按同意後照它辦（fp/actions.py）。"""
    import datetime
    from . import proactive
    st = getattr(ctx, "store", None)
    low = (ctx.text or "").lower()
    base = {"restore": False, "todo": [], "names": "", "req": "", "need_ask": False, "from_last": False, "last_event": "", "done_already": False,
            "already": "", "muted": "", "has_muted": False, "service": False, "service_last": False, "txn": False,
            "all_names": "、".join(v[0] for v in proactive.TOPICS.values())}
    if st is None:  # 不在對話回合裡（例如對內標準介面）：不設定，請客戶到對話裡說
        return dict(base, need_ask=True)
    neg = any(w in low for w in proactive.NEG_WORDS)
    restore = bool(proactive.ON_RE.search(low)) and not neg  # 「不要繼續提醒」「不要再提醒我開啟自動扣繳」是要停，不是恢復（獨立審查）
    named = [t for t, ws in proactive.TOPIC_WORDS.items() if any(w in low for w in ws)]
    service = any(w in low for w in proactive.SERVICE_WORDS)
    txn = any(w in low for w in proactive.TXN_WORDS)
    every = any(w in low for w in proactive.ALL_WORDS)
    mutes = proactive.muted(st, ctx.cid)
    last = None
    if not named and not every and not restore and not service and not txn:
        since = (datetime.datetime.now() - datetime.timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        rows = st.q("SELECT rule_id, event, at FROM nudges_sent WHERE customer_id=? AND status IN ('已送出','已點開') AND at>=? ORDER BY id DESC LIMIT 1", (ctx.cid, since))
        if rows:
            try:
                ev = json.loads(rows[0]["event"])
            except ValueError:
                ev = {}
            rule = (ctx.cfg.get("nudges") or {}).get(rows[0]["rule_id"]) or {}
            last = {"topic": proactive.topic_of(ev.get("type", "")), "event": ev.get("name", ""), "at": rows[0]["at"], "service": bool(rule.get("service_only"))}
    if every:
        topics = sorted(mutes) if restore else list(proactive.TOPICS)
    elif named:
        topics = named
    elif restore:
        topics = sorted(mutes)  # 「恢復提醒」沒說哪一類：停掉的全部恢復
    elif last and last["topic"] and not last["service"]:
        topics = [last["topic"]]
    else:
        topics = []
    service_last = bool(last and (last["service"] or not last["topic"]))
    todo = [t for t in proactive.TOPICS if t in topics and (t in mutes) == restore]  # 要停的是還沒停的、要恢復的是停掉的（照固定順序）
    ctx.action_topic = ",".join(todo)
    ctx.access("提醒設定", "客戶說過不要再提醒的類別", "、".join(v["name"] for v in mutes.values()) or "沒有")
    only_service = (service or txn or service_last) and not topics
    return dict(base, restore=restore, todo=todo, names="、".join(proactive.TOPICS[t][0] for t in todo), need_ask=not topics and not only_service,
                from_last=bool(last) and not named and not every and not service_last, last_event=(last or {}).get("event", ""),
                done_already=bool(topics) and not todo, already="、".join(proactive.TOPICS[t][0] for t in proactive.TOPICS if t in topics and t in mutes),
                req="、".join(proactive.TOPICS[t][0] for t in proactive.TOPICS if t in topics), muted="、".join(v["name"] for v in mutes.values()),
                has_muted=bool(mutes), service=service and not txn, service_last=service_last and not service and not txn, txn=txn)


FX_NAMES = {"JPY": "日圓", "KRW": "韓元", "EUR": "歐元", "USD": "美元", "CNY": "人民幣", "HKD": "港幣", "GBP": "英鎊", "AUD": "澳幣", "CHF": "瑞士法郎", "SGD": "新加坡幣", "THB": "泰銖"}


@tool("search_knowledge")
def search_knowledge(ctx):
    """從知識庫找答案。只看已發布、在有效期內、且這個通路可以看的筆記。"""
    # 先看關聯圖：問的是「關係」（某張卡有什麼活動、兩張卡差在哪…）而且圖上有答案，就沿著關係回答或由圖指出該看哪一篇
    search = lambda text: knowledge.search(ctx.cfg, text, ctx.U, channel=ctx.channel, vec=getattr(ctx, "vec", None) if getattr(ctx, "kb_only", False) else None)  # noqa: E731
    g = graph.answer(ctx.cfg, ctx.text, ctx.channel, skills=ctx.skills)
    r = None
    if g and g.get("redirect"):  # 圖指出該看哪一篇，內容仍引用那篇筆記
        if g.get("fallback"):
            r = search(ctx.text)
            r = r if r["found"] else knowledge.cite(ctx.cfg, g["redirect"], channel=ctx.channel)
        elif g.get("search"):
            r = knowledge.cite(ctx.cfg, g["redirect"], channel=ctx.channel, query=g["search"])
        else:
            r = knowledge.cite(ctx.cfg, g["redirect"], g.get("heading"), g.get("focus"), ctx.channel)
        if r and (not g.get("fallback") or r.get("via") == "graph"):
            r["via"], r["path"] = "graph", g["path"]
    elif g:
        r = g
    if r and r.get("via") == "graph":
        ctx.access("關聯圖", "沿著關係找到", r["path"])
    r = r or search(ctx.text)
    r["optional"] = len(ctx.skills) > 1  # 與其他情境一起執行時，找不到就不說話
    if r["found"]:
        t = r["top"]
        how = {"keyword": "關鍵字", "both": "關鍵字＋語意", "graph": "關聯圖", "vector": f"語意相似 {r.get('vscore')}（待模型確認）"}[r.get("via", "keyword")]
        ctx.access("知識庫", "引用筆記", f"《{t['title']}》〈{t['heading']}〉・{t['level']}・{expr.fmt_md(t['checked']) if t['checked'] else '未查核'} 查核・{how}")
        for a in r["also"]:
            ctx.access("知識庫", "相關段落", f"《{a['title']}》〈{a['heading']}〉")
        ctx.kb = r
    else:
        near = r.get("nearest")
        ctx.access("知識庫", "搜尋結果", "沒有夠相關的筆記" + (f"（最接近：《{near['title']}》〈{near['heading']}〉）" if near else ""))
        if not r["optional"]:
            ctx.kb_miss = near or {}
    return r


# 行動支付（ROADMAP 00-0「認不出的常見問法」：Apple Pay 有什麼優惠）：說法 → 對客名稱
WALLETS = {"applepay": "Apple Pay", "googlepay": "Google Pay", "samsungpay": "Samsung Pay", "garminpay": "Garmin Pay", "linepay": "LINE Pay",
           "全支付": "全支付", "街口": "街口支付", "悠遊付": "悠遊付", "台灣pay": "台灣 Pay"}
_PERIOD = re.compile(r"期間[^0-9]{0,12}(\d{4})[/.年](\d{1,2})[/.月](\d{1,2})日?\s*[-~～至到]\s*(?:(\d{4})[/.年])?(\d{1,2})[/.月](\d{1,2})")


def _wallets(text):
    low = (text or "").lower().replace(" ", "")
    return list(dict.fromkeys(v for k, v in WALLETS.items() if k in low))


_CONTENT = re.compile(r"活動內容\s*[|｜:：]\s*([^|\n]+)")


def _note_excluded(cfg, text):
    """官網活動筆記裡寫「不適用」的那幾行點到的本行卡片（「DAWAY卡、永豐SPORT卡、幣倍卡…不適用本活動」）。"""
    lines = [l.replace(" ", "") for l in (text or "").splitlines() if "不適用" in l or "排除卡別" in l]
    out = set()
    for p in cfg["products"].values():
        names = {(p.get("short") or "").replace(" ", ""), (p.get("name") or "").replace(" ", "")} - {""}
        if any(n in l for n in names for l in lines):
            out.add(p["id"])
    return out


def _note_period(text):
    """官網活動筆記裡第一個「活動期間 2026/10/1-12/31」：回傳 (開始, 結束)；寫法認不出就回 None（不猜）。"""
    m = _PERIOD.search(text or "")
    if not m:
        return None
    y1, m1, d1, y2, m2, d2 = m.groups()
    y2 = y2 or y1
    return "%s-%02d-%02d" % (y1, int(m1), int(d1)), "%s-%02d-%02d" % (y2, int(m2), int(d2))


@tool("pay_promos")
def pay_promos(ctx):
    """用某個行動支付（Apple Pay、LINE Pay…）有什麼優惠：三個來源都是查得到出處的資料，不自己編。
    1. 商品欄位 pay_bonus（例如 SPORT 卡綁指定行動支付加碼 3%，官網卡片介紹）；2. 活動資料庫裡指定這個支付的進行中活動（merchants）；
    3. 官網擷取的活動筆記：內文提到這個支付、而且「活動期間」今天還在進行（期間寫法認不出就不列）。適用卡別、登錄與上限依官網活動頁。"""
    names = _wallets(ctx.text)
    label = "、".join(names) or "行動支付"
    cards, unknown = ctx.soft([], ctx.bank.cards, ctx.cid)
    held = {k["id"] for k in cards}
    only = _named_product(ctx)  # 點名某張卡（「SPORT 卡綁 Apple Pay 有加碼嗎」）：卡片加碼與活動只講那張
    hit = lambda ws: not names or any(n.lower().replace(" ", "") in [w.lower().replace(" ", "") for w in ws] for n in names)  # noqa: E731
    prods = []
    for p in ctx.cfg["products"].values():
        pb = p.get("pay_bonus") or {}
        if p.get("status", "已發布") == "已發布" and pb.get("add") and hit(pb.get("wallets") or []) and (not only or only["id"] == p["id"]):
            prods.append({"card": p["id"], "short": p.get("short") or p["name"], "add": pb["add"], "cap": pb.get("cap", 0), "wallets": "、".join(pb.get("wallets") or []),
                          "note": pb.get("note", ""), "held": p["id"] in held, "unknown": unknown})
    camps = []
    for k in ctx.cfg.get("campaigns", {}).values():
        ws = [WALLETS.get(w.lower().replace(" ", ""), w) for w in k.get("merchants", [])]
        if k.get("status") == "已發布" and k["start"] <= ctx.today <= k["end"] and ws and hit(ws) and (not only or only["id"] == k["card"]):
            camps.append({"name": k["name"], "card": k["card"], "bonus": k.get("bonus", 0), "end_md": expr.fmt_md(k["end"]), "held": k["card"] in held,
                          "need_register": bool(k.get("need_register")), "todo": k.get("todo") or "登錄", "note": k.get("exclusions", "")})
    notes = []
    for n in ctx.cfg.get("notes", {}).values():
        if n.get("type") != "活動" or not knowledge.usable(n, ctx.today, ctx.channel) or guards.doc_inject(ctx.cfg, n):
            continue
        txt, title = n.get("text", ""), n.get("title", "")
        low, tl = txt.lower().replace(" ", ""), title.lower().replace(" ", "")
        # 標題就是講這個支付（「Apple Pay 捷運任你乘」），或標題講支付綁定、內文列到這個支付（「支付綁定 有PAY賺回饋」）；只是內文順帶提到的通路活動不算
        about_pay = "支付" in title or "pay" in tl
        if names and not any(w.lower().replace(" ", "") in tl or (about_pay and w.lower().replace(" ", "") in low) for w in names):
            continue
        if not names and not about_pay:
            continue
        per = _note_period(txt)
        if not per or not (per[0] <= ctx.today <= per[1]):
            continue
        ex = _note_excluded(ctx.cfg, txt)
        if only and only["id"] in ex:  # 客戶點名的卡官網寫明不適用：不列（獨立審查 2026-12-09）
            continue
        mc = _CONTENT.search(txt)
        what = re.sub(r"^活動期間[，,]?", "", mc.group(1).strip()) if mc else ""
        notes.append({"title": n["title"], "end_md": expr.fmt_md(per[1]), "end": per[1], "source": n.get("source", ""),
                      "what": (what[:70] + "…") if len(what) > 70 else what,
                      "not_for": "、".join(_nm(ctx, k) for k in sorted(ex & held)) if not only else ""})
    notes = sorted(notes, key=lambda x: x["end"])[:3]
    ctx.access("商品資料庫", f"{label}加碼", "、".join(f"{x['short']} +{x['add']}%" for x in prods) or "沒有")
    ctx.access("活動資料庫", f"指定{label}的活動", "、".join(x["name"] for x in camps) or "沒有")
    ctx.access("知識庫", f"官網{label}相關活動（今天仍在期間內）", "、".join(f"{x['title']}（到 {x['end_md']}）" for x in notes) or "沒有")
    if unknown:
        ctx.access("發卡系統", "客戶持卡", "查不到（只列公開的優惠，不說客戶有沒有這張）")
    use = ("用 " + label + " ") if names and label[:1].isascii() else "用" + label
    how = label if names and len(names) == 1 and names[0] in ("Apple Pay", "Google Pay", "Samsung Pay", "Garmin Pay") else ("Apple Pay" if not names else "")  # 知識庫有綁定說明的才建議問
    return {"only": (only.get("short") or only["name"]) if only else "", "label": label, "lab": (" " + label + " ") if label[:1].isascii() else label, "use": use, "how": how, "named": bool(names), "prods": prods, "camps": camps, "notes": notes, "n": len(prods) + len(camps) + len(notes),
            "held_unknown": unknown, "any_register": any(c["need_register"] for c in camps) or bool(notes)}
