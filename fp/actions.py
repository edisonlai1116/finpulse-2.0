"""代客戶辦理：寫入類動作一律要客戶「當下」同意，同意的文字、時間、通路都留紀錄。

流程：回覆帶出「幫我改成電子帳單」這類按鈕 → 畫面先顯示確認文字（設定裡的 confirm），同時發一次性「同意代碼」
→ 客戶按同意，畫面把代碼送回 → 這裡檢查代碼（綁客戶、動作、通路、對話、顯示確認的人，幾分鐘內有效，只能用一次）
與授權（動作存在、對應工具啟用而且授權給上架中的 Agent、客戶是示範客戶）→ 寫入 → 同意紀錄（顯示與同意兩個時間）＋稽核。

為什麼要代碼：沒有代碼時，任何人送一次「confirm=true」就能代辦，稽核卻記成「客戶同意」（2026-11-30 審查 R3）。
代碼只存雜湊；確認文字是伺服器在發代碼時記下的，客戶同意的就是他看到的那段字。
發代碼前還要確認：這個動作確實是 Agent 在這位客戶、這個通路的某一則回覆裡提出的（對話編號），而且那則回覆不太舊。

PoC 的「寫入」是改模擬客戶資料（代表帳務系統）；正式環境換成呼叫行內 API，代碼再綁 App 登入身分，
並加上交易驗證（OTP／裝置綁定）。
"""
import hashlib
import json
import secrets
import time

from . import expr
from .connectors import MockBank
from .store import now


class ActionError(Exception):
    pass


def catalog(cfg):
    return (cfg.get("settings", {}).get("actions") or {}).get("items", {})


CARD_TOOLS = ("freeze_card", "unfreeze_card")  # 對象是單一張卡（最近一筆交易的卡），不是帳單


def _target(store, cfg, cid, conv_id):
    """暫停／恢復的是哪張卡：照提出這個動作的那則回覆記下的卡（客戶點名的、或盜刷那筆的卡）。"""
    bank = MockBank(cfg)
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
    bank = MockBank(cfg)
    if tool in CARD_TOOLS:
        if card == "*":
            held = [k["id"] for k in bank.customer(cid)["cards"]]
            ids = [k for k in held if k in bank.frozen(cid)] if tool == "unfreeze_card" else held
            return "全部卡片（" + "、".join(expr.fmt_card(k) for k in (ids or held)) + "）"
        return expr.fmt_card(card or bank.target_card(cid))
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


def preview(cfg, cid, name, card=None):
    """顯示給客戶確認的文字（還沒執行）。"""
    a = catalog(cfg).get(name)
    if not a:
        raise ActionError(f"沒有這個動作：{name}")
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
    shown = preview(cfg, cid, name, _target(store, cfg, cid, conv_id) if (catalog(cfg).get(name) or {}).get("tool") in CARD_TOOLS else None)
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
    store.x("INSERT INTO consent_asks(hash,at,exp,customer_id,action,channel,conv_id,by,shown,used_at) VALUES(?,?,?,?,?,?,?,?,?,NULL)",
            (_h(token), now(), time.time() + ttl, cid, name, channel, conv_id, user.get("id", ""), shown["confirm"]))
    return dict(shown, token=token, ttl_s=ttl)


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


def perform(store, cfg, user, cid, name, channel="cust", conv_id=None, token=None):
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
    store.x("INSERT INTO consents(at,customer_id,action,tool,shown,channel,conv_id,by,result,asked_at,ask_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (now(), cid, name, a["tool"], asked["shown"], channel, asked["conv_id"], user.get("id", ""), "完成", asked["at"], asked["id"]))
    store.audit(user, "代客戶辦理", f"{cid}：{name}",
                f"客戶當下同意（{channel}，對話 #{asked['conv_id']}）；顯示確認 {asked['at']}、按同意 {now()}；確認文字：{asked['shown']}；結果：完成")
    return {"done": done, "undo": a.get("undo", ""), "agent": agents[0]["name"], "changed": {k: after[k] for k in after if before.get(k) != after.get(k)}}


def recent(store, limit=20):
    return store.q("SELECT id,asked_at,at,customer_id,action,channel,conv_id,result FROM consents ORDER BY id DESC LIMIT ?", (limit,))
