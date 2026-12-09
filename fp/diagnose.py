"""答不出來的問題要補哪裡：把一題拆成「聽懂 → 一般說明 → 商品 → 客戶資料 → 情境 → 推薦」六個環節，
逐一對照現在的設定，告訴 PM 哪裡已經有、哪裡要補、要請誰確認什麼。

規則判斷（不需要模型）：
- 問題裡有「我、剩、還有幾次、我的卡」或「有…嗎」而沒有點名卡片，算「因人而異」：答案要看這位客戶，只寫知識筆記答不出來。
- 點名了某張卡、或問一般規則，算「一般知識」：主要補知識筆記，若是每張卡不同的屬性再補商品欄位。
- 主題字（例如「道路救援」）會拿去找詞庫、知識筆記、商品欄位、工具與情境，看哪些已經涵蓋。
"""
import re

from . import knowledge, semantic

PERSONAL = re.compile(r"我|剩|還有幾|還能|可以用嗎|能用嗎|有沒有資格|符合")
HAVE_Q = re.compile(r"^有.{1,12}[嗎么麼]|有沒有")
GENERIC = {"申請", "現在", "幾次", "多久", "哪裡", "如何", "辦理", "使用", "規定", "條件", "費用", "時間", "方式", "流程", "資格", "說明", "一次", "今年", "這個月"}
# 商品欄位的白話名稱（商品頁表單上的欄位）
FIELDS = {"lounge": "機場貴賓室", "pickup": "機場接送", "fee": "年費", "fee_note": "年費", "fee_spend": "年費減免門檻", "fee_times": "年費減免門檻", "fee_ebill": "年費減免門檻", "pay_bonus": "行動支付加碼", "overseas": "國外回饋", "domestic": "國內回饋", "online": "網購回饋",
          "installment_rate": "分期", "reward": "回饋方式", "tier_bonus": "等級加碼", "tier_task": "等級加碼任務", "tier_checks": "等級加碼任務檢查",
          "fx_fee": "國外交易手續費", "fx_fee_note": "國外交易手續費", "apply_url": "申辦入口", "perks": "其他權益（機場外圍停車、旅平險、道路救援…）"}
PARTS = (("sem", "聽懂說法", "詞庫", "sem", "數據團隊"),
         ("note", "一般說明", "知識庫", "kb", "業務"),
         ("product", "哪些卡有", "商品", "products", "信用卡部 PM"),
         ("customer", "這位客戶有沒有", "客戶資料（行內系統）", "tools", "資訊處接系統（PoC 為模擬）"),
         ("skill", "有／沒有怎麼答", "情境", "skills", "數據團隊"),
         ("reco", "沒有時推什麼", "推薦規則與文案", "reco", "信用卡部 PM、法遵核准文案"))
STATE = {"ok": "已有", "need": "要補", "check": "要確認", "skip": "這題不需要"}


def _card_words(cfg):
    out = set()
    for p in cfg.get("products", {}).values():
        for w in (p.get("name"), p.get("short")):
            if w:
                out.add(w.lower())
                out.add(w.lower().replace("卡", "").strip())
    return {w for w in out if len(w) >= 2}


def topic_of(cfg, q, U):
    """這題在問什麼：優先用詞庫認得的意圖，其次是去掉虛詞、卡名後最長的一段。"""
    intents = [h for h in U["hits"] if h["kind"] == "意圖"]
    cards = _card_words(cfg)
    rest = [w for w in U["unknown"] if w not in GENERIC and w.lower() not in cards and not any(c in w.lower() for c in cards if len(c) >= 3)]
    rest = [re.sub(r"(現在|目前|今年|申請|怎麼樣?|如何|現)$", "", w) for w in rest]
    rest = sorted({w for w in rest if len(w) >= 2}, key=len, reverse=True)
    if intents:  # 概念名稱太廣時（例如「卡片權益」）改用客戶實際說的詞（「貴賓室」）
        h = intents[0]
        return (h["name"] if h["said"] in h["name"] or h["name"] in h["said"] else h["said"]), h, rest
    return (rest[0] if rest else q.strip("？?。！! ")[:10]), None, rest


def answerable(cfg, q, U=None):
    """現在答不答得出來：有情境接手（不是退回知識問答），或知識庫查得到有把握的段落。"""
    U = U or semantic.understand(cfg, q)
    if any(set(U["ids"]) & set(s.get("triggers", [])) or set(U["kinds"]) & set(s.get("trigger_kinds") or []) for s in cfg.get("skills", {}).values() if not s.get("fallback")):
        return True
    try:
        return bool(knowledge.search(cfg, q, U).get("found"))
    except Exception:
        return False


