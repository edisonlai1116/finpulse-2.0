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
          "fx_fee": "國外交易手續費", "fx_fee_note": "國外交易手續費", "apply_url": "申辦入口"}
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
    if any(set(U["ids"]) & set(s.get("triggers", [])) for s in cfg.get("skills", {}).values() if not s.get("fallback")):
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
        steps["sem"] = ("need", f"「{topic}」不在詞庫裡，系統只能靠全文比對", f"到詞庫新增概念「{topic}」，把客戶常見的說法都加進去",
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
        steps["product"] = ("need", f"商品資料沒有「{topic}」", f"在商品頁新增「{topic}」欄位，逐張卡填：有沒有、怎麼取得（條件、次數或金額）、官網來源",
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
        steps["customer"] = ("need", f"沒有工具能查「這位客戶有沒有{topic}」", f"請資訊處確認資料在哪個系統，新增一個唯讀工具（PoC 先用模擬資料）並授權給信用卡 Agent",
                             f"客戶有沒有「{topic}」、剩多少、是否已登錄，要從哪個系統查？多久更新一次？")

    # ⑤ 情境：認得這個意圖之後，有沒有情境接手並寫好有／沒有的回答
    skills = [s for s in cfg.get("skills", {}).values() if intent and intent["id"] in s.get("triggers", [])]
    if skills:
        from .tools import CARRY_KINDS
        kinds = list(dict.fromkeys(CARRY_KINDS[k] for s in skills for k in (s.get("carry") or []) if k in CARRY_KINDS))  # 接手時沿用：這句沒講的會沿用前面講過的
        steps["skill"] = ("ok", "由情境「" + "、".join(s["name"] for s in skills) + "」回答" + (f"；客戶這句沒講{'、'.join(kinds)}時，沿用同一段對話前面講過的" if kinds else ""), "", "")
    elif personal:
        steps["skill"] = ("need", f"沒有情境處理「{topic}」", f"新增情境「{topic}」：觸發概念選「{topic}」，步驟用上面的工具，分別寫好「有」「沒有」「條件不符」的回答",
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
    from . import runtime  # 延後載入：避免循環引用
    scope_out = not skills and runtime.out_of_scope(cfg, U, q)
    if scope_out:  # 審查 U8：範圍外的問題客戶會收到服務範圍說明，不是知識缺口
        summary = ("這題沒有任何信用卡或銀行相關的詞，系統會當成「不在服務範圍」：回覆說明可以問什麼，不記成知識缺口。"
                   "如果它其實是業務範圍，請在平台設定的服務範圍詞（settings/host 的 scope_words）加上關鍵字。")
    test = {"expect_skills": [skills[0]["id"]] if skills else ["kb"], "customer": customer or "C001"}
    return {"question": q, "topic": topic, "kind": kind, "summary": summary, "out_of_scope": scope_out, "steps": out, "answerable": answerable(cfg, q, U), "test": test,
            "in_tests": any(q in t.get("turns", []) for t in cfg.get("tests", {}).values()),
            "asks": [s["ask"] for s in todo if s["ask"]], "notes": [{"id": n["id"], "title": n["title"]} for n in notes[:5]]}
