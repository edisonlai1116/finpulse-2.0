"""模擬「App 登入系統」簽 RS256 客戶身分權杖（給 IT 試公鑰驗章用；正式環境由行內 IdP 簽）。只用標準函式庫。

    python tools/customer_token.py keygen var/idp        # 產生一組 RSA 2048 金鑰：var/idp.private.json（私鑰，自己留著）、var/idp.jwks.json（公鑰）
    FP_CUSTOMER_TOKEN_JWKS=var/idp.jwks.json python server.py   # 平台只拿公鑰
    python tools/customer_token.py sign var/idp C001     # 用私鑰替客戶 C001 簽一張 10 分鐘的權杖，貼進 /v1 的 customer_token

私鑰只寫在你指定的本機檔案（var/ 不進版本庫），平台程式從頭到尾不讀它。這支的 RSA 只為了示範與測試，
正式的簽發一定在行內 IdP（HSM／金鑰管理服務），不要拿這支產生的金鑰上線。
"""
import base64
import hashlib
import json
import os
import secrets
import sys
import time

DI_SHA256 = bytes.fromhex("3031300d060960864801650304020105000420")


def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _int_b64(n):
    return _b64(n.to_bytes((n.bit_length() + 7) // 8, "big"))


def _probable_prime(n, rounds=40):
    if n < 2:
        return False
    for p in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37):
        if n % p == 0:
            return n == p
    d, r = n - 1, 0
    while d % 2 == 0:
        d //= 2
        r += 1
    for _ in range(rounds):
        a = secrets.randbelow(n - 3) + 2
        x = pow(a, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _prime(bits):
    while True:
        c = secrets.randbits(bits) | (1 << (bits - 1)) | (1 << (bits - 2)) | 1
        if _probable_prime(c):
            return c


def _inv(a, m):
    """模反元素（Python 3.7 沒有 pow(a, -1, m)）。"""
    g, x0, x1, b = m, 0, 1, a % m
    while b:
        q = g // b
        g, b = b, g - q * b
        x0, x1 = x1, x0 - q * x1
    if g != 1:
        raise ValueError("不可逆")
    return x0 % m


def keygen(bits=2048, kid=None):
    """回傳 (私鑰 dict, JWKS dict)。"""
    e = 65537
    while True:
        p, q = _prime(bits // 2), _prime(bits // 2)
        if p == q:
            continue
        phi = (p - 1) * (q - 1)
        if phi % e and (p * q).bit_length() == bits:
            break
    n = p * q
    d = _inv(e, phi)
    kid = kid or "idp-" + time.strftime("%Y%m%d") + "-" + secrets.token_hex(3)
    pub = {"kty": "RSA", "use": "sig", "alg": "RS256", "kid": kid, "n": _int_b64(n), "e": _int_b64(e)}
    return {"kid": kid, "n": n, "e": e, "d": d}, {"keys": [pub]}


def sign(priv, cid, ttl=600, iss=None, aud="finpulse", now=None):
    """用私鑰簽一張 RS256 權杖（RSASSA-PKCS1-v1_5＋SHA-256）。"""
    t = int(now if now is not None else time.time())
    head = _b64(json.dumps({"alg": "RS256", "typ": "JWT", "kid": priv["kid"]}, separators=(",", ":")).encode())
    claims = {"sub": str(cid), "aud": aud, "iat": t, "exp": t + int(ttl)}
    if iss:
        claims["iss"] = iss
    body = _b64(json.dumps(claims, separators=(",", ":")).encode())
    return sign_raw(priv, head, body)


def sign_raw(priv, head, body):
    """替已經編好的 header.payload 簽章（測試用來造各種權杖）。"""
    n, d = priv["n"], priv["d"]
    k = (n.bit_length() + 7) // 8
    tt = DI_SHA256 + hashlib.sha256(f"{head}.{body}".encode("ascii")).digest()
    em = b"\x00\x01" + b"\xff" * (k - len(tt) - 3) + b"\x00" + tt
    sig = pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")
    return f"{head}.{body}.{_b64(sig)}"


def main(argv):
    if len(argv) >= 2 and argv[0] == "keygen":
        base = argv[1]
        os.makedirs(os.path.dirname(base) or ".", exist_ok=True)
        priv, jwks = keygen()
        with open(base + ".private.json", "w", encoding="utf-8") as f:
            json.dump({k: (str(v) if isinstance(v, int) else v) for k, v in priv.items()}, f)
        os.chmod(base + ".private.json", 0o600)
        with open(base + ".jwks.json", "w", encoding="utf-8") as f:
            json.dump(jwks, f, indent=1)
        print(f"私鑰：{base}.private.json（自己留著，不要給平台）\n公鑰：{base}.jwks.json → 設 FP_CUSTOMER_TOKEN_JWKS={base}.jwks.json")
        return 0
    if len(argv) >= 3 and argv[0] == "sign":
        with open(argv[1] + ".private.json", encoding="utf-8") as f:
            raw = json.load(f)
        priv = {"kid": raw["kid"], "n": int(raw["n"]), "e": int(raw["e"]), "d": int(raw["d"])}
        print(sign(priv, argv[2], iss=os.environ.get("FP_CUSTOMER_TOKEN_ISS") or None))
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