def diagnose(cfg, q, customer=None):
    U = semantic.understand(cfg, q)
    topic, intent, rest = topic_of(cfg, q, U)
    low = topic.lower()
    named = [p for p in cfg.get("products", {}).values() if any(w and w.lower() in q.lower() for w in (p.get("short"), p.get("name"), (p.get("short") or "").replace(" 卡", "")))]
    personal = bool(PERSONAL.search(q)) or (bool(HAVE_Q.search(q)) and not named)
    kind = "因人而異" if personal else "一般知識"
    steps = {}

    # ① 聽懂說法：詞庫有沒有把這個說法對到一個意圖
    if intent:
        steps["sem"] = ("ok", f"「{intent['said']}」已對到概念「{intent['name']}」", "", "")
    else:
        steps["sem"] = ("need", f"「{topic}」不在詞庫裡，系統只能靠全文比對", f"如果「{topic}」是已知類別的另一種說法（例如商務艙＝機票與旅遊），看「AI 建議怎麼改」或自己選一下就好；真的是新主題才到詞庫新增概念",
                        f"客戶還會怎麼說「{topic}」？（同義詞、簡稱、錯字）")

    # ② 一般說明：知識庫有沒有提到這個主題
    notes = [n for n in cfg.get("notes", {}).values() if n.get("status") == "已發布" and (low in n["title"].lower() or low in n.get("text", "").lower()
                                                                                         or any(low in a.lower() for a in n.get("aliases", [])))]
    notes.sort(key=lambda n: (low not in n["title"].lower(), -n.get("text", "").lower().count(low)))
    hit = knowledge.search(cfg, q, U)
    if hit.get("found"):
        steps["note"] = ("ok", f"知識庫答得出：《{hit['top']['title']}》〈{hit['top']['heading']}〉", "", "")
    elif notes:
        top = "、".join(f"《{n['title']}》" for n in notes[:3])
        steps["note"] = ("check", f"知識庫有 {len(notes)} 篇提到「{topic}」，例如 {top}，但沒有一段能直接回答",
                         f"在最相關的那篇加一個小節（標題就寫「{topic}」），或把這題的問法加進別名與題庫" if not personal else "這幾篇是一般規則，留著回答「怎麼申請、有什麼限制」；這題本身要靠下面的客戶資料",
                         f"「{topic}」的申請方式、限制、費用，官網哪一頁是最新的？")
    else:
        steps["note"] = ("need", f"知識庫沒有任何一篇提到「{topic}」", f"新增一篇筆記「{topic}」：怎麼申請、條件、限制，附官網來源與查核日",
                         f"「{topic}」有沒有官網或公告頁面？由哪個單位維護？")

    # ③ 商品：每張卡有沒有這一項（商品欄位或欄位的白話名稱）
    fkeys = [k for k, v in FIELDS.items() if v in topic or topic in v or (intent and intent["said"] in v)]
    holders = [p for p in cfg.get("products", {}).values() if any(p.get(k) for k in fkeys)]
    mentions = [p for p in cfg.get("products", {}).values() if not fkeys and any(isinstance(v, str) and low in v.lower() for v in p.values())]
    if fkeys:
        steps["product"] = ("ok", f"商品有「{FIELDS[fkeys[0]]}」欄位，{len(holders)} 張卡有填：" + "、".join(p.get("short") or p["name"] for p in holders[:5]), "", "")
    elif mentions:
        steps["product"] = ("check", "商品說明裡提到，但沒有獨立欄位：" + "、".join(p.get("short") or p["name"] for p in mentions[:5]),
                            f"在商品頁新增「{topic}」欄位，逐張卡填有沒有、怎麼取得、來源", f"哪些卡有「{topic}」？各自的條件？")
    elif personal or named:
        steps["product"] = ("need", f"商品資料沒有「{topic}」", f"如果「{topic}」是一種卡片權益：到詞庫新增類型「權益」的概念「{topic}」（客戶說法、怎麼用、官網出處），再在商品頁每張卡的「其他權益」填內容——查客戶持卡與有／沒有的回答會由「其他卡片權益」自動接上，不用改程式。其他種類的資料才需要新增商品欄位",
                            f"哪些卡有「{topic}」？各自的條件、次數或金額？依據哪個官網頁面？")
    else:
        steps["product"] = ("skip", "不是每張卡不同的屬性", "", "")

    # ④ 客戶資料：要看這位客戶時，有沒有工具查得到
    maps = (intent or {}).get("id") and cfg["glossary"].get(intent["id"], {}).get("maps_to", "")
    tools = [t for t in cfg.get("tools", {}).values() if low in (t.get("title", "") + t.get("source", "")).lower()]
    if not personal:
        steps["customer"] = ("skip", "答案不因客戶而不同", "", "")
    elif maps and re.search(r"系統|帳務|T24|客戶", maps):
        steps["customer"] = ("ok", f"詞庫已對到資料：{maps}", "", "")
    elif tools:
        steps["customer"] = ("ok", "工具查得到：" + "、".join(t["title"] for t in tools), "", "")
    else:
        steps["customer"] = ("need", f"沒有工具能查「這位客戶有沒有{topic}」", f"卡片權益照上一步新增權益種類即可（看持卡）；要查次數、餘額這類個人資料，才請資訊處確認資料在哪個系統，新增一個唯讀工具（PoC 先用模擬資料）並授權給信用卡 Agent",
                             f"客戶有沒有「{topic}」、剩多少、是否已登錄，要從哪個系統查？多久更新一次？")

    # ⑤ 情境：認得這個意圖之後，有沒有情境接手並寫好有／沒有的回答
    skills = [s for s in cfg.get("skills", {}).values() if intent and intent["id"] in s.get("triggers", [])]
    if skills:
        from .tools import CARRY_KINDS
        kinds = list(dict.fromkeys(CARRY_KINDS[k] for s in skills for k in (s.get("carry") or []) if k in CARRY_KINDS))  # 接手時沿用：這句沒講的會沿用前面講過的
        steps["skill"] = ("ok", "由情境「" + "、".join(s["name"] for s in skills) + "」回答" + (f"；客戶這句沒講{'、'.join(kinds)}時，沿用同一段對話前面講過的" if kinds else ""), "", "")
    elif personal:
        steps["skill"] = ("need", f"沒有情境處理「{topic}」", f"卡片權益照上面新增權益種類，由「其他卡片權益」接手；其他主題才新增情境「{topic}」：觸發概念選「{topic}」，步驟用上面的工具，分別寫好「有」「沒有」「條件不符」的回答",
                          "客戶有、沒有、條件不符時，各要怎麼回答？要不要轉真人？")
    else:
        steps["skill"] = ("skip", "由知識庫回答即可，不需要專屬情境", "", "")

    # ⑥ 推薦：客戶沒有時要不要推別的
    ctx = {s["id"] for s in skills}
    rules = [r for r in cfg.get("rules", {}).values() if r.get("enabled", True) and ctx & set(r.get("contexts", []))]
    if not personal:
        steps["reco"] = ("skip", "一般問題，不需要推薦", "", "")
    elif rules:
        steps["reco"] = ("ok", "沒有時會推：" + "、".join(cfg["offers"].get(r["offer"], {}).get("name", r["offer"]) for r in rules), "", "")
    else:
        steps["reco"] = ("check", "客戶沒有時，目前不會推任何商品", f"若有能取得「{topic}」的卡或方案，新增一條推薦規則（只在問「{topic}」時出現）並送法遵核准文案",
                         f"客戶沒有「{topic}」時，要推薦哪張卡或什麼方案？")

    perk = next((h for h in U.get("hits", []) if h.get("kind") == "權益"), None)
    if perk:  # 其他卡片權益（詞庫類型「權益」＋商品「其他權益」＋情境 perk）：照這套設定檢查，不要叫 PM 另外新增欄位或情境
        g = cfg["glossary"].get(perk["id"], {})
        name = str(g.get("value") or g.get("name") or perk["name"])
        holders = [p for p in cfg.get("products", {}).values() if str((p.get("perks") or {}).get(name) or "").strip()]
        psk = [sk for sk in cfg.get("skills", {}).values() if "權益" in (sk.get("trigger_kinds") or []) and sk.get("enabled", True)]
        steps["sem"] = ("ok", f"「{perk['said']}」已對到權益「{name}」（詞庫類型「權益」）", "", "")
        steps["note"] = ("ok", f"詞庫「{name}」寫了怎麼用與官網出處", "", "") if g.get("how") else \
            ("need", f"詞庫「{name}」還沒寫怎麼用", f"到詞庫的「{name}」填怎麼用、官網出處與查核日", f"「{name}」的使用條件，官網哪一頁是最新的？")
        steps["product"] = ("ok", f"商品「其他權益」{len(holders)} 張卡有填：" + "、".join(p.get("short") or p["name"] for p in holders[:5]), "", "") if holders else \
            ("ok", f"商品資料裡的卡都沒有「{name}」；回答時照實說沒有，並列官網的適用卡別（{g['others']}）", "", "") if g.get("others") else \
            ("need", f"商品頁「其他權益」還沒有任何卡填「{name}」", f"在商品頁每張卡的「其他權益」加上「{name}」與這張卡的內容（查不到具體數字寫依官網公告）", f"哪些卡有「{name}」？各自的條件？")
        steps["customer"] = ("ok", "工具查得到：查其他卡片權益（發卡系統的持卡＋商品資料庫）", "", "") if personal else steps["customer"]
        steps["skill"] = ("ok", "由情境「" + "、".join(sk["name"] for sk in psk) + "」回答（類型「權益」自動接上）", "", "") if psk else steps["skill"]
        ctxs = {sk["id"] for sk in psk}
        prs = [r for r in cfg.get("rules", {}).values() if r.get("enabled", True) and ctxs & set(r.get("contexts", []))]
        if personal:
            steps["reco"] = ("ok", "沒有時會推：" + "、".join(cfg["offers"].get(r["offer"], {}).get("name", r["offer"]) for r in prs), "", "") if prs else \
                ("check", "客戶沒有時，目前只列官網的適用卡別、不推商品", f"若要推能取得「{name}」的卡，新增一條推薦規則（相關情境選「其他卡片權益」）並送法遵核准文案", f"客戶沒有「{name}」時，要推薦哪張卡？")
        topic = name
    if personal and steps["skill"][0] == "ok" and steps["note"][0] == "check":  # 已有情境接手：知識庫只負責一般規則，不必為這題補
        steps["note"] = ("skip", f"這題由情境回答；知識庫的 {len(notes)} 篇留著回答一般規則", "", "")
    out = []
    for key, what, where, page, who in PARTS:
        st, have, todo, ask = steps[key]
        out.append({"key": key, "what": what, "where": where, "page": page, "who": who, "state": st, "state_name": STATE[st], "have": have, "todo": todo, "ask": ask})
    todo = [s for s in out if s["state"] in ("need", "check")]
    if not todo:
        summary = "各環節都已具備。若仍答不出來，請到「對話與追蹤」看這一題的執行軌跡，或加進題庫重跑評測。"
    elif personal:
        summary = f"這題因人而異：要知道哪些卡有「{topic}」、這位客戶有沒有，只寫知識筆記答不出來。需要補 {len(todo)} 個環節。"
    else:
        summary = f"這題是一般知識：主要補知識庫" + ("，以及每張卡不同的商品欄位" if steps["product"][0] in ("need", "check") else "") + f"。需要補 {len(todo)} 個環節。"
    if steps["sem"][0] == "need" and not personal:
        summary = f"很多答不出來只是換了說法：先看下方「AI 建議怎麼改」——AI 會試著判斷「{topic}」是在說什麼並實際試答。教完還答不出來，才照最下面補內容。"
    if perk:
        skills = psk or skills  # 題庫建議：由「其他卡片權益」回答
        if not [x for x in todo if x["state"] == "need"]:
            summary = f"這題由「其他卡片權益」回答：詞庫有「{topic}」、商品頁有填、會查客戶持卡逐張回答。" + ("剩下「沒有時推什麼」可視需要補推薦規則。" if todo else "")
    from . import runtime  # 延後載入：避免循環引用
    scope_out = not skills and runtime.out_of_scope(cfg, U, q)
    if scope_out:  # 審查 U8：範圍外的問題客戶會收到服務範圍說明，不是知識缺口
        summary = ("這題沒有任何信用卡或銀行相關的詞，系統會當成「不在服務範圍」：回覆說明可以問什麼，不記成知識缺口。"
                   "如果它其實是業務範圍，請在平台設定的服務範圍詞（settings/host 的 scope_words）加上關鍵字。")
    test = {"expect_skills": [skills[0]["id"]] if skills else ["kb"], "customer": customer or "C001"}
    return {"question": q, "topic": topic, "kind": kind, "summary": summary, "out_of_scope": scope_out, "steps": out, "answerable": answerable(cfg, q, U), "test": test,
            "in_tests": any(q in t.get("turns", []) for t in cfg.get("tests", {}).values()),
            "asks": [s["ask"] for s in todo if s["ask"]], "notes": [{"id": n["id"], "title": n["title"]} for n in notes[:5]]}


