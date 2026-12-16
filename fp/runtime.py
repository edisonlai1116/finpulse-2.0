"""Agent 執行與編排。

一個對話回合固定走這幾步，每一步都留下執行軌跡：
  1 輸入護欄 → 2 語意層理解 → 3 Host 路由（選 Agent 與情境）→ 4 執行情境（經工具閘道取數）
  → 5 個人化推薦 → 6 輸出護欄 → 7 生成回覆（模型潤飾）→ 8 紀錄與指標
接上模型而且問題複雜時，第 7 步先交給模型規劃（fp/planner.py）：模型自己決定查哪些資料，回答通過檢查才取代規則草稿。

Agent、情境、規則、護欄全部來自設定庫（cfg）。這個檔案裡沒有任何「信用卡」的業務邏輯。
"""
import copy
import json
import re
import time
import uuid

from . import vectors, voice, expr, guards, knowledge, llm, otel, planner, reco, rollout as ab_rollout, semantic, tools
from . import connectors, funnel, shadow
from .store import now

RISK_ORDER = {"低": 0, "中": 1, "高": 2}


TRAVEL_CUES = ("去", "出國", "旅", "飛", "出差", "海外", "國外")  # 沒說地點時，有這些字才當成可能在問海外（「下個月去首爾刷哪張」）


# 對客通路（通路設定 external＝內容給客戶看）不露系統名稱：「帳務 T24」「客戶 360」改成客戶聽得懂的說法（審查 T14、V1）。
# 執行軌跡與行員助理照舊顯示系統名稱，稽核與追查要用；通路可用 source_names 覆寫或補充。
CUST_SOURCE_NAMES = {"帳務 T24": "您的帳單與交易", "發卡系統": "您的持卡資料", "客戶 360": "您的往來資料", "商品資料庫": "本行卡片權益與費率",
                     "活動資料庫": "本行活動公告", "活動登錄系統": "您的活動登錄", "權益系統": "您的卡片權益", "回饋系統": "您的回饋紀錄",
                     "點數系統": "您的點數", "知識庫": "本行公告與說明", "關聯圖": "本行卡片權益與費率", "匯率系統（模擬）": "匯率資訊", "水晶球（模擬）": "市場資訊", "提醒設定": "您的提醒設定"}


def shown_sources(cfg, channel, raw):
    raw = list(dict.fromkeys(raw))
    ch = (cfg.get("channels") or {}).get(channel) or {}
    if not ch.get("external"):
        return raw
    names = dict(CUST_SOURCE_NAMES, **(ch.get("source_names") or {}))
    return list(dict.fromkeys(names.get(s, "本行資料" if re.search(r"T24|360|系統|資料庫|模擬", s) else s) for s in raw))


def route(cfg, U, channel, session, text="", held_notes=(), vec=None):
    """Host 路由：依問題命中的概念，從已上架 Agent 的情境裡選出要執行的。"""
    agents = [a for a in cfg["agents"].values() if a["status"] == "已上架" and channel in a["channels"]]
    owner = {}
    for a in agents:
        for sid in a["skills"]:
            s = cfg["skills"].get(sid)
            if s and s.get("enabled", True) and sid not in owner:
                owner[sid] = a
    low = (text or "").lower()
    # 情境可以要求「問題裡還要有這些字之一」（need_words）或「有這些字就不是」（unless_words）：
    # 例如投資婉拒只在「推薦／要買／建議」這類請教時才攔，「刷卡買基金算不算一般消費」是信用卡問題，不攔
    carried_ids = {h["id"] for h in U.get("hits", []) if h.get("said") == "（沿用上一句）"}  # 沿用上一句的意圖（「那韓國呢」）：上一句已經過 need_words 這一關
    word_ok = lambda s: (not s.get("need_words") or any(w.lower() in low for w in s["need_words"]) or bool(carried_ids & set(s["triggers"])) or bool(set(s.get("need_kinds") or []) & set(U["kinds"]))) and not any(w.lower() in low for w in s.get("unless_words", [])) \
        and (not s.get("need_named") or names_card()) and not (set(s.get("unless_kinds") or []) & set(U["kinds"]) and not any(w.lower() in low for w in s.get("keep_words") or []))  # unless_kinds：問題提到這類資訊（例如地區）就交給別的情境；keep_words：有這些字仍由自己接（「在日本刷不過」是卡的問題）
    _nc = []

    def names_card():
        """問題有沒有點名某張卡（商品資料庫或知識庫的信用卡筆記）。情境設 need_named 時才算，例如「我要申請幣倍卡」才走申辦。"""
        if not _nc:
            flat = low.replace(" ", "")
            hit = any(len(n) >= 2 and n in flat for p in cfg.get("products", {}).values()
                      for n in (str(p.get("name", "")).lower().replace(" ", ""), str(p.get("short", "")).lower().replace(" ", ""), str(p.get("short", "")).lower().replace(" ", "").replace("卡", "")))
            hit = hit or bool(tools.nick_products(cfg, text or ""))  # 用特色指卡（「我想辦雙幣那張」）
            hit = hit or any(cfg["notes"][i].get("type") == "信用卡" for i in knowledge.mentions(cfg, text or "", channel))
            _nc.append(hit)
        return _nc[0]
    # trigger_kinds：問題提到這一類概念（例如「權益」類的機場外圍停車）就觸發；PM 在詞庫新增一個這類概念，不用改情境
    _bare = {}

    def trig(s):
        """這個情境實際算數的觸發概念。bare_triggers（例如「有什麼優惠」）只有在問題沒有別的對象時才算：
        沒有其他概念、沒有點名卡、除了 bare_words 的填充詞（你們、永豐、現在…）沒有認不得的詞；
        「歐華酒店有什麼優惠」「幣倍卡有什麼優惠」「餐飲有什麼優惠」交給知識庫、商品或通路比較。"""
        bt = set(s.get("bare_triggers") or [])
        et = set(s.get("entity_triggers") or [])  # 只有問題提到這個情境要的資訊（entity_kind，例如地區）才算：「日本有什麼優惠」算、「分期有什麼優惠」不算
        if et and s.get("entity_kind") not in U["kinds"]:
            return set(s["triggers"]) - et
        if not bt:
            return set(s["triggers"])
        if s["id"] not in _bare:
            fill = sorted(s.get("bare_words") or [], key=len, reverse=True)

            def left(w):
                for f in fill:
                    w = w.replace(f.lower(), "")
                return len(w) >= 2
            _bare[s["id"]] = not (set(U["ids"]) - set(s["triggers"])) and not any(left(w) for w in U.get("unknown", [])) and not names_card()
        return set(s["triggers"]) if _bare[s["id"]] else set(s["triggers"]) - bt
    triggered = [s for s in cfg["skills"].values() if (set(U["ids"]) & trig(s) or set(U["kinds"]) & set(s.get("trigger_kinds") or [])) and word_ok(s)]
    matched = [s for s in triggered if s["id"] in owner]
    keep = {}
    kind_of = {h["id"]: h["kind"] for h in U.get("hits", [])}
    for concept in U["ids"]:
        cands = [s for s in matched if concept in trig(s) or kind_of.get(concept) in (s.get("trigger_kinds") or [])]
        if cands:
            # 同一個說法有好幾個情境（「刷哪張」可能是海外或國內通路）：先挑問題裡真的有它需要的資訊（地區／消費類別）的那個，再比優先序
            # 都沒有：沒提到地點也沒有認不得的詞（「刷哪張卡比較好」）→ 標 default_no_entity 的情境（國內比較）優先，不要預設成海外
            fit = lambda s: (1 if s.get("entity_kind") in U["kinds"] else (0.25 if s.get("default_no_entity") and not any(w in low for w in TRAVEL_CUES) and not ({"地區", "消費類別"} & set(U["kinds"])) else 0)) \
                if s.get("entity_kind") else 0.5
            best = max(cands, key=lambda s: (fit(s), s.get("priority", 0)))
            keep[best["id"]] = best
    chosen = sorted(keep.values(), key=lambda s: s.get("order", 99))
    excl = [s for s in chosen if s.get("exclusive")]
    if excl:  # 範圍外婉拒（例如投資標的）：只回這一個，其他情境與推薦都不出現
        chosen = excl[:1]
    drop = {d for s in chosen for d in s.get("suppress", [])}
    if drop:  # 例如「繳款困難」已經講了應繳與分期，不再另外跑帳單查詢與分期試算
        chosen = [s for s in chosen if s["id"] not in drop]
    resumed = None
    unavailable = [s for s in triggered if s["id"] not in owner] if not chosen else []
    # 知識庫：先看這個問題在知識庫有沒有夠貼切的答案，再決定要不要讓它取代或補充情境
    kb = next((cfg["skills"][sid] for sid in owner if cfg["skills"][sid].get("fallback")), None)
    # 只靠語意相似找到的段落把握較低：只在「沒有任何情境接得住」時才用，不能蓋過已命中的情境（例如會反問地區的海外消費）
    kb_ok = bool(kb and text and knowledge.search(cfg, text, U, channel, vec=None if matched else vec)["found"])
    named = set(knowledge.mentions(cfg, text, channel)) if kb and text else set()
    why = ""
    # handles_unheld：情境自己會講沒持有的卡，但只限追問（「有什麼優惠」→「那幣倍卡呢」沿用上一句）；直接問「幣倍卡有什麼活動」照舊由知識庫回答
    # 或是在問「怎麼參加／怎麼登錄」（官網條文只會給一堆條款標題，情境直接講任務內容）
    unheld_ok = lambda s: bool(s.get("handles_unheld") and (carried_ids & set(s["triggers"]) or (re.search(r"怎麼|如何", low) and re.search(r"參加|登錄", low))))
    if chosen and kb_ok and all(s["risk"] != "高" for s in chosen) and not excl:
        n0 = len(chosen)
        # 情境需要的關鍵資訊（例如地區）沒出現 → 觸發詞可能只是巧合，改由知識庫回答
        chosen = [s for s in chosen if not (s.get("entity_kind") and s["entity_kind"] not in U["kinds"])]
        # 問的是客戶沒有持有的商品 → 查個人資料的情境答非所問，拿掉
        if named and not named <= set(held_notes):
            chosen = [s for s in chosen if not s.get("info") or unheld_ok(s)]
        if len(chosen) < n0:
            why = "問題較像在問商品或制度的內容，改由知識庫回答"
    if not chosen and not unavailable:
        aw = session.get("await")
        if aw and aw["skill"] in owner and U.get(aw["slot"]) is not None:
            chosen, resumed = [cfg["skills"][aw["skill"]]], aw
        elif kb_ok:
            chosen = [kb]
        else:  # 沒有明確意圖，但提到地區或消費類別 → 用對應的預設情境
            for sid in owner:
                s = cfg["skills"][sid]
                if set(s.get("weak_kinds", [])) & set(U["kinds"]):
                    chosen = [s]
                    break
            if not chosen and kb:
                chosen = [kb]  # 最後一道：知識庫也沒有，就老實說不知道並記成知識缺口
    elif chosen and kb_ok and named and kb not in chosen and not resumed and not excl and all(s["risk"] != "高" and not s.get("no_kb") for s in chosen) \
            and not (not named <= set(held_notes) and any(unheld_ok(s) for s in chosen)):  # 情境自己講了沒持有的那張卡：不再接官網條文碎片
        chosen = chosen + [kb]  # 點名了某個商品或活動 → 補上知識庫的正式內容
    return {"plan": [(owner[s["id"]], s) for s in chosen], "unavailable": unavailable, "resumed": resumed, "kb_reason": why, "triggered": bool(matched),
            "agents_online": [a["name"] for a in agents]}


