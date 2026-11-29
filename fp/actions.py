"""代客戶辦理：寫入類動作一律要客戶「當下」同意，同意的文字、時間、通路都留紀錄。

流程：回覆帶出「幫我改成電子帳單」這類按鈕 → 畫面先顯示確認文字（設定裡的 confirm）→ 客戶按同意
→ 這裡檢查（動作存在、對應工具啟用而且授權給上架中的 Agent、客戶是示範客戶）→ 寫入 → 同意紀錄＋稽核。
PoC 的「寫入」是改模擬客戶資料（代表帳務系統）；正式環境換成呼叫行內 API，並加上交易驗證（OTP／裝置綁定）。
"""
import json

from . import expr
from .connectors import MockBank
from .store import now


class ActionError(Exception):
    pass


def catalog(cfg):
    return (cfg.get("settings", {}).get("actions") or {}).get("items", {})


def _card(cfg, cid):
    c = MockBank(cfg).customer(cid)
    return expr.fmt_card(c.get("bill", {}).get("card", ""))


def preview(cfg, cid, name):
    """顯示給客戶確認的文字（還沒執行）。"""
    a = catalog(cfg).get(name)
    if not a:
        raise ActionError(f"沒有這個動作：{name}")
    card = _card(cfg, cid)
    return {"action": name, "confirm": a["confirm"].replace("{card}", card), "undo": a.get("undo", "")}


def perform(store, cfg, user, cid, name, channel="cust", conv_id=None, consent=False):
    a = catalog(cfg).get(name)
    if not a:
        raise ActionError(f"沒有這個動作：{name}")
    if not consent:
        raise ActionError("需要客戶當下同意才能代為辦理")
    tool = cfg.get("tools", {}).get(a["tool"])
    if not tool or not tool.get("enabled", True):
        raise ActionError("這個動作的工具目前停用")
    agents = [g for g in cfg.get("agents", {}).values() if g.get("status") == "已上架" and a["tool"] in g.get("tools", []) and channel in g.get("channels", [])]
    if not agents:
        raise ActionError("沒有上架中的 Agent 被授權在這個通路代辦此事")
    c = cfg.get("mock_customers", {}).get(cid)
    if not c:
        raise ActionError("PoC 只開放三位示範客戶代為辦理")
    shown = preview(cfg, cid, name)
    before, after = dict(c), dict(c)
    if a["tool"] == "set_ebill":
        if c.get("ebill"):
            raise ActionError("已經是電子帳單了")
        after["ebill"] = True
    else:
        raise ActionError("這個動作還沒有實作")
    store.put("mock_customers", cid, after, "代客戶辦理", note=f"{name}（客戶同意）")  # 模擬帳務系統的寫入
    done = a["done"].replace("{card}", _card(cfg, cid))
    store.x("INSERT INTO consents(at,customer_id,action,tool,shown,channel,conv_id,by,result) VALUES(?,?,?,?,?,?,?,?,?)",
            (now(), cid, name, a["tool"], shown["confirm"], channel, conv_id, user.get("id", ""), "完成"))
    store.audit(user, "代客戶辦理", f"{cid}：{name}", f"客戶當下同意（{channel}）；確認文字：{shown['confirm']}；結果：完成")
    return {"done": done, "undo": a.get("undo", ""), "agent": agents[0]["name"], "changed": {k: after[k] for k in after if before.get(k) != after.get(k)}}


def recent(store, limit=20):
    return store.q("SELECT id,at,customer_id,action,channel,result FROM consents ORDER BY id DESC LIMIT ?", (limit,))