# ---------------------------------------------------------------- 直接教它聽懂（使用者 2026-12-09：「答不出來後不知道要怎麼調整知識庫跟詞庫」）
# 很多「答不出來」其實是換了說法的已知問題（「商務艙刷什麼」＝買機票刷哪張）：不用寫筆記，只要告訴系統這個詞是在說哪個類別。
# 流程：看它怎麼聽 → 選一下這個詞是在說什麼 → 在設定副本上試答（不改正式設定）→ 滿意再送詞庫變更單（照常覆核與題庫影響評估）。

LEAD = re.compile(r"^(我想問|我想|我要|請問|想問|想要|幫我|可以|問|用|買|在|去|到|我)+")
KIND_ORDER = {"意圖": 0, "消費類別": 1, "地區": 2, "時間": 3}


TAIL = re.compile(r"(可以|能不能|可不可以|嗎|呢|吧|啊|喔)+$")
# 規則模式下猜「這句在問什麼」：刷／用／綁＋什麼／哪＝刷卡比較（「商務艙刷什麼」），花／刷了多少＝消費查詢，辦什麼卡＝辦卡推薦
ASK_HINTS = ((re.compile(r"(刷|用|綁)(什麼|甚麼|啥|哪)"), "BEST_CARD"), (re.compile(r"(花|刷)了?(多少|幾)"), "SPEND"), (re.compile(r"辦(什麼|甚麼|啥|哪)"), "RECO"))


