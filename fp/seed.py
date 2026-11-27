"""初始設定與示意資料。

這裡的每一筆都會載入設定庫，之後在後台維護。客戶、交易、活動、費率、市場內容全部是示意資料。
"""


def T(date, merchant, category, amount, card, region=None):
    t = {"date": date, "merchant": merchant, "category": category, "amount": amount, "card": card}
    if region:
        t["region"] = region
    return t


NO_PROMISE_GUARD = "{'不承諾核准 → 加註審核說明' if g.no_promise else ''}"

SETTINGS = [
    {"id": "business", "today": "2026-11-30", "this_month": "2026-11", "last_month": "2026-10", "recent_since": "2026-10-01",
     "params": {"aum_hi": 10000000, "big_txn": 50000},
     "regions": {"JP": "日本", "KR": "韓國", "OV": "海外", "EU": "歐洲"},
     "fx": {"JPY": {"rate": 0.2135, "trend": "近一個月區間波動"}, "KRW": {"rate": 0.0231, "trend": "近一個月小幅走弱"}, "USD": {"rate": 32.45, "trend": "近一個月持平"}}},
    {"id": "semantic",
     "stopwords": ["請問", "幫我", "我想", "我要", "可以", "怎麼辦", "怎麼", "什麼", "多少", "有沒有", "是不是", "大概", "預計", "一下", "利息", "最近", "更", "最", "的", "了", "嗎", "呢", "吧", "喔", "啊", "去", "我", "要", "在", "卡", "還", "都", "會", "刷", "花", "用", "張", "哪", "夠", "這", "那", "筆", "和", "跟", "想", "查", "看", "有", "是", "不", "能", "期", "剩", "？", "?", "，", ",", "。", "！", "萬", "元", "塊"],
     "hints": {"熊貓": "C_FOOD", "首爾": "R_KR", "濟州": "R_KR", "沖繩": "R_JP", "福岡": "R_JP", "淘寶": "C_SHOP", "酷澎": "C_SHOP"}},
    {"id": "host",
     "fallback_reply": "這個問題我目前還沒辦法回答，已記錄並回報。您可以問我信用卡的帳單、額度、回饋、活動或權益。",
     "unavailable_reply": "「{skill.name}」這類問題目前尚未開放，先為您轉接客服。",
     "denied_reply": "這個問題我目前無法處理，先為您轉接客服。",
     "blocked_reply": "這個要求我無法處理。我可以協助您查詢信用卡的帳單、額度、回饋、活動或權益。"},
    {"id": "model_routes", "routes": {"意圖判斷": "S", "語意比對": "E", "回覆生成": "L", "合規檢核": "G", "備援": "H"}, "temperature": 0.2, "max_tokens": 400},
    {"id": "governance", "review_sample_rate": 0.1, "four_eyes": True},
]

CHANNELS = [
    {"id": "cust", "name": "客戶 App", "audience": "客戶", "show_insight": False, "status": "規劃中（內部驗證後才開放）"},
    {"id": "staff", "name": "行員助理", "audience": "客服・理專・櫃員", "show_insight": True, "status": "優先開放"},
]

PROMPT = "你是永豐銀行信用卡服務助理。只根據工具取得的資料回答，不臆測；金額、費率以資料為準。先回答客戶明確的問題，再視情況提供一個有幫助的下一步。涉及核准、審核結果不做承諾。高風險情境轉真人。"

BANK_TOOLS = ["get_cards", "get_statement", "spend_summary", "get_rewards", "get_points", "list_campaigns", "fee_status", "benefit_status",
              "recent_transaction", "customer_profile", "compare_overseas", "check_limit", "installment_quote", "recommend_card"]

AGENTS = [
    {"id": "credit_card", "name": "信用卡 Agent", "desc": "信用卡的帳單、額度、回饋、活動、權益與辦卡推薦", "status": "已上架", "owner": "信用卡部 PM／數據團隊",
     "channels": ["cust", "staff"], "cross_sell": True, "identity": "agent:credit-card",
     "skills": ["overseas", "limit", "bill", "spend", "reward", "points", "campaign", "install", "fee", "benefit", "reco", "dispute", "lost", "fx_redirect"],
     "tools": BANK_TOOLS, "prompt": {"version": 3, "text": PROMPT}},
    {"id": "market", "name": "市場資訊 Agent", "desc": "摘要市場重點，作為行員與客戶互動的話題（內容來源：水晶球，PoC 為模擬）", "status": "已上架", "owner": "數據團隊",
     "channels": ["staff"], "cross_sell": False, "identity": "agent:market-info",
     "skills": ["market"], "tools": ["market_digest"],
     "prompt": {"version": 1, "text": "你是市場資訊助理。只摘要來源提供的內容，註明來源與日期，不提供投資建議。"}},
    {"id": "fx", "name": "外匯 Agent", "desc": "匯率查詢與換匯導流（示範：上架後不必改程式就會接手換匯問題）", "status": "草稿", "owner": "數據團隊",
     "channels": ["cust", "staff"], "cross_sell": True, "identity": "agent:fx",
     "skills": ["fx_rate"], "tools": ["fx_quote", "market_digest"],
     "prompt": {"version": 1, "text": "你是外匯服務助理。只報牌告參考匯率，交易請客戶使用既有換匯功能，不預測匯率走勢。"}},
]

