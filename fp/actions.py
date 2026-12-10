"""代客戶辦理：寫入類動作一律要客戶「當下」同意，同意的文字、時間、通路都留紀錄。

流程：回覆帶出「幫我改成電子帳單」這類按鈕 → 畫面先顯示確認文字（設定裡的 confirm），同時發一次性「同意代碼」
→ 客戶按同意，畫面把代碼送回 → 這裡檢查代碼（綁客戶、動作、通路、對話、顯示確認的人，幾分鐘內有效，只能用一次）
與授權（動作存在、對應工具啟用而且授權給上架中的 Agent、客戶是示範客戶）→ 寫入 → 同意紀錄（顯示與同意兩個時間）＋稽核。

為什麼要代碼：沒有代碼時，任何人送一次「confirm=true」就能代辦，稽核卻記成「客戶同意」（2026-11-30 審查 R3）。
代碼只存雜湊；確認文字是伺服器在發代碼時記下的，客戶同意的就是他看到的那段字。
發代碼前還要確認：這個動作確實是 Agent 在這位客戶、這個通路的某一則回覆裡提出的（對話編號），而且那則回覆不太舊。

PoC 的「寫入」是改模擬客戶資料（代表帳務系統）；正式環境換成呼叫行內 API，代碼再綁 App 登入身分。
會打開風險的動作（恢復卡片…）另外要交易驗證（fp/stepup.py）：客戶在 App 用裝置綁定＋生物辨識（或動態密碼）
確認「這一筆」，由 App 登入系統簽 step_up_token，平台核對內容一字不差才辦。
"""
import hashlib
import contextlib
import json
import secrets
import threading
import time

from . import expr
from . import connectors
from . import stepup
from .store import now


class ActionError(Exception):
    pass


def catalog(cfg):
    return (cfg.get("settings", {}).get("actions") or {}).get("items", {})


CARD_TOOLS = ("freeze_card", "unfreeze_card")  # 對象是單一張卡（最近一筆交易的卡），不是帳單
NUDGE_TOOLS = ("mute_nudges", "unmute_nudges")  # 對象是幾類主動提醒（提出這個動作的那則回覆記下的 action_topic）；寫平台自己的偏好表，不是行內系統


def _topics(store, conv_id):
    """停掉／恢復哪幾類提醒：照提出這個動作的那則回覆記下的類別（排序好的代號清單）。"""
    from . import proactive
    row = store.q("SELECT reply FROM conversations WHERE id=?", (conv_id,)) if conv_id not in (None, "") else []
    try:
        raw = json.loads(row[0]["reply"] or "{}").get("action_topic") if row else ""
    except ValueError:
        raw = ""
    return sorted(t for t in str(raw or "").split(",") if t in proactive.TOPICS)


def _topic_names(topics):
    from . import proactive
    return "、".join(proactive.TOPICS[t][0] for t in topics) or "這類提醒"


_LOCAL = threading.local()


def _bank(cfg):
    """平常照設定（模擬或行內系統）；交易驗證演練時這個執行緒一律用模擬資料（不呼叫行內系統、不受斷線演練影響）。"""
    if getattr(_LOCAL, "mock", False):
        return connectors.MockBank(cfg, drill=False)
    return connectors.bank(cfg)


@contextlib.contextmanager
def mock_bank():
    _LOCAL.mock = True
    try:
        yield
    finally:
        _LOCAL.mock = False


def _target(store, cfg, cid, conv_id):
    """暫停／恢復的是哪張卡：照提出這個動作的那則回覆記下的卡（客戶點名的、或盜刷那筆的卡）。"""
    bank = _bank(cfg)
    held = [k["id"] for k in bank.customer(cid)["cards"]]
    row = store.q("SELECT reply FROM conversations WHERE id=?", (conv_id,)) if conv_id not in (None, "") else []
    try:
        card = json.loads(row[0]["reply"] or "{}").get("action_card") if row else None
    except ValueError:
        card = None
    if card == "*" and len(held) > 1:  # 「兩張都掉了」：這則回覆提出的是全部卡片
        return "*"
    return card if card in held else bank.target_card(cid)


