"""交易驗證（step-up）：會「打開風險」的代辦（例如恢復卡片），客戶按同意之後還要在 App 再驗一次身分，
而且驗的是「這一筆」的確切內容（動態連結，dynamic linking；PSD2 強客戶驗證、AWS AgentCore 代付款同樣要求）。

為什麼不是每個動作都要：暫停卡片是止血，多一道就慢一步，業界一律讓客戶馬上做；恢復卡片、改帳單寄送這類
會讓卡重新可以刷、或改變通知去向的，才要求再驗一次。哪個動作要驗是設定（settings/actions 的 items.*.verify）。

流程（和 RFC 9470 Step-up Authentication 同一個想法）：
  1. /v1/act 第一次呼叫回 confirm_text、consent_token，另外回 verification：
     {required, level, acr_values, txn_digest}——txn_digest＝客戶、動作、確認文字原文、這次同意代碼 四樣的指紋。
  2. App 讓客戶看確認文字、按同意，接著用 App 自己的交易驗證（裝置金鑰＋指紋／臉部，或動態密碼），
     由 App 登入系統（行內 IdP）簽一張 step_up_token（JWT）：sub＝客戶、aud＝finpulse、txn＝txn_digest、
     amr＝用了哪些驗證方式（RFC 8176：hwk 裝置金鑰、fpt 指紋、face 臉部、otp 動態密碼…）、5 分鐘內、jti 一次性。
  3. 第二次呼叫帶 confirm=true＋consent_token＋step_up_token；平台驗簽章（和客戶身分權杖同一把公鑰）、
     txn 一字不差、amr 夠強、jti 沒用過，才執行。確認文字被換掉、拿別筆的驗證、驗證方式不夠，都辦不了。
平台自己永遠拿不到客戶的指紋、密碼或卡號；只看得到 IdP 簽的結果。
示範金鑰（沒設 FP_CUSTOMER_TOKEN_* 時）才能由平台代簽，給前台與嵌入頁的「模擬指紋確認」用；正式環境不能代簽。
"""
import base64
import hashlib
import hmac
import json
import secrets
import time

from . import identity

DDL = "CREATE TABLE IF NOT EXISTS stepup_used(jti TEXT PRIMARY KEY, at INTEGER);"

LEVELS = {
    "device": {"name": "裝置綁定＋生物辨識", "acr": "urn:finpulse:acr:device", "ok": ({"hwk"},),
               "how": "App 用綁定的裝置金鑰＋指紋或臉部辨識確認"},
    "otp": {"name": "動態密碼", "acr": "urn:finpulse:acr:otp", "ok": ({"otp"}, {"sms"}, {"hwk"}),
            "how": "App 推播或簡訊動態密碼（裝置綁定＋生物辨識也算）"},
}
MAX_AGE = 300  # 驗證完 5 分鐘內要用掉


class StepUpError(Exception):
    """code：insufficient_user_authentication（沒帶或不夠強，照 RFC 9470 的名稱）或 step_up_invalid（帶了但不對）。"""

    def __init__(self, code, msg, level=""):
        super().__init__(msg)
        self.code, self.level = code, level


def attach(store):
    with store.lock:
        store.db.executescript(DDL)
        store.db.commit()


def digest(cid, action, shown, ask_hash):
    """這一筆的指紋：客戶、動作、確認文字原文、同意代碼（雜湊）。任何一樣不同，指紋就不同。"""
    raw = json.dumps([str(cid), str(action), str(shown), str(ask_hash)], ensure_ascii=False, separators=(",", ":"))
    return base64.urlsafe_b64encode(hashlib.sha256(raw.encode("utf-8")).digest()).rstrip(b"=").decode("ascii")


def describe(level):
    lv = LEVELS.get(level)
    if not lv:
        return {"required": False}
    return {"required": True, "level": level, "level_name": lv["name"], "acr_values": lv["acr"], "how": lv["how"]}


def _enough(level, amr):
    have = {str(a) for a in amr} if isinstance(amr, list) else set()
    return any(need <= have for need in LEVELS[level]["ok"])


def verify(store, token, cid, txn, level, now=None):
    """驗 step_up_token。成功回傳 amr（用了哪些驗證方式）；不合格丟 StepUpError。"""
    if level not in LEVELS:
        return []
    if not token:
        raise StepUpError("insufficient_user_authentication", f"這個動作要先在 App 完成交易驗證（{LEVELS[level]['name']}）", level)
    try:
        c = identity.claims(str(token), now=now)
    except identity.TokenError:
        raise StepUpError("step_up_invalid", "交易驗證無效或已過期，請重新驗證", level)
    t = int(now if now is not None else time.time())
    if str(c.get("sub")) != str(cid):
        raise StepUpError("step_up_invalid", "交易驗證不是這位客戶的", level)
    if not hmac.compare_digest(str(c.get("txn") or ""), str(txn)):
        raise StepUpError("step_up_invalid", "交易驗證的內容和這次要辦的不一樣，請重新確認", level)
    if t - int(c.get("iat", 0)) > MAX_AGE:
        raise StepUpError("step_up_invalid", "交易驗證已超過 5 分鐘，請重新驗證", level)
    if not _enough(level, c.get("amr")):
        raise StepUpError("insufficient_user_authentication", f"驗證方式不夠：這個動作要{LEVELS[level]['name']}", level)
    jti = str(c.get("jti") or "")
    if not jti or len(jti) > 128:
        raise StepUpError("step_up_invalid", "交易驗證缺少一次性代號", level)
    with store.lock:
        store.x("DELETE FROM stepup_used WHERE at < ?", (t - 86400,))
        try:
            store.x("INSERT INTO stepup_used(jti, at) VALUES(?, ?)", (hashlib.sha256(jti.encode()).hexdigest(), t))
        except Exception:  # noqa: BLE001  主鍵重複＝同一張驗證用第二次
            raise StepUpError("step_up_invalid", "這次交易驗證已經用過，請重新驗證", level)
    return [str(a) for a in c.get("amr")]


def can_demo_sign():
    """只有示範金鑰（沒設正式的客戶權杖驗章方式）時，平台才能代簽「模擬指紋確認」。"""
    return not identity.configured()


def demo_sign(cid, txn, amr=("hwk", "fpt"), now=None):
    if not can_demo_sign():
        raise StepUpError("step_up_invalid", "已設定正式的身分驗證，平台不能代簽交易驗證")
    t = int(now if now is not None else time.time())
    head = identity._b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = identity._b64(json.dumps({"sub": str(cid), "aud": identity.AUD, "iat": t, "exp": t + 120, "txn": txn, "amr": list(amr),
                                     "jti": secrets.token_urlsafe(12)}, separators=(",", ":")).encode())
    sig = hmac.new(identity._secret(), f"{head}.{body}".encode("ascii"), hashlib.sha256).digest()
    return f"{head}.{body}.{identity._b64(sig)}"