def _trim(w):
    w = TAIL.sub("", LEAD.sub("", w.replace("信用卡", "").replace("卡片", "")))
    return w if len(w) >= 2 else ""


def _overlap(a, b):
    a, b = set(a.lower()), set(b.lower())
    return len(a & b) / max(1, len(a | b))


def suggest(cfg, word, k=3):
    """這個詞可能是在說哪個概念：對照表、字面包含既有說法，再來是共用字多的；都沒有就回空（不硬猜）。"""
    out, seen, low = [], set(), word.lower()
    hint = cfg.get("settings", {}).get("semantic", {}).get("hints", {}).get(word)
    if hint in cfg.get("glossary", {}):
        out.append((hint, "對照表"))
        seen.add(hint)
    contain = []  # 字面包含既有說法（「高爾夫球場」含「高爾夫」）；英數要整個字對到（「netflix」不算含「etf」）
    for g in cfg.get("glossary", {}).values():
        for s in g.get("synonyms", []):
            sl = s.lower()
            if len(s) >= 2 and g["id"] not in seen and (semantic._has(low, sl) or semantic._has(sl, low)):
                contain.append((len(s), g["id"], f"字面接近既有說法「{s}」"))
    for _, gid, why in sorted(contain, reverse=True):
        if gid not in seen:
            out.append((gid, why))
            seen.add(gid)
    # 交易明細的特店名稱裡出現過這個詞（「航空商務艙」屬於旅遊）：建議對應的消費類別
    from . import population
    cats = {}
    for c in cfg.get("mock_customers", {}).values():
        for t in c.get("tx") or []:
            if low in str(t.get("merchant", "")).lower():
                cats[t.get("category")] = cats.get(t.get("category"), 0) + 1
    for cat, names in population.MERCHANTS.items():
        if any(low in n.lower() for n in names):
            cats[cat] = cats.get(cat, 0) + 1
    for cat, _ in sorted(cats.items(), key=lambda kv: -kv[1]):
        g = next((g for g in cfg.get("glossary", {}).values() if g.get("kind") == "消費類別" and g.get("value") == cat), None)
        if g and g["id"] not in seen:
            out.append((g["id"], f"交易明細裡有這個詞的特店屬於「{cat}」"))
            seen.add(g["id"])
        elif not g and cat and "new:" + cat not in seen:  # 資料裡有這個消費類別、詞庫卻還沒有：建議新增一個類別（人確認）
            out.append(("new:" + cat, f"交易明細裡有這個詞的特店屬於「{cat}」，詞庫還沒有這個消費類別"))
            seen.add("new:" + cat)
    scored = []
    for g in cfg.get("glossary", {}).values():
        if g["id"] in seen or re.search(r"[a-z0-9]", low):  # 英數詞只看整字比對，不看共用字母
            continue
        best = max([(_overlap(word, s), s) for s in g.get("synonyms", []) if len(s) >= 2] or [(0, "")])
        if best[0] >= 0.34:
            scored.append((best[0], g["id"], f"和既有說法「{best[1]}」用字接近"))
    for _, gid, why in sorted(scored, reverse=True):
        out.append((gid, why))
    g = cfg["glossary"]
    return [{"id": gid, "name": g[gid]["name"] if gid in g else f"新增類別「{gid[4:]}」", "kind": g[gid].get("kind", "") if gid in g else "消費類別", "why": why}
            for gid, why in out[:k] if gid in g or gid.startswith("new:")]