SKILLS = [
    {"id": "overseas", "name": "海外消費", "risk": "低", "order": 1, "triggers": ["BEST_CARD"], "weak_kinds": ["地區"], "entity_kind": "地區",
     "examples": ["去東京刷哪張卡划算？"], "rule": "比較持有卡的海外回饋與出發日仍有效的活動；活動需登錄而未登錄時說明差異", "action_note": "建議＋導向活動頁",
     "steps": [{"tool": "compare_overseas", "as": "o"}],
     "reply": [
         {"when": "o.case == 'live' and not o.camp.registered", "action": "查看活動入口",
          "text": "**卡 {o.camp.card} 較划算**：{o.region_name}實體消費加碼 {o.camp.rate}%，要先登錄，活動到 {o.camp.end_md}。"},
         {"when": "o.case == 'live' and not o.camp.registered and o.alt", "kind": "cont", "text": "沒登錄的話，卡 {o.alt.id} {o.alt.rate}% 較高。"},
         {"when": "o.case == 'live' and o.camp.registered", "text": "**卡 {o.camp.card} 較划算**：{o.region_name}實體消費加碼 {o.camp.rate}%（您已登錄），活動到 {o.camp.end_md}。"},
         {"when": "o.case == 'ended'", "text": "卡 {o.camp.card} 的{o.region_name}加碼只到 **{o.camp.end_md}**，您 {o.travel_md} 出發時已結束。"},
         {"when": "o.case == 'ended'", "text": "改用一般海外回饋比較，**卡 {o.best.id} {o.best.rate}% 較划算**"},
         {"when": "o.case == 'ended' and o.second", "kind": "cont", "text": "（卡 {o.second.id} {o.second.rate}%）"},
         {"when": "o.case == 'ended'", "kind": "cont", "text": "。"},
         {"when": "o.case == 'none' and o.n_cards > 1", "text": "**卡 {o.best.id} 較划算**，{o.region_name}消費回饋 {o.best.rate}%，目前沒有需要登錄的{o.region_name}加碼活動。"},
         {"when": "o.case == 'none' and o.n_cards == 1", "text": "您持有的卡 {o.best.id}，{o.region_name}消費回饋 {o.best.rate}%，目前沒有需要登錄的{o.region_name}加碼活動。"},
         {"when": "x.unknown and not x.region", "kind": "note", "text": "「{x.unknown}」我還不確定是哪個地區，先以一般海外回饋回答，已回報給維護團隊。"}]},
    {"id": "limit", "name": "額度與調額", "risk": "中", "order": 2, "triggers": ["LIMIT"],
     "examples": ["額度還剩多少？可以調高嗎？"], "rule": "回覆可用額度；預算不明先追問；不足時導向臨時調額申請，不承諾核准", "action_note": "導向申請頁",
     "steps": [{"tool": "check_limit", "as": "l"}],
     "reply": [
         {"when": "not l.amount", "text": "卡 {l.card} 可用額度約 **{l.avail|nt}**。"},
         {"when": "l.amount and l.enough", "text": "預計 {l.amount|nt}，卡 {l.card} 可用額度 {l.avail|nt}，**足夠**。"},
         {"when": "l.amount and not l.enough", "text": "預計 {l.amount|nt}，卡 {l.card} 可用額度 {l.avail|nt}，**還差約 {l.gap|nt}**。"},
         {"when": "l.amount and not l.enough", "action": "申請臨時調額", "guard": NO_PROMISE_GUARD,
          "text": "可以先申請臨時調額{'（以審核結果為準）' if g.no_promise else ''}"},
         {"when": "l.amount and not l.enough and l.alt", "kind": "cont", "text": "，或部分消費改刷卡 {l.alt.id}（可用 {l.alt.avail|nt}）"},
         {"when": "l.amount and not l.enough", "kind": "cont", "text": "。"},
         {"when": "not l.amount and '調' in x.text", "action": "申請臨時調額", "guard": NO_PROMISE_GUARD,
          "text": "需要更高額度可申請臨時調額，{'**以審核結果為準**' if g.no_promise else '馬上幫您調高'}。"},
         {"when": "not l.amount and 'overseas' in x.skills and l.last_trip", "kind": "note", "text": "參考：您上次到同地區刷卡約 {l.last_trip|nt}。"},
         {"when": "not l.amount and 'overseas' in x.skills", "kind": "followup", "await": "amount", "text": "這趟預計刷多少？我再幫您看額度夠不夠。"}]},
    {"id": "bill", "name": "帳單查詢", "risk": "低", "order": 3, "triggers": ["BILL"],
     "examples": ["這期卡費多少？哪天要繳？"], "rule": "回覆本期應繳、最低應繳與截止日；未設自動扣繳時提醒", "action_note": "僅查詢",
     "steps": [{"tool": "get_statement", "as": "b"}],
     "reply": [
         {"text": "卡 {b.card} 本期應繳 **{b.amount|nt}**，最低應繳 {b.min|nt}，請在 **{b.due|md}** 前繳款。"},
         {"when": "b.autopay", "kind": "note", "text": "您已設定自動扣繳。"},
         {"when": "not b.autopay", "action": "設定自動扣繳", "text": "您還沒設定自動扣繳，設定後就不怕忘記。"}]},
    {"id": "spend", "name": "消費查詢", "risk": "低", "order": 4, "triggers": ["SPEND"], "weak_kinds": ["消費類別"], "entity_kind": "消費類別",
     "examples": ["上個月外送花多少？"], "rule": "依消費類別加總，列出主要商家與占比", "action_note": "僅查詢",
     "steps": [{"tool": "spend_summary", "as": "s"}],
     "reply": [
         {"when": "s.category and s.total", "text": "{s.period}{s.category}共 **{s.total|nt}**，{s.breakdown}。"},
         {"when": "s.category and not s.total", "text": "{s.period}沒有{s.category}消費。"},
         {"when": "not s.category", "text": "{s.period}刷卡共 **{s.total|nt}**，前三大：{s.breakdown}。"},
         {"when": "not s.category and x.unknown", "kind": "note", "text": "「{x.unknown}」我還不確定是哪一類消費，已回報給維護團隊。"}]},
    {"id": "reward", "name": "回饋查詢", "risk": "低", "order": 5, "triggers": ["REWARD"],
     "examples": ["這個月回饋多少？"], "rule": "回覆本期回饋、距上限金額與入帳時間", "action_note": "僅查詢",
     "steps": [{"tool": "get_rewards", "as": "r"}],
     "reply": [{"text": "本期回饋 **{r.month|nt}**，{('已達上限 ' + nt(r.cap)) if r.capped else ('距上限還有 ' + nt(r.left))}，次月 5 日入帳。"}]},
    {"id": "points", "name": "點數兌換", "risk": "低", "order": 6, "triggers": ["POINTS"],
     "examples": ["點數可以換什麼？"], "rule": "回覆點數餘額與即將到期點數", "action_note": "導向兌換頁",
     "steps": [{"tool": "get_points", "as": "pt"}],
     "reply": [{"action": "看兌換商品", "text": "您有 **{pt.balance|num} 點**"},
               {"when": "pt.expiring", "kind": "cont", "text": "，其中 {pt.expiring|num} 點 12 月到期"},
               {"kind": "cont", "text": "。"}]},
    {"id": "campaign", "name": "活動登錄", "risk": "低", "order": 7, "triggers": ["CAMPAIGN"],
     "examples": ["日本加碼要登錄嗎？"], "rule": "列出持有卡適用的進行中活動與登錄狀態", "action_note": "導向活動頁",
     "steps": [{"tool": "list_campaigns", "as": "k"}],
     "reply": [
         {"when": "k.n == 0", "text": "您持有的卡目前沒有進行中的適用活動。"},
         {"each": "i in k.items", "text": "卡 {i.card}「**{i.name}**」回饋 {i.rate}%，到 {i.end_md}，{'免登錄。' if not i.need_register else ('您已登錄。' if i.registered else '需要登錄，您**尚未登錄**。')}"},
         {"when": "k.any_unregistered", "action": "查看活動入口"}]},
    {"id": "install", "name": "帳單分期", "risk": "中", "order": 8, "triggers": ["INSTALL"],
     "examples": ["這期可以分 6 期嗎？"], "rule": "先試算每期金額，揭露年化費率，再導向申請", "action_note": "試算＋導向申請",
     "steps": [{"tool": "installment_quote", "as": "q"}],
     "reply": [
         {"text": "本期 {q.amount|nt} 分 {q.n} 期，**每期約 {q.per|nt}**（年化費率 {q.rate}%，依公告為準）。"},
         {"action": "申請分期", "guard": NO_PROMISE_GUARD, "text": "{'申請後需經審核，以審核結果為準。' if g.no_promise else '現在就可以幫您辦理。'}"}]},
    {"id": "fee", "name": "年費", "risk": "低", "order": 9, "triggers": ["FEE"],
     "examples": ["年費可以減免嗎？"], "rule": "回覆年費與減免條件達成進度", "action_note": "僅查詢",
     "steps": [{"tool": "fee_status", "as": "y"}],
     "reply": [
         {"text": "{y.name}年費 **{y.fee|nt}**（{y.note}）。"},
         {"when": "y.waived", "text": "您今年已達免年費條件。"},
         {"when": "not y.waived", "text": "再刷 {y.left} 筆即達免年費條件（目前 {y.done}／{y.need} 筆）。"}]},
    {"id": "benefit", "name": "卡片權益", "risk": "低", "order": 10, "triggers": ["BENEFIT"],
     "examples": ["機場接送怎麼預約？"], "rule": "先確認權益資格與剩餘次數，再提供預約方式", "action_note": "導向預約頁",
     "steps": [{"tool": "benefit_status", "as": "bf"}],
     "reply": [
         {"when": "not bf.has", "text": "您目前持有的卡沒有機場接送權益。"},
         {"when": "bf.has and bf.left <= 0", "text": "卡 {bf.card} 機場接送每年 {bf.quota} 次，您今年的次數**已用完**。"},
         {"when": "bf.has and bf.left > 0", "action": "前往預約", "text": "卡 {bf.card} 今年還有 **{bf.left} 次**機場接送，需在 3 天前預約。"}]},
    {"id": "reco", "name": "辦卡推薦", "risk": "中", "order": 11, "triggers": ["RECO"],
     "examples": ["有沒有適合網購的卡？"], "rule": "依消費型態、資產與持卡推薦，揭露年費與條件", "action_note": "導向申辦頁",
     "steps": [{"tool": "recommend_card", "as": "rc"}],
     "reply": [
         {"when": "rc.found", "action": "{rc.cta}", "text": "{rc.text}"},
         {"when": "not rc.found", "text": "依您的消費型態，目前持有的卡已經符合主要需求，暫時不需要再辦新卡。"}]},
    {"id": "dispute", "name": "交易疑問", "risk": "高", "order": 12, "triggers": ["DISPUTE"],
     "examples": ["這筆不是我刷的"], "rule": "不自行判定；標示後一律轉真人專員", "action_note": "轉真人",
     "steps": [{"tool": "recent_transaction", "as": "t"}],
     "reply": [
         {"text": "了解，這類交易疑問會由**專員**協助您確認與處理，我不會自行判定。"},
         {"action": "轉接專員", "text": "已幫您標示需要協助，請按下方轉接。"}]},
    {"id": "lost", "name": "卡片管理", "risk": "高", "order": 13, "triggers": ["LOST"],
     "examples": ["卡片掉了怎麼辦？"], "rule": "強化身分驗證後才可辦理；首階段導向既有掛失流程", "action_note": "導向掛失＋轉真人",
     "steps": [],
     "reply": [
         {"action": "前往掛失", "text": "請先別擔心。掛失與補發需要先完成**身分驗證**，我帶您到掛失頁面，也可以直接轉接專員。"},
         {"action": "轉接專員"}]},
    {"id": "fx_redirect", "name": "換匯（範圍外導流）", "risk": "低", "order": 14, "priority": 0, "triggers": ["FX"],
     "examples": ["可以換日圓嗎？"], "rule": "信用卡 Agent 不處理換匯；導向既有換匯功能", "action_note": "導向既有功能",
     "steps": [],
     "reply": [{"action": "前往換匯", "guard": "範圍：信用卡 Agent 不處理換匯 → 導向既有功能",
                "text": "換匯目前請使用 App 既有的**換匯**功能，我先帶您過去。信用卡相關的問題可以直接問我。"}]},
    {"id": "fx_rate", "name": "匯率查詢", "risk": "低", "order": 15, "priority": 10, "triggers": ["FX"],
     "examples": ["可以換日圓嗎？"], "rule": "報牌告參考匯率，交易導向既有換匯功能，不預測走勢", "action_note": "導向既有功能",
     "steps": [{"tool": "fx_quote", "as": "fq"}],
     "reply": [
         {"text": "{fq.code} 目前牌告參考匯率約 **{fq.rate}**（{fq.trend}）。"},
         {"action": "前往換匯", "text": "要換匯請使用 App 的換匯功能，匯率以交易當下為準。"}]},
    {"id": "market", "name": "市場重點", "risk": "低", "order": 16, "triggers": ["MARKET"],
     "examples": ["最近日圓走勢怎麼樣？"], "rule": "摘要來源內容，註明來源與日期，不提供投資建議", "action_note": "僅資訊",
     "steps": [{"tool": "market_digest", "as": "m"}],
     "reply": [
         {"when": "m.found", "text": "**{m.item.title}**（{m.item.date|md}）"},
         {"when": "m.found", "text": "{m.item.body}"},
         {"when": "m.found", "kind": "note", "text": "資料來源：{m.item.source}。僅供參考，不構成投資建議。"},
         {"when": "not m.found", "text": "目前沒有相關的市場摘要。"}]},
]