def _card(cfg, cid, tool="", card=None):
    bank = _bank(cfg)
    if tool in CARD_TOOLS:
        if card == "*":
            held = [k["id"] for k in bank.customer(cid)["cards"]]
            ids = [k for k in held if k in bank.frozen(cid)] if tool == "unfreeze_card" else held
            return "全部卡片（" + "、".join(expr.fmt_card(k) for k in (ids or held)) + "）"
        return expr.fmt_card(card or bank.target_card(cid))
    if tool == "set_ebill":  # 電子帳單是整位客戶一起改（名下每張卡的帳單），不是只改第一張（獨立審查 2026-12-11）
        held = [k["id"] for k in bank.customer(cid).get("cards") or []]
        if held:
            return "、".join(expr.fmt_card(k) for k in held)
    return expr.fmt_card(bank.customer(cid).get("bill", {}).get("card", ""))


TTL_S = 300        # 同意代碼幾秒內有效（settings/actions 的 consent_ttl_s 可改）
CONV_MAX_S = 1800  # 提出這個動作的回覆最多多久以前（超過就要客戶重新問一次）
BAD = "這次確認已失效或與辦理內容不符，請重新按一次按鈕確認"


def _h(token):
    return hashlib.sha256(("fp-consent:" + str(token)).encode()).hexdigest()


def _age_s(at):
    try:
        return time.time() - time.mktime(time.strptime(at, "%Y-%m-%d %H:%M:%S"))
    except (TypeError, ValueError):
        return 1e9


def preview(cfg, cid, name, card=None, topics=None):
    """顯示給客戶確認的文字（還沒執行）。"""
    a = catalog(cfg).get(name)
    if not a:
        raise ActionError(f"沒有這個動作：{name}")
    if a.get("tool") in NUDGE_TOOLS:
        return {"action": name, "confirm": a["confirm"].replace("{topic}", _topic_names(topics or [])), "undo": a.get("undo", "")}
    card = _card(cfg, cid, a.get("tool"), card)
    return {"action": name, "confirm": a["confirm"].replace("{card}", card), "undo": a.get("undo", "")}


def ask(store, cfg, user, cid, name, channel="cust", conv_id=None):
    """顯示確認文字並發一次性同意代碼。代碼只回給畫面一次，伺服器只存雜湊。"""
    if cid not in cfg.get("mock_customers", {}):  # 先擋：不要讓客戶按了同意才說不能辦
        raise ActionError("PoC 只開放三位示範客戶代為辦理，其他客戶請轉接專員")
    try:
        conv_id = int(conv_id)
    except (TypeError, ValueError):
        raise ActionError("要從對話裡的按鈕發起，才能代為辦理")
    tool_ = (catalog(cfg).get(name) or {}).get("tool")
    if tool_ in NUDGE_TOOLS and not _topics(store, conv_id):
        raise ActionError("不確定要設定哪一類提醒，請再跟我說一次是哪一類")
    shown = preview(cfg, cid, name, _target(store, cfg, cid, conv_id) if tool_ in CARD_TOOLS else None, _topics(store, conv_id) if tool_ in NUDGE_TOOLS else None)
    row = store.q("SELECT customer_id, channel, reply, at FROM conversations WHERE id=?", (conv_id,))
    if not row or row[0]["customer_id"] != cid or row[0]["channel"] != channel:
        raise ActionError("這段對話不是這位客戶的，不能代為辦理")
    try:
        offered = json.loads(row[0]["reply"] or "{}").get("actions") or []
    except ValueError:
        offered = []
    if name not in offered:
        raise ActionError("這個動作不是助理在這段對話裡提出的，不能代為辦理")
    if _age_s(row[0]["at"]) > CONV_MAX_S:
        raise ActionError("這段對話太久了，請重新問一次再辦理")
    ttl = int((cfg.get("settings", {}).get("actions") or {}).get("consent_ttl_s") or TTL_S)
    token = secrets.token_urlsafe(24)
    tgt = _targets(store, cfg, cid, conv_id, (catalog(cfg).get(name) or {}).get("tool"))  # 確認時就定好要辦哪幾張卡：執行時只辦這幾張
    store.x("INSERT INTO consent_asks(hash,at,exp,customer_id,action,channel,conv_id,by,shown,used_at,target) VALUES(?,?,?,?,?,?,?,?,?,NULL,?)",
            (_h(token), now(), time.time() + ttl, cid, name, channel, conv_id, user.get("id", ""), shown["confirm"], json.dumps(tgt)))
    lv = level(cfg, name, channel)
    ver = dict(stepup.describe(lv), txn_digest=stepup.digest(cid, name, shown["confirm"], _h(token), tgt)) if lv else {"required": False}
    return dict(shown, token=token, ttl_s=ttl, verification=ver)