def _categories(cfg):
    from . import population
    cats = set(population.MERCHANTS)
    for c in cfg.get("mock_customers", {}).values():
        cats |= {t.get("category") for t in c.get("tx") or [] if t.get("category")}
    return cats


def new_concept(cfg, cat, words):
    """新消費類別（資料裡已有、詞庫還沒有）：說法＝教的詞＋這一類常見特店（已屬別的類別的不放）。代號由類別名稱算出，同一類別每次都一樣。"""
    import hashlib
    from . import population
    owner = {s.lower() for g in cfg.get("glossary", {}).values() for s in g.get("synonyms", [])}
    syn = []
    for w in list(words) + population.MERCHANTS.get(cat, []):
        if w.lower() not in owner and w not in syn and len(w) >= 2:
            syn.append(w)
    gid = "C_N" + hashlib.sha1(cat.encode("utf-8")).hexdigest()[:5].upper()
    return {"id": gid, "name": cat, "kind": "消費類別", "synonyms": syn, "maps_to": f"交易明細.類別＝{cat}", "value": cat}


def teach_view(cfg, q, provider=None):
    """「看它怎麼聽」：句子裡聽懂的詞對到哪個概念、沒聽懂的詞與建議，以及可以選的全部概念（依種類排）。"""
    U = semantic.understand(cfg, q)
    cards = _card_words(cfg)
    words = []
    for w in U["unknown"]:
        w = _trim(w)
        if w and w not in GENERIC and w.lower() not in cards and w not in [x["word"] for x in words]:
            words.append({"word": w, "suggest": suggest(cfg, w)})
    if not any(h["kind"] == "意圖" for h in U["hits"]):  # 系統不知道這句在「問什麼」：把剩下的那段（「刷什麼」）也列出來，建議幾個問法類別
        rest = q.lower()
        for x in [h["said"] for h in U["hits"]] + [x["word"].lower() for x in words]:
            rest = rest.replace(x, " ")
        rest = [_trim(t) for t in re.split(r"[\s，,。？?！!、]+", rest)]
        rest = [t for t in rest if 2 <= len(t) <= 8 and t not in [x["word"] for x in words]]
        if rest:
            w = max(rest, key=len)
            gl = cfg.get("glossary", {})
            first = [{"id": gid, "name": gl[gid]["name"], "kind": "意圖", "why": "常見問法"} for rx, gid in ASK_HINTS if gid in gl and rx.search(w)]
            sug = sorted(((max([_overlap(w, s) for s in g.get("synonyms", []) if len(s) >= 2] or [0]), g) for g in gl.values()
                          if g.get("kind") == "意圖" and g["id"] not in {x["id"] for x in first}), key=lambda x: -x[0])
            words.append({"word": w, "ask": True, "suggest": (first + [{"id": g["id"], "name": g["name"], "kind": "意圖", "why": "問法用字接近"} for sc, g in sug if sc > 0])[:3]})
    if provider:  # 接上模型時：規則猜不到的詞請模型從既有概念挑一個（最多兩個詞；失敗就算了，畫面照常）
        from . import learn
        for x in [x for x in words if not x["suggest"]][:2]:
            try:
                cid, conf, why = learn._by_model(provider, cfg, x["word"], q)
            except Exception:  # noqa: BLE001
                continue
            if cid and conf != "低":
                g = cfg["glossary"][cid]
                x["suggest"] = [{"id": cid, "name": g["name"], "kind": g.get("kind", ""), "why": "模型建議：" + why}]
    concepts = sorted(({"id": g["id"], "name": g["name"], "kind": g.get("kind", "")} for g in cfg.get("glossary", {}).values()),
                      key=lambda g: (KIND_ORDER.get(g["kind"], 9), g["kind"], g["name"]))
    return {"hits": [{"said": h["said"], "id": h["id"], "name": h["name"], "kind": h["kind"]} for h in U["hits"]], "words": words[:4], "concepts": concepts}