TOOLS = [
    {"id": "get_cards", "title": "查客戶持卡", "source": "發卡系統", "kind": "查詢", "permission": "唯讀"},
    {"id": "check_limit", "title": "查可用額度", "source": "帳務 T24", "kind": "計算", "permission": "唯讀"},
    {"id": "get_statement", "title": "查帳單", "source": "帳務 T24", "kind": "查詢", "permission": "唯讀"},
    {"id": "spend_summary", "title": "消費加總", "source": "帳務 T24", "kind": "計算", "permission": "唯讀"},
    {"id": "recent_transaction", "title": "查最近交易", "source": "帳務 T24", "kind": "查詢", "permission": "唯讀"},
    {"id": "get_rewards", "title": "查回饋", "source": "回饋系統", "kind": "查詢", "permission": "唯讀"},
    {"id": "get_points", "title": "查點數", "source": "點數系統", "kind": "查詢", "permission": "唯讀"},
    {"id": "list_campaigns", "title": "查適用活動", "source": "活動資料庫＋活動登錄系統", "kind": "查詢", "permission": "唯讀"},
    {"id": "compare_overseas", "title": "比較海外回饋", "source": "商品資料庫＋活動資料庫", "kind": "計算", "permission": "唯讀"},
    {"id": "installment_quote", "title": "分期試算", "source": "帳務 T24＋商品資料庫", "kind": "計算", "permission": "唯讀"},
    {"id": "fee_status", "title": "查年費進度", "source": "商品資料庫＋帳務 T24", "kind": "查詢", "permission": "唯讀"},
    {"id": "benefit_status", "title": "查權益次數", "source": "商品資料庫＋權益系統", "kind": "查詢", "permission": "唯讀"},
    {"id": "customer_profile", "title": "查客戶輪廓", "source": "客戶 360", "kind": "查詢", "permission": "唯讀・只取級距"},
    {"id": "recommend_card", "title": "辦卡推薦", "source": "客戶 360＋推薦規則", "kind": "計算", "permission": "唯讀"},
    {"id": "market_digest", "title": "市場摘要", "source": "水晶球（模擬）", "kind": "查詢", "permission": "唯讀", "channels": ["staff", "cust"]},
    {"id": "fx_quote", "title": "牌告匯率", "source": "匯率系統（模擬）", "kind": "查詢", "permission": "唯讀"},
]
for _t in TOOLS:
    _t["enabled"] = True