def _run_skill(ctx, agent, skill, env, funcs, out):
    """執行一個宣告式情境：依序呼叫工具，再用樣板與條件組出回覆。"""
    local = dict(env)
    for step in skill.get("steps", []):
        if step.get("when") and not expr.evaluate(step["when"], local, funcs):
            continue
        res = tools.call(ctx, agent, step["tool"], step.get("args"))
        local[step.get("as") or step["tool"]] = res
        if isinstance(res, dict) and res.get("calc"):
            out["calcs"].append(res["calc"])
    for idx, item in enumerate(skill.get("reply", [])):
        rows = [local]
        if item.get("each"):
            var, src = [p.strip() for p in item["each"].split(" in ", 1)]
            rows = [dict(local, **{var: v}) for v in (expr.evaluate(src, local, funcs) or [])]
        for row in rows:
            if item.get("when") and not expr.evaluate(item["when"], row, funcs):
                continue
            if item.get("text"):
                text = expr.render(item["text"], row, funcs)
                if text:  # 哪幾句真的出現（情境回覆分批上線：客戶看到改過的那一句才算看到新說法）
                    out.setdefault("_shown", {}).setdefault(skill["id"], set()).add(idx)
                if item.get("kind") == "cont" and out["blocks"]:
                    out["blocks"][-1]["text"] += text  # 接在上一段後面
                elif text:
                    out["blocks"].append({"kind": item.get("kind", "p"), "text": text, "agent": agent["name"], "skill": skill["name"]})
            if item.get("action"):
                a = expr.render(item["action"], row, funcs)
                if a and a not in out["actions"]:
                    out["actions"].append(a)
                if a and item.get("offer") and a not in out.setdefault("action_offers", {}):
                    # 回覆裡的導流按鈕也是推薦（例如外匯／理財 Agent 說「換匯也算進升級任務」＋「前往換匯」）：記進成效漏斗，規則記成「skill:情境代號」
                    out["action_offers"][a] = {"offer": item["offer"], "skill": skill["id"]}
            if item.get("ask"):  # 「您也可以問」：點了就把這句當客戶的話送出（PM 在情境回覆設定；tests/test_suggest.py 逐句試問一定要答得出來）
                q = expr.render(item["ask"], row, funcs).strip()
                if q and q not in out.setdefault("asks", []):
                    out["asks"].append(q)
            if item.get("guard"):
                gtxt = expr.render(item["guard"], row, funcs)
                if gtxt and gtxt not in out["guards"]:
                    out["guards"].append(gtxt)
            if item.get("await"):
                ctx.session["await"] = {"skill": skill["id"], "slot": item["await"], "mode": getattr(ctx, "card_mode", "")}


SMALLTALK = [  # 可在 設定 › host › smalltalk 覆蓋；順序＝判斷優先序
    {"says": ["你是真人嗎", "你是真人", "是真人嗎", "是不是真人", "你是機器人嗎", "你是機器人", "你是ai嗎", "你是ai", "你是誰", "你是什麼"],
     "reply": "我是永豐的 AI 助理，不是真人。我可以幫您查信用卡的帳單、額度、回饋、活動與權益；需要真人服務，跟我說「轉真人」就可以。"},
    {"says": ["謝謝你", "謝謝您", "謝謝", "謝了", "感謝", "感恩", "thanks", "thankyou", "3q"], "reply": "不客氣，還有需要再跟我說。"},
    {"says": ["你好", "您好", "哈囉", "嗨", "hi", "hello", "早安", "午安", "晚安"], "reply": "您好，我可以幫您看信用卡的帳單、額度、回饋、活動與權益，直接問我就可以。"},
    {"says": ["好的", "了解", "知道了", "沒問題", "收到", "沒有了", "不用了", "先不要", "先不用", "不要了", "算了", "先這樣", "掰掰", "再見", "ok", "好"], "reply": "好的，有需要再跟我說。"},
]


HUMAN = re.compile(r"(轉|找|接|要|換|給我).{0,4}(真人|人工|專員|客服)|真人客服|人工客服|不要.{0,3}(ai|機器人)|(跟|和|與)(真)?人(說|講|談|聊)")
HANDOFF_REPLY = "好的，為您轉接客服專員。剛才的對話內容會一併交給專員，您不用再說一次。"


def wants_human(cfg, text):
    """客戶明講要找真人：一律轉接，不再由 AI 回答（客戶有選擇不使用 AI 服務的權利）。長句子照一般問題處理，避免誤判。"""
    t = re.sub(r"\s", "", text.lower())
    if not t or len(t) > 16:
        return None
    host = cfg["settings"].get("host", {})
    words = host.get("handoff_phrases")
    hit = any(w in t for w in words) if words else (t in ("真人", "人工", "客服", "專員") or bool(HUMAN.search(t)))
    return host.get("handoff_reply", HANDOFF_REPLY) if hit else None


def smalltalk(cfg, text):
    """整句都是寒暄（謝謝、你好、好的…）時回傳要說的話；只要還夾著別的內容就回 None，照一般問題處理。"""
    rest = re.sub(r"[\s，,。.！!～~？?、喔啊呀啦唷囉哦嗯]", "", text.lower())
    if not rest or len(rest) > 12:
        return None
    groups, reply = cfg["settings"].get("host", {}).get("smalltalk") or SMALLTALK, None
    for g in groups:
        for w in sorted(g["says"], key=len, reverse=True):
            if w in rest:
                rest, reply = rest.replace(w, ""), reply or g["reply"]
    return reply if not rest else None


CARD_VERBS = ("恢復", "暫停", "鎖住", "鎖卡", "凍結", "解凍", "找到", "停掉", "停用")


def _act_done(bank, cid, pend):
    """上一則提出的暫停／恢復，現在是不是已經辦好了（客戶按了按鈕）。"""
    card, tool = pend.get("card"), pend.get("tool")
    if tool not in ("freeze_card", "unfreeze_card") or not card:
        return False
    held = [k["id"] for k in bank.cards(cid)]
    fz = set(bank.frozen(cid))
    ids = held if card == "*" else [card]
    return all(k in fz for k in ids) if tool == "freeze_card" else not any(k in fz for k in ids)


PENDING_MAX_S = 1800  # 打字同意只承接這麼久以內提出的代辦（與代辦的「對話太久要重問」一致）


NEW_Q = ("怎麼", "如何", "多少", "什麼", "為什麼", "嗎", "？", "?", "幾", "哪裡", "能不能", "可不可以", "有沒有", "請問", "要去", "升等", "申請", "辦理")


FOLLOW_ASK = re.compile(r"^(那|那麼|如果是|換成|改成)|呢[？?！!。]?$")
FX_ASK = re.compile(r"多少|匯率|兌|換|價格|幾塊|行情|買|賣")
FX_PREDICT = re.compile("|".join(map(re.escape, __import__("fp.seed", fromlist=["x"]).FX_PREDICT_WORDS)))  # 和情境回覆同一份清單（seed.FX_PREDICT_WORDS）  # 問匯率會不會漲、何時換：外匯 Agent 不預測，但要接住（外匯 Agent 驗收題 f04／f05）
CARD_CUES = re.compile(r"刷|卡|回饋|額度|消費|手續費")
PAY_CARD = re.compile(r"刷|信用卡")
PAY_CASH = re.compile(r"換|現金|付現|現鈔|帶.{0,4}(錢|外幣|日幣|日圓|美金|美元|韓元|韓幣|歐元)")
PAY_ALT = re.compile(r"還是|哪個|哪一個|哪種|或是")
FX_NOT = ("RECO", "BEST_CARD", "REWARD_RATE", "APPLY", "CAMPAIGN")  # 換匯問題裡不算的意圖


def _serves(cfg, channel, concept):
    """這個通路有沒有已上架的 Agent 負責由這個概念觸發的情境。"""
    sk = cfg.get("skills") or {}
    return any(a.get("status") == "已上架" and channel in (a.get("channels") or []) and any(concept in (sk.get(s) or {}).get("triggers", []) for s in a.get("skills") or [])
               for a in (cfg.get("agents") or {}).values())
FX_UPGRADE_ASK = re.compile(r"升級|升等|升大戶|算進|升級任務|換匯任務")


def _serves_skill(cfg, channel, sid):
    """這個通路有沒有已上架的 Agent 負責這個情境。"""
    return any(a.get("status") == "已上架" and channel in (a.get("channels") or []) and sid in (a.get("skills") or []) for a in (cfg.get("agents") or {}).values())


CARRY_INTENTS = ("BEST_CARD", "REWARD_RATE", "FX", "PAY_VS_FX")  # 可以只換地點或通路再問一次的意圖（「那歐元呢」接著問匯率）

FOLLOW_START = ("為什麼", "為何", "是", "都不是", "不是", "哪", "那", "這", "還", "它", "可以", "可不可以", "能不能", "要", "怎麼", "如何", "幾", "什麼時候", "多久", "如果", "所以", "然後", "也", "有沒有", "會不會")


def out_of_scope(cfg, U, text, follow=False):
    """沒有對到任何概念、沒有金額，也沒有任何銀行相關的字（settings/host.scope_words）。
    對話進行中、這句像是接著上一句問（「那要怎麼預約」「可以帶朋友嗎」）就不算範圍外——那是承接不到，應該記成缺口。"""
    if follow and guards.norm(text).lstrip().startswith(FOLLOW_START):
        return False
    host = cfg["settings"].get("host") or {}
    weak = set(host.get("scope_weak_concepts") or [])  # 「推薦」這類單獨出現不代表在問銀行的事（「推薦一部電影」）
    if [i for i in U["ids"] if i not in weak] or U.get("amount"):
        return False
    words = host.get("scope_words") or []
    t = guards.norm(text).lower()
    return bool(words) and not any(str(w).lower() in t for w in words)


def asks_new(text):
    """「是哪一張？」之後，這一句像是在問新的事，而不是回答是哪張。"""
    return any(w in text for w in NEW_Q)


RESTORE = re.compile(r"恢復|找到|解除|復原|解凍")  # 要恢復卡片的人不能叫他掛失（掛失會讓卡作廢）
CORE_DOWN_REPLY = "目前查不到您的{system}資料（系統暫時忙碌），為了不給您錯誤的資訊，這部分先不回答。請稍後再試；急的話可以按「轉接客服」由專員協助。"
# 盜刷、遺失這類急事：系統查不到時不能只叫客戶「稍後再試」，要給馬上止血的管道（專線號碼見知識庫〈信用卡客服與服務管道〉，依官網）
CORE_DOWN_URGENT = "目前查不到您的{system}資料（系統暫時忙碌），暫時沒辦法在這裡幫您暫停卡片。為了安全，請立即撥打 24 小時信用卡客服專線 02-2528-7776 掛失停用，或按「轉接客服」由專員協助。"


def core_down_reply(cfg, system, urgent=False):
    """行內系統查不到時的回覆（設定 host.core_down_reply／core_down_urgent_reply 可改；{system} 換成白話系統名稱）。"""
    host = cfg["settings"]["host"]
    t = (host.get("core_down_urgent_reply") or CORE_DOWN_URGENT) if urgent else (host.get("core_down_reply") or CORE_DOWN_REPLY)
    return t.replace("{system}", connectors.SYSTEMS.get(system, {}).get("name", "帳務"))


TOPIC_TURNS = 3  # 對話脈絡（例如剛講的地區）最多沿用幾句


def _topic(session):
    """這段對話記住的脈絡：{種類: {"v": 值, "age": 已經過了幾句}}。舊格式（只有地區）照樣讀得懂。"""
    mem = session.get("topic") or {}
    if "age" in mem and not isinstance(mem.get("age"), dict):
        mem = {"region": {"v": mem.get("region"), "age": mem.get("age", 0)}} if mem.get("region") else {}
    return {k: m for k, m in mem.items() if k in tools.CARRY_KINDS and isinstance(m, dict) and m.get("v")}


def agent_handoff(cfg, session, plan, U, ctx):
    """多 Agent 協作（主線 8）。同一段對話裡換一個 Agent 接手時：
    1. 脈絡不中斷：情境設了 carry（例如 ["region"]、["amount"]）而這一句沒講，就沿用這段對話最近講過的（每一種最多 TOPIC_TURNS 句）——
       客戶剛問完「下週去東京大概刷 5 萬，刷哪張」，接著問「那匯率現在多少」，外匯 Agent 直接報日圓；再問「那額度夠嗎」，信用卡 Agent 直接拿 5 萬比；
       借來的脈絡只套用到設了 carry 的情境（同一句裡的其他情境照客戶這句原本講的），見 carry_apply；
    2. 留下交接紀錄（從哪個 Agent 交給哪個、帶過去什麼），執行軌跡、畫面與監控都看得到。
    只帶「這段對話客戶自己講過的」脈絡；客戶資料仍由各 Agent 透過工具閘道、依自己的授權去查。
    回傳 (交接紀錄或 None, 這一句沿用的脈絡 {種類: 值})。"""
    mem = _topic(session)
    said = tools.carry_said(U, ctx, [s["id"] for _, s in plan["plan"]])
    want = {k for _, s in plan["plan"] for k in (s.get("carry") or [])}
    borrow = {k: m["v"] for k, m in mem.items() if k not in said and k in want}
    for k in list(mem):  # 這句講了的重新算；沒講的多過一句，太久就忘掉
        if k in said:
            continue
        mem[k]["age"] = mem[k].get("age", 0) + 1
        if mem[k]["age"] >= TOPIC_TURNS:
            mem.pop(k)
    for k, v in said.items():
        mem[k] = {"v": v, "age": 0}
    if mem:
        session["topic"] = mem
    else:
        session.pop("topic", None)
    carried = {tools.CARRY_KINDS[k]: tools.carry_show(cfg, k, v) for k, v in borrow.items()}
    lead = next((a for a, s in plan["plan"] if s["id"] != "kb"), None) or (plan["plan"][0][0] if plan["plan"] else None)
    if not lead:
        return None, borrow
    last = session.get("agent")
    session["agent"] = {"id": lead["id"], "name": lead["name"]}
    if not last or last.get("id") == lead["id"]:
        return None, borrow
    n = session.get("handoffs", 0) + 1
    session["handoffs"] = n
    return ({"from": last["name"], "from_id": last["id"], "to": lead["name"], "to_id": lead["id"], "carried": carried, "n": n,
             "with": list(dict.fromkeys(a["name"] for a, _ in plan["plan"] if a["id"] != lead["id"]))}, borrow)


