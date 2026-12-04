"""客戶身分權杖：對外 API（/v1）的客戶是誰，由 App 的登入系統簽章決定，不信任請求裡的 customer_id。

格式是標準 JWT（HS256 或 RS256）：header {"alg": "HS256"|"RS256", "typ": "JWT", "kid": 公鑰代號}、payload {"sub": 客戶代號, "aud": "finpulse", "exp": 到期秒數, "iat": 簽發秒數}。
- App 的登入系統（或 App 後端）在客戶登入後簽發，有效期短（建議 5～15 分鐘），App 後端呼叫 /v1 時帶在 customer_token。
- 平台只驗簽章、對象（aud）、到期（與設定時的簽發者 iss），取出 sub 當客戶代號；只收 HS256／RS256（不收 none、不收其他演算法）。
- 簽章金鑰放環境變數 FP_CUSTOMER_TOKEN_SECRET（與 App 登入系統共用，不進設定庫、稽核、匯出）。
  沒設定時用每次啟動隨機產生的「示範金鑰」，只在這台伺服器記憶體裡，重啟就換；管理畫面可以用它代簽示範權杖。
- 正式環境建議用非對稱簽章（主線 6，2026-12-03 已支援）：App 登入系統（行內 IdP／OIDC）用私鑰簽 RS256，平台只拿公鑰。
  公鑰用 OIDC 標準的 JWKS 格式給：環境變數 FP_CUSTOMER_TOKEN_JWKS＝JWKS 內容（JSON）、檔案路徑，或 IdP 的 jwks_uri 網址
  （網址或檔案每 10 分鐘重讀；遇到沒看過的 kid 立刻重讀一次，最多一分鐘一次——IdP 換金鑰不用重啟平台）。
  設了 JWKS 之後只收 RS256（除非同時設了 FP_CUSTOMER_TOKEN_SECRET 過渡），示範金鑰簽的 HS256 一律不收；平台自己沒有私鑰，不能代簽。
  另可設 FP_CUSTOMER_TOKEN_ISS 要求簽發者（iss）相符。RSA 驗章用標準函式庫的整數運算（PKCS#1 v1.5＋SHA-256，整段比對，不解析），金鑰至少 2048 位元。
只用 Python 標準函式庫。
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import urllib.request

AUD = "finpulse"
MAX_TTL = 3600   # 權杖最長有效期（秒）：超過的一律不收，避免簽出長效權杖
SKEW = 30        # 允許的時鐘誤差（秒）
_DEV = secrets.token_bytes(32)


class TokenError(Exception):
    pass


def configured():
    """是否設了正式的驗章方式（共用金鑰或公鑰）。False＝用示範金鑰，平台可以代簽。"""
    return bool(os.environ.get("FP_CUSTOMER_TOKEN_SECRET") or os.environ.get(JWKS_ENV, "").strip())


JWKS_ENV, ISS_ENV = "FP_CUSTOMER_TOKEN_JWKS", "FP_CUSTOMER_TOKEN_ISS"
JWKS_TTL = 600     # 從網址抓的公鑰幾秒後重抓
MIN_BITS = 2048
# PKCS#1 v1.5 的 DigestInfo（SHA-256）：RFC 8017 9.2 註 1
_DI_SHA256 = bytes.fromhex("3031300d060960864801650304020105000420")
_JW = {"src": None, "at": 0.0, "keys": {}, "error": "", "tried": 0.0, "busy": False}
_JW_LOCK = threading.Lock()


def _load_jwks(src):
    """讀 JWKS（JSON 內容、檔案或網址），回傳 {kid: (n, e)}。只收 RSA、用途是簽章、至少 2048 位元的公鑰。"""
    if src.startswith("{"):
        data = json.loads(src)
    elif src.startswith("http://"):
        raise ValueError("公鑰網址要用 https（http 可被中間人換掉公鑰）")
    elif src.startswith("https://"):
        with urllib.request.urlopen(src, timeout=5) as r:  # 行內 IdP 的 jwks_uri；正式環境走行內網路
            data = json.loads(r.read(256 * 1024).decode("utf-8"))
    else:
        with open(src, encoding="utf-8") as f:
            data = json.load(f)
    keys = {}
    for k in (data.get("keys") or []) if isinstance(data, dict) else []:
        if not isinstance(k, dict) or k.get("kty") != "RSA" or k.get("use", "sig") != "sig" or k.get("alg", "RS256") != "RS256":
            continue
        try:
            n, e = int.from_bytes(_unb64(k["n"]), "big"), int.from_bytes(_unb64(k["e"]), "big")
        except (KeyError, ValueError, TypeError):
            continue
        if n.bit_length() >= MIN_BITS and e >= 3 and e % 2 == 1:
            keys[str(k.get("kid") or "")] = (n, e)
    return keys


def _jwks(kid=None, force=False):
    """目前的公鑰。網址或檔案每 JWKS_TTL 秒重讀；遇到沒看過的 kid 立刻重讀（最多 60 秒一次）。
    重讀在鎖外面做（審查：IdP 慢的時候不能讓所有驗章一起卡住）：同一時間只有一個請求去讀，其他請求先用手上的那一份；
    第一次讀（手上還沒有）才等。讀不到時沿用上一份，畫面顯示原因。"""
    src = os.environ.get(JWKS_ENV, "").strip()
    if not src:
        return {}
    dyn = not src.startswith("{")  # 網址或檔案：IdP 換金鑰時內容會變，要定期重讀；直接給內容的只在內容變了才重讀
    with _JW_LOCK:
        t = time.time()
        fresh = _JW["src"] == src
        stale = not fresh or (dyn and t - _JW["at"] > JWKS_TTL) or force
        if kid is not None and kid not in _JW["keys"] and fresh and dyn and t - _JW["tried"] > 60:
            stale = True
        if not stale or (fresh and _JW.get("busy")):
            return dict(_JW["keys"])
        _JW["busy"], _JW["tried"] = True, t
    try:
        keys, err = _load_jwks(src), ""
    except Exception as ex:  # noqa: BLE001  讀不到：記下原因（畫面顯示），沿用上一份
        keys, err = None, type(ex).__name__
    with _JW_LOCK:
        _JW["busy"] = False
        if keys is not None:
            _JW.update(src=src, at=time.time(), keys=keys, error="")
        else:
            _JW["error"] = err
            if _JW["src"] != src:
                _JW.update(src=src, at=time.time(), keys={})
        return dict(_JW["keys"])


def status():
    """管理畫面用：目前用哪一種驗章方式（不回金鑰內容）。"""
    if os.environ.get(JWKS_ENV, "").strip():
        keys = _jwks()
        src = os.environ[JWKS_ENV].strip()
        return {"mode": "rs256", "name": "公鑰驗章（RS256，平台只有公鑰）", "kids": sorted(k or "（未命名）" for k in keys),
                "source": "網址" if src.startswith(("https://", "http://")) else "內容" if src.startswith("{") else "檔案",
                "iss": os.environ.get(ISS_ENV, ""), "error": _JW["error"], "hs256_too": bool(os.environ.get("FP_CUSTOMER_TOKEN_SECRET"))}
    if os.environ.get("FP_CUSTOMER_TOKEN_SECRET"):
        return {"mode": "hs256", "name": "共用金鑰（HS256）", "iss": os.environ.get(ISS_ENV, "")}
    return {"mode": "demo", "name": "示範金鑰（每次啟動隨機產生）", "iss": ""}


def _rs256_ok(key, msg, sig):
    """RSASSA-PKCS1-v1_5＋SHA-256 驗章：把簽章還原成整段編碼後「整段」和應有的樣子比對（不解析內容，避免偽造）。"""
    n, e = key
    k = (n.bit_length() + 7) // 8
    if len(sig) != k:
        return False
    s = int.from_bytes(sig, "big")
    if s >= n:
        return False
    em = pow(s, e, n).to_bytes(k, "big")
    t = _DI_SHA256 + hashlib.sha256(msg).digest()
    if k < len(t) + 11:
        return False
    return hmac.compare_digest(em, b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t)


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


def verify(token, secret=None, now=None, jwks=None, iss=None):
    """驗證並回傳客戶代號（說明見 claims）。交易驗證（帶 txn 的）不能拿來當客戶身分權杖。"""
    body = claims(token, secret=secret, now=now, jwks=jwks, iss=iss)
    if "txn" in body:
        raise TokenError("客戶身分權杖無效")
    return str(body["sub"])


def claims(token, secret=None, now=None, jwks=None, iss=None):
    """驗證並回傳客戶代號。不合格丟 TokenError（訊息不透露哪一段錯，只分「格式」「過期」「無效」）。
    RS256 用公鑰（jwks 參數或環境變數 FP_CUSTOMER_TOKEN_JWKS）；HS256 用共用金鑰（secret 參數或 FP_CUSTOMER_TOKEN_SECRET，沒有就是示範金鑰）。
    設了公鑰之後，HS256 只有在也設了共用金鑰（過渡期）時才收。演算法以設定為準，不信任權杖自己宣稱的。"""
    parts = str(token or "").split(".")
    if len(parts) != 3 or not all(parts) or len(token) > 8192:
        raise TokenError("客戶身分權杖格式不對")
    try:
        head, body = json.loads(_unb64(parts[0])), json.loads(_unb64(parts[1]))
        sig = _unb64(parts[2])
    except (ValueError, TypeError):
        raise TokenError("客戶身分權杖格式不對")
    if not isinstance(head, dict) or not isinstance(body, dict) or "crit" in head:  # crit：要求認得某些擴充，平台都不認得就一律不收（RFC 7515）
        raise TokenError("客戶身分權杖無效")
    signed = f"{parts[0]}.{parts[1]}".encode("ascii")
    use_jwks = jwks is not None or bool(os.environ.get(JWKS_ENV, "").strip())
    alg = head.get("alg")
    if alg == "RS256" and use_jwks:
        kid = str(head.get("kid") or "")
        keys = jwks if jwks is not None else _jwks(kid)
        key = keys.get(kid) or (next(iter(keys.values())) if not kid and len(keys) == 1 else None)
        if not key or not _rs256_ok(key, signed, sig):
            raise TokenError("客戶身分權杖無效")
    elif alg == "HS256" and (secret is not None or not use_jwks or os.environ.get("FP_CUSTOMER_TOKEN_SECRET")):
        want = hmac.new(secret or _secret(), signed, hashlib.sha256).digest()
        if not hmac.compare_digest(sig, want):
            raise TokenError("客戶身分權杖無效")
    else:  # none、其他演算法、或設了公鑰卻送 HS256（示範金鑰簽的）
        raise TokenError("客戶身分權杖無效")
    t = int(now if now is not None else time.time())
    exp, iat = body.get("exp"), body.get("iat", t)
    aud = body.get("aud")
    if not (aud == AUD or (isinstance(aud, list) and AUD in aud)) or not isinstance(exp, int) or not isinstance(iat, int) or not body.get("sub"):
        raise TokenError("客戶身分權杖無效")
    nbf = body.get("nbf")
    if nbf is not None and (not isinstance(nbf, int) or nbf - SKEW > t):
        raise TokenError("客戶身分權杖還沒生效")
    want_iss = iss if iss is not None else os.environ.get(ISS_ENV, "")
    if want_iss and body.get("iss") != want_iss:
        raise TokenError("客戶身分權杖無效（簽發者不符）")
    if exp + SKEW < t:
        raise TokenError("客戶身分權杖已過期，請 App 重新取得")
    if exp - iat > MAX_TTL or iat - SKEW > t:
        raise TokenError("客戶身分權杖無效（有效期太長或簽發時間在未來）")
    return body