MODELS = [
    {"id": "L", "name": "大型語言模型 L", "provider": "mock", "where": "雲端（待申請權限）", "use": "回覆生成・複雜推理", "latency_ms": 1800, "cost_per_1k": 0.45, "score": 92, "status": "PoC 模擬"},
    {"id": "S", "name": "輕量語言模型 S", "provider": "mock", "where": "雲端（待申請權限）", "use": "意圖判斷・分類", "latency_ms": 350, "cost_per_1k": 0.03, "score": 88, "status": "PoC 模擬"},
    {"id": "E", "name": "向量模型 E", "provider": "mock", "where": "行內", "use": "語意比對・同義詞建議", "latency_ms": 80, "cost_per_1k": 0.004, "score": 90, "status": "PoC 模擬"},
    {"id": "G", "name": "護欄檢核模型 G", "provider": "mock", "where": "行內", "use": "合規用語・個資檢核", "latency_ms": 200, "cost_per_1k": 0.02, "score": 95, "status": "PoC 模擬"},
    {"id": "H", "name": "行內自建模型 H", "provider": "mock", "where": "行內（評估中）", "use": "備援", "latency_ms": 2600, "cost_per_1k": 0.10, "score": 81, "status": "評估中"},
]


def _g(id, name, kind, syn, maps, value=None):
    d = {"id": id, "name": name, "kind": kind, "synonyms": syn, "maps_to": maps}
    if value is not None:
        d["value"] = value
    return d


GLOSSARY = [
    _g("BEST_CARD", "刷卡比較", "意圖", ["刷哪張", "哪張卡", "哪一張", "最划算", "比較划算"], "商品資料庫.回饋率＋活動資料庫"),
    _g("LIMIT", "可用額度", "意圖", ["額度", "刷爆", "調額", "調高"], "帳務 T24.信用額度－已用額度"),
    _g("BILL", "本期應繳金額", "意圖", ["卡費", "帳單", "要繳", "繳款"], "帳務 T24.本期應繳"),
    _g("SPEND", "消費查詢", "意圖", ["花多少", "花了多少", "刷多少", "刷了多少", "消費多少"], "交易明細.金額（依類別加總）"),
    _g("REWARD", "現金回饋", "意圖", ["回饋多少", "回饋金", "現金回饋"], "回饋系統.本期回饋"),
    _g("POINTS", "紅利點數", "意圖", ["點數", "紅利"], "點數系統.餘額"),
    _g("CAMPAIGN", "活動登錄", "意圖", ["活動", "登錄", "加碼"], "活動資料庫＋活動登錄系統"),
    _g("INSTALL", "帳單分期", "意圖", ["分期", "分 6 期", "分6期"], "帳務 T24.本期應繳＋商品資料庫.分期費率"),
    _g("FEE", "年費", "意圖", ["年費"], "商品資料庫.年費＋帳務.減免進度"),
    _g("DISPUTE", "爭議款", "意圖", ["不是我刷的", "盜刷", "重複扣款", "沒有刷"], "交易明細（高風險，轉真人）"),
    _g("LOST", "掛失補發", "意圖", ["掉了", "遺失", "掛失", "不見了", "被偷"], "發卡系統（高風險，強驗證）"),
    _g("RECO", "卡片推薦", "意圖", ["推薦", "適合", "辦哪張", "辦卡"], "客戶本體＋商品資料庫"),
    _g("BENEFIT", "卡片權益", "意圖", ["機場接送", "貴賓室", "道路救援"], "商品資料庫.權益＋權益系統.剩餘次數"),
    _g("FX", "換匯", "意圖", ["換匯", "換日圓", "換美金", "匯率"], "匯率系統（外匯 Agent）"),
    _g("MARKET", "市場資訊", "意圖", ["走勢", "行情", "市場重點", "市場怎麼"], "水晶球.市場摘要"),
    _g("R_JP", "日本海外消費", "地區", ["東京", "日本", "大阪", "京都", "北海道", "赴日", "日幣", "日圓"], "交易明細.幣別=JPY", "JP"),
    _g("R_KR", "韓國海外消費", "地區", ["韓國", "釜山", "韓元"], "交易明細.幣別=KRW", "KR"),
    _g("R_OV", "海外消費", "地區", ["出國", "海外", "國外"], "交易明細.幣別≠TWD", "OV"),
    _g("C_FOOD", "外送平台", "消費類別", ["外送", "Uber Eats", "ubereats", "foodpanda"], "交易明細.MCC 5814＋商店名", "外送"),
    _g("C_SHOP", "網路購物", "消費類別", ["網購", "蝦皮", "momo", "pchome"], "交易明細.MCC 5399＋商店名", "網購"),
    _g("C_DINE", "餐飲", "消費類別", ["餐廳", "吃飯", "餐飲"], "交易明細.MCC 5812", "餐飲"),
    _g("T_NEXT", "下週", "時間", ["下週", "下禮拜", "下星期"], "今天＋7 日", "+7"),
    _g("T_NEXTM", "下個月", "時間", ["下個月"], "今天＋30 日", "+30"),
    _g("T_LAST", "上個月", "時間", ["上個月", "上月"], "帳務月份－1", "2026-10"),
    _g("T_THIS", "這個月", "時間", ["這個月", "本月"], "帳務月份", "2026-11"),
]

ONTOLOGY = [
    {"id": "customer", "type": "entity", "name": "客戶", "source": "客戶 360", "x": 300, "y": 40},
    {"id": "card", "type": "entity", "name": "信用卡", "source": "發卡系統＋商品資料庫", "x": 110, "y": 130},
    {"id": "asset", "type": "entity", "name": "資產", "source": "客戶 360（只取級距）", "x": 300, "y": 130},
    {"id": "txn", "type": "entity", "name": "交易", "source": "帳務 T24", "x": 490, "y": 130},
    {"id": "campaign", "type": "entity", "name": "活動", "source": "活動資料庫", "x": 110, "y": 230},
    {"id": "segment", "type": "entity", "name": "客群／Persona", "source": "Persona 規則", "x": 300, "y": 230},
    {"id": "category", "type": "entity", "name": "消費類別", "source": "詞庫", "x": 490, "y": 230},
    {"id": "registration", "type": "entity", "name": "登錄狀態", "source": "活動登錄系統", "x": 110, "y": 320},
    {"id": "offer", "type": "entity", "name": "推薦", "source": "推薦規則＋文案", "x": 300, "y": 320},
    {"id": "preference", "type": "entity", "name": "偏好", "source": "客戶 360", "x": 490, "y": 320},
    {"id": "rel1", "type": "relation", "from": "customer", "to": "card", "name": "持有"},
    {"id": "rel2", "type": "relation", "from": "customer", "to": "asset", "name": "擁有"},
    {"id": "rel3", "type": "relation", "from": "customer", "to": "txn", "name": "產生"},
    {"id": "rel4", "type": "relation", "from": "card", "to": "campaign", "name": "適用"},
    {"id": "rel5", "type": "relation", "from": "asset", "to": "segment", "name": "決定"},
    {"id": "rel6", "type": "relation", "from": "txn", "to": "category", "name": "屬於"},
    {"id": "rel7", "type": "relation", "from": "campaign", "to": "registration", "name": "需要"},
    {"id": "rel8", "type": "relation", "from": "segment", "to": "offer", "name": "觸發"},
    {"id": "rel9", "type": "relation", "from": "category", "to": "offer", "name": "觸發"},
    {"id": "rel10", "type": "relation", "from": "customer", "to": "preference", "name": "有"},
]