def _targets(store, cfg, cid, conv_id, tool):
    """這次實際會動到哪幾張卡（排序好的代號清單）或哪幾類提醒；都不是回 None。"""
    if tool in NUDGE_TOOLS:
        return _topics(store, conv_id)
    if tool not in CARD_TOOLS:
        return None
    card = _target(store, cfg, cid, conv_id)
    if card != "*":
        return [card]
    bank = _bank(cfg)
    held, fz = [k["id"] for k in bank.customer(cid)["cards"]], set(bank.frozen(cid))
    return sorted(k for k in held if (k in fz) == (tool == "unfreeze_card"))


def demo_txn(store, user, cid, txn):
    """示範用的「模擬指紋確認」只替這個人自己發起、還沒用掉、還沒過期、而且要交易驗證的那一筆代簽（不替任意內容簽）。"""
    for r in store.q("SELECT * FROM consent_asks WHERE customer_id=? AND by=? AND used_at IS NULL AND exp > ? ORDER BY id DESC LIMIT 20",
                     (cid, user.get("id", ""), time.time())):
        try:
            tgt = json.loads(r.get("target") or "null")
        except ValueError:
            tgt = None
        if stepup.digest(cid, r["action"], r["shown"], r["hash"], tgt) == txn:
            return r
    return None


def level(cfg, name, channel):
    """這個動作在這個通路要不要交易驗證、要哪一級。行員通路由行員依作業程序核對身分，不另外要求。"""
    a = catalog(cfg).get(name) or {}
    lv = a.get("verify") or ""
    return lv if lv in stepup.LEVELS and channel in (a.get("verify_channels") or ["cust"]) else ""


def _check_token(store, user, cid, name, channel, conv_id, token):
    if not token:
        raise ActionError("需要客戶當下同意才能代為辦理（要先顯示確認內容，客戶按同意）")
    r = store.q("SELECT * FROM consent_asks WHERE hash=?", (_h(token),))
    r = r and r[0]
    why = ("找不到這次確認" if not r else "已經用過" if r["used_at"] else "已過期" if r["exp"] < time.time()
           else "客戶、動作或通路不符" if (r["customer_id"], r["action"], r["channel"]) != (cid, name, channel)
           else "對話不符" if conv_id not in (None, "", r["conv_id"]) and str(conv_id) != str(r["conv_id"])
           else "確認與同意不是同一位操作者" if r["by"] != user.get("id", "") else "")
    if why:
        store.audit(user, "代辦同意驗證失敗", f"{cid}：{name}", why)
        raise ActionError(BAD)
    return r


def _consume(store, ask_id):
    """作廢代碼；兩個請求同時用同一個代碼時只有一個成功。"""
    with store.lock:
        cur = store.db.execute("UPDATE consent_asks SET used_at=? WHERE id=? AND used_at IS NULL", (now(), ask_id))
        store.db.commit()
        return cur.rowcount == 1


class StepUpNeeded(ActionError):
    def __init__(self, e):
        super().__init__(str(e))
        self.code, self.level, self.void = e.code, e.level, getattr(e, "void", False)