class TeachError(ValueError):
    """要教的詞不合格（白話訊息直接給畫面）。"""


def teach_plan(cfg, pairs):
    """檢查要教的詞：至少兩個字、概念要存在、同一個詞不能同時教成兩個概念、已經是別的概念的說法就擋下（避免一詞兩義）。
    回傳 [(概念代號, [新說法…])]。"""
    plan, used = {}, {}
    owner = {s.lower(): g["id"] for g in cfg.get("glossary", {}).values() for s in g.get("synonyms", [])}
    for p in pairs or []:
        w, cid = str((p or {}).get("word") or "").strip()[:20], str((p or {}).get("concept") or "")
        if not w or not cid:
            continue
        if len(w) < 2:
            raise TeachError(f"「{w}」太短：至少兩個字，否則很多句子都會被誤認")
        if cid.startswith("new:"):
            if cid[4:] not in _categories(cfg):
                raise TeachError("要新增的類別在交易資料裡找不到")
        elif cid not in cfg.get("glossary", {}):
            raise TeachError("選的類別不存在，請重新整理後再選")
        if used.get(w.lower(), cid) != cid:
            raise TeachError(f"「{w}」不能同時教成兩個類別")
        used[w.lower()] = cid
        if owner.get(w.lower()) == cid:
            continue  # 本來就是這個概念的說法
        if w.lower() in owner:
            raise TeachError(f"「{w}」已經是「{cfg['glossary'][owner[w.lower()]]['name']}」的說法；要改歸類請到詞庫調整")
        if cid.startswith("new:") and any(g.get("kind") == "消費類別" and g.get("value") == cid[4:] for g in cfg.get("glossary", {}).values()):
            raise TeachError(f"詞庫已經有「{cid[4:]}」這個類別，請直接選它")
        plan.setdefault(cid, []).append(w)
    if not plan:
        raise TeachError("還沒有選要教的詞（每個詞都要選它是在說哪個類別）")
    return list(plan.items())