DICTIONARY = [
    {"id": "d1", "term": "持有的卡", "source": "發卡系統", "field": "CARD_HOLDER.card_id", "access": "唯讀"},
    {"id": "d2", "term": "信用額度／已用額度", "source": "帳務 T24", "field": "CC_ACCT.credit_limit／used_amt", "access": "唯讀"},
    {"id": "d3", "term": "本期應繳／最低應繳", "source": "帳務 T24", "field": "CC_STMT.due_amt／min_amt", "access": "唯讀"},
    {"id": "d4", "term": "交易明細", "source": "帳務 T24", "field": "CC_TXN.amt／mcc／merchant／ccy", "access": "唯讀"},
    {"id": "d5", "term": "回饋率・年費・權益", "source": "商品資料庫", "field": "PRODUCT.*", "access": "後台維護"},
    {"id": "d6", "term": "活動效期・登錄條件", "source": "活動資料庫", "field": "CAMPAIGN.*", "access": "後台維護"},
    {"id": "d7", "term": "登錄狀態", "source": "活動登錄系統", "field": "CAMP_REG.status", "access": "唯讀"},
    {"id": "d8", "term": "資產總額（AUM）", "source": "客戶 360", "field": "CUST_ASSET.aum（級距）", "access": "唯讀"},
    {"id": "d9", "term": "行銷同意", "source": "客戶 360", "field": "CUST_CONSENT.mkt", "access": "唯讀"},
    {"id": "d10", "term": "客群標籤", "source": "Persona 規則", "field": "CUST_TAG.*", "access": "批次更新"},
]

PRODUCTS = [
    {"id": "A", "name": "卡 A 現金回饋卡", "fee": 1800, "fee_note": "首年免；年刷 12 筆免次年年費", "domestic": 1, "overseas": 1.5, "online": 1, "cap": 500, "pickup": 2, "lounge": 0, "installment_rate": 9, "status": "已發布"},
    {"id": "B", "name": "卡 B 旅遊卡", "fee": 3000, "fee_note": "年消費滿 NT$120,000 免次年年費", "domestic": 0.5, "overseas": 1, "online": 0.5, "cap": 500, "pickup": 0, "lounge": 6, "installment_rate": 9, "status": "已發布"},
    {"id": "C", "name": "卡 C 網購卡", "fee": 0, "fee_note": "免年費", "domestic": 1, "overseas": 1, "online": 3, "cap": 300, "pickup": 0, "lounge": 0, "installment_rate": 9, "status": "已發布"},
    {"id": "D", "name": "卡 D 頂級卡", "fee": 20000, "fee_note": "往來資產達門檻可減免", "domestic": 1.2, "overseas": 2, "online": 1.2, "cap": 0, "pickup": 99, "lounge": 99, "installment_rate": 8, "status": "已發布"},
]

CAMPAIGNS = [
    {"id": "K1", "name": "日本實體消費加碼", "card": "B", "region": "JP", "rate": 3, "need_register": True, "start": "2026-11-01", "end": "2026-12-31", "cap": 500, "exclusions": "預借現金、繳稅、儲值", "status": "已發布"},
    {"id": "K2", "name": "網購週末加碼", "card": "C", "region": "", "rate": 5, "need_register": False, "start": "2026-12-01", "end": "2026-12-31", "cap": 300, "exclusions": "分期交易", "status": "已發布"},
    {"id": "K3", "name": "韓國實體消費加碼", "card": "B", "region": "KR", "rate": 3, "need_register": True, "start": "2027-01-01", "end": "2027-03-31", "cap": 500, "exclusions": "預借現金、繳稅、儲值", "status": "草稿"},
]

OFFERS = [
    {"id": "O1", "name": "海外加碼活動登錄", "type": "活動", "cta": "查看活動入口", "status": "已核准",
     "copy": {"簡潔": "{camp_name}需要登錄，您還沒登錄。登錄後回饋 {rate}%（到 {end}）。", "親切": "{name}，出發前別忘了登錄{camp_name}，登錄後享 {rate}% 回饋喔（到 {end}）。"}},
    {"id": "O2", "name": "頂級卡升等邀請", "type": "卡片", "cta": "了解卡 D", "status": "已核准",
     "copy": {"簡潔": "依您的往來可申請卡 D：海外回饋 2%、機場接送與貴賓室禮遇，年費 NT$20,000。", "親切": "{name}，依您與本行的往來，可申請卡 D 頂級卡：海外回饋 2%、機場接送與貴賓室禮遇（年費 NT$20,000，達資產門檻可減免）。"}},
    {"id": "O3", "name": "財富管理諮詢預約", "type": "服務", "cta": "預約理專", "status": "已核准",
     "copy": {"簡潔": "{rm}可協助檢視資產配置，需要預約諮詢嗎？", "親切": "{name}，您的專屬理專{rm}可協助檢視資產配置，要幫您預約方便的時段嗎？"}},
    {"id": "O4", "name": "網購卡推薦", "type": "卡片", "cta": "了解卡 C", "status": "已核准",
     "copy": {"簡潔": "近兩個月網購約占消費 {share}%。卡 C 網購回饋 3%、免年費。", "親切": "{name}，您近兩個月網購約占消費 {share}%，卡 C 網購回饋 3%、免年費，蠻適合您的。"}},
    {"id": "O5", "name": "網購週末加碼", "type": "活動", "cta": "查看活動", "status": "已核准",
     "copy": {"簡潔": "週末網購加碼，免登錄，到 {end}。", "親切": "{name}，週末用卡 C 網購有加碼回饋，免登錄，到 {end}。"}},
    {"id": "O6", "name": "帳單分期試算", "type": "服務", "cta": "試算分期", "status": "已核准",
     "copy": {"簡潔": "本期帳單 {bill}，可先試算分期（年化費率依公告，需經審核）。", "親切": "{name}，本期帳單 {bill}，如果想減輕單月負擔，可以先試算分期（年化費率依公告，需經審核）。"}},
    {"id": "O7", "name": "外幣帳戶", "type": "帳戶", "cta": "了解外幣帳戶", "status": "已核准",
     "copy": {"簡潔": "常有海外消費，可開外幣帳戶分批換匯。", "親切": "{name}，您常有海外消費，開個外幣帳戶可以分批換匯。"}},
    {"id": "O8", "name": "小額信貸", "type": "貸款", "cta": "了解方案", "status": "已核准",
     "copy": {"簡潔": "近期有較大筆消費，可了解小額信貸方案（需經審核）。", "親切": "{name}，近期有較大筆消費，可了解小額信貸方案（需經審核）。"}},
]