def _authorize(store, cfg, user, cid, name, channel, conv_id, token, step_up, jwks=None):
    """執行前的所有把關（同意代碼、工具與 Agent 授權、對象沒變、交易驗證）。不寫入任何客戶資料；交易驗證演練也只跑到這裡。"""
    a = catalog(cfg).get(name)
    if not a:
        raise ActionError(f"沒有這個動作：{name}")
    asked = _check_token(store, user, cid, name, channel, conv_id, token)
    tool = cfg.get("tools", {}).get(a["tool"])
    if not tool or not tool.get("enabled", True):
        raise ActionError("這個動作的工具目前停用")
    agents = [g for g in cfg.get("agents", {}).values() if g.get("status") == "已上架" and a["tool"] in g.get("tools", []) and channel in g.get("channels", [])]
    if not agents:
        raise ActionError("沒有上架中的 Agent 被授權在這個通路代辦此事")
    c = cfg.get("mock_customers", {}).get(cid)
    if not c:
        raise ActionError("PoC 只開放三位示範客戶代為辦理")
    try:
        tgt = json.loads(asked.get("target") or "null")
    except ValueError:
        tgt = None
    if a["tool"] in CARD_TOOLS and tgt != _targets(store, cfg, cid, asked["conv_id"], a["tool"]):
        store.audit(user, "代辦同意驗證失敗", f"{cid}：{name}", "確認之後卡片狀態變了（確認的對象和現在要辦的不同）")
        raise ActionError("卡片狀態剛剛有變動（例如另一個通路已經處理），為了安全請重新確認一次")
    lv, amr = level(cfg, name, channel), []
    if lv:  # 交易驗證：綁定這次的確認文字、同意代碼與對象（動態連結）；失敗不作廢同意代碼，客戶重新驗證就好——但連錯太多次就作廢
        try:
            amr = stepup.verify(store, step_up, cid, stepup.digest(cid, name, asked["shown"], asked["hash"], tgt), lv, jwks=jwks)
        except stepup.StepUpError as e:
            if e.code == "step_up_invalid" or (e.code == "insufficient_user_authentication" and step_up):  # 帶了卻不對或不夠強都留紀錄；沒帶是正常流程的第一步
                store.audit(user, stepup.FAIL_ACTION, f"{cid}：{name}", str(e))
                stepup.fail_alert(store, user, cid)
            if e.counts and stepup.fail(store, asked["id"]) >= stepup.MAX_FAILS and _consume(store, asked["id"]):
                store.audit(user, stepup.VOID_ACTION, f"{cid}：{name}", f"同一次同意累計 {stepup.MAX_FAILS} 次驗證不對（不是本人、內容不符或簽章不對；可能有人在試）")
                stepup.void_alert(store, user, cid)
                e = stepup.StepUpError("step_up_invalid", f"累計 {stepup.MAX_FAILS} 次驗證不對，這次同意已作廢；請重新按一次按鈕確認", lv, void=True)
            raise StepUpNeeded(e)
    return a, asked, tgt, lv, amr, agents, c