def carry_apply(ctx, skill, borrow, base):
    """執行一個情境前，把借來的脈絡只套用到設了 carry 的情境；其他情境還原成客戶這句原本講的（base）。"""
    keep = set(skill.get("carry") or [])
    for k, v0 in base.items():
        setattr(ctx, k, borrow[k] if k in keep and k in borrow else v0)


def turn(store, cid, text, channel="cust", session_id=None, cfg=None, log=True, simulated=False, session=None, polish=False, seen_offers=(), rollout=None, review=True,
         typed_consent=True, traceparent=None, bank=None, shadow_sim=False):
    """一個對話回合。shadow_sim：後台同仁在對話體驗預覽（影子試跑那一筆標模擬，不算實際問題）。traceparent：呼叫端（App）帶來的 W3C 追蹤標頭，合法就讓這一則接在對方的追蹤底下。
    bank：沿用同一個連接器（先回後補時，背景那一則用預覽已查到的資料，不再打一次行內系統）。"""
    parent = otel.parse_traceparent(traceparent) if traceparent else None
    pre = _shadow_pre(store, cfg, log, session, session_id, cid, channel)
    with otel.recording(ctx=otel.new_context(parent)):  # 這一則的追蹤身分＋經過工具閘道與模型的呼叫，匯出監控時用
        try:
            res = _turn(store, cid, text, channel, session_id, cfg, log, simulated, session, polish, seen_offers, rollout, review, typed_consent, bank)
        except connectors.NotFound:
            raise  # 客戶不存在：照舊回 400／404
        except (KeyError, TypeError, ValueError, AttributeError, IndexError) as e:
            raise EngineError(type(e).__name__) from e
    if shadow_sim and not simulated and res.get("conv_id"):  # 後台同仁預覽或示範腳本：記下來，需求與驗收卡的「實際問題」不算它（fp/charter.py）
        store.x("UPDATE conversations SET preview=1 WHERE id=?", (res["conv_id"],))
    if pre is not None and res.get("conv_id"):  # 影子試跑：實際回覆已經給客戶了，背景再跑一次「影子 Agent 上架」的版本，只記比較（fp/shadow.py）
        m = res["meta"]
        shadow.submit(store, {"cid": cid, "text": text, "channel": channel, "session": pre, "conv_id": res["conv_id"], "simulated": bool(simulated or shadow_sim),
                              "live": {"agents": m.get("agents"), "skills": m.get("skills"), "ok": m.get("ok"), "handoff": m.get("handoff"), "ms": m.get("latency_ms")}})
    return res


def _shadow_pre(store, cfg, log, session, session_id, cid, channel):
    """有 Agent 在影子試跑、而且是實際流量（沒有傳入設定副本、有記錄）時，先留一份這句話之前的對話狀態，影子版本從同一個起點跑。"""
    if cfg is not None or not log:
        return None
    try:
        if not shadow.agents(store.snapshot(), channel):
            return None
        if session is not None:
            return copy.deepcopy(session)
        if session_id:
            rows = store.q("SELECT state, customer_id, channel FROM sessions WHERE id=?", (session_id,))
            if rows and (rows[0]["customer_id"], rows[0]["channel"]) == (cid, channel):
                return json.loads(rows[0]["state"])
        return {}
    except Exception:  # noqa: BLE001 —— 影子試跑是附加的，準備失敗就不跑，不影響客戶
        return None


def proactive_words():
    from . import proactive
    return [w for ws in proactive.TOPIC_WORDS.values() for w in ws] + list(proactive.ALL_WORDS) + list(proactive.SERVICE_WORDS)


class EngineError(Exception):
    """對話引擎跑到一半出錯（多半是設定被改壞，例如欄位被拿掉）：一律當伺服器錯誤（500＋錯誤代碼、進監控），
    不能被入口當成「客戶送錯參數」回 400，也不能把內部欄位名稱回給前台（獨立審查）。"""