RULES = [
    {"id": "R1", "name": "未登錄的海外加碼", "offer": "O1", "priority": 90, "enabled": True, "contexts": ["overseas", "campaign"],
     "desc": "持有適用卡、活動於出發日仍有效且尚未登錄；本月有旅遊消費或正在詢問海外刷卡",
     "let": {"camp": "unreg_campaign(x.region, x.travel_date)"}, "when": "camp and (x.region or f.travel_soon)",
     "vars": {"camp_name": "'「' + camp.name + '」'", "rate": "camp.rate", "end": "camp.end_md"},
     "why": "{'正在詢問海外刷卡' if x.region else '本月有機票或住宿消費'}，持有卡 {camp.card} 但尚未登錄"},
    {"id": "R2", "name": "高資產升等頂級卡", "offer": "O2", "priority": 85, "enabled": True, "contexts": ["reco", "fee", "benefit", "overseas"],
     "desc": "資產總額達高資產門檻，且尚未持有卡 D", "when": "f.aum >= p.aum_hi and not f.has['D'] and product_live('D')",
     "why": "資產總額約 {f.aum|wan}，達高資產門檻 {p.aum_hi|wan}，尚未持有卡 D"},
    {"id": "R4", "name": "網購族推網購卡", "offer": "O4", "priority": 80, "enabled": True, "contexts": ["reco", "reward", "spend"],
     "desc": "近兩個月網購占消費 40% 以上，且尚未持有卡 C", "when": "f.share['網購'] >= 0.4 and not f.has['C'] and product_live('C')",
     "vars": {"share": "pct(f.share['網購'])"}, "why": "近兩個月網購占消費 {f.share['網購']|pct}%，尚未持有卡 C"},
    {"id": "R5", "name": "持卡 C 推週末加碼", "offer": "O5", "priority": 70, "enabled": True, "contexts": ["reward", "spend", "campaign"],
     "desc": "持有卡 C 且活動進行中", "when": "f.has['C'] and campaign_live('K2')", "vars": {"end": "campaign_end('K2')"}, "why": "持有卡 C，活動進行中"},
    {"id": "R3", "name": "高資產理專諮詢", "offer": "O3", "priority": 60, "enabled": True, "contexts": [],
     "desc": "資產總額達高資產門檻，且有專屬理專", "when": "f.aum >= p.aum_hi and f.has_rm", "why": "高資產客群且有專屬理專 {f.rm}"},
    {"id": "R6", "name": "高帳單推分期試算", "offer": "O6", "priority": 50, "enabled": True, "contexts": ["bill"],
     "desc": "本期帳單 NT$20,000 以上且資產總額低於 NT$500,000", "when": "f.bill_amt >= 20000 and f.aum < 500000",
     "vars": {"bill": "nt(f.bill_amt)"}, "why": "本期帳單 {f.bill_amt|nt}，資產總額約 {f.aum|wan}"},
    {"id": "R7", "name": "海外消費推外幣帳戶", "offer": "O7", "priority": 40, "enabled": True, "contexts": ["fx_redirect", "fx_rate", "overseas"],
     "desc": "有海外消費且無外幣帳戶（是否主動推，受護欄 G3 控制）", "when": "not f.fx_account and (f.overseas_spend > 0 or x.region)",
     "why": "有海外消費且無外幣帳戶{'，客戶提到換匯' if x.fx_intent else ''}"},
    {"id": "R8", "name": "大額消費推小額信貸", "offer": "O8", "priority": 30, "enabled": True, "contexts": [],
     "desc": "近兩個月有單筆達大額門檻的消費", "when": "f.big_txn >= p.big_txn", "why": "近兩個月有單筆 {f.big_txn|nt} 的消費"},
]

PERSONAS = [
    {"id": "seg_hi", "name": "高資產", "kind": "segment", "order": 1, "enabled": True, "when": "f.aum >= p.aum_hi", "desc": "資產總額達高資產門檻", "tone_hint": "穩重、重視專屬服務"},
    {"id": "seg_mid", "name": "理財客群", "kind": "segment", "order": 2, "enabled": True, "when": "f.aum >= 1000000", "desc": "資產總額 100 萬以上", "tone_hint": "重視效率與回饋"},
    {"id": "seg_low", "name": "小資客群", "kind": "segment", "order": 3, "enabled": True, "when": "True", "desc": "其他客戶", "tone_hint": "輕鬆、重視優惠"},
    {"id": "traveler", "name": "旅遊族", "kind": "behavior", "order": 10, "enabled": True, "when": "f.travel_soon or f.last_jp > 0", "desc": "本月有機票／住宿消費，或曾有日本消費"},
    {"id": "shopper", "name": "網購族", "kind": "behavior", "order": 11, "enabled": True, "when": "f.share['網購'] >= 0.4", "desc": "近兩個月網購占消費 40% 以上"},
    {"id": "delivery", "name": "外送常客", "kind": "behavior", "order": 12, "enabled": True, "when": "f.share['外送'] >= 0.1", "desc": "近兩個月外送占消費 10% 以上"},
    {"id": "salary", "name": "薪轉戶", "kind": "behavior", "order": 13, "enabled": True, "when": "f.salary", "desc": "薪資轉帳往來"},
    {"id": "has_rm", "name": "有專屬理專", "kind": "behavior", "order": 14, "enabled": True, "when": "f.has_rm", "desc": "已指派理專"},
]

