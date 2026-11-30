"""客戶身分權杖：對外 API（/v1）的客戶是誰，由 App 的登入系統簽章決定，不信任請求裡的 customer_id。

格式是標準 JWT（HS256）：header {"alg": "HS256", "typ": "JWT"}、payload {"sub": 客戶代號, "aud": "finpulse", "exp": 到期秒數, "iat": 簽發秒數}。
- App 的登入系統（或 App 後端）在客戶登入後簽發，有效期短（建議 5～15 分鐘），App 後端呼叫 /v1 時帶在 customer_token。
- 平台只驗簽章、對象（aud）、到期，取出 sub 當客戶代號；演算法只收 HS256（不收 none、不收其他演算法）。
- 簽章金鑰放環境變數 FP_CUSTOMER_TOKEN_SECRET（與 App 登入系統共用，不進設定庫、稽核、匯出）。
  沒設定時用每次啟動隨機產生的「示範金鑰」，只在這台伺服器記憶體裡，重啟就換；管理畫面可以用它代簽示範權杖。
- 正式環境建議改成非對稱簽章（RS256／ES256，平台只拿公鑰）或接行內 OIDC 的 introspection；介面相同，換 verify() 的實作即可。
只用 Python 標準函式庫。
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import time

AUD = "finpulse"
MAX_TTL = 3600   # 權杖最長有效期（秒）：超過的一律不收，避免簽出長效權杖
SKEW = 30        # 允許的時鐘誤差（秒）
_DEV = secrets.token_bytes(32)


class TokenError(Exception):
    pass


def configured():
    """是否設了正式的簽章金鑰（False＝用示範金鑰）。"""
    return bool(os.environ.get("FP_CUSTOMER_TOKEN_SECRET"))


def _secret():
    s = os.environ.get("FP_CUSTOMER_TOKEN_SECRET")
    return s.encode("utf-8") if s else _DEV


def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def sign(cid, ttl=600, secret=None, now=None):
    """簽一張客戶身分權杖。正式環境由 App 登入系統簽，平台不代簽（只有示範金鑰時才開放代簽）。"""
    t = int(now if now is not None else time.time())
    head = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = _b64(json.dumps({"sub": str(cid), "aud": AUD, "iat": t, "exp": t + int(ttl)}, separators=(",", ":")).encode())
    sig = hmac.new(secret or _secret(), f"{head}.{body}".encode("ascii"), hashlib.sha256).digest()
    return f"{head}.{body}.{_b64(sig)}"


def verify(token, secret=None, now=None):
    """驗證並回傳客戶代號。不合格丟 TokenError（訊息不透露哪一段錯，只分「格式」「過期」「無效」）。"""
    parts = str(token or "").split(".")
    if len(parts) != 3 or not all(parts):
        raise TokenError("客戶身分權杖格式不對")
    try:
        head, body = json.loads(_unb64(parts[0])), json.loads(_unb64(parts[1]))
        sig = _unb64(parts[2])
    except (ValueError, TypeError):
        raise TokenError("客戶身分權杖格式不對")
    if not isinstance(head, dict) or head.get("alg") != "HS256" or not isinstance(body, dict):
        raise TokenError("客戶身分權杖無效")
    want = hmac.new(secret or _secret(), f"{parts[0]}.{parts[1]}".encode("ascii"), hashlib.sha256).digest()
    if not hmac.compare_digest(sig, want):
        raise TokenError("客戶身分權杖無效")
    t = int(now if now is not None else time.time())
    exp, iat = body.get("exp"), body.get("iat", t)
    if body.get("aud") != AUD or not isinstance(exp, int) or not isinstance(iat, int) or not body.get("sub"):
        raise TokenError("客戶身分權杖無效")
    if exp + SKEW < t:
        raise TokenError("客戶身分權杖已過期，請 App 重新取得")
    if exp - iat > MAX_TTL or iat - SKEW > t:
        raise TokenError("客戶身分權杖無效（有效期太長或簽發時間在未來）")
    return str(body["sub"])
