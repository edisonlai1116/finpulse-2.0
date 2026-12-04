"""行內單一登入（OpenID Connect）＋ AD 群組對應角色。

IT 第一輪會問：「行員怎麼登入？要另外管一套帳號嗎？離職、調職怎麼辦？」
這裡的答案是：平台不保存行員密碼、也不另管帳號——
  1. 行員按「用行內帳號登入」→ 導到行內身分系統（AD FS、Entra ID、Keycloak 等 OIDC 標準 IdP），多因子在那裡做。
  2. IdP 回授權碼 → 平台在伺服器端用授權碼＋client secret＋PKCE 換 ID 權杖（授權碼被攔走也換不到）。
  3. 平台用 IdP 的公鑰驗章（RS256，只收這一種）、核對簽發者、對象、到期、nonce（擋重送）。
  4. 權杖裡的 AD 群組依設定 `settings/sso` 對應到平台角色；沒有對應的群組一律拒絕（預設不給權限）。
  5. 每個請求都重新對一次群組 → 改了對應或從 AD 群組拿掉人，下一個請求就生效；離職帳號在 IdP 停用就再也換不到權杖。

設定（環境變數，金鑰只放這裡）：
  FP_AUTH=oidc
  FP_OIDC_ISSUER         IdP 的 issuer（https；平台抓 {issuer}/.well-known/openid-configuration）
  FP_OIDC_CLIENT_ID      在 IdP 登錄的應用程式代號
  FP_OIDC_CLIENT_SECRET  應用程式密鑰（機密）
  FP_OIDC_REDIRECT       回呼網址（https://平台網域/auth/oidc/callback；要和 IdP 登錄的一字不差）
  FP_OIDC_GROUPS_CLAIM   群組放在哪個欄位（預設 groups；AD FS 常用 group、Keycloak 常用 groups）
  FP_OIDC_USER_CLAIM     員工代號放在哪個欄位（預設 preferred_username，沒有就用 upn、email、sub）
  FP_OIDC_SCOPES         預設 "openid profile email"
  FP_OIDC_CA_FILE        行內自簽憑證的 CA 檔（IdP 用行內 CA 簽的 https 憑證時）

狀態都在資料庫（oidc_pending 登入中、sso_sessions 已登入），多台共用同一個資料庫時哪一台接到回呼都可以。
只用 Python 標準函式庫；RSA 驗章沿用 identity._rs256_ok（PKCS#1 v1.5 整段比對）。
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import identity

COOKIE = "fp_sso"          # 登入後的工作階段代碼（伺服器只存雜湊）
STATE_COOKIE = "fp_oidc"   # 登入途中：把 state 綁在這個瀏覽器，擋「登入 CSRF」（別人把他的授權碼塞給你）
PENDING_TTL = 600          # 導去 IdP 之後 10 分鐘內要回來
SKEW = 60
MAX_AGE = 600              # ID 權杖簽發後 10 分鐘內才收
DISC_TTL = 600

DDL = """
CREATE TABLE IF NOT EXISTS oidc_pending(state TEXT PRIMARY KEY, nonce TEXT, verifier TEXT, created INTEGER, back TEXT);
CREATE TABLE IF NOT EXISTS sso_sessions(token TEXT PRIMARY KEY, uid TEXT, name TEXT, sub TEXT, groups TEXT, created INTEGER, seen INTEGER, ip TEXT);
CREATE INDEX IF NOT EXISTS sso_sessions_uid ON sso_sessions(uid);
CREATE INDEX IF NOT EXISTS oidc_pending_created ON oidc_pending(created);
CREATE TABLE IF NOT EXISTS sso_people(uid TEXT PRIMARY KEY, name TEXT, role TEXT, grp TEXT, first_at INTEGER, last_at INTEGER, logins INTEGER DEFAULT 0, blocked INTEGER DEFAULT 0);
"""
MAX_PENDING = 20000        # 登入途中最多幾筆：超過就先清最舊的（沒登入的人狂按「登入」也灌不爆資料表）
BACK_OK = re.compile(r"/(?![/\\])[A-Za-z0-9/_\-.~]*(\?[A-Za-z0-9_\-.~=&%]*)?(#[A-Za-z0-9_\-.~=&%]*)?")

ENV_NAMES = ("FP_OIDC_ISSUER", "FP_OIDC_CLIENT_ID", "FP_OIDC_CLIENT_SECRET", "FP_OIDC_REDIRECT", "FP_OIDC_GROUPS_CLAIM",
             "FP_OIDC_USER_CLAIM", "FP_OIDC_SCOPES", "FP_OIDC_CA_FILE")


class Denied(Exception):
    """登入被拒：訊息給人看（白話），step 是哪一步擋下（畫面與稽核用）。"""

    def __init__(self, msg, step=""):
        super().__init__(msg)
        self.step = step


def attach(store):
    with store.lock:
        store.db.executescript(DDL)
        store.db.commit()


def _env(k, d=""):
    return (os.environ.get(k) or d).strip()


def _local(url):
    h = (urllib.parse.urlsplit(url).hostname or "").lower()
    return h in ("127.0.0.1", "localhost", "::1")


def _prod():
    return _env("FP_ENV").lower() == "prod"


def url_ok(url):
    """IdP 的網址一律 https；只有不是正式環境、而且是本機（模擬 IdP）才收 http。"""
    u = urllib.parse.urlsplit(url or "")
    return u.scheme == "https" and bool(u.netloc) or (u.scheme == "http" and _local(url) and not _prod())


def config():
    return {"issuer": _env("FP_OIDC_ISSUER").rstrip("/"), "client_id": _env("FP_OIDC_CLIENT_ID"), "secret": _env("FP_OIDC_CLIENT_SECRET"),
            "redirect": _env("FP_OIDC_REDIRECT"), "groups_claim": _env("FP_OIDC_GROUPS_CLAIM", "groups"),
            "user_claim": _env("FP_OIDC_USER_CLAIM", "preferred_username"), "scopes": _env("FP_OIDC_SCOPES", "openid profile email"),
            "ca": _env("FP_OIDC_CA_FILE")}


def problems(c=None):
    """設定少了什麼（白話）。空清單＝齊全。不回任何金鑰內容。"""
    c = c or config()
    out = []
    if not c["issuer"]:
        out.append("沒有設 FP_OIDC_ISSUER（行內身分系統的位址）")
    elif not url_ok(c["issuer"]):
        out.append("FP_OIDC_ISSUER 要用 https")
    if not c["client_id"]:
        out.append("沒有設 FP_OIDC_CLIENT_ID")
    if not c["secret"]:
        out.append("沒有設 FP_OIDC_CLIENT_SECRET")
    if c["redirect"] and not (c["redirect"].startswith("https://") or (not _prod() and _local(c["redirect"]))):
        out.append("FP_OIDC_REDIRECT 要用 https")
    if c["redirect"] and urllib.parse.urlsplit(c["redirect"]).path != "/auth/oidc/callback":
        out.append("FP_OIDC_REDIRECT 的路徑要是 /auth/oidc/callback（不然身分系統導回來會找不到頁面）")
    if c["ca"] and not os.path.isfile(c["ca"]):
        out.append("FP_OIDC_CA_FILE 指到的檔案不存在")
    if _prod() and not c["redirect"]:
        out.append("正式環境要設 FP_OIDC_REDIRECT（不能由請求的 Host 推算）")
    if "openid" not in c["scopes"].split():
        out.append("FP_OIDC_SCOPES 一定要包含 openid")
    return out


# ---------------------------------------------------------------- 群組 → 角色

def mapping(cfg):
    """settings/sso 的群組對應（照順序，前面的優先）。"""
    doc = (cfg.get("settings") or {}).get("sso") or {}
    return [r for r in (doc.get("group_roles") or []) if isinstance(r, dict) and r.get("group") and r.get("role")]


def _norm_dn(s):
    return ",".join(p.strip() for p in str(s).lower().split(","))


def _gnames(g):
    """權杖裡的群組可能是名稱、DN（CN=SG-FinPulse-PM,OU=…）或物件代號（Entra 送 GUID）。
    回傳 (完整值集合, 只有 CN 的集合)：對應表寫完整 DN 時只比完整值（最嚴）；寫名稱時也比 CN。"""
    s = str(g).strip()
    full = {_norm_dn(s)}
    m = re.match(r"(?i)cn=([^,]+)", s)
    return full, ({m.group(1).strip().lower()} if m else set())


def role_for(cfg, groups):
    """回傳 (角色代號或 None, 對到的群組, 同時符合的其他角色)。"""
    full, cn = set(), set()
    for g in groups or []:
        f, c = _gnames(g)
        full |= f
        cn |= c
    hit, others = None, []
    for r in mapping(cfg):
        want = _norm_dn(str(r["group"]).strip())
        if (want in full or ("=" not in want and want in cn)) and r["role"] in cfg.get("roles", {}):
            if hit is None:
                hit = r
            elif r["role"] != hit["role"] and r["role"] not in others:
                others.append(r["role"])
    return (hit["role"], hit["group"], others) if hit else (None, "", [])


def check_mapping(cfg, doc):
    """存檔前檢查（變更單送出時呼叫）。回傳錯誤訊息或 None。"""
    rows = doc.get("group_roles")
    if not isinstance(rows, list) or not rows:
        return "至少要有一條群組對應"
    if len(rows) > 50:
        return "群組對應最多 50 條"
    seen = set()
    for r in rows:
        if not isinstance(r, dict):
            return "群組對應格式不對"
        g, role = str(r.get("group") or "").strip(), r.get("role")
        if not g or len(g) > 256 or any(ch in g for ch in "\r\n\t"):
            return "群組名稱不能空白、不能超過 256 字"
        if role not in cfg.get("roles", {}):
            return f"角色 {role} 不存在"
        if g.lower() in seen:
            return f"群組「{g}」重複了（同一個群組只能對到一個角色）"
        seen.add(g.lower())
    if not any(cfg["roles"][r["role"]].get("admin") for r in rows):
        return "至少要有一個群組對到系統管理員，否則單一登入後沒有人能管理帳號"
    return None


def make_user(cfg, uid, name, role, dept=""):
    """和 governance.user_of 同樣的形狀（權限檢查、稽核都用這份）。"""
    r = cfg["roles"][role]
    return {"id": uid, "name": name or uid, "role": r["id"], "role_name": r["name"], "approve": r.get("approve", []), "review": bool(r.get("review")),
            "admin": bool(r.get("admin")), "readonly": bool(r.get("readonly")), "front_only": bool(r.get("front_only")), "dept": dept, "enabled": True,
            "channels": list(r.get("channels") or []), "sso": True}


def _uid_of(claims, c):
    for k in (c["user_claim"], "preferred_username", "upn", "email"):
        v = str(claims.get(k) or "").strip().lower()
        if v and len(v) <= 128 and re.fullmatch(r"[a-z0-9._@\\\-]+", v):
            return v  # 整串保留（含網域）：不把 DOMAIN\ 或 @網域 去掉，免得 EVIL\u_admin 和平台帳號 u_admin 同名
    return "sso-" + hashlib.sha256(str(claims.get("sub")).encode()).hexdigest()[:12]


def local_block(cfg, uid):
    """平台這邊的緊急停權：users 集合有同一個代號（或 email）而且停用 → 不讓進（AD 那邊還沒處理完時用）。"""
    for u in cfg.get("users", {}).values():
        if not u.get("enabled", True) and uid in {u["id"].lower(), str(u.get("email", "")).lower(), str(u.get("login", "")).lower()} - {""}:
            return True
    return False


def blocked(store, uid):
    """平台這邊的急件停權（系統管理員按「平台停用」，立即生效、留稽核）：AD 那邊還沒處理完時用。"""
    r = store.q("SELECT blocked FROM sso_people WHERE uid=?", (uid,))
    return bool(r and r[0]["blocked"])


def set_blocked(store, uid, on):
    if not store.q("SELECT 1 FROM sso_people WHERE uid=?", (uid,)):
        raise Denied("這位同仁還沒有用單一登入進來過", "config")
    store.x("UPDATE sso_people SET blocked=? WHERE uid=?", (1 if on else 0, uid))
    if on:
        revoke(store, uid)


# ---------------------------------------------------------------- 連 IdP

def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # IdP 的端點不該轉址；跟著轉可能被帶去別的地方
        return None


class HttpProvider:
    """真正的 IdP：discovery、JWKS、換權杖都走 HTTP。快取在記憶體（每台各自、10 分鐘重讀，遇到沒看過的金鑰立刻重讀）。"""

    def __init__(self, c=None):
        self.c = c or config()
        self._lock = threading.Lock()
        self._disc, self._disc_at, self._keys, self._keys_at, self.error = None, 0.0, {}, 0.0, ""

    def _open(self, req):
        ctx = ssl.create_default_context(cafile=self.c["ca"] or None)
        opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=ctx))
        with opener.open(req, timeout=5) as r:
            return json.loads(r.read(256 * 1024).decode("utf-8"))

    def discovery(self, force=False):
        with self._lock:
            if self._disc and not force and time.time() - self._disc_at < DISC_TTL:
                return self._disc
        url = self.c["issuer"] + "/.well-known/openid-configuration"
        if not url_ok(url):
            raise Denied("IdP 位址要用 https", "discovery")
        try:
            d = self._open(urllib.request.Request(url, headers={"Accept": "application/json"}))
        except Exception as ex:  # noqa: BLE001
            self.error = type(ex).__name__
            raise Denied("連不上行內身分系統，請稍後再試或洽資訊處", "discovery")
        if not isinstance(d, dict) or str(d.get("issuer", "")).rstrip("/") != self.c["issuer"]:
            self.error = "issuer 不符"
            raise Denied("身分系統回報的簽發者和設定不符，已拒絕", "discovery")
        for k in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            if not url_ok(d.get(k)):
                raise Denied(f"身分系統的 {k} 不是 https", "discovery")
        if "RS256" not in (d.get("id_token_signing_alg_values_supported") or ["RS256"]):
            raise Denied("身分系統不支援 RS256 簽章", "discovery")
        with self._lock:
            self._disc, self._disc_at, self.error = d, time.time(), ""
        return d

    def keys(self, kid=""):
        with self._lock:
            fresh = time.time() - self._keys_at < DISC_TTL and (not kid or kid in self._keys or time.time() - self._keys_at < 60)
            if self._keys and fresh:
                return dict(self._keys)
        d = self.discovery()
        try:
            data = self._open(urllib.request.Request(d["jwks_uri"], headers={"Accept": "application/json"}))
            ks = identity._load_jwks(json.dumps(data))
        except Exception as ex:  # noqa: BLE001
            self.error = type(ex).__name__
            if self._keys:
                return dict(self._keys)
            raise Denied("讀不到身分系統的公鑰", "jwks")
        with self._lock:
            self._keys, self._keys_at = ks, time.time()
        return dict(ks)

    def token(self, form):
        d = self.discovery()
        basic = base64.b64encode(f"{urllib.parse.quote(self.c['client_id'], safe='')}:{urllib.parse.quote(self.c['secret'], safe='')}".encode()).decode()
        req = urllib.request.Request(d["token_endpoint"], data=urllib.parse.urlencode(form).encode(), method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json", "Authorization": "Basic " + basic})
        try:
            return self._open(req)
        except urllib.error.HTTPError as ex:
            raise Denied(f"身分系統拒絕換發權杖（HTTP {ex.code}）：授權碼可能已用過或過期，請重新登入", "token")
        except Exception as ex:  # noqa: BLE001
            self.error = type(ex).__name__
            raise Denied("連不上身分系統換發權杖，請稍後再試", "token")


_PROVIDER = {"p": None, "sig": None}
_PLOCK = threading.Lock()


def provider():
    c = config()
    sig = (c["issuer"], c["client_id"], c["secret"], c["ca"])
    with _PLOCK:
        if _PROVIDER["sig"] != sig:
            _PROVIDER.update(p=HttpProvider(c), sig=sig)
        return _PROVIDER["p"]


# ---------------------------------------------------------------- 登入流程

def _redirect_uri(c, base):
    return c["redirect"] or (base.rstrip("/") + "/auth/oidc/callback")


def safe_back(back):
    """登入後要回去的頁面：只收本站路徑的安全字元（不收 \\、控制字元、非 ASCII、//），否則回首頁。
    擋開放轉址（/\\evil.example）與標頭注入（換行塞 Set-Cookie）。"""
    return back if isinstance(back, str) and len(back) < 200 and BACK_OK.fullmatch(back) else "/"


def begin(store, base, back="/", prov=None, c=None):
    """第一步：產生 state、nonce、PKCE，存進資料庫，回傳 (導去 IdP 的網址, 要放進瀏覽器的 state)。"""
    c, prov = c or config(), prov or provider()
    bad = problems(c)
    if bad:
        raise Denied("單一登入還沒設定好：" + "；".join(bad), "config")
    d = prov.discovery()
    state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    now = int(time.time())
    store.x("DELETE FROM oidc_pending WHERE created < ?", (now - PENDING_TTL,))
    if store.q("SELECT COUNT(*) n FROM oidc_pending")[0]["n"] >= MAX_PENDING:
        store.x("DELETE FROM oidc_pending WHERE state IN (SELECT state FROM oidc_pending ORDER BY created LIMIT ?)", (MAX_PENDING // 10,))
    back = safe_back(back)
    store.x("INSERT INTO oidc_pending(state,nonce,verifier,created,back) VALUES(?,?,?,?,?)",
            (hashlib.sha256(state.encode()).hexdigest(), nonce, verifier, now, back))
    q = {"response_type": "code", "client_id": c["client_id"], "redirect_uri": _redirect_uri(c, base), "scope": c["scopes"],
         "state": state, "nonce": nonce, "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()), "code_challenge_method": "S256"}
    sep = "&" if "?" in d["authorization_endpoint"] else "?"
    return d["authorization_endpoint"] + sep + urllib.parse.urlencode(q), state


def verify_id_token(tok, keys, c, nonce, now=None):
    """驗 ID 權杖，回傳 claims；不合格丟 Denied（訊息不透露細節，step 寫在哪一關）。"""
    parts = str(tok or "").split(".")
    if len(parts) != 3 or len(tok) > 16384:
        raise Denied("身分權杖格式不對", "verify")
    try:
        head, body, sig = json.loads(_unb64(parts[0])), json.loads(_unb64(parts[1])), _unb64(parts[2])
    except (ValueError, TypeError):
        raise Denied("身分權杖格式不對", "verify")
    if not isinstance(head, dict) or not isinstance(body, dict) or "crit" in head or head.get("alg") != "RS256":
        raise Denied("身分權杖的簽章方式不收（只收 RS256）", "verify")
    kid = str(head.get("kid") or "")
    key = keys.get(kid) or (next(iter(keys.values())) if not kid and len(keys) == 1 else None)
    if not key or not identity._rs256_ok(key, f"{parts[0]}.{parts[1]}".encode("ascii"), sig):
        raise Denied("身分證明的簽章對不上（內容被改過，或不是行內身分系統簽的）", "signature")
    t = int(now if now is not None else time.time())
    if str(body.get("iss", "")).rstrip("/") != c["issuer"]:
        raise Denied("身分證明的簽發者不是設定的行內身分系統", "claims")
    aud = body.get("aud")
    auds = aud if isinstance(aud, list) else [aud]
    if c["client_id"] not in auds or (len(auds) > 1 and body.get("azp") != c["client_id"]):
        raise Denied("身分權杖不是發給這個平台的", "claims")
    exp, iat = body.get("exp"), body.get("iat")
    if not isinstance(exp, int) or not isinstance(iat, int) or exp + SKEW < t or iat - SKEW > t or t - iat > MAX_AGE:
        raise Denied("身分權杖已過期或時間不對，請重新登入", "claims")
    nbf = body.get("nbf")
    if nbf is not None and (not isinstance(nbf, int) or nbf - SKEW > t):
        raise Denied("身分權杖還沒生效", "claims")
    if not nonce or not hmac.compare_digest(str(body.get("nonce", "")), nonce):
        raise Denied("身分證明不是這次登入發的（拿舊的或別人的來重送）", "nonce")
    if not body.get("sub"):
        raise Denied("身分權杖沒有使用者代號", "claims")
    return body


def finish(store, cfg, base, state, state_cookie, code, ip="", prov=None, c=None, now=None, steps=None):
    """回呼：核對 state → 換權杖 → 驗章 → 對群組 → 開工作階段。回傳 (代碼, 使用者, 原本要去的頁面, {group, others})。
    steps：演練時傳一個 list 進來，每一關的結果會依序放進去。"""
    c, prov = c or config(), prov or provider()
    log = steps if steps is not None else []

    def ok(step, txt):
        log.append({"step": step, "ok": True, "text": txt})

    try:
        if not state or not state_cookie or not hmac.compare_digest(str(state), str(state_cookie)):
            raise Denied("登入請求不是從這個瀏覽器發出的（state 不符），請重新登入", "state")
        key = hashlib.sha256(str(state).encode()).hexdigest()
        with store.lock:
            r = store.q("SELECT * FROM oidc_pending WHERE state=?", (key,))
            cur = store.db.execute("DELETE FROM oidc_pending WHERE state=?", (key,))  # 一次性：同一個 state 不能用第二次；
            store.db.commit()                                                         # 多台共用資料庫時以「刪得到」為準，兩台不會都成功
        if not r or cur.rowcount != 1 or int(time.time()) - r[0]["created"] > PENDING_TTL:
            raise Denied("登入逾時或已經用過，請重新登入", "state")
        p = r[0]
        ok("state", "確認這次登入是從同一個瀏覽器發起、通行碼只用一次（擋掉從別台電腦送回來的登入）")
        if not code or len(str(code)) > 2048:
            raise Denied("身分系統沒有回授權碼", "token")
        tok = prov.token({"grant_type": "authorization_code", "code": str(code), "redirect_uri": _redirect_uri(c, base), "code_verifier": p["verifier"]})
        idt = tok.get("id_token") if isinstance(tok, dict) else None
        if not idt:
            raise Denied("身分系統沒有給 ID 權杖", "token")
        ok("token", "平台在後端用授權碼＋只有平台知道的密鑰換到身分證明（授權碼被攔走，別人也換不到）")
        try:
            hk = json.loads(_unb64(idt.split(".")[0])).get("kid", "")
        except (ValueError, TypeError, IndexError):
            hk = ""
        claims = verify_id_token(idt, prov.keys(str(hk or "")), c, p["nonce"], now=now)
        ok("verify", "確認身分證明是行內身分系統簽的、發給這個平台、還沒過期、不是拿舊的重送（RS256 驗章、對象、時效、nonce）")
        if "_claim_names" in claims and c["groups_claim"] in (claims.get("_claim_names") or {}):
            raise Denied("這位同仁的群組太多，身分系統沒有把群組放進權杖；請資訊處在 IdP 設定「只送指派給這個應用程式的群組」", "groups")
        groups = claims.get(c["groups_claim"]) or []
        if isinstance(groups, str):
            groups = [groups]
        elif not isinstance(groups, list):
            raise Denied("身分系統送來的群組格式不對（應該是清單），請資訊處檢查 IdP 設定", "groups")
        groups = [g for g in groups if isinstance(g, str) and 0 < len(g) <= 512][:500]
        uid = _uid_of(claims, c)
        name = str(claims.get("name") or claims.get("given_name") or uid)[:60]
        role, grp, others = role_for(cfg, groups)
        if not role:
            raise Denied(f"{name} 的 AD 群組沒有對應到平台的任何角色（預設不給權限）。請依行內流程申請加入對應群組", "groups")
        if local_block(cfg, uid) or blocked(store, uid):
            raise Denied(f"{name} 的帳號已在平台停用", "groups")
        ok("groups", f"AD 群組「{grp}」→ {cfg['roles'][role]['name']}" + (f"（也符合 {'、'.join(cfg['roles'][o]['name'] for o in others)}，依對應順序採用第一個）" if others else ""))
    except Denied as e:
        log.append({"step": e.step, "ok": False, "text": str(e)})
        raise
    token, t = secrets.token_urlsafe(32), int(time.time())
    with store.lock:
        if store.q("SELECT 1 FROM sso_people WHERE uid=?", (uid,)):
            store.x("UPDATE sso_people SET name=?, role=?, grp=?, last_at=?, logins=logins+1 WHERE uid=?", (name, role, grp, t, uid))
        else:
            store.x("INSERT INTO sso_people(uid,name,role,grp,first_at,last_at,logins) VALUES(?,?,?,?,?,?,1)", (uid, name, role, grp, t, t))
    store.x("INSERT INTO sso_sessions(token,uid,name,sub,groups,created,seen,ip) VALUES(?,?,?,?,?,?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), uid, name, str(claims["sub"])[:200], json.dumps(groups[:200], ensure_ascii=False), t, t, ip))
    return token, make_user(cfg, uid, name, role), p["back"], {"group": grp, "others": others}


def session(store, cfg, token, policy, touch=True):
    """代碼有效就回傳使用者；逾時、群組不再對得到角色、平台停用一律回 None（並刪掉這個工作階段）。"""
    if not token:
        return None
    key, now = hashlib.sha256(token.encode()).hexdigest(), int(time.time())
    r = store.q("SELECT * FROM sso_sessions WHERE token=?", (key,))
    if not r:
        return None
    s = r[0]
    role = role_for(cfg, json.loads(s["groups"] or "[]"))[0]
    if not role or local_block(cfg, s["uid"]) or blocked(store, s["uid"]) or now - s["seen"] > policy["idle_minutes"] * 60 or now - s["created"] > policy["session_hours"] * 3600:
        store.x("DELETE FROM sso_sessions WHERE token=?", (key,))
        return None
    if touch and now - s["seen"] >= 20:
        store.x("UPDATE sso_sessions SET seen=? WHERE token=?", (now, key))
    return make_user(cfg, s["uid"], s["name"], role)


def logout(store, token, prov=None):
    """刪掉平台的工作階段，回傳 IdP 的登出網址（有的話，讓瀏覽器順便登出 IdP）。"""
    if token:
        store.x("DELETE FROM sso_sessions WHERE token=?", (hashlib.sha256(token.encode()).hexdigest(),))
    try:
        d = (prov or provider()).discovery()
    except Denied:
        return ""
    end = d.get("end_session_endpoint") or ""
    if not url_ok(end):
        return ""
    return end + ("&" if "?" in end else "?") + urllib.parse.urlencode({"client_id": config()["client_id"]})


def revoke(store, uid):
    store.x("DELETE FROM sso_sessions WHERE uid=?", (uid,))


def online(store, cfg, policy):
    """目前線上的單一登入人員（給系統管理員看；不含代碼）。"""
    now, out = int(time.time()), {}
    for s in store.q("SELECT uid, name, groups, created, seen FROM sso_sessions ORDER BY seen DESC LIMIT 500"):
        if now - s["seen"] > policy["idle_minutes"] * 60 or now - s["created"] > policy["session_hours"] * 3600:
            continue
        role, grp, _ = role_for(cfg, json.loads(s["groups"] or "[]"))
        o = out.setdefault(s["uid"], {"id": s["uid"], "name": s["name"], "role": role or "", "role_name": cfg["roles"].get(role, {}).get("name", "（已無角色）"),
                                      "group": grp, "sessions": 0, "seen": time.strftime("%Y-%m-%d %H:%M", time.localtime(s["seen"]))})
        o["sessions"] += 1
    return list(out.values())


def status(store=None):
    """管理畫面：設定齊不齊、連得上嗎（不回金鑰內容）。"""
    c = config()
    st = {"issuer": c["issuer"], "client_id": c["client_id"], "secret_set": bool(c["secret"]), "redirect": c["redirect"] or "（由網址推算）",
          "groups_claim": c["groups_claim"], "user_claim": c["user_claim"], "scopes": c["scopes"], "ca": bool(c["ca"]),
          "problems": problems(c), "reachable": None, "error": ""}
    if c["issuer"] and not st["problems"]:
        p = provider()
        st["reachable"] = bool(p._disc)
        st["error"] = "連不上或回應不對，詳見伺服器紀錄" if p.error else ""  # 不外露例外類別
    return st


def people(store, cfg, limit=500):
    """曾經以單一登入進來的人（定期權限覆核用）：最近一次登入時的群組與角色、現在的群組對應下還有沒有權限。"""
    out = []
    for r in store.q("SELECT * FROM sso_people ORDER BY last_at DESC LIMIT ?", (limit,)):
        out.append({"id": r["uid"], "name": r["name"], "role_name": cfg["roles"].get(r["role"], {}).get("name", r["role"]), "group": r["grp"],
                    "still": bool(role_for(cfg, [r["grp"]])[0]), "logins": r["logins"], "blocked": bool(r["blocked"]) or local_block(cfg, r["uid"]),
                    "last": time.strftime("%Y-%m-%d %H:%M", time.localtime(r["last_at"]))})
    return out


def name_of(store, uid):
    try:
        r = store.q("SELECT name FROM sso_people WHERE uid=?", (uid,))
    except Exception:  # noqa: BLE001  舊資料庫還沒有這張表
        return ""
    return r[0]["name"] if r else ""


# ---------------------------------------------------------------- 模擬 IdP（演練與測試用，不是正式元件）

def _probable_prime(n, rounds=24):
    for p in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47):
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


def _inv(a, m):
    g, x0, x1, b = m, 0, 1, a % m
    while b:
        q = g // b
        g, b = b, g - q * b
        x0, x1 = x1, x0 - q * x1
    return x0 % m


def rsa_keygen(bits=2048):
    e = 65537
    while True:
        p, q = (next(c for c in iter(lambda: secrets.randbits(bits // 2) | (3 << (bits // 2 - 2)) | 1, None) if _probable_prime(c)) for _ in range(2))
        phi = (p - 1) * (q - 1)
        if p != q and phi % e and (p * q).bit_length() == bits:
            return {"n": p * q, "e": e, "d": _inv(e, phi), "kid": "mock-" + secrets.token_hex(3)}


def rs256_sign(priv, claims, head_extra=None):
    head = dict({"alg": "RS256", "typ": "JWT", "kid": priv["kid"]}, **(head_extra or {}))
    h = _b64(json.dumps(head, separators=(",", ":")).encode())
    b = _b64(json.dumps(claims, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    n, k = priv["n"], (priv["n"].bit_length() + 7) // 8
    t = identity._DI_SHA256 + hashlib.sha256(f"{h}.{b}".encode("ascii")).digest()
    em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return f"{h}.{b}.{_b64(pow(int.from_bytes(em, 'big'), priv['d'], n).to_bytes(k, 'big'))}"


# 模擬的行內員工（只用來演練；名字是虛構的）
MOCK_PEOPLE = {
    "emp1001": {"name": "王怡君", "dept": "信用卡部", "groups": ["CN=SG-FinPulse-PM,OU=Groups,DC=bank,DC=local", "CN=SG-AllStaff,OU=Groups,DC=bank,DC=local"], "enabled": True},
    "emp2001": {"name": "周志明", "dept": "法令遵循處", "groups": ["SG-FinPulse-Risk", "SG-AllStaff"], "enabled": True},
    "emp3001": {"name": "林佳蓉", "dept": "資訊處", "groups": ["SG-FinPulse-Admin", "SG-AllStaff"], "enabled": True},
    "emp4001": {"name": "張國華", "dept": "信義分行", "groups": ["SG-Branch-Sales", "SG-AllStaff"], "enabled": True},
    "emp5001": {"name": "陳美玲", "dept": "信用卡部（已離職）", "groups": ["SG-FinPulse-PM"], "enabled": False},
}


class MockIdP:
    """最小的 OIDC 提供者：授權碼＋PKCE、RS256 ID 權杖、JWKS。tools/mock_idp.py 把它包成 HTTP 服務；
    畫面上的演練直接在記憶體裡呼叫（同一套 begin／finish 程式碼，只是不走網路）。"""

    def __init__(self, issuer, client_id, secret, people=None, key=None):
        self.issuer, self.client_id, self.secret = issuer.rstrip("/"), client_id, secret
        self.people = dict(people or MOCK_PEOPLE)
        self.key = key or rsa_keygen()
        self.codes, self.error = {}, ""
        self._lock = threading.Lock()

    def discovery(self, force=False):
        i = self.issuer
        return {"issuer": i, "authorization_endpoint": i + "/authorize", "token_endpoint": i + "/token", "jwks_uri": i + "/jwks",
                "end_session_endpoint": i + "/logout", "id_token_signing_alg_values_supported": ["RS256"], "response_types_supported": ["code"],
                "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["client_secret_basic"]}

    def jwks(self):
        k = self.key
        n = k["n"].to_bytes((k["n"].bit_length() + 7) // 8, "big")
        return {"keys": [{"kty": "RSA", "use": "sig", "alg": "RS256", "kid": k["kid"], "n": _b64(n), "e": _b64(k["e"].to_bytes(3, "big"))}]}

    def keys(self, kid=""):
        return identity._load_jwks(json.dumps(self.jwks()))

    def authorize(self, q, who):
        """員工在 IdP 登入成功（多因子在這裡）→ 回授權碼。回傳導回平台的網址。"""
        if q.get("client_id") != self.client_id or q.get("response_type") != "code" or q.get("code_challenge_method") != "S256" or not q.get("code_challenge"):
            raise Denied("IdP：請求不合規（client、response_type 或 PKCE）", "authorize")
        p = self.people.get(who)
        if not p or not p.get("enabled", True):
            raise Denied("IdP：這個 AD 帳號已停用，無法登入", "authorize")
        code = secrets.token_urlsafe(24)
        with self._lock:
            self.codes[code] = {"who": who, "redirect": q.get("redirect_uri"), "challenge": q["code_challenge"], "nonce": q.get("nonce", ""), "exp": time.time() + 60}
        return q["redirect_uri"] + ("&" if "?" in q["redirect_uri"] else "?") + urllib.parse.urlencode({"code": code, "state": q.get("state", "")})

    def token(self, form, client_id=None, secret=None, tamper=""):
        client_id = self.client_id if client_id is None else client_id
        secret = self.secret if secret is None else secret
        if client_id != self.client_id or not hmac.compare_digest(str(secret), self.secret):
            raise Denied("IdP：應用程式密鑰不對（HTTP 401）", "token")
        with self._lock:
            g = self.codes.pop(str(form.get("code")), None)
        if not g or g["exp"] < time.time() or g["redirect"] != form.get("redirect_uri"):
            raise Denied("身分系統拒絕換發權杖（HTTP 400）：授權碼可能已用過或過期，請重新登入", "token")
        if _b64(hashlib.sha256(str(form.get("code_verifier", "")).encode()).digest()) != g["challenge"]:
            raise Denied("身分系統拒絕換發權杖（HTTP 400）：PKCE 驗證碼不符", "token")
        p, t = self.people[g["who"]], int(time.time())
        claims = {"iss": self.issuer, "aud": self.client_id, "sub": "ad-" + hashlib.sha256(g["who"].encode()).hexdigest()[:16], "iat": t, "exp": t + 300,
                  "nonce": g["nonce"], "name": p["name"], "preferred_username": g["who"] + "@bank.local", "groups": p["groups"]}
        if tamper == "nonce":
            claims["nonce"] = "replayed-" + secrets.token_hex(4)
        if tamper == "issuer":
            claims["iss"] = "https://evil.example/adfs"
        tok = rs256_sign(self.key, claims)
        if tamper == "forged":  # 攻擊者自己產生一把金鑰、把群組寫成系統管理員、標頭冒用身分系統的 kid：公鑰對不上
            fake = _forger()
            return {"token_type": "Bearer", "id_token": rs256_sign(dict(fake, kid=self.key["kid"]), dict(claims, groups=["SG-FinPulse-Admin"])), "expires_in": 300}
        if tamper == "groups":  # 簽完才把群組改成系統管理員：簽章就對不上了
            h, b, s = tok.split(".")
            c2 = json.loads(_unb64(b))
            c2["groups"] = ["SG-FinPulse-Admin"]
            tok = h + "." + _b64(json.dumps(c2, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) + "." + s
        return {"token_type": "Bearer", "id_token": tok, "access_token": secrets.token_urlsafe(16), "expires_in": 300}


_FORGER = {}


def _forger():
    if "k" not in _FORGER:
        _FORGER["k"] = rsa_keygen()
    return _FORGER["k"]


class _DrillProvider:
    """演練用：把 MockIdP 當成 provider，另外可以模擬攻擊。"""

    def __init__(self, idp, tamper=""):
        self.idp, self.tamper = idp, tamper

    def discovery(self, force=False):
        return self.idp.discovery()

    def keys(self, kid=""):
        return self.idp.keys(kid)

    def token(self, form):
        if self.tamper == "stolen":  # 攻擊者攔到授權碼（例如手機上別的 App 攔截導頁），但沒有只存在平台的 PKCE 驗證碼
            form = dict(form, code_verifier=secrets.token_urlsafe(48))
        return self.idp.token(form, tamper=self.tamper)


_DRILL = {"idp": None}
_DRILL_LOCK = threading.Lock()
TAMPERS = {"": "正常登入", "groups": "身分證明被改成系統管理員群組", "nonce": "拿舊的身分證明來重送", "issuer": "假冒的身分系統簽發",
           "stolen": "授權碼被攔走（攻擊者沒有平台的一次性驗證碼）", "state": "從別台電腦送回授權碼（誘騙登入）",
           "forged": "攻擊者自己簽一張、冒用身分系統的金鑰代號"}


def drill(store, cfg, who, tamper=""):
    """在記憶體裡完整走一次 OIDC 登入（不動目前的登入方式、不開工作階段）。回傳每一關的結果。"""
    if who not in MOCK_PEOPLE or tamper not in TAMPERS:
        raise Denied("沒有這位模擬員工或這種演練", "config")
    t0 = time.time()
    with _DRILL_LOCK:
        if _DRILL["idp"] is None:
            _DRILL["idp"] = MockIdP("https://adfs.bank.local/adfs", "finpulse-drill", secrets.token_urlsafe(24))
        idp = _DRILL["idp"]
    gen_ms = int((time.time() - t0) * 1000)
    c = dict(config(), issuer=idp.issuer, client_id=idp.client_id, secret=idp.secret, redirect="https://finpulse.bank.local/auth/oidc/callback")
    prov, steps = _DrillProvider(idp, tamper), []
    out = {"who": who, "name": MOCK_PEOPLE[who]["name"], "groups": MOCK_PEOPLE[who]["groups"], "tamper": TAMPERS[tamper], "steps": steps, "keygen_ms": gen_ms}
    try:
        url, state = begin(store, "https://finpulse.bank.local", "/", prov=prov, c=c)
        steps.append({"step": "begin", "ok": True, "text": "帶同仁到行內身分系統登入，附上三個一次性通行碼（state、nonce、PKCE）"})
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        back = idp.authorize(q, who)
        steps.append({"step": "authorize", "ok": True, "text": "同仁在行內身分系統登入（多因子驗證在那裡做），拿到一次性的授權碼"})
        bq = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(back).query))
        cookie = "someone-else" if tamper == "state" else state
        token, user, _, extra = finish(store, cfg, "https://finpulse.bank.local", bq.get("state"), cookie, bq.get("code"), prov=prov, c=c, steps=steps)
        store.x("DELETE FROM sso_sessions WHERE token=?", (hashlib.sha256(token.encode()).hexdigest(),))  # 演練不留工作階段
        out.update(ok=True, result=f"登入成功：{user['name']} → {user['role_name']}", role=user["role"], role_name=user["role_name"], group=extra["group"])
    except Denied as e:
        if not steps or steps[-1].get("ok"):
            steps.append({"step": e.step, "ok": False, "text": str(e)})
        out.update(ok=False, result="已拒絕：" + str(e), role="", role_name="")
    out["ms"] = int((time.time() - t0) * 1000)
    out["expected"] = (tamper == "" and bool(role_for(cfg, MOCK_PEOPLE[who]["groups"])[0]) and MOCK_PEOPLE[who]["enabled"]) == out["ok"]
    return out