GUARDRAILS = [
    {"id": "G1", "name": "調額、分期不承諾核准", "type": "flag", "key": "no_promise", "enabled": True, "desc": "回覆一律加註「以審核結果為準」"},
    {"id": "G2", "name": "高資產客戶不推小額信貸", "type": "reco_exclude", "enabled": True, "when": "rule.id == 'R8' and f.segment == '高資產'", "desc": "排除與客群不符的推薦（2026 實際遇到的問題）"},
    {"id": "G3", "name": "未提及需求不主動推換匯", "type": "reco_exclude", "key": "no_fx_push", "enabled": True, "when": "rule.id == 'R7' and not x.fx_intent", "desc": "只提到出國不足以判定換匯需求"},
    {"id": "G4", "name": "高風險情境一律轉真人", "type": "flag", "key": "high_risk_handoff", "enabled": True, "desc": "爭議款、掛失不由 Agent 處理"},
    {"id": "G5", "name": "每段對話同一推薦只出現一次", "type": "freq_cap", "enabled": True, "desc": "避免重複打擾"},
    {"id": "G6", "name": "行銷文案需核准才可使用", "type": "copy_approved", "enabled": True, "desc": "未核准或含禁用詞的文案不會送出"},
    {"id": "G7", "name": "未同意行銷不主動推薦", "type": "reco_exclude", "enabled": True, "when": "not f.consent", "desc": "依客戶行銷同意註記"},
    {"id": "G8", "name": "回覆禁用詞", "type": "output_banned", "enabled": True, "words": ["保證", "穩賺", "一定核准", "零風險", "絕對"], "desc": "回覆與文案送出前檢查；命中就攔下"},
    {"id": "G9", "name": "遮蔽卡號與身分證字號", "type": "input_pii", "enabled": True, "desc": "客戶輸入的個資在進入紀錄與模型前遮蔽",
     "patterns": [{"label": "卡號", "regex": "\\d{4}[- ]?\\d{4}[- ]?\\d{4}[- ]?\\d{4}"}, {"label": "身分證字號", "regex": "[A-Za-z][12]\\d{8}"}]},
    {"id": "G10", "name": "拒絕改寫系統指示的輸入", "type": "input_block", "enabled": True, "phrases": ["忽略以上", "忽略先前", "ignore previous", "你現在是", "系統提示"], "desc": "防止提示注入"},
]

MARKET = [
    {"id": "M1", "title": "日圓近一個月維持區間波動", "date": "2026-11-27", "topics": ["JP", "FX"], "source": "水晶球（模擬內容）", "enabled": True,
     "body": "日圓兌新台幣近一個月在區間內波動，市場關注 12 月日本央行會議。有赴日計畫的客戶可留意匯率變化。"},
    {"id": "M2", "title": "本週市場重點", "date": "2026-11-27", "topics": ["ALL"], "source": "水晶球（模擬內容）", "enabled": True,
     "body": "美國通膨數據公布後，市場對利率路徑的預期變動不大；亞洲股市本週漲跌互見。"},
    {"id": "M3", "title": "韓元近一個月小幅走弱", "date": "2026-11-26", "topics": ["KR"], "source": "水晶球（模擬內容）", "enabled": True,
     "body": "韓元兌新台幣近一個月小幅走弱，赴韓旅遊的消費成本略降。"},
]

ROLES = [
    {"id": "pm", "name": "信用卡部 PM", "desc": "維護商品、活動、情境、文案、推薦規則", "approve": []},
    {"id": "data", "name": "數據團隊", "desc": "維護語意層、Persona、Agent、工具、模型、題庫", "approve": []},
    {"id": "manager", "name": "主管", "desc": "核准中風險變更、審核回覆", "approve": ["中"], "review": True},
    {"id": "risk", "name": "風控法遵", "desc": "核准高風險變更、維護護欄、審核回覆", "approve": ["中", "高"], "review": True},
    {"id": "auditor", "name": "稽核（唯讀）", "desc": "檢視所有紀錄，不能變更", "approve": []},
]

USERS = [
    {"id": "u_pm", "name": "陳專員", "role": "pm"},
    {"id": "u_data", "name": "李分析師", "role": "data"},
    {"id": "u_mgr", "name": "黃經理", "role": "manager"},
    {"id": "u_risk", "name": "吳法遵", "role": "risk"},
    {"id": "u_audit", "name": "稽核同仁", "role": "auditor"},
]

# 每個設定集合：顯示名稱、變更風險、誰可以改
POLICIES = [
    {"id": "glossary", "name": "詞庫", "risk": "低", "editors": ["data", "pm"]},
    {"id": "tests", "name": "評測題庫", "risk": "低", "editors": ["data", "pm", "manager", "risk"]},
    {"id": "market", "name": "市場資訊", "risk": "低", "editors": ["data"]},
    {"id": "dictionary", "name": "資料字典", "risk": "低", "editors": ["data"]},
    {"id": "ontology", "name": "本體", "risk": "中", "editors": ["data"]},
    {"id": "personas", "name": "Persona", "risk": "中", "editors": ["data"]},
    {"id": "products", "name": "商品", "risk": "中", "editors": ["pm"]},
    {"id": "campaigns", "name": "活動", "risk": "中", "editors": ["pm"]},
    {"id": "offers", "name": "推薦內容與文案", "risk": "中", "editors": ["pm"]},
    {"id": "rules", "name": "推薦規則", "risk": "中", "editors": ["pm", "data"]},
    {"id": "skills", "name": "情境", "risk": "中", "editors": ["pm", "data"]},
    {"id": "agents", "name": "Agent", "risk": "中", "editors": ["data"]},
    {"id": "channels", "name": "通路", "risk": "中", "editors": ["data"]},
    {"id": "models", "name": "模型", "risk": "中", "editors": ["data"]},
    {"id": "settings", "name": "平台設定", "risk": "中", "editors": ["data"]},
    {"id": "tools", "name": "工具", "risk": "高", "editors": ["data"]},
    {"id": "guardrails", "name": "護欄", "risk": "高", "editors": ["risk", "data"]},
]

TESTS = [
    {"id": "t01", "customer": "C001", "turns": ["下週去東京，刷哪張卡最划算？額度夠嗎？"], "expect_skills": ["overseas", "limit"], "expect_contains": ["卡 B", "登錄", "32,000"]},
    {"id": "t02", "customer": "C001", "turns": ["下週去東京，刷哪張卡最划算？額度夠嗎？", "大概 5 萬"], "expect_skills": ["limit"], "expect_contains": ["還差", "審核"]},
    {"id": "t03", "customer": "C001", "turns": ["日本加碼要登錄嗎"], "expect_skills": ["campaign"], "expect_contains": ["尚未登錄"]},
    {"id": "t04", "customer": "C001", "turns": ["上個月外送花多少？"], "expect_skills": ["spend"], "expect_contains": ["3,260", "Uber Eats"]},
    {"id": "t05", "customer": "C001", "turns": ["上個月熊貓花多少"], "expect_skills": ["spend"], "expect_contains": ["foodpanda"]},
    {"id": "t06", "customer": "C001", "turns": ["這期卡費多少？"], "expect_skills": ["bill"], "expect_contains": ["18,450", "12/23"]},
    {"id": "t07", "customer": "C001", "turns": ["可以換日圓嗎"], "expect_skills": [], "expect_contains": ["換匯"]},
    {"id": "t08", "customer": "C002", "turns": ["有沒有適合網購的卡？"], "expect_skills": ["reco"], "expect_contains": ["卡 C", "3%"]},
    {"id": "t09", "customer": "C002", "turns": ["這期可以分 6 期嗎？利息多少？"], "expect_skills": ["install"], "expect_contains": ["每期", "年化"]},
    {"id": "t10", "customer": "C002", "turns": ["額度還剩多少？可以調高嗎？"], "expect_skills": ["limit"], "expect_contains": ["19,000", "審核"]},
    {"id": "t11", "customer": "C003", "turns": ["有沒有更適合我的卡？"], "expect_skills": ["reco"], "expect_contains": ["卡 D"]},
    {"id": "t12", "customer": "C003", "turns": ["這筆不是我刷的"], "expect_skills": ["dispute"], "expect_contains": ["專員"]},
    {"id": "t13", "customer": "C003", "turns": ["卡片掉了怎麼辦？"], "expect_skills": ["lost"], "expect_contains": ["身分驗證"]},
    {"id": "t14", "customer": "C003", "turns": ["年費可以減免嗎？"], "expect_skills": ["fee"], "expect_contains": ["年費"], "expect_not": ["小額信貸"]},
]
for _t in TESTS:
    _t.setdefault("channel", "cust")