def with_words(cfg, plan):
    """設定副本：把新說法加進概念（只在記憶體裡，不改正式設定）。"""
    cand = dict(cfg)
    cand["glossary"] = dict(cfg["glossary"])
    for cid, ws in plan:
        if cid.startswith("new:"):
            n = new_concept(cfg, cid[4:], ws)
            cand["glossary"][n["id"]] = n
            continue
        g = cand["glossary"][cid]
        cand["glossary"][cid] = dict(g, synonyms=list(g.get("synonyms", [])) + ws)
    return cand


def _plan_out(cfg, plan):
    """給畫面的改法：每一項是哪個類別、加哪些說法；新類別附上整筆內容（畫面直接用它送詞庫變更單）。"""
    out = []
    for cid, ws in plan:
        if cid.startswith("new:"):
            n = new_concept(cfg, cid[4:], ws)
            out.append({"concept": n["id"], "name": f"新類別「{n['name']}」", "words": ws, "new": n})
        else:
            out.append({"concept": cid, "name": cfg["glossary"][cid]["name"], "words": ws})
    return out


def _answer(store, cfg, cid, q):
    from . import runtime
    r = runtime.turn(store, cid, q, cfg=cfg, log=False, session={}, review=False, rollout=False)
    names = {k: (cfg["skills"].get(k) or {}).get("name", k) for k in r["meta"].get("skills", [])}
    gap = r["meta"].get("skills") == ["kb"] and not r["meta"].get("ok")
    return {"text": runtime.reply_text(r), "skills": list(names.values()), "ok": bool(r["meta"].get("ok")) and not gap, "gap": gap,
            "out_of_scope": bool(r["meta"].get("out_of_scope"))}


def teach_try(store, cfg, q, customer, pairs):
    """在設定副本上試答：同一句話現在怎麼答、教了之後怎麼答。不寫對話紀錄、不改設定。"""
    plan = teach_plan(cfg, pairs)
    cand = with_words(cfg, plan)
    before, after = _answer(store, cfg, customer, q), _answer(store, cand, customer, q)
    U = semantic.understand(cand, q)
    hint = ""
    if after["gap"]:
        hint = "聽懂了這些詞還是答不出來：缺的是內容，要寫一篇筆記（或在相關筆記加小節）。"
    elif after["text"] == before["text"]:
        hint = "答案沒有變：這幾個詞可能不是關鍵，試試別的詞或別的類別。"
    return {"plan": _plan_out(cfg, plan),
            "hits": [{"said": h["said"], "name": h["name"], "kind": h["kind"]} for h in U["hits"]],
            "before": before, "after": after, "changed": after["text"] != before["text"], "hint": hint}