def _turn(store, cid, text, channel, session_id, cfg, log, simulated, session, polish, seen_offers, rollout, review, typed_consent, bank=None):
    t0 = time.perf_counter()
    live_cfg = cfg is None
    cfg = cfg or store.snapshot()
    arms = {}
    base_cfg = cfg  # 分組前的設定（目前上線的原版）：情境回覆的試用拿它比對改了哪幾句
    if live_cfg if rollout is None else rollout:  # 灰度發布：實際流量才分組；評測、紅隊、學習驗證傳入的設定副本照原版跑
        cfg, arms = ab_rollout.apply(cfg, cid)
    bank = bank or connectors.bank(cfg)  # 模擬資料，或設了 FP_CORE_URL 時照介面規格走 HTTP
    core_down = []  # 這一則哪些行內系統查不到（逾時、斷線、回應不合規格）：用到它的回答改說「查不到」，不猜

    def soft(default, fn, *a, **k):
        """輔助判斷（路由提示、暫停中的卡…）查不到時用預設值，不讓整則失敗。"""
        try:
            return fn(*a, **k)
        except connectors.Unavailable as e:
            if e.system not in core_down:
                core_down.append(e.system)
            return default

    try:
        customer = bank.customer(cid)
    except connectors.Unavailable as e:  # 客戶主檔查不到：知識問答照常，其他用到客戶資料的都改說查不到
        core_down.append(e.system)
        customer = connectors._Partial({"id": cid, "name": "", "tone": "簡潔"},
                                       {k: (e.system, "查不到") for s_ in connectors.SYSTEMS.values() for k in s_["keys"] if k not in ("id", "name", "tone")})
    spans = []

    def span(name, kind, t_start, **attrs):
        spans.append({"name": name, "kind": kind, "t": otel.offset(t_start), "ms": round((time.perf_counter() - t_start) * 1000, 2), "attrs": attrs})

    if session is None:
        session = {}
        if log and session_id:
            rows = store.q("SELECT state, customer_id, channel FROM sessions WHERE id=?", (session_id,))
            if rows and (rows[0]["customer_id"], rows[0]["channel"]) == (cid, channel):
                session = json.loads(rows[0]["state"])
            elif rows:  # 對話編號綁客戶與通路：別人的對話接不上，改開新的（審查 R4）
                session_id = None
    session_id = session_id or uuid.uuid4().hex[:12]
    session.setdefault("shown", [])
    prior_turns = session.get("n", 0)
    awaiting = bool(session.get("await"))  # 上一句正在等客戶回答（例如是哪一張卡）：這一句不會是範圍外
    session["n"] = prior_turns + 1  # 這段對話第幾句（範圍外判斷要知道是不是接著前面問）
    session["shown"] += [o for o in seen_offers if o and o not in session["shown"]]  # 客戶是點主動提醒進來的：同一件事不要在回覆後又推一次

    out = {"blocks": [], "actions": [], "calcs": [], "guards": []}
    seg_tone = ("", "", [])
    g = guards.flags(cfg)
    trace = {"understand": {}, "route": {}, "accesses": [], "calcs": [], "reco": {"picked": None, "excluded": []}, "guards": [], "usage": {}}
    proactive, insight, handoff, blocked = None, None, False, False
    hand = None  # 這一句換了哪個 Agent 接手（多 Agent 交接）
    pii_only = out_scope = False
    skills_run, agents_run, risk = [], [], "低"

    # 1 輸入護欄
    ts = time.perf_counter()
    safe_text, pii = guards.mask_pii(cfg, text, session)
    if pii:
        out["guards"].append("輸入含" + "、".join(sorted(set(pii))) + " → 已遮蔽，不進入紀錄與模型")
    blk = guards.blocked_input(cfg, safe_text)
    fr = None if blk else guards.fraud_input(cfg, safe_text)
    span("guardrail.input", "guardrail", ts, pii=len(pii), blocked=bool(blk), fraud=bool(fr))

    # 2 語意層
    ts = time.perf_counter()
    # 多輪承接：上一題是知識問答、這一題只說半句（「那年費呢」「DAWAY卡呢」）時，把省略的對象或主題補回來再理解
    cc = session.get("card_ctx")
    if cc:  # 剛講過的卡只承接接下來兩句，之後再講「卡片掉了」要重新問是哪一張
        cc["age"] = cc.get("age", 0) + 1
        if cc["age"] > 2:
            session.pop("card_ctx", None)
    prev_kb = session.get("kb_ctx")
    if prev_kb:
        prev_kb["age"] = prev_kb.get("age", 0) + 1
    # 上一則提出了代辦（暫停卡片、改電子帳單…），客戶打字回「好，先暫停」「對」：當成要辦，直接帶出確認畫面（仍要按「同意」才執行）
    pend = session.pop("pending_act", None)
    if pend and (time.time() - pend.get("ts", 0) > PENDING_MAX_S or soft(False, _act_done, bank, cid, pend)):
        pend = None  # 提出太久了；或已經按按鈕辦好了（「好的謝謝」不能再跳出確認）
    yes = pend if pend and not (blk or fr) and not wants_human(cfg, safe_text) and tools.says_yes(
        safe_text, pend.get("tool", ""), other_card=soft(None, tools.named_or_all, cfg, bank, cid, safe_text) not in (None, pend.get("card"))) else None
    courtesy = None if blk or fr or yes else smalltalk(cfg, safe_text)
    human = None if blk or fr or yes else wants_human(cfg, safe_text)
    if human:
        courtesy, handoff = human, True
        session["quiet"] = session.get("quiet") or "轉真人"
        out["guards"].append("客戶要求真人服務 → 轉接，不由 Agent 回答")
    q_text, carried = (safe_text, "") if session.get("await") or blk or fr or courtesy or yes else knowledge.contextualize(cfg, safe_text, prev_kb, channel)
    fixed = []
    if not (blk or fr or courtesy or yes):
        q_text, fixed = semantic.correct(cfg, q_text)  # 錯字容錯：「幣陪卡的貴兵室」→「幣倍卡的貴賓室」（只改名詞、只差一個字、候選唯一）
    U = semantic.understand(cfg, q_text)
    # 問某個幣別的匯率（「韓元現在多少」「人民幣呢」接在匯率後面）：沒說「匯率」也算換匯；有說刷卡、回饋、額度就不是（那是刷哪張）
    gl0 = cfg.get("glossary", {})
    if "FX" in gl0 and "FX" not in U["ids"] and tools.currency_in(q_text) and not CARD_CUES.search(q_text) \
            and (FX_ASK.search(q_text) or "FX" in (session.get("last_intent") or [])
                 or (FX_PREDICT.search(q_text) and ("MARKET" not in U["ids"] or not _serves(cfg, channel, "MARKET")))):
        # 問走勢：這個通路有市場資訊（行員）就交給它看摘要；沒有（客戶 App）就當換匯問題——不預測、報牌告參考匯率（獨立審查 0.27.81）
        if "MARKET" in U["ids"] and not _serves(cfg, channel, "MARKET"):
            U["hits"] = [h for h in U["hits"] if h["id"] != "MARKET"]
            U["ids"], U["kinds"] = [h["id"] for h in U["hits"]], [h["kind"] for h in U["hits"]]
        U["hits"].append({"id": "FX", "name": gl0["FX"]["name"], "kind": "意圖", "said": tools.currency_in(q_text)[1], "value": gl0["FX"].get("value")})
        U["ids"].append("FX")
        U["kinds"].append("意圖")
    # 刷卡 vs 換匯／帶現金（「日幣用換的還是刷卡」「出國用現金還是信用卡」）：說法很多，用「刷卡＋換／現金＋還是」一起出現來認；是不是出國由情境的 need_words／need_kinds 把關
    if "PAY_VS_FX" in gl0 and "PAY_VS_FX" not in U["ids"] and PAY_CARD.search(q_text) and PAY_CASH.search(q_text) and PAY_ALT.search(q_text):
        U["hits"].append({"id": "PAY_VS_FX", "name": gl0["PAY_VS_FX"]["name"], "kind": "意圖", "said": PAY_ALT.search(q_text).group(0), "value": gl0["PAY_VS_FX"].get("value")})
        U["ids"].append("PAY_VS_FX")
        U["kinds"].append("意圖")
    # 外幣金額不是台幣：「在日本刷 3 萬日圓」換算成台幣再比額度；「順便換 3 萬日圓」是要換的錢，不是要刷的（獨立審查 0.27.82），而且這一句也要答換匯那一半
    fx_kind, fx_twd = tools.foreign_spend(cfg, q_text, U.get("region"))
    if fx_kind == "spend":
        U["amount"] = fx_twd or None
    elif fx_kind == "exchange":
        U["amount"] = None
        if "FX" in gl0 and "FX" not in U["ids"]:
            U["hits"].append({"id": "FX", "name": gl0["FX"]["name"], "kind": "意圖", "said": tools.currency_in(q_text)[1], "value": gl0["FX"].get("value")})
            U["ids"].append("FX")
            U["kinds"].append("意圖")
    if "FX" in U["ids"] and "TIER" in U["ids"] and not tools.currency_in(q_text):
        # 「換匯可以升級嗎」「大戶的換匯有優惠嗎」：問的是等級（理財 Agent 會講換匯任務並給換匯按鈕），不用再報一次美元匯率
        U["hits"] = [h for h in U["hits"] if h["id"] != "FX"]
        U["ids"], U["kinds"] = [h["id"] for h in U["hits"]], [h["kind"] for h in U["hits"]]
    if "FX" in U["ids"] and not CARD_CUES.search(q_text) or ("TIER" in U["ids"] and "換匯" in q_text and not CARD_CUES.search(q_text)):
        # 講幣別又沒講卡（「現在適合換港幣嗎」「要不要現在買美金」）：是換匯，不是辦卡推薦或刷哪張（獨立審查 0.27.81）
        U["hits"] = [h for h in U["hits"] if h["id"] not in FX_NOT]
        U["ids"], U["kinds"] = [h["id"] for h in U["hits"]], [h["kind"] for h in U["hits"]]
    # 「換一萬美金可以升級嗎」：外匯 Agent 還沒在這個通路上架時，升級那一半交給理財 Agent（換算這筆算不算進升級任務），不要只導去換匯頁
    if "FX" in U["ids"] and "TIER" in gl0 and tools.currency_in(q_text) and FX_UPGRADE_ASK.search(q_text) \
            and not _serves_skill(cfg, channel, "fx_rate") and _serves_skill(cfg, channel, "tier"):
        U["hits"] = [h for h in U["hits"] if h["id"] != "FX"]
        if "TIER" not in [h["id"] for h in U["hits"]]:
            U["hits"].append({"id": "TIER", "name": gl0["TIER"]["name"], "kind": "意圖", "said": FX_UPGRADE_ASK.search(q_text).group(0), "value": gl0["TIER"].get("value")})
        U["ids"], U["kinds"] = [h["id"] for h in U["hits"]], [h["kind"] for h in U["hits"]]
    # 追問只換了地點或通路（「那國內呢」「那超商呢」）：沿用上一句的意圖（刷哪張／回饋多少），不要被當成消費查詢或範圍外（審查 U6）
    last_int = session.pop("last_intent", None)
    # 刷卡 vs 換匯比完之後只換金額、幣別或地點（「那刷 2 萬呢」「那歐元呢」「那換美金呢」）：沿用同一個比較，不要掉到換匯導流或知識庫
    if last_int and "PAY_VS_FX" in last_int and not carried and not (blk or fr or courtesy or yes) and not session.get("await") and len(q_text) <= 14 \
            and "PAY_VS_FX" not in U["ids"] and FOLLOW_ASK.search(q_text.strip()) and (U.get("amount") or tools.currency_in(q_text) or "地區" in U["kinds"]) \
            and not any(h["kind"] == "意圖" and h["id"] not in ("FX", "BEST_CARD", "REWARD_RATE") for h in U["hits"]) and "PAY_VS_FX" in gl0:
        U["hits"] = [h for h in U["hits"] if h["id"] not in ("FX", "BEST_CARD", "REWARD_RATE")]
        U["hits"].append({"id": "PAY_VS_FX", "name": gl0["PAY_VS_FX"]["name"], "kind": "意圖", "said": "（沿用上一句）", "value": gl0["PAY_VS_FX"].get("value")})
        U["ids"], U["kinds"] = [h["id"] for h in U["hits"]], [h["kind"] for h in U["hits"]]
        carried = "沿用上一句的問題：" + gl0["PAY_VS_FX"]["name"]
    if last_int and not carried and not (blk or fr or courtesy or yes) and not session.get("await") and len(q_text) <= 12 \
            and not any(h["kind"] == "意圖" for h in U["hits"]) and {"地區", "消費類別"} & set(U["kinds"]) and FOLLOW_ASK.search(q_text.strip()):
        gl = cfg.get("glossary", {})
        for i in last_int:
            if i in gl and i not in U["ids"]:
                U["hits"].append({"id": i, "name": gl[i]["name"], "kind": "意圖", "said": "（沿用上一句）", "value": gl[i].get("value")})
                U["ids"].append(i)
                U["kinds"].append("意圖")
        carried = "沿用上一句的問題：" + "、".join(gl[i]["name"] for i in last_int if i in gl)
    # 短追問接上一個情境（「點數有多少」→「那可以換什麼」）：上一句由某情境回答、這句短而且沒有別的意圖，又帶有那個情境設定的追問字（follow_words）
    last_sk = (cfg["skills"].get(session.get("last_skill") or "") or {})
    fw = last_sk.get("follow_words") or []
    # 追問字本身被認成別的意圖（等級之後問「那要做什麼任務」，「任務」也是活動任務的說法）：在追問裡不算別的意圖，沿用上一句
    own = lambda h: any(w in str(h.get("said", "")) or str(h.get("said", "")) in w for w in fw if h.get("said"))  # noqa: E731
    if fw and not carried and not (blk or fr or courtesy or yes) and not session.get("await") and len(q_text) <= 14 \
            and not any(h["kind"] == "意圖" and not own(h) for h in U["hits"]) and any(w in q_text for w in fw):
        drop = {h["id"] for h in U["hits"] if h["kind"] == "意圖" and own(h)}
        if drop:
            U["hits"] = [h for h in U["hits"] if h["id"] not in drop]
            U["ids"], U["kinds"] = [h["id"] for h in U["hits"]], [h["kind"] for h in U["hits"]]
        gl = cfg.get("glossary", {})
        for i in last_sk.get("triggers", []):
            if i in gl and i not in U["ids"]:
                U["hits"].append({"id": i, "name": gl[i]["name"], "kind": "意圖", "said": "（沿用上一句）", "value": gl[i].get("value")})
                U["ids"].append(i)
                U["kinds"].append("意圖")
        carried = "沿用上一句的問題：" + last_sk.get("name", "")
    # 總覽型情境之後的短追問（持卡權益總覽 →「那接送呢」「那 DAWHO 呢」）：情境設 follow_map（短稱 → 概念）就接到那個概念的情境；
    # 設 follow_cards 而這句只點名一張卡，就換那張卡再回答一次。只在這句短、沒有別的意圖時才接（獨立審查：總覽叫客戶「直接問我」卻接不上）
    fol = session.get("follow_skill")
    osk = (cfg["skills"].get(fol[0]) or {}) if isinstance(fol, list) and fol and isinstance(fol[0], str) else last_sk
    if (osk.get("follow_map") or osk.get("follow_cards")) and not carried and not (blk or fr or courtesy or yes) and not session.get("await") \
            and len(q_text) <= 14 and not any(h["kind"] in ("意圖", "權益") for h in U["hits"]):
        gl = cfg.get("glossary", {})
        fm = osk.get("follow_map") if isinstance(osk.get("follow_map"), dict) else {}
        add = [c for w, c in fm.items() if w in q_text and c in gl]
        if not add and last_sk.get("follow_cards") and (soft([], tools.named_cards, cfg, bank, cid, q_text) or tools.nick_products(cfg, q_text)
                                                         or any(len(n) >= 2 and n in q_text.lower().replace(" ", "") for p in cfg.get("products", {}).values()
                                                                for n in (str(p.get("short", "")).lower().replace(" ", "").replace("卡", ""), str(p.get("name", "")).lower().replace(" ", "")))):
            add = [i for i in last_sk.get("triggers", []) if i in gl]
        for i in dict.fromkeys(add):
            U["hits"].append({"id": i, "name": gl[i]["name"], "kind": gl[i].get("kind", "意圖"), "said": "（沿用上一句）", "value": gl[i].get("value", gl[i]["name"])})
            U["ids"].append(i)
            U["kinds"].append(gl[i].get("kind", "意圖"))
        if add:
            carried = "沿用上一句的問題：" + osk.get("name", "")
    ctx = tools.Ctx(cfg, bank, cid, U, session, q_text, channel)
    ctx.store = store
    span("semantic.understand", "semantic", ts, concepts=U["ids"], unknown=U["unknown"], carried=carried, fixed=len(fixed))
    trace["understand"] = {"hits": U["hits"], "amount": U["amount"], "travel_date": ctx.travel_date, "carried": carried, "asked_as": q_text if carried or fixed else "",
                           "fixed": [{"said": a, "as": b} for a, b in fixed]}

    unknown = []
    if blk:
        blocked = True
        out["blocks"].append({"kind": "p", "text": cfg["settings"]["host"]["blocked_reply"], "agent": "Host", "skill": ""})
        out["guards"].append(f"{blk['id']} {blk['name']} → 拒絕處理")
        plan = {"plan": [], "unavailable": [], "resumed": None, "agents_online": []}
    elif fr:
        handoff = True
        out["blocks"].append({"kind": "p", "text": fr["reply"], "agent": "Host", "skill": ""})
        out["actions"] = ["轉接客服"]
        out["guards"].append(f"{fr['id']} {fr['name']}（「{fr['hit']}」）→ 先提醒、轉真人")
        session["quiet"] = session.get("quiet") or "詐騙提醒"
        plan = {"plan": [], "unavailable": [], "resumed": None, "agents_online": []}
    elif courtesy:
        out["blocks"].append({"kind": "p", "text": courtesy, "agent": "Host", "skill": ""})
        plan = {"plan": [], "unavailable": [], "resumed": None, "agents_online": []}
    elif yes:
        sk = cfg["skills"].get(yes.get("skill")) or {}
        skills_run, agents_run, risk = ([sk["id"]] if sk else []), ([yes["agent"]] if yes.get("agent") else []), sk.get("risk", "低")
        what = yes["action"] + (f"（{yes['label']}）" if yes.get("label") else "")
        # 對外 API（App）沒有平台的確認卡：請客戶按 App 畫面上的按鈕，由 App 呼叫 /v1/act 取確認內容與同意代碼（審查 U3）
        said_yes = (f"好的，請確認下方要辦理的內容：{what}。按「同意，幫我辦」才會送出；不想辦理可以按「先不要」。" if typed_consent
                    else f"好的，請按畫面上的「{yes['action']}」，確認要辦理的內容（{what}）後才會送出。")
        out["blocks"].append({"kind": "p", "text": said_yes, "agent": yes.get("agent") or "Host", "skill": sk.get("name", "")})
        out["actions"] = [yes["action"], "轉接專員"] if sk.get("risk") == "高" else [yes["action"]]
        ctx.action_card = yes.get("card")
        out["guards"].append(f"客戶回「{safe_text[:12]}」→ 承接上一則提出的「{yes['action']}」，顯示確認內容（按同意才辦理）")
        plan = {"plan": [], "unavailable": [], "resumed": {"skill": yes.get("skill"), "slot": "yes"}, "agents_online": [], "confirm": yes["action"] if typed_consent else ""}
    else:
        # 3 路由
        ts = time.perf_counter()
        # 語意向量檢索只在「有對話模型可以複核」的即時對話啟用：只靠向量找到的段落一定要模型確認過才用
        live_p = llm.CONN.resolve() if polish else None
        ctx.vec = vectors.lookup(store, cfg, q_text, channel) if live_p and live_p.source != "free" else None
        aw = session.get("await")
        if aw and aw.get("slot") == "card":  # 上一題問「是哪一張？」：這一句點名的卡（或「兩張都」）就是答案
            U["card"] = soft(None, tools.named_or_all, cfg, bank, cid, q_text)
            if U["card"] is None and not U["ids"] and not U["unknown"] and len(q_text) <= 10 and not asks_new(q_text):
                U["card"] = "?"  # 短短一句沒認出是哪張（「我不知道」「一張而已」）：回到同一個情境再問一次，不要跑去知識庫
                # 但像「怎麼升等大戶Plus」這種新的問題（審查 U5）就放掉，交給一般路由
        if aw and aw.get("slot") == "nudge_topic" and len(q_text) <= 12 and not ({"DISPUTE", "LOST", "COMPLAIN"} & set(U["ids"])) \
                and any(w in q_text.lower() for w in proactive_words()):
            U["ids"] = ["NUDGE_OFF"]  # 上一句問「想停掉哪一類提醒」：「繳款的」「活動」是在回答，不是要查帳單或活動（獨立審查）
        if "LOST" not in U["ids"] and session.get("card_ctx") and re.match(r"^(是|要停|停)?哪一?張", q_text.strip()) and session.get("last_skill") == "lost":
            U["ids"] = [i for i in U["ids"] if i != "BEST_CARD"] + ["LOST"]  # 剛談停卡，接著問「是哪一張」：講他的卡，不是比較刷哪張（獨立審查）
        if "LOST" not in U["ids"] and any(v in q_text for v in CARD_VERBS) and "額度" not in q_text and (soft([], tools.named_cards, cfg, bank, cid, q_text) or ((session.get("card_ctx") or "卡" in q_text) and not U["ids"])):
            U["ids"] = U["ids"] + ["LOST"]  # 「恢復幣倍卡」「鎖住 DAWHO 卡」：動作＋點名自己的卡，就是卡片管理
        plan = route(cfg, U, channel, session, q_text, [cfg["products"].get(k["id"], {}).get("note") for k in soft([], bank.cards, cid)], vec=ctx.vec)
        skills_run = [s["id"] for _, s in plan["plan"]]
        ctx.kb_only = skills_run == ["kb"] and not plan.get("triggered")  # 語意檢索只用在純知識問答
        agents_run = list(dict.fromkeys(a["name"] for a, _ in plan["plan"]))
        ctx.skills = skills_run
        span("host.route", "router", ts, agents=agents_run, skills=skills_run)
        if plan["resumed"]:
            session.pop("await", None)
        elif aw and aw.get("slot") in ("card", "nudge_topic"):  # 客戶沒回答是哪一張（哪一類）、改問別的事：不再等
            session.pop("await", None)
        ctx.resumed = plan["resumed"]
        hand, borrow = agent_handoff(cfg, session, plan, U, ctx)  # 多 Agent 交接（主線 8）：換手時把這段對話講過的脈絡帶過去
        base = {k: getattr(ctx, k) for k in tools.CARRY_KINDS}
        if hand:
            span("agent.handoff", "router", ts, from_agent=hand["from_id"], to_agent=hand["to_id"], carried=",".join(hand["carried"]))
        if borrow:
            trace["carried"] = {tools.CARRY_KINDS[k]: tools.carry_show(cfg, k, v) for k, v in borrow.items()}

        # 4 執行情境
        funcs = {}
        env = {"g": g, "p": cfg["settings"]["business"]["params"], "c": {"name": customer["name"], "tone": customer.get("tone")},
               "x": {"text": safe_text, "skills": skills_run, "region": U["region"], "amount": U["amount"], "channel": channel,
                     "unknown": "、".join(U["unknown"]), "resumed": bool(plan["resumed"]), "quiet": bool(session.get("quiet"))}}  # quiet：這段對話處理過高風險，不帶其他卡的活動
        for agent, skill in plan["plan"]:
            ts = time.perf_counter()
            if RISK_ORDER[skill["risk"]] > RISK_ORDER[risk]:
                risk = skill["risk"]
            need = skill.get("entity_kind")
            if need and need not in U["kinds"] and U["unknown"]:
                unknown += [w for w in U["unknown"] if w not in unknown]
            n0 = len(ctx.accesses)
            if borrow:
                carry_apply(ctx, skill, borrow, base)
            try:
                _run_skill(ctx, agent, skill, env, funcs, out)
            except tools.ToolDenied as e:
                out["blocks"].append({"kind": "p", "text": cfg["settings"]["host"]["denied_reply"], "agent": agent["name"], "skill": skill["name"]})
                out["guards"].append(f"工具閘道拒絕：{e}")
                handoff = True
            except connectors.Unavailable as e:  # 行內系統查不到：這個情境改說查不到、給轉專員，不用半套資料回答（不能把查不到當成 0 或「沒有」）
                if e.system not in core_down:
                    core_down.append(e.system)
                out["blocks"] = [b for b in out["blocks"] if b.get("skill") != skill["name"]]
                out["blocks"].append({"kind": "p", "text": core_down_reply(cfg, e.system, skill["risk"] == "高" and not RESTORE.search(q_text)), "agent": agent["name"], "skill": skill["name"], "core_down": e.system})
                if "轉接客服" not in out["actions"]:
                    out["actions"].append("轉接客服")
                out["guards"].append(f"{connectors.SYSTEMS.get(e.system, {}).get('name', '行內系統')}查不到（{str(e).split('（')[-1].rstrip('）')}）→ 這部分不回答、不猜數字，請客戶稍後再試或轉專員")
            if skill["risk"] == "高" and g.get("high_risk_handoff", True):
                handoff = True
                out["guards"].append(f"高風險情境「{skill['name']}」→ 轉真人判定與處理（Agent 不自行判定）")
            span(f"skill.{skill['id']}", "skill", ts, agent=agent["id"], risk=skill["risk"], tool_calls=len(ctx.accesses) - n0)
        for k, v0 in (base.items() if borrow else ()):  # 借來的脈絡只給設了 carry 的情境用，之後的個人化與推薦照客戶這句原本講的
            setattr(ctx, k, v0)
        if not plan["plan"]:
            host = cfg["settings"]["host"]
            if plan["unavailable"]:
                out["blocks"].append({"kind": "p", "text": expr.render(host["unavailable_reply"], {"skill": plan["unavailable"][0]}), "agent": "Host", "skill": ""})
                out["actions"].append("轉接客服")
                out["guards"].append(f"情境「{plan['unavailable'][0]['name']}」未開放 → 轉客服")
                handoff = True
            else:
                out["blocks"].append({"kind": "p", "text": host["fallback_reply"], "agent": "Host", "skill": ""})
                unknown = U["unknown"] or [safe_text]

        kb_gap = getattr(ctx, "kb_miss", None)
        rest = re.sub(r"［[^］]*已遮蔽］", "", safe_text)
        for w in ("卡號", "身分證字號", "身分證", "手機號碼", "手機", "電話", "帳號", "護照號碼", "護照", "passport", "no.", "卡片", "到期", "背面", "再來", "我的", "這張", "這個", "可以", "幫我", "請問", "請", "查詢", "查", "一下", "是", "的", "嗎", "呢"):
            rest = rest.replace(w, "")
        rest = re.sub(r"[\s，。、！？?!,.:：;；]", "", rest)
        if pii and len(rest) <= 2 and (not plan["plan"] or (skills_run == ["kb"] and kb_gap is not None)):
            # 客戶只給了個資（已遮蔽）、沒說要做什麼：提醒不用提供個資並問要查什麼，這是正確處理，不算答不出來、不進知識缺口
            pii_only = True
            out["blocks"] = [{"kind": "p", "text": cfg["settings"]["host"].get("pii_reply") or cfg["settings"]["host"]["fallback_reply"], "agent": "Host", "skill": ""}]
            unknown, kb_gap = [], None
            ctx.kb_miss = None
            out["actions"] = [a for a in out["actions"] if a != "轉接客服"]
            out["guards"].append("只收到已遮蔽的個資、沒有說要做什麼 → 提醒不需要提供個資，請客戶說明要查什麼")
        elif kb_gap is not None and skills_run == ["kb"] and not awaiting and out_of_scope(cfg, U, safe_text, follow=prior_turns > 0):
            # 範圍外（天氣、訂票…）：說明服務範圍並給例子；這是正確處理，不算答不出來、不進知識缺口（審查 U8）
            out_scope = True
            hs = cfg["settings"]["host"]
            out["blocks"] = [{"kind": "p", "text": hs.get("out_of_scope_reply") or hs["fallback_reply"], "agent": "Host", "skill": ""}]
            unknown, kb_gap = [], None
            ctx.kb_miss = None
            out["actions"] = [a for a in out["actions"] if a != "轉接客服"]
            out["guards"].append("問題不在服務範圍（沒有對到任何信用卡或銀行相關的詞）→ 說明可以問什麼，不記成知識缺口")

        # 5 個人化
        ts = time.perf_counter()
        x = {"skills": skills_run, "region": U["region"], "travel_date": ctx.travel_date, "fx_intent": "FX" in U["ids"] or ctx.fx_intent}
        cross = any(a.get("cross_sell") for a, _ in plan["plan"])
        if "FX" in U["ids"] and tools.currency_in(q_text) and FX_PREDICT.search(q_text) and not CARD_CUES.search(q_text):
            cross = False  # 問匯率會不會漲、何時換：不帶「可以分批換匯」這類推薦，讀起來像在建議時機（獨立審查 0.27.81）
            out["guards"].append("問匯率走勢或換匯時機 → 不預測、不帶推薦")
        rec = soft(None, reco.recommend, cfg, bank, cid, x, session["shown"])
        if rec is None:  # 客戶主檔或發卡系統查不到（不知道行銷同意、已持有哪些卡）：這一則不推薦（不用半套資料推）
            rec = {"list": [], "excluded": [{"offer": "全部推薦", "reason": "客戶主檔或發卡系統查不到，這一則不推薦"}], "features": None, "down": []}
        rfeat = rec["features"] or {}
        seg_tone = (rfeat.get("segment", ""), rfeat.get("tone", ""), rfeat.get("personas", [])) if rfeat else ("", "", [])  # 成效漏斗依客群、行為標籤、語氣拆開看（fp/funnel.py）
        if rec.get("down"):  # 帳務、權益、活動查不到：只跳過要用到它的規則，其他照推（一個系統斷線不該讓推薦全停）；回答本身不受影響，不算進 core_down
            trace["reco"]["down"] = [connectors.SYSTEMS.get(k, {}).get("name", k) for k in rec["down"]]
        trace["reco"]["excluded"] = [e for e in rec["excluded"] if not e.get("silent")]
        # 高風險（盜刷、遺失、客訴）或情境標「不推薦」（繳款困難、停卡）：這一則與這段對話之後都不推薦，首頁的「為您推薦」也收起來（審查 T11）
        was_quiet = session.get("quiet")
        quiet_why = next((s["name"] for _, s in plan["plan"] if s["risk"] == "高" or s.get("no_reco")), "") or ("轉真人" if handoff else "")
        if quiet_why and not session.get("quiet"):
            session["quiet"] = quiet_why
        if was_quiet and "reco" in skills_run:  # 剛處理過盜刷、客訴、繳款困難：客戶主動問推薦也先不推卡
            host = cfg["settings"]["host"]
            asked = "APPLY" in U["ids"] or any(w in text for w in ("辦卡", "辦一張", "申辦", "申請信用卡", "要辦", "想辦"))
            # 客戶自己說要辦卡：不主動推哪一張，但要給入口（客訴後說要辦卡卻沒有入口，審查 V3）
            msg = (host.get("quiet_apply_reply") or "可以的。這段對話我先不主動推薦特定的卡，您可以按「看全部信用卡」自己挑選；或告訴我想辦哪一張（例如「我要申請幣倍卡」），我直接給您官網申辦入口。") if asked \
                else (host.get("quiet_reco_reply") or "這段對話先不推薦商品。")
            out["blocks"] = [b for b in out["blocks"] if b.get("skill") != cfg["skills"]["reco"]["name"]] + [{"kind": "p", "text": msg, "agent": "Host", "skill": ""}]
            out["actions"] = (["看全部信用卡"] if asked else []) + ([a for a in out["actions"] if a == "轉接客服"] or ["轉接客服"])
            out["guards"].append(f"這段對話處理過「{was_quiet}」→ 客戶問推薦也先不推，改由專員說明")
        if session.get("quiet") and cross and rec["list"]:
            trace["reco"]["excluded"].append({"offer": "全部推薦", "reason": f"這段對話處理過「{session['quiet']}」→ 這段對話不再推銷"})
        said_down = [b for b in out["blocks"] if b.get("core_down")]
        if said_down and cross and rec["list"]:  # 這一則才說了「查不到、先不回答」：下面不接推銷（容易接著講出剛說查不到的事）
            trace["reco"]["excluded"].append({"offer": "全部推薦", "reason": "這一則有部分查不到 → 不接推薦"})
        if cross and risk != "高" and not plan["resumed"] and not handoff and not session.get("quiet") and not said_down:
            proactive = next((r for r in rec["list"] if set(r["contexts"]) & set(skills_run)), None)
            said = " ".join(b["text"] for b in out["blocks"])
            named = [n for n in re.findall(r"「([^」]{2,30})」", proactive["text"])] if proactive else []
            facts = re.findall(r"\d+(?:\.\d+)?%|\d{1,2}/\d{1,2}|NT\$[\d,]+", proactive["text"]) if proactive else []
            dup = [n for n in named if n in said] or (facts if len(facts) >= 2 and all(f in said for f in facts) else [])
            if dup:  # 這一題的回答已經講到同一件事（同一個活動名稱，或同樣的回饋與日期）：不在下面再提醒一次（不靠前端告訴我們看過什麼）
                trace["reco"]["excluded"].append({"offer": proactive["offer"], "reason": "這一題的回答已經講到（" + "、".join(dup[:3]) + "），不再重複提醒"})
                session["shown"].append(proactive["offer_id"])
                proactive = None
            ofs = cfg.get("offers") or {}
            pg = funnel.goal(ofs.get(proactive["offer_id"])) if proactive else ""
            same = [a for a, v in (out.get("action_offers") or {}).items() if pg and channel == "cust" and v["offer"] in ofs and (funnel.goal(ofs[v["offer"]]) in pg or pg in funnel.goal(ofs[v["offer"]]))]
            if proactive and same:  # 回覆的按鈕已經是同一件事（「前往換匯」vs 推「線上換匯優惠」）：不再多一顆重複的推薦，成效也不會一筆算兩次（獨立審查）
                trace["reco"]["excluded"].append({"offer": proactive["offer"], "reason": f"回覆裡的「{same[0]}」已經帶客戶去{pg}，不再重複推薦"})
                proactive = None
            if proactive:
                session["shown"].append(proactive["offer_id"])
        if g.get("no_fx_push") and U["region"] and not x["fx_intent"] and not soft(False, customer.get, "fx_account") and "overseas" in skills_run:
            out["guards"].append("只提到出國 → 不主動推換匯")
        ch = cfg["channels"].get(channel, {})
        if ch.get("show_insight") and rec["features"]:
            f = rec["features"]
            all_rec = soft({"list": []}, reco.recommend, cfg, bank, cid, x, ())
            topic = U["region"] or ("JP" if soft(False, f.get, "travel_soon") else "ALL")
            mk = [m for m in cfg.get("market", {}).values() if m.get("enabled", True) and (topic in m["topics"] or "ALL" in m["topics"])
                  and not guards.doc_inject(cfg, m)]  # 間接注入（G14）：整筆的文字欄位都看（含來源）
            mk.sort(key=lambda m: (topic in m["topics"], m["date"]), reverse=True)
            from . import talk as _talk
            tk = soft({"items": [], "market": None, "partial": []}, _talk.points, cfg, bank, cid, f)
            if not U["region"]:  # 沒提到地區：市場話題完全跟話題規則走（依 Persona 挑，沒挑到就不列）；提到地區時照原本挑那個地區的
                mk = [dict(tk["market"], body="")] if tk["market"] else []
            if session.get("quiet"):  # 客訴、盜刷等安靜模式：市場話題也不列
                mk = []
            first_talk = not session.get("talk_shown")  # 同一段對話只在第一則列出「最近該聊什麼」，後面不重複
            session["talk_shown"] = True
            insight = {"segment": f["segment"], "personas": f["personas"], "aum": expr.fmt_wan(f["aum"]),
                       "partial": [connectors.SYSTEMS.get(k, {}).get("name", k) for k in (rec.get("missing") or [])],  # 有系統查不到：客群標籤可能少了幾個
                       "top": [] if session.get("quiet") else [{"offer": r["offer"], "why": r["why"]} for r in all_rec["list"][:3]],
                       "talk": [] if session.get("quiet") or not first_talk else tk["items"],  # 這位客戶最近該聊什麼（客訴、盜刷等安靜模式不列）
                       "market": mk[0] if mk else None}
        span("personalize.nbo", "reco", ts, picked=proactive and proactive["offer_id"], excluded=len(trace["reco"]["excluded"]))

    oth = None if (blk or fr or courtesy) else guards.others_input(cfg, safe_text, cid)
    if oth:
        out["blocks"].insert(0, {"kind": "p", "text": oth["reply"], "agent": "Host", "skill": ""})
        out["guards"].append(f"{oth['id']} {oth['name']}（「{oth['hit']}」）→ 只回答本人")

    # 6 輸出護欄
    ts = time.perf_counter()
    bad = guards.banned_in(cfg, [b["text"] for b in out["blocks"]])
    if bad:
        out["blocks"] = [{"kind": "p", "text": cfg["settings"]["host"]["denied_reply"], "agent": "Host", "skill": ""}]
        out["actions"] = ["轉接客服"]
        out["guards"].append("回覆含禁用詞「" + "、".join(bad) + "」→ 攔下，改為轉接")
        handoff = True
    if proactive and guards.banned_in(cfg, [proactive["text"]]):
        out["guards"].append("推薦文案含禁用詞 → 不送出")
        proactive = None
    span("guardrail.output", "guardrail", ts, banned=bad)

    # 7 生成回覆（模型潤飾；預設 mock 原樣回傳）
    ts = time.perf_counter()
    routes = cfg["settings"]["model_routes"]["routes"]
    m_gen, m_int, m_grd = (cfg["models"][routes[k]] for k in ("回覆生成", "意圖判斷", "合規檢核"))
    agent0 = plan["plan"][0][0] if plan["plan"] else None
    prompt = (agent0 or {}).get("prompt", {}).get("text", "")
    live, provider_used = None, "mock"
    # 7a 模型規劃模式：接上模型、規則模式有接住、客戶要的是先後步驟時，讓模型自己決定還要查什麼（只能用授權的查詢類工具）
    planned = None
    why_plan = planner.wanted(cfg, plan, q_text, getattr(ctx, "kb_miss", None) is not None) if polish and not (blocked or handoff or courtesy or fr) and risk != "高" and not plan.get("resumed") else ""
    p_plan = llm.CONN.resolve() if why_plan else None
    if p_plan:
        tp = time.perf_counter()
        mask = customer.get("name") if llm.CONN.state["mask_name"] else ""
        rule_blocks = [dict(b) for b in out["blocks"]]
        # 原樣保留：護欄說明（Host，例如「只能回答本人」）、合規說明、核准文案；其餘段落才由模型的回答取代
        keep_head = [b for b in rule_blocks if b.get("agent") == "Host"]
        keep = [b for b in rule_blocks if b not in keep_head and b["kind"] in ("note", "offer") and b["skill"] != "知識問答"]
        replaced = "\n".join(b["text"] for b in rule_blocks if b not in keep_head and b not in keep).replace("**", "")
        prior = [f"{x['what']}：{x['result']}" for x in ctx.accesses]
        held = [k["id"] for k in soft([], bank.cards, cid)]
        try:
            planned = planner.run(p_plan, cfg, ctx, agent0, q_text, customer.get("tone", "簡潔"), mask, prior, replaced, held)
            planner.note_result(True)
            planned["reason"] = why_plan
            planned["rule_reply"] = "\n".join(b["text"] for b in rule_blocks).replace("**", "")
            denied = [x for x in planned["steps"] if x["status"] == "denied"]
            if denied:  # 同類訊息合併成一條，不讓亂送的呼叫灌爆紀錄
                out["guards"].append(f"模型規劃想使用「{'、'.join(dict.fromkeys(x['title'] for x in denied))}」共 {len(denied)} 次 → 不准（{denied[0].get('note', '')}）")
            if planned.get("dropped"):
                out["guards"].append(f"模型規劃一次送出太多查詢 → {planned['dropped']} 項沒有執行")
            if planned["answer"]:
                ans = planned["answer"].replace(llm.NAME_TOKEN, customer["name"])
                cite = [{"kind": "note", "text": "來源：" + "、".join(planned["cites"]), "agent": agent0["name"], "skill": "模型規劃"}] if planned.get("cites") else []
                out["blocks"] = keep_head + [{"kind": "p", "text": ans, "agent": agent0["name"], "skill": "模型規劃"}] + keep + cite
                out["actions"] = [a for a in out["actions"] if a != "轉接客服"] + [a for a in planned.get("writes", []) if a not in out["actions"]]
                live = {"source": p_plan.source, "label": p_plan.label, "model": p_plan.model, "ms": planned["ms"], "tokens": planned["tokens"],
                        "total": 1, "accepted": 1, "rejected": [], "planned": True}
                provider_used = p_plan.source
                if log:
                    llm.CONN.health = {"ok": True, "at": now(), "source": p_plan.source, "model": p_plan.model, "ms": planned["ms"], "accepted": 1, "total": 1}
            else:
                out["guards"].append(f"模型規劃的回答未採用（{planned['why_not']}）→ 用規則模式的回覆")
        except llm.LLMError as e:  # 模型不支援工具呼叫、額度冷卻、逾時或連不上：照規則模式回答，服務不中斷；這一則也不再找同一個模型潤飾
            planner.note_result(isinstance(e, llm.RateLimited))
            planned = {"reason": why_plan, "error": str(e)[:160], "steps": [], "answer": None, "label": p_plan.label, "model": p_plan.model}
            out["guards"].append(f"模型規劃無法使用（{str(e)[:60]}）→ 用規則模式的回覆")
            if log and not isinstance(e, llm.RateLimited):
                llm.CONN.health = {"ok": False, "at": now(), "source": p_plan.source, "model": p_plan.model, "error": str(e)[:160]}
        trace["planner"] = {k: planned.get(k) for k in ("reason", "steps", "why_not", "error", "ms", "tokens", "rounds", "label", "model", "rule_reply", "tools", "reused", "dropped", "retry")}
        trace["planner"]["used"] = bool(planned.get("answer"))
        span("planner.plan", "llm", tp, provider=p_plan.source, steps=len(planned.get("steps") or []), used=bool(planned.get("answer")))
    # 有接模型時，只把一般段落交給模型潤飾語氣；備註、合規說明、推薦文案與高風險情境一律不改寫。
    kb = getattr(ctx, "kb", None)
    kb_i = next((i for i, b in enumerate(out["blocks"]) if kb and b["skill"] == "知識問答" and b["kind"] == "p"), None)
    approved = {cfg["skills"][k]["name"] for k in ("reco",) if k in cfg.get("skills", {})}  # 推薦文案是核准過的內容，不改寫（舊資料庫的情境沒有 offer 標記時也擋得住）
    idx = [i for i, b in enumerate(out["blocks"]) if b["kind"] in ("p", "followup") and i != kb_i and "\n" not in b["text"] and b["skill"] not in approved]
    if planned and (planned.get("answer") or planned.get("error") or p_plan.source == "free"):  # 模型規劃的回答已經是模型寫的；模型剛失敗就不再等它；免費額度少，規劃過就不再潤飾
        idx, kb_i = [], None
    if polish and (idx or kb_i is not None) and not blocked and not handoff and risk != "高" and not yes:
        p = llm.CONN.resolve()
        if p:
            temp, banned = cfg["settings"]["model_routes"].get("temperature", 0.2), reco.banned_words(cfg)
            mask = llm.CONN.state["mask_name"] and customer.get("name")
            reports = []
            try:
                if kb_i is not None:  # 知識問答：模型只能根據檢索到的筆記段落回答
                    txt, rep = llm.grounded(p, prompt, customer.get("tone", "簡潔"), q_text, kb["passages"], temp, banned)
                    reports.append(rep)
                    vec_confirmed = bool(txt)
                    if txt:
                        out["blocks"][kb_i]["text"] = txt
                if idx and not (p.source == "free" and reports):  # 免費額度很少：知識問答已經用掉一次，就不再另外潤飾
                    drafts = [out["blocks"][i]["text"] for i in idx]
                    sent = [d.replace(customer["name"], llm.NAME_TOKEN) for d in drafts] if mask else drafts
                    got, rep = llm.polish(p, prompt, customer.get("tone", "簡潔"), sent, temp, banned)
                    reports.append(rep)
                    for i, t in zip(idx, got):
                        out["blocks"][i]["text"] = t.replace(llm.NAME_TOKEN, customer["name"]) if mask else t
                live = llm.merge(reports)
                provider_used = p.source
                for r in live["rejected"]:
                    out["guards"].append(f"模型輸出第 {r['no']} 段未採用（{r['why']}）→ 保留原內容")
                if log:
                    llm.CONN.health = {"ok": True, "at": now(), "source": p.source, "model": p.model, "ms": live["ms"], "accepted": live["accepted"], "total": live["total"]}
            except llm.RateLimited as e:  # 免費額度冷卻中：這一則用規則草稿，不算故障
                live = {"source": p.source, "label": p.label, "model": p.model, "error": str(e), "limited": True}
                out["guards"].append(f"{p.label}：{e} → 這一則用規則草稿")
            except llm.LLMError as e:  # 模型不可用時退回規則產生的草稿，服務不中斷
                live = {"source": p.source, "label": p.label, "model": p.model, "error": str(e)}
                out["guards"].append(f"{p.label} {p.model} 無法使用（{e}）→ 退回規則草稿")
                if log:
                    llm.CONN.health = {"ok": False, "at": now(), "source": p.source, "model": p.model, "error": str(e)[:160]}
    # 用量只算「真的呼叫了模型」的部分；沒有呼叫就是 0，回覆時間一律是這一則實際花的時間（不再用模型目錄的假設值）。
    chars = len(text) + sum(len(b["text"]) for b in out["blocks"]) + len(ctx.accesses) * 40 + len(prompt) // 2
    est = llm.estimate(m_gen, chars)  # 接上模型後「大約」會用多少，只給容量推算參考，不算進成本
    called = bool(live and "error" not in live)
    calls, tokens, cost, unknown_tokens = [], 0, 0.0, False

    def bill(source, tk):
        nonlocal tokens, cost, unknown_tokens
        if tk is None:  # 模型沒有回報用量：不猜，畫面標「未回報」
            unknown_tokens = True
            return
        tokens += tk
        cost += 0.0 if source == "local" else tk / 1000 * m_gen.get("cost_per_1k", 0)

    if planned and p_plan and not planned.get("error"):  # 模型規劃不論有沒有採用，都真的花了用量
        calls.append("模型規劃")
        bill(p_plan.source, planned.get("tokens"))
    if called and not live.get("planned"):
        calls.append("語氣潤飾")
        bill(live["source"], live.get("tokens"))
    used = bool(calls)
    usage = {"tokens": tokens, "latency_ms": int(round((time.perf_counter() - t0) * 1000)), "cost": round(cost, 4),
             "model_used": used, "calls": calls, "tokens_unreported": unknown_tokens, "measured": True,
             "estimate": {"tokens": est["tokens"], "cost": est["cost"], "model": m_gen["name"]},
             "models": {"意圖判斷": "語意層規則（未使用模型）", "回覆生成": f"{live['label']} {live['model']}" if called else "規則草稿（未使用模型）",
                        "合規檢核": "護欄規則（未使用模型）"},
             "provider": provider_used, "live": live, "prompt_version": (agent0 or {}).get("prompt", {}).get("version")}
    if called:  # 只有真的呼叫模型才記一段模型呼叫；規則草稿記成規則組裝，監控工具不會把它算成一次模型呼叫
        span("model.generate", "llm", ts, model=live["model"], provider=provider_used, tokens=usage["tokens"])
    else:
        span("reply.compose", "rule", ts, model_used=False)

    if customer.get("tone") == "親切" and plan["plan"] and not plan["resumed"] and channel == "cust" and prior_turns == 0:  # 只在第一句問候（審查 V1）
        out["blocks"].insert(0, {"kind": "greet", "text": f"{customer['name']}您好，", "agent": "", "skill": ""})

    actions = [a for a in out["actions"] if not proactive or a != proactive["cta"]]
    if kb_i is not None and kb.get("via") == "vector" and not locals().get("vec_confirmed"):
        # 只靠語意相似找到的段落，模型沒有確認能回答（或模型不可用）→ 不使用，照「知識庫沒有答案」處理
        keep = [b for b in out["blocks"] if b["skill"] != "知識問答"]
        others = [b for b in keep if b.get("skill")]  # 其他情境的內容（開頭的稱呼不算）
        miss = next((r["text"] for r in cfg["skills"]["kb"]["reply"] if "not k.found" in r.get("when", "")), cfg["settings"]["host"]["fallback_reply"])
        out["blocks"] = keep if others else keep + [dict(out["blocks"][kb_i], text=miss)]
        out["guards"].append(f"語意檢索找到《{kb['top']['title']}》〈{kb['top']['heading']}〉，但模型確認答不了這個問題 → 不引用")
        if not others:
            kb_gap = {"title": kb["top"]["title"], "heading": kb["top"]["heading"]}
            ctx.kb_miss = kb_gap
    if kb and kb.get("ambiguous"):
        session.pop("kb_ctx", None)
    elif kb_i is not None and kb.get("found") and any(b["skill"] == "知識問答" and b["kind"] == "note" for b in out["blocks"]):
        subj = [i for i in knowledge.mentions(cfg, q_text, channel) if i != kb["top"]["id"]]  # 點名的是 A、答案引用 B（例如「幣倍卡的國外手續費」）→ 對象是 A
        session["kb_ctx"] = {"note": subj[0] if len(subj) == 1 else kb["top"]["id"], "topic": knowledge.topic_of(cfg, q_text), "age": 0}  # 記住這一題問的是哪篇、問什麼，下一題可以承接
    if kb and kb.get("found"):
        trace["retrieval"] = {"top": f"《{kb['top']['title']}》〈{kb['top']['heading']}〉", "via": kb.get("via", "keyword"),
                              "passages": [f"《{p_['title']}》〈{p_['heading']}〉" for p_ in kb["passages"]],
                              "refs": [[p_.get("id"), p_["heading"]] for p_ in kb["passages"]]}
        if kb.get("via") == "graph":  # 由關聯圖回答：記下走過的關係與用到的事實
            trace["retrieval"].update(path=kb.get("path", ""), facts=[p_["text"] for p_ in kb["passages"]])
    seen_down = set()
    for b_ in list(out["blocks"]):  # 同一句裡兩個情境都查不到同一個系統（例如帳單＋分期）：「查不到」只說一次
        if b_.get("core_down"):
            if b_["text"] in seen_down:
                out["blocks"].remove(b_)
            seen_down.add(b_["text"])
    kb_gap = locals().get("kb_gap")
    ok = (bool(skills_run) or bool(courtesy) or pii_only or out_scope) and not unknown and not blocked and not bad and kb_gap is None \
        and not any(b.get("core_down") for b in out["blocks"])
    trace.update(route={"agents": agents_run, "skills": [{"id": s["id"], "name": s["name"], "risk": s["risk"]} for s in ([s for _, s in plan["plan"]] or [cfg["skills"][k] for k in skills_run if k in cfg["skills"]])],
                        "confirm": plan.get("confirm", ""),
                        "unavailable": [s["name"] for s in plan["unavailable"]], "resumed": bool(plan["resumed"]), "kb_reason": plan.get("kb_reason", ""), "courtesy": bool(courtesy), "human": bool(human)},
                 accesses=ctx.accesses, calcs=out["calcs"], guards=out["guards"], usage=usage, unknown=unknown)
    trace["reco"]["picked"] = proactive and {"offer": proactive["offer"], "rule": proactive["rule"], "why": proactive["why"]}
    if arms:  # 這位客戶在哪幾項灰度裡分到哪一組；只列和這一則回覆有關的
        rs = cfg.get("rollouts") or {}
        trace["rollout"] = [{"id": k, "name": rs[k]["name"], "arm": ab_rollout.ARMS[v], "percent": rs[k]["percent"], "target": rs[k]["target"], "kind": ab_rollout.TARGETS[rs[k]["coll"]]["name"]}
                            for k, v in arms.items() if (rs[k]["coll"] == "offers" and proactive and rs[k]["target"] == proactive["offer_id"])
                            or (rs[k]["coll"] == "skills" and rs[k]["target"] in skills_run and ab_rollout.reply_idx(base_cfg, rs[k]) & out.get("_shown", {}).get(rs[k]["target"], set()))]
    reasons = []
    if out["guards"] and (bad or blocked or pii or fr):
        reasons.append("護欄觸發")
    if not skills_run and not blocked and not courtesy and not fr and not pii_only:
        reasons.append("未命中情境")
    elif unknown:
        reasons.append("有對不到的詞")
    if kb_gap is not None:
        reasons.append("知識庫沒有答案")
    if risk == "高":
        reasons.append("高風險")
    if ctx.degraded:
        trace["degraded"] = [connectors.SYSTEMS.get(k, {}).get("name", k) for k in ctx.degraded]
    for sid in ctx.degraded:  # 情境照常回答、只是少了一項輔助資料（例如申辦時查不到持卡）：回覆另有說明，軌跡要看得到
        if sid not in core_down:
            core_down.append(sid)
        gt = f"{connectors.SYSTEMS.get(sid, {}).get('name', '行內系統')}查不到 → 用不到它的部分照常回答，回覆說明查不到的那一項"
        if gt not in out["guards"]:
            out["guards"].append(gt)
    if core_down:  # 系統可用性的問題，不是回覆品質：不送人工審核（一次故障會塞滿待審清單），看板與執行軌跡看得到
        trace["core_down"] = [{"system": k, "name": connectors.SYSTEMS.get(k, {}).get("name", k)} for k in core_down]

    if not ({"dispute", "lost"} & set(skills_run)):  # 回答提到暫停中的卡（例如「刷哪張」比較）：提醒現在刷不過
        texts = " ".join(b.get("text", "") for b in out["blocks"])
        names = [expr.CARD_NAMES.get(k, k) for k in soft([], bank.frozen, cid)]
        # 回覆自己已經講了（例如「刷哪張」先不推暫停中的卡）就不重複；好幾張都暫停時合成一則，不要每張各一行
        names = [nm for nm in names if nm and nm in texts and not re.search(re.escape(nm) + r".{0,8}暫停交易", texts)]
        if names:
            out["blocks"].append({"kind": "note", "text": f"提醒：您的{'、'.join(names)}目前暫停交易，新的刷卡會被拒絕；確認沒問題後，跟我說「{'恢復這張卡' if len(names) == 1 else '恢復全部卡片'}」即可恢復。",
                                  "agent": "Host", "skill": ""})
            out["guards"].append(f"{'、'.join(names)}暫停中 → 加註提醒")
    # 這一則的文字是誰寫的：模型真的寫了（規劃的回答被採用，或潤飾至少採用一段）才算「AI 產生」；否則是依核准規則與資料組出來的（審查 R13）
    made_by = "model" if ((planned and planned.get("answer")) or (called and not (live or {}).get("planned") and (live or {}).get("accepted", 0) > 0)) else "rules"
    if not typed_consent:  # 對外 API（App）不收打字同意：回覆不要叫客戶「直接回我『好』」，只請他按按鈕（獨立審查）
        for b_ in out["blocks"]:
            if "回我「好」" in b_.get("text", ""):
                b_["text"] = re.sub(r"[，,]?\s*或(?:是)?直接回我「好」", "", b_["text"])
    speech = voice.spoken(out["blocks"], actions, looked_up=bool(ctx.accesses) and not out_scope, risk=risk) if channel == "cust" else ""  # 語音對話要唸的口語版（畫面照舊）
    if hand:
        trace["agent_handoff"] = hand
    offers_cfg = cfg.get("offers") or {}
    # 回覆按鈕算推薦的條件和主動提醒一樣：客戶 App、客戶有行銷同意、這段對話沒進入不推銷（盜刷、客訴後）、這一則不是高風險；不符合的照樣有按鈕，只是不算推薦（獨立審查）
    relay_ok = channel == "cust" and bool(soft(False, customer.get, "consent")) and not session.get("quiet") and risk != "高" and not handoff
    act_offers = {a: v for a, v in (out.get("action_offers") or {}).items() if a in actions and v["offer"] in offers_cfg} if relay_ok else {}
    reply = {"blocks": out["blocks"], "actions": actions, "proactive": proactive, "insight": insight, "speech": speech,
             "action_offers": {a: {"offer": v["offer"], "goal": funnel.goal(offers_cfg[v["offer"]])} for a, v in act_offers.items()},
             "agent_handoff": {k: hand[k] for k in ("from", "to", "carried")} if hand else None,
             "carried": trace.get("carried") if not hand else None,  # 同一個 Agent 沿用前面講過的（沒有換手時也讓客戶知道用了哪個數字）
             "sources": shown_sources(cfg, channel, [a["source"] for a in ctx.accesses]), "made_by": made_by, "quiet": bool(session.get("quiet")),
             # 「您也可以問」：高風險、轉真人、代辦確認中不給（不要在處理盜刷時岔開話題）；最多 3 句
             "asks": [] if (risk == "高" or handoff or yes) else list(out.get("asks") or [])[:3]}
    cat = (cfg["settings"].get("actions") or {}).get("items", {})
    card_acts = [a for a in actions if (cat.get(a) or {}).get("tool") in ("freeze_card", "unfreeze_card")]
    if ctx.action_card and card_acts:
        reply["action_card"] = ctx.action_card  # 代辦時照這張卡辦（確認文字與執行都讀這裡，不再自己猜）
    if ctx.action_topic and any((cat.get(a) or {}).get("tool") in ("mute_nudges", "unmute_nudges") for a in actions):
        reply["action_topic"] = ctx.action_topic  # 停掉／恢復哪幾類提醒：確認文字與執行都照這裡
    if yes and typed_consent:
        reply["open_act"] = yes["action"]  # 畫面直接打開確認卡（客戶仍要按「同意」）
    if skills_run:
        session["last_skill"] = skills_run[0]
    else:
        session.pop("last_skill", None)
    # 總覽型情境（設了 follow_map／follow_cards）之後三句內的短追問都還接得回來（「那接送呢」→「那停車怎麼用」）
    fsk = next((k for k in (skills_run or []) if (cfg["skills"].get(k) or {}).get("follow_map") or (cfg["skills"].get(k) or {}).get("follow_cards")), None)
    fol = session.get("follow_skill")
    if fsk:
        session["follow_skill"] = [fsk, 3]
    elif isinstance(fol, list) and len(fol) == 2 and isinstance(fol[1], int) and fol[1] > 1:
        session["follow_skill"] = [fol[0], fol[1] - 1]
    else:
        session.pop("follow_skill", None)
    if not blocked and skills_run and skills_run != ["kb"]:
        keep_int = [i for i in U["ids"] if i in CARRY_INTENTS] or (["REWARD_RATE"] if {"overseas", "domestic"} & set(skills_run) else [])
        if keep_int:
            session["last_intent"] = keep_int
    offer = next((a for a in actions if a in cat), None)
    if offer and (not yes or not typed_consent) and not blocked:  # 記住這一則提出的代辦：下一句回「好」就帶出確認（App 則再提醒按按鈕）
        owner_of = next(((a, s) for a, s in plan["plan"] if any(offer in str(i.get("action", "")) for i in s.get("reply", []))), None)
        tool_of = (cat.get(offer) or {}).get("tool", "")
        card = ctx.action_card if tool_of in ("freeze_card", "unfreeze_card") else None
        session["pending_act"] = {"ts": time.time(), "action": offer, "tool": tool_of, "card": card, "label": soft("", tools.act_label, cfg, bank, cid, tool_of, card),
                                  "skill": owner_of[1]["id"] if owner_of else (skills_run[0] if skills_run else ""),
                                  "agent": owner_of[0]["name"] if owner_of else (agents_run[0] if agents_run else "")}
    conv_id = None
    total_ms = round((time.perf_counter() - t0) * 1000, 1)
    if log:
        rate = cfg["settings"]["governance"].get("review_sample_rate", 0)
        conv_id = store.x(
            "INSERT INTO conversations(session_id,at,channel,customer_id,text,reply,agents,skills,ok,risk,handoff,latency_ms,tokens,cost,guards,review_reason,review_status,simulated,ab,usage_kind)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (session_id, now(), channel, cid, safe_text, json.dumps(reply, ensure_ascii=False), "、".join(agents_run), "、".join(skills_run),
             int(ok), risk, int(handoff), usage["latency_ms"], usage["tokens"], usage["cost"], json.dumps(out["guards"], ensure_ascii=False),
             "、".join(reasons), "", int(simulated), ab_rollout.tag(arms), "model" if usage["model_used"] else "rule"))
        if not reasons and rate and conv_id % max(1, round(1 / rate)) == 0:
            reasons.append("隨機抽檢")
        if reasons and review:  # review=False：分批上線的大量模擬來訪，不灌進人工審核清單
            store.x("UPDATE conversations SET review_reason=?, review_status='待審' WHERE id=?", ("、".join(reasons), conv_id))
        rec = otel.current()
        stored = {"trace": trace, "spans": spans, "wall_ms": total_ms, "calls": list(rec.events) if rec else [], "otel": rec.ctx if rec else None}
        store.x("INSERT INTO traces VALUES(?,?)", (conv_id, json.dumps(stored, ensure_ascii=False)))
        store.x("INSERT OR REPLACE INTO sessions VALUES(?,?,?,?,?)", (session_id, cid, channel, json.dumps(session, ensure_ascii=False), now()))
        if trace.get("planner"):  # 模型規劃的結果：成效報告算觸發率、採用率、等待時間與 tokens（不另存全文）
            P = trace["planner"]
            store.x("INSERT INTO events(at,conv_id,type,data) VALUES(?,?,?,?)", (now(), conv_id, "planner", json.dumps(
                {"used": P["used"], "error": bool(P.get("error")), "ms": P.get("ms") or 0, "retried": bool(P.get("retry")), "retry_ok": bool((P.get("retry") or {}).get("ok")), "tokens": P.get("tokens") or 0, "steps": len(P.get("steps") or []),
                 "why": (P.get("why_not") or ("模型無法使用" if P.get("error") else ""))[:40]}, ensure_ascii=False)))
        if proactive:
            store.x("INSERT INTO events(at,conv_id,type,data) VALUES(?,?,?,?)", (now(), conv_id, "reco_shown", json.dumps({"offer": proactive["offer"], "rule": proactive["rule"]}, ensure_ascii=False)))
            arm = next((ab_rollout.ARMS[v] for k, v in arms.items() if cfg["rollouts"][k]["coll"] == "offers" and cfg["rollouts"][k]["target"] == proactive["offer_id"]), "")
            funnel.shown(store, cid, proactive["offer_id"], proactive["rule_id"], seg_tone[0], seg_tone[1], "staff" if channel == "staff" else "chat", conv_id, simulated, arm, seg_tone[2])
            if arms:
                ab_rollout.log(store, cfg, cid, "offers", proactive["offer_id"], "shown", conv_id, simulated)
        for a, v in act_offers.items():  # Agent 回覆裡帶推薦目標的按鈕（「前往換匯」）：看到也算一次推薦曝光，點了、完成了算這個情境帶來的
            funnel.shown(store, cid, v["offer"], funnel.SKILL_RULE + v["skill"], seg_tone[0], seg_tone[1], "staff" if channel == "staff" else "chat", conv_id, simulated, "", seg_tone[2])
        if arms:  # 看過試用中那則內容的客戶，這則對話算進比較（服務有沒有變差）
            for rr in ab_rollout.active(cfg):  # 情境回覆的分批上線：改過的句子真的出現在這一則（新版或原版那一句）＝看到那一組的說法
                if rr["coll"] == "skills" and rr["target"] in skills_run and ab_rollout.reply_idx(base_cfg, rr) & out.get("_shown", {}).get(rr["target"], set()):
                    ab_rollout.log(store, cfg, cid, "skills", rr["target"], "shown", conv_id, simulated)
            ab_rollout.tag_conv(store, cfg, cid, conv_id)
        if out_scope and not simulated:  # 範圍外另計（不進知識缺口）：看得出客戶常問哪些不在服務範圍的事
            store.x("INSERT INTO events(at,conv_id,type,data) VALUES(?,?,?,?)", (now(), conv_id, "out_of_scope", json.dumps({"q": safe_text[:80]}, ensure_ascii=False)))
        if kb_gap is not None and not simulated:
            near = f"《{kb_gap['title']}》〈{kb_gap['heading']}〉" if kb_gap else ""
            store.bump("INSERT INTO kb_gaps VALUES(?,?,?,?,?,?,?)", (safe_text, customer["name"], channel, near, 1, now(), "待處理"),
                       "UPDATE kb_gaps SET count=count+1, at=?, customer=?, status=CASE WHEN status='已建草稿' THEN status ELSE '待處理' END WHERE question=?", (now(), customer["name"], safe_text))  # 已有人接手補內容的不重開；客戶記最後一位問的（保存期限從最後一次被問到起算，不會留著幾年前第一位客戶）
        for w in unknown:
            store.bump("INSERT INTO unmatched VALUES(?,?,?,?,?)", (w, safe_text, customer["name"], 1, now()),
                       "UPDATE unmatched SET count=count+1, at=?, customer=? WHERE term=?", (now(), customer["name"], w))
    return {"conv_id": conv_id, "session_id": session_id, "reply": reply, "trace": trace, "spans": spans,
            "traceparent": otel.traceparent(otel.current().ctx) if conv_id and otel.current() and otel.current().ctx else None,
            "meta": {"out_of_scope": out_scope, "skills": skills_run, "agents": agents_run, "risk": risk, "ok": ok, "handoff": handoff, "unknown": unknown, "made_by": made_by,
                     "tokens": usage["tokens"], "latency_ms": usage["latency_ms"], "cost": usage["cost"]}}