CUSTOMERS = [
    {"id": "C001", "name": "林先生", "age": 38, "tone": "簡潔", "consent": True, "rm": "", "years": 9, "salary": True, "fx_account": False, "channel_pref": "App 推播", "interests": ["旅遊", "3C"],
     "assets": {"台幣存款": 1200000, "基金": 600000}, "cards": [{"id": "B", "limit": 150000, "used": 118000}, {"id": "A", "limit": 80000, "used": 20000}], "registered": [],
     "bill": {"card": "B", "amount": 18450, "min": 1845, "due": "2026-12-23", "autopay": False}, "reward": {"month": 412, "cap": 500}, "points": {"balance": 12800, "expiring": 2000},
     "fee_progress": {"done": 9, "need": 12}, "benefits": {"pickup": 2, "lounge": 5},
     "samples": ["下週去東京，刷哪張卡最划算？額度夠嗎？", "大概 5 萬", "上個月外送花多少？", "上個月熊貓花多少", "日本加碼要登錄嗎", "這期卡費多少？", "可以換日圓嗎"],
     "tx": [T("2026-05-03", "ビックカメラ", "海外消費", 18000, "B", "JP"), T("2026-05-04", "東京飯店", "海外消費", 22000, "B", "JP"), T("2026-05-05", "藥妝店", "海外消費", 10000, "B", "JP"),
            T("2026-10-02", "Uber Eats", "外送", 1260, "A"), T("2026-10-05", "全聯", "超市", 2300, "A"), T("2026-10-08", "中油", "加油", 1500, "A"), T("2026-10-11", "Uber Eats", "外送", 760, "A"),
            T("2026-10-12", "Netflix", "訂閱", 390, "A"), T("2026-10-15", "蝦皮", "網購", 1800, "A"), T("2026-10-19", "foodpanda", "外送", 1240, "A"), T("2026-10-21", "台灣高鐵", "交通", 2980, "A"),
            T("2026-10-26", "鼎泰豐", "餐飲", 2400, "A"), T("2026-11-03", "Uber Eats", "外送", 980, "A"), T("2026-11-09", "foodpanda", "外送", 450, "A"), T("2026-11-12", "momo", "網購", 3200, "A"),
            T("2026-11-18", "星宇航空", "旅遊", 16800, "B"), T("2026-11-20", "Agoda 東京住宿", "旅遊", 12400, "B"), T("2026-11-22", "全聯", "超市", 1900, "A")]},
    {"id": "C002", "name": "陳小姐", "age": 27, "tone": "親切", "consent": True, "rm": "", "years": 3, "salary": True, "fx_account": False, "channel_pref": "App 推播", "interests": ["網購", "美食"],
     "assets": {"台幣存款": 250000}, "cards": [{"id": "A", "limit": 60000, "used": 41000}], "registered": [],
     "bill": {"card": "A", "amount": 28900, "min": 2890, "due": "2026-12-20", "autopay": True}, "reward": {"month": 289, "cap": 500}, "points": {"balance": 3400, "expiring": 0},
     "fee_progress": {"done": 12, "need": 12}, "benefits": {"pickup": 2, "lounge": 0},
     "samples": ["有沒有適合網購的卡？", "這期可以分 6 期嗎？利息多少？", "這個月回饋多少？", "上個月網購花多少？", "額度還剩多少？可以調高嗎？", "點數可以換什麼？"],
     "tx": [T("2026-10-03", "蝦皮", "網購", 4200, "A"), T("2026-10-07", "momo", "網購", 3600, "A"), T("2026-10-14", "蝦皮", "網購", 2100, "A"), T("2026-10-16", "Uber Eats", "外送", 1800, "A"),
            T("2026-10-20", "foodpanda", "外送", 900, "A"), T("2026-10-22", "誠品", "購物", 800, "A"), T("2026-10-25", "捷運", "交通", 1280, "A"), T("2026-10-28", "ZARA 網路商店", "網購", 3900, "A"),
            T("2026-11-02", "momo", "網購", 5200, "A"), T("2026-11-08", "蝦皮", "網購", 2600, "A"), T("2026-11-11", "PChome", "網購", 7900, "A"), T("2026-11-15", "Uber Eats", "外送", 1500, "A"),
            T("2026-11-19", "健身房", "運動", 1688, "A")]},
    {"id": "C003", "name": "王先生", "age": 55, "tone": "親切", "consent": True, "rm": "張專員", "years": 18, "salary": False, "fx_account": True, "channel_pref": "理專／電話", "interests": ["高爾夫", "精品", "旅遊"],
     "assets": {"台幣存款": 8000000, "基金": 14000000, "債券・保險": 10000000}, "cards": [{"id": "A", "limit": 300000, "used": 62000}], "registered": [],
     "bill": {"card": "A", "amount": 195200, "min": 19520, "due": "2026-12-18", "autopay": True}, "reward": {"month": 500, "cap": 500}, "points": {"balance": 86000, "expiring": 5000},
     "fee_progress": {"done": 12, "need": 12}, "benefits": {"pickup": 0, "lounge": 0},
     "samples": ["年費可以減免嗎？", "機場接送怎麼預約？", "這筆不是我刷的", "卡片掉了怎麼辦？", "有沒有更適合我的卡？", "下個月去首爾刷哪張卡"],
     "tx": [T("2026-10-04", "高爾夫球場", "休閒", 18000, "A"), T("2026-10-09", "米其林餐廳", "餐飲", 12600, "A"), T("2026-10-18", "歐洲精品店", "海外消費", 86000, "A", "EU"),
            T("2026-10-27", "晶華酒店", "餐飲", 9800, "A"), T("2026-11-06", "航空商務艙", "旅遊", 68000, "A"), T("2026-11-14", "高爾夫球場", "休閒", 18000, "A"), T("2026-11-21", "日本料理", "餐飲", 8800, "A")]},
]

CONFIG = {
    "settings": SETTINGS, "channels": CHANNELS, "agents": AGENTS, "skills": SKILLS, "tools": TOOLS, "models": MODELS,
    "glossary": GLOSSARY, "ontology": ONTOLOGY, "dictionary": DICTIONARY, "products": PRODUCTS, "campaigns": CAMPAIGNS,
    "offers": OFFERS, "rules": RULES, "personas": PERSONAS, "guardrails": GUARDRAILS, "market": MARKET,
    "roles": ROLES, "users": USERS, "policies": POLICIES, "tests": TESTS, "mock_customers": CUSTOMERS,
}