def perform(store, cfg, user, cid, name, channel="cust", conv_id=None, token=None, step_up=None):
    a, asked, tgt, lv, amr, agents, c = _authorize(store, cfg, user, cid, name, channel, conv_id, token, step_up)
    asked["verified"] = (stepup.LEVELS[lv]["name"] + "（" + "、".join(amr) + "）") if lv else ("行員依作業程序核對客戶身分" if a.get("verify") else "")
    asked["targets"] = tgt
    if a["tool"] in NUDGE_TOOLS:  # 主動提醒偏好是平台自己的設定（不是行內系統）：照確認時定好的類別記下
        return _perform_pref(store, cfg, user, cid, name, channel, a, asked, agents, tgt or [])
    bank = _bank(cfg)
    if bank.remote:  # 設了 FP_CORE_URL：照介面規格呼叫行內系統辦理，狀態以行內系統為準
        return _perform_remote(store, cfg, user, cid, name, channel, a, asked, agents, bank)
    before, after = dict(c), dict(c)
    card = None
    if a["tool"] == "set_ebill":
        if c.get("ebill"):
            raise ActionError("已經是電子帳單了")
        after["ebill"] = True
    elif a["tool"] in CARD_TOOLS:
        card, frozen = _target(store, cfg, cid, asked["conv_id"]), list(c.get("frozen") or [])
        held = [k["id"] for k in c.get("cards", [])]
        if card == "*":  # 全部卡片：暫停還沒暫停的、恢復暫停中的
            if a["tool"] == "freeze_card":
                if set(held) <= set(frozen):
                    raise ActionError("這些卡都已經暫停了")
                after["frozen"] = frozen + [k for k in held if k not in frozen]
            else:
                if not frozen:
                    raise ActionError("目前沒有暫停中的卡")
                after["frozen"] = []
        elif a["tool"] == "freeze_card":
            if card in frozen:
                raise ActionError("這張卡已經暫停了")
            after["frozen"] = frozen + [card]
        else:
            if card not in frozen:
                raise ActionError("這張卡目前沒有暫停")
            after["frozen"] = [k for k in frozen if k != card]
    else:
        raise ActionError("這個動作還沒有實作")
    if not _consume(store, asked["id"]):
        store.audit(user, "代辦同意驗證失敗", f"{cid}：{name}", "已經用過（同時送出）")
        raise ActionError(BAD)
    store.put("mock_customers", cid, after, "代客戶辦理", note=f"{name}（客戶同意）")  # 模擬帳務系統的寫入
    done = a["done"].replace("{card}", _card(cfg, cid, a["tool"], card if a["tool"] in CARD_TOOLS else None))
    store.x("INSERT INTO consents(at,customer_id,action,tool,shown,channel,conv_id,by,result,asked_at,ask_id,verified) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (now(), cid, name, a["tool"], asked["shown"], channel, asked["conv_id"], user.get("id", ""), "完成", asked["at"], asked["id"], asked["verified"]))
    store.audit(user, "代客戶辦理", f"{cid}：{name}",
                f"客戶當下同意（{channel}，對話 #{asked['conv_id']}）；顯示確認 {asked['at']}、按同意 {now()}；確認文字：{asked['shown']}"
                + (f"；交易驗證：{asked['verified']}" if asked["verified"] else "") + "；結果：完成")
    return {"done": done, "undo": a.get("undo", ""), "agent": agents[0]["name"], "changed": {k: after[k] for k in after if before.get(k) != after.get(k)}}


def _perform_pref(store, cfg, user, cid, name, channel, a, asked, agents, topics):
    """客戶說不要再提醒（或恢復）：記進 cust_prefs（跨對話記住），之後主動提醒的治理檢查會擋下這幾類。同意與稽核和其他代辦一樣留。"""
    from . import proactive
    if not topics:
        raise ActionError("不確定要設定哪一類提醒，請再跟我說一次是哪一類")
    if not _consume(store, asked["id"]):
        store.audit(user, "代辦同意驗證失敗", f"{cid}：{name}", "已經用過（同時送出）")
        raise ActionError(BAD)
    on = a["tool"] == "mute_nudges"
    proactive.set_mute(store, cid, topics, on, via={"cust": "客戶在 App 說", "staff": "行員代為設定"}.get(channel, channel), conv_id=asked["conv_id"])
    names = _topic_names(topics)
    store.x("INSERT INTO consents(at,customer_id,action,tool,shown,channel,conv_id,by,result,asked_at,ask_id,verified) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (now(), cid, name, a["tool"], asked["shown"], channel, asked["conv_id"], user.get("id", ""), "完成", asked["at"], asked["id"], ""))
    store.audit(user, "代客戶辦理", f"{cid}：{name}", f"客戶當下同意（{channel}，對話 #{asked['conv_id']}）；確認文字：{asked['shown']}；類別：{names}；結果：完成")
    return {"done": a["done"].replace("{topic}", names), "undo": a.get("undo", ""), "agent": agents[0]["name"], "changed": {"nudge_off" if on else "nudge_on": topics}}


def _perform_remote(store, cfg, user, cid, name, channel, a, asked, agents, bank):
    """寫入走行內系統：Idempotency-Key 由這次同意產生（同一次同意重送只會辦一次）；行內回錯照實告訴客戶，不記成完成。"""
    tool = a["tool"]
    try:
        if tool == "set_ebill":
            ops = [("ebill", None)]
        else:
            card = _target(store, cfg, cid, asked["conv_id"])
            fz = bank.frozen(cid)
            held = [k["id"] for k in bank.cards(cid)]
            if card == "*":
                ids = [k for k in held if k not in fz] if tool == "freeze_card" else [k for k in held if k in fz]
                if not ids:
                    raise ActionError("這些卡都已經暫停了" if tool == "freeze_card" else "目前沒有暫停中的卡")
            else:
                ids = [card]
            ops = [("freeze" if tool == "freeze_card" else "unfreeze", k) for k in ids]
    except connectors.Unavailable as e:
        raise ActionError(f"{connectors.SYSTEMS.get(e.system, {}).get('name', '行內系統')}暫時查不到，這次沒有辦理，請稍後再試或轉接專員")
    if not _consume(store, asked["id"]):
        store.audit(user, "代辦同意驗證失敗", f"{cid}：{name}", "已經用過（同時送出）")
        raise ActionError(BAD)
    done_ids, err, unsure = [], "", False
    for op, card in ops:
        # 冪等鍵：客戶代號＋這次同意（隨機代碼的雜湊）＋動作＋卡片。同一次同意重送只辦一次；換資料庫、多個環境接同一個閘道也不會撞號
        key = f"fp-{cid}-{asked['hash'][:32]}-{op}-{card or ''}"
        try:
            r = bank.write(op, cid, card, key=key)
            done_ids.append(r.get("request_id", ""))
        except connectors.Unavailable as e:
            # 逾時或回應壞掉：行內系統可能其實已經辦好了。重查一次狀態，照實記錄（審查：不能把「不知道」記成「未完成」）
            got = _verify(cfg, cid, op, card)
            if got is True:
                done_ids.append("（逾時後查證已完成）")
                continue
            err = f"{connectors.SYSTEMS.get(e.system, {}).get('name', '行內系統')}沒有回應"
            unsure = got is None
            break
        except connectors.ConnectorError as e:
            err = str(e)[:60]
            break
    result = "完成" if not err else ("結果未確認：" if unsure else "部分完成：" if done_ids else "未完成：") + err
    store.x("INSERT INTO consents(at,customer_id,action,tool,shown,channel,conv_id,by,result,asked_at,ask_id,verified) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (now(), cid, name, tool, asked["shown"], channel, asked["conv_id"], user.get("id", ""), result, asked["at"], asked["id"], asked.get("verified", "")))
    store.audit(user, "代客戶辦理", f"{cid}：{name}",
                f"客戶當下同意（{channel}，對話 #{asked['conv_id']}）；顯示確認 {asked['at']}、按同意 {now()}；確認文字：{asked['shown']}；"
                + (f"交易驗證：{asked['verified']}；" if asked.get("verified") else "") +
                f"行內系統交易序號：{'、'.join(x for x in done_ids if x) or '無'}；結果：{result}")
    if err and unsure:
        raise ActionError(f"行內系統回應逾時，還在確認是否已經辦好（{err}）。請先不要重複操作，稍後再問我一次狀態，或按「轉接客服」由專員確認")
    if err:
        raise ActionError(f"這次沒有辦理完成（{err}），請稍後再試或轉接專員；已經辦好的部分不會重複辦理")
    card = ops[0][1] if len(ops) == 1 else ("*" if ops and ops[0][1] else None)
    done = a["done"].replace("{card}", _card(cfg, cid, tool, card if tool in CARD_TOOLS else None))
    return {"done": done, "undo": a.get("undo", ""), "agent": agents[0]["name"], "changed": {"core_request_ids": [x for x in done_ids if x]}}


def _verify(cfg, cid, op, card):
    """寫入逾時後重查狀態：True＝其實已經辦好、False＝確定沒辦、None＝還是查不到。"""
    try:
        b = _bank(cfg)
        if op == "ebill":
            return bool(b.customer(cid).get("ebill"))
        fz = b.frozen(cid)
        return (card in fz) if op == "freeze" else (card not in fz)
    except connectors.ConnectorError:
        return None


def recent(store, limit=20):
    return store.q("SELECT id,asked_at,at,customer_id,action,channel,conv_id,result FROM consents ORDER BY id DESC LIMIT ?", (limit,))