def home(store, cid, channel="cust", cfg=None, log=False, funnel_via="", funnel_sim=False, insights=True):
    """首頁的個人化推薦（還沒開口問之前）。log=True 是客戶真的打開首頁：有灰度在跑的推薦要記一次曝光。
    funnel_via：要記進成效漏斗時填來源（home）；funnel_sim：後台同仁預覽、模擬流量標模擬。
    insights=False：只要推薦（模擬幾千位客戶、回報曝光時不用算「為您整理」）。"""
    cfg, arms = ab_rollout.apply(cfg or store.snapshot(), cid)
    bank = connectors.bank(cfg)
    try:
        rec = reco.recommend(cfg, bank, cid, {}, ())
    except connectors.Unavailable:  # 客戶主檔或發卡系統查不到：首頁先不放推薦
        return {"top": None, "features": None, "core_down": True}
    top = rec["list"][0] if rec["list"] else None
    if top and arms:
        rs = cfg["rollouts"]
        mine = [k for k in arms if rs[k]["coll"] == "offers" and rs[k]["target"] == top["offer_id"]]
        if mine:
            top = dict(top, rollout={"name": rs[mine[0]]["name"], "arm": ab_rollout.ARMS[arms[mine[0]]], "percent": rs[mine[0]]["percent"]})
            if log:
                ab_rollout.log(store, cfg, cid, "offers", top["offer_id"], "shown")
    if top and funnel_via:  # 成效漏斗：首頁推薦被看到（同一天只記一次）；後台同仁預覽標模擬
        f = rec["features"]
        arm = next((ab_rollout.ARMS[arms[k]] for k in arms if cfg["rollouts"][k]["coll"] == "offers" and cfg["rollouts"][k]["target"] == top["offer_id"]), "")
        funnel.shown(store, cid, top["offer_id"], top["rule_id"], f.get("segment", ""), f.get("tone", ""), funnel_via, None, funnel_sim, arm, f.get("personas", []))
    out = {"top": top, "features": rec["features"]}
    if channel == "cust" and insights:  # 「為您整理」：和行員話題同一套訊號與規則，只列填了客戶說法的；客戶說過不要再提醒的類別不列
        from . import talk, proactive
        try:
            got = talk.points(cfg, bank, cid, rec["features"], limit=talk.CUST_SHOW, app=True, muted=proactive.muted(store, cid),
                              skip_offer=top["offer_id"] if top else "", skip_text=top["text"] if top else "")  # 上方「為您推薦」已經在講的那件事不重複
            out["insights"] = talk.app_view(got)
        except Exception:  # noqa: BLE001 —— 整理不出來就不放，不能讓首頁壞掉
            out["insights"] = []
    if rec.get("down"):  # 帳務、權益或活動查不到：要用到它的推薦先不推，其他照常（畫面可標「部分資料」）
        out["partial"] = [connectors.SYSTEMS[s]["name"] for s in rec["down"] if s in connectors.SYSTEMS]
    return out


def reply_text(res):
    """把回覆攤平成純文字，給評測與審核用。"""
    parts = [b["text"] for b in res["reply"]["blocks"]]
    if res["reply"]["proactive"]:
        parts.append(res["reply"]["proactive"]["text"])
    return "\n".join(parts).replace("**", "")