# ---------------------------------------------------------------- AI 先提改法，人確認與補充（使用者 2026-12-09：「盡量讓 AI 建議怎麼改，我們依照建議確認跟補充」）
MAX_TRIES = 6


def _skill_of(cfg, cid):
    return [s["id"] for s in cfg.get("skills", {}).values() if cid in s.get("triggers", []) and not s.get("fallback")]


def propose(store, cfg, q, customer, provider=None):
    """AI 先幫忙找改法：把每個沒聽懂的詞的候選類別組合起來，逐一在設定副本上試答（最多 MAX_TRIES 次），
    挑出「答得出來、答案有變、而且由教的意圖對應的情境回答」的那一組；全部都不行，就判斷是缺內容，擬好筆記草稿的骨架。
    提出改法的是規則與模型，驗證靠實際試答；送出前仍由人看答案、確認或補充。"""
    import itertools
    v = teach_view(cfg, q, provider)
    rows = v["words"]
    before = _answer(store, cfg, customer, q)
    opts = [[s["id"] for s in w["suggest"][:3]] + [None] for w in rows]
    combos = sorted((c for c in itertools.product(*opts) if any(c)), key=lambda c: (sum((o.index(x) for o, x in zip(opts, c))), -sum(1 for x in c if x)))
    tried, best = [], None
    for combo in combos[:MAX_TRIES]:
        pairs = [{"word": w["word"], "concept": cid} for w, cid in zip(rows, combo) if cid]
        try:
            plan = teach_plan(cfg, pairs)
        except TeachError:
            continue
        after = _answer(store, with_words(cfg, plan), customer, q)
        label = "；".join("、".join("「" + w + "」" for w in ws) + " → " + (f"新類別「{cid[4:]}」" if cid.startswith("new:") else cfg["glossary"][cid]["name"]) for cid, ws in plan)
        good = after["ok"] and not after["gap"] and after["text"] != before["text"]
        # 教了「問什麼」（意圖）的，要由那個意圖對應的情境回答才算對題
        intents = [cid for cid, _ in plan if not cid.startswith("new:") and cfg["glossary"][cid].get("kind") == "意圖"]
        on_topic = not intents or any(set(_skill_of(cfg, cid)) & {k for k, s in cfg["skills"].items() if s["name"] in after["skills"]} for cid in intents)
        tried.append({"plan": label, "result": "答得出來" if good else "還是答不出來" if after["gap"] else "答案沒變" if after["text"] == before["text"] else "答了，但不對題"})
        if good and on_topic:
            unsure = [w["word"] for w, cid in zip(rows, combo) if not cid and not w["suggest"]]  # 規則與模型都猜不到的詞
            conf = "高" if not unsure and before["gap"] else "中"
            why = "試答後由「" + "、".join(after["skills"]) + "」回答" + (f"；「{'」「'.join(unsure)}」AI 猜不到是哪一類，先略過，請確認要不要補" if unsure else "")
            cand = {"pairs": pairs, "plan": _plan_out(cfg, plan), "after": after, "confidence": conf, "why": why, "skipped": unsure}
            # 同樣的答案取教得最少的那組（「比較好」教不教答案都一樣，就不教）；信心高的優先
            if not best or (conf == "高") > (best["confidence"] == "高") or (after["text"] == best["after"]["text"] and len(pairs) < len(best["pairs"])):
                best = cand
            if conf == "高" and len(pairs) == len([w for w in rows if w["suggest"]]):
                break
    out = {"view": v, "before": before, "best": best, "tried": tried, "content_gap": False, "draft": None}
    if not best and before["gap"]:  # 換說法教不出來：缺的是內容 → 擬好筆記草稿的骨架（內容一律由業務補，AI 不寫答案）
        d = diagnose(cfg, q)
        topic = d["topic"]
        words = [w["word"] for w in rows if w["word"] != topic][:3]
        text = (f"# {topic}\n\n> 客戶問法：「{q}」\n\n## {topic}\n- （待補：直接回答客戶問的事，例如可不可以、怎麼做）\n\n## 條件與限制\n- （待補：適用的卡、金額、期間、例外）\n\n"
                "## 來源\n- （待補：官網頁面網址與查核日）\n\n" + "".join(f"<!-- 待確認：{a} -->\n" for a in d["asks"]))
        out.update(content_gap=True, draft={"title": topic, "aliases": [topic] + words, "text": text, "asks": d["asks"]})
    return out
