"""帳號登入、密碼政策、工作階段。

三種登入方式（同一套角色與權限，只差「怎麼確認你是誰」）：
  demo      示範模式：右上角自由切換身分，不用密碼。給展示與教育訓練用。
  accounts  帳號密碼：每人一組帳號，密碼雜湊保存，錯誤鎖定、閒置逾時、定期更換。
  sso       單一登入（閘道）：由行內的反向代理（AD／OIDC 閘道）驗證後，用標頭把員工代號帶進來。
  oidc      行內單一登入（OIDC）：平台自己走 OpenID Connect 授權碼流程，角色由 AD 群組對應（fp/oidc.py）。

密碼只存 PBKDF2-HMAC-SHA256 的雜湊（每人一把鹽），資料庫與設定匯出都看不到明碼；
工作階段代碼只存雜湊，資料庫外洩也不能拿來登入。
帳號本身（姓名、角色、啟用與否）是設定庫的 users 集合，異動走變更單與覆核；這裡只管憑證。
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time

COOKIE = "fp_user"
AUDIT_ROLES = ("auditor", "risk", "admin")  # 稽核紀錄只給稽核、風控法遵、系統管理員；PM、數據團隊、主管看不到（審查 V8：最小權限）

MODES = {"demo": "示範模式", "accounts": "帳號密碼", "sso": "單一登入（閘道）", "oidc": "行內單一登入（OIDC）"}
ITER = 600_000  # OWASP 對 PBKDF2-HMAC-SHA256 的建議下限；自動化測試會調低
DEFAULTS = {"min_len": 12, "classes": 3, "history": 5, "max_age_days": 90,
            "lock_after": 5, "lock_minutes": 15, "idle_minutes": 15, "session_hours": 8}
LIMITS = {"min_len": (8, 64), "classes": (1, 4), "history": (0, 24), "max_age_days": (0, 365),
          "lock_after": (3, 10), "lock_minutes": (1, 1440), "idle_minutes": (5, 240), "session_hours": (1, 24)}
LABELS = {"min_len": "密碼最短長度", "classes": "字元種類（大寫／小寫／數字／符號）至少幾種", "history": "不可重複最近幾次密碼",
          "max_age_days": "密碼最長使用天數（0＝不強制更換）", "lock_after": "連續錯幾次鎖定", "lock_minutes": "鎖定幾分鐘",
          "idle_minutes": "閒置幾分鐘自動登出", "session_hours": "單次登入最長幾小時"}

DDL = """
CREATE TABLE IF NOT EXISTS credentials(user_id TEXT PRIMARY KEY, salt TEXT, hash TEXT, iter INTEGER, changed_at INTEGER, history TEXT,
  fails INTEGER DEFAULT 0, locked_until INTEGER DEFAULT 0, last_login INTEGER DEFAULT 0, last_ip TEXT DEFAULT '', must_change INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS auth_sessions(token TEXT PRIMARY KEY, user_id TEXT, created INTEGER, seen INTEGER, ip TEXT);
CREATE TABLE IF NOT EXISTS sysmeta(k TEXT PRIMARY KEY, v TEXT);
"""

_ip_fails, _ip_lock = {}, threading.Lock()


class Denied(Exception):
    pass


def attach(store):
    with store.lock:
        store.db.executescript(DDL)
        store.db.commit()


# ---------------------------------------------------------------- 登入方式

def pinned():
    """部署時用環境變數 FP_AUTH 指定登入方式；指定之後不能在畫面上切換。"""
    m = os.environ.get("FP_AUTH", "").strip().lower()
    return m if m in MODES else ""


def mode(store):
    p = pinned()
    if p:
        return p
    r = store.q("SELECT v FROM sysmeta WHERE k='auth_mode'")
    return r[0]["v"] if r and r[0]["v"] in MODES else "demo"


def set_mode(store, m):
    if m not in MODES:
        raise Denied("沒有這種登入方式")
    if pinned():
        raise Denied("登入方式已由部署設定（FP_AUTH）指定，不能在這裡切換")
    store.x("INSERT OR REPLACE INTO sysmeta(k,v) VALUES('auth_mode',?)", (m,))
    if m != "accounts":
        store.x("DELETE FROM auth_sessions")


def sso_domains():
    """允許的網域（FP_SSO_DOMAINS，逗號分隔，例如 sinopac.com,SINOPAC）。只在標頭帶的是員工代號＋網域時使用。"""
    return {d.strip().lower() for d in os.environ.get("FP_SSO_DOMAINS", "").split(",") if d.strip()}


def sso_check(cfg, headers, peer):
    """單一登入：只接受來自受信任代理的標頭。回傳 (使用者代號或 None, 拒絕原因或 "")。

    比對規則（審查 R16：原本只取 @ 前面，u_admin@evil.example 會被當成系統管理員）：
    - 帳號有登記 email：標頭是完整 email（UPN）時必須完全相同。
    - 員工代號：DOMAIN\\emp001 或 emp001@網域 時，網域必須在 FP_SSO_DOMAINS；沒設就一律拒絕帶網域的寫法。
    - 只有員工代號（沒帶網域）：代理本身已驗證過，直接比對。
    """
    proxies = [p.strip() for p in os.environ.get("FP_SSO_PROXIES", "127.0.0.1,::1").split(",") if p.strip()]
    if peer not in proxies:
        return None, ""
    val = (headers.get(os.environ.get("FP_SSO_HEADER", "X-Forwarded-User")) or "").strip()
    if not val:
        return None, ""
    if len(val) > 256 or any(c in val for c in "\r\n\t"):
        return None, "標頭格式不正確"
    low, domain = val.lower(), ""
    if "\\" in low:
        domain, key = low.rsplit("\\", 1)
    elif "@" in low:
        key, domain = low.rsplit("@", 1)
    else:
        key = low
    for u in cfg["users"].values():
        email = str(u.get("email", "")).lower()
        if email and low == email:
            return (u["id"], "") if u.get("enabled", True) else (None, "帳號已停用")
    if ("@" in low or "\\" in low) and not domain:
        return None, "標頭格式不正確（網域空白）"
    if domain and domain not in sso_domains():
        return None, f"網域「{domain}」不在允許清單（FP_SSO_DOMAINS）"
    for u in cfg["users"].values():
        if key and key in (u["id"].lower(), str(u.get("login", "")).lower()):
            return (u["id"], "") if u.get("enabled", True) else (None, "帳號已停用")
    return None, "找不到對應的帳號"


def sso_user(cfg, headers, peer):
    return sso_check(cfg, headers, peer)[0]


# ---------------------------------------------------------------- 密碼政策

def policy(cfg):
    p = dict(DEFAULTS)
    for k, v in ((cfg.get("settings") or {}).get("security") or {}).items():
        if k in DEFAULTS and isinstance(v, int) and not isinstance(v, bool):
            p[k] = v
    return p


def check_policy(doc):
    """設定存檔前的檢查：數值要在合理範圍內。回傳錯誤訊息或 None。"""
    for k, (lo, hi) in LIMITS.items():
        v = doc.get(k)
        if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
            return f"「{LABELS[k]}」要是 {lo}～{hi} 的整數"
    return None


def _hash(pw, salt, n):
    return hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), bytes.fromhex(salt), n).hex()


def _row(store, uid):
    r = store.q("SELECT * FROM credentials WHERE user_id=?", (uid,))
    return r[0] if r else None


def check_password(pol, user, pw, history=()):
    pw = pw or ""
    if len(pw) < pol["min_len"]:
        raise Denied(f"密碼至少要 {pol['min_len']} 個字元")
    if len(pw) > 128:
        raise Denied("密碼太長（上限 128 個字元）")
    kinds = sum(bool(re.search(p, pw)) for p in (r"[a-z]", r"[A-Z]", r"\d", r"[^A-Za-z0-9]"))
    if kinds < pol["classes"]:
        raise Denied(f"密碼要包含大寫、小寫、數字、符號其中至少 {pol['classes']} 種")
    low = pw.lower()
    for word in (user.get("id", ""), user.get("name", ""), str(user.get("login", ""))):
        if len(word) >= 3 and word.lower() in low:
            raise Denied("密碼不能包含自己的帳號或姓名")
    for h in history:
        if hmac.compare_digest(_hash(pw, h["salt"], h["iter"]), h["hash"]):
            raise Denied(f"不能使用最近 {pol['history']} 次用過的密碼")


def set_password(store, cfg, uid, pw, must_change=False, enforce=True):
    user = cfg["users"].get(uid)
    if not user:
        raise Denied("沒有這個帳號")
    pol, row = policy(cfg), _row(store, uid)
    hist = json.loads(row["history"] or "[]") if row else []
    if row and row["hash"]:
        hist = [{"salt": row["salt"], "hash": row["hash"], "iter": row["iter"]}] + hist
    hist = hist[:pol["history"]]
    if enforce:
        check_password(pol, user, pw, hist)
    salt = secrets.token_hex(16)
    keep = json.dumps(hist[:max(0, pol["history"] - 1)] if pol["history"] else [])
    vals = (salt, _hash(pw, salt, ITER), ITER, int(time.time()), keep, 1 if must_change else 0, uid)
    if row:  # 不用 upsert 語法：舊版 Python 內建的 SQLite 不支援
        store.x("UPDATE credentials SET salt=?, hash=?, iter=?, changed_at=?, history=?, fails=0, locked_until=0, must_change=? WHERE user_id=?", vals)
    else:
        store.x("INSERT INTO credentials(salt,hash,iter,changed_at,history,fails,locked_until,must_change,user_id) VALUES(?,?,?,?,?,0,0,?,?)", vals)


def issue_temp(store, cfg, uid):
    """管理員發臨時密碼：只顯示這一次，使用者第一次登入必須改掉；同時登出這個帳號所有裝置。"""
    pw = "-".join("".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789") for _ in range(5)) for _ in range(3)) + "#" + str(secrets.randbelow(90) + 10)
    set_password(store, cfg, uid, pw, must_change=True, enforce=False)
    revoke(store, uid)
    return pw


# ---------------------------------------------------------------- 登入與工作階段

def _throttled(ip, now):
    with _ip_lock:
        fails = [t for t in _ip_fails.get(ip, []) if now - t < 300]
        _ip_fails[ip] = fails
        return len(fails) >= 20


def login(store, cfg, uid, pw, ip=""):
    """回傳 (代碼, 使用者代號)。失敗一律丟同一句話，不透露帳號存不存在。"""
    now, pol = int(time.time()), policy(cfg)
    bad = Denied(f"帳號或密碼不正確；連續錯 {pol['lock_after']} 次會鎖定 {pol['lock_minutes']} 分鐘")
    if _throttled(ip, now):
        raise Denied("這個來源嘗試次數過多，請稍後再試")
    uid = (uid or "").strip()
    user = cfg["users"].get(uid) or next((u for u in cfg["users"].values() if str(u.get("login", "")).lower() == uid.lower() and uid), None)
    row = _row(store, user["id"]) if user else None
    if not user or not row or not row["hash"]:
        _hash(pw or "", "00" * 16, ITER)  # 沒有這個帳號也算一次，回應時間才不會洩漏帳號存不存在
        with _ip_lock:
            _ip_fails.setdefault(ip, []).append(now)
        store.audit({"name": uid or "（空白）", "role_name": ""}, "登入失敗", uid, f"來源 {ip}")
        raise bad
    uid = user["id"]
    who = {"name": user["name"], "role_name": cfg["roles"].get(user["role"], {}).get("name", "")}
    if not user.get("enabled", True):
        store.audit(who, "登入失敗", uid, f"帳號已停用・來源 {ip}")
        raise bad
    if row["locked_until"] > now:
        store.audit(who, "登入失敗", uid, f"帳號鎖定中・來源 {ip}")
        raise bad
    if not hmac.compare_digest(_hash(pw or "", row["salt"], row["iter"]), row["hash"]):
        fails = row["fails"] + 1
        lock = now + pol["lock_minutes"] * 60 if fails >= pol["lock_after"] else 0
        store.x("UPDATE credentials SET fails=?, locked_until=? WHERE user_id=?", (0 if lock else fails, lock, uid))
        with _ip_lock:
            _ip_fails.setdefault(ip, []).append(now)
        store.audit(who, "帳號鎖定" if lock else "登入失敗", uid, (f"連續錯誤 {fails} 次，鎖定 {pol['lock_minutes']} 分鐘・" if lock else f"第 {fails} 次錯誤・") + f"來源 {ip}")
        raise bad
    token = secrets.token_urlsafe(32)
    store.x("DELETE FROM auth_sessions WHERE created < ?", (now - 24 * 3600,))
    store.x("INSERT INTO auth_sessions(token,user_id,created,seen,ip) VALUES(?,?,?,?,?)", (hashlib.sha256(token.encode()).hexdigest(), uid, now, now, ip))
    store.x("UPDATE credentials SET fails=0, locked_until=0, last_login=?, last_ip=? WHERE user_id=?", (now, ip, uid))
    store.audit(who, "登入", uid, f"來源 {ip}")
    return token, uid


def start_session(store, uid, ip=""):
    now, token = int(time.time()), secrets.token_urlsafe(32)
    store.x("INSERT INTO auth_sessions(token,user_id,created,seen,ip) VALUES(?,?,?,?,?)", (hashlib.sha256(token.encode()).hexdigest(), uid, now, now, ip))
    store.x("UPDATE credentials SET last_login=?, last_ip=? WHERE user_id=?", (now, ip, uid))
    return token


def session(store, cfg, token, touch=True):
    """代碼有效就回傳 {uid, must_change, expired}；逾時或帳號停用回傳 None。"""
    if not token:
        return None
    key, now, pol = hashlib.sha256(token.encode()).hexdigest(), int(time.time()), policy(cfg)
    r = store.q("SELECT * FROM auth_sessions WHERE token=?", (key,))
    if not r:
        return None
    s, user = r[0], cfg["users"].get(r[0]["user_id"])
    if not user or not user.get("enabled", True) or now - s["seen"] > pol["idle_minutes"] * 60 or now - s["created"] > pol["session_hours"] * 3600:
        store.x("DELETE FROM auth_sessions WHERE token=?", (key,))
        return None
    if touch and now - s["seen"] >= 20:
        store.x("UPDATE auth_sessions SET seen=? WHERE token=?", (now, key))
    row = _row(store, s["user_id"]) or {}
    aged = bool(pol["max_age_days"] and row.get("changed_at") and now - row["changed_at"] > pol["max_age_days"] * 86400)
    return {"uid": s["user_id"], "must_change": bool(row.get("must_change")) or aged, "expired": aged}


def logout(store, token):
    if token:
        store.x("DELETE FROM auth_sessions WHERE token=?", (hashlib.sha256(token.encode()).hexdigest(),))


def revoke(store, uid):
    store.x("DELETE FROM auth_sessions WHERE user_id=?", (uid,))


def unlock(store, uid):
    store.x("UPDATE credentials SET fails=0, locked_until=0 WHERE user_id=?", (uid,))


def change_password(store, cfg, uid, old, new):
    row = _row(store, uid)
    if not row or not hmac.compare_digest(_hash(old or "", row["salt"], row["iter"]), row["hash"]):
        raise Denied("目前的密碼不正確")
    if old == new:
        raise Denied("新密碼不能和目前的一樣")
    set_password(store, cfg, uid, new)


def status(store, cfg):
    """帳號清單：憑證與登入狀態（不含任何密碼資料）。"""
    now, pol = int(time.time()), policy(cfg)
    creds = {r["user_id"]: r for r in store.q("SELECT * FROM credentials")}
    live = {}
    for s in store.q("SELECT user_id, seen, created FROM auth_sessions"):
        if now - s["seen"] <= pol["idle_minutes"] * 60 and now - s["created"] <= pol["session_hours"] * 3600:
            live[s["user_id"]] = live.get(s["user_id"], 0) + 1
    out = []
    for u in cfg["users"].values():
        c, role = creds.get(u["id"]) or {}, cfg["roles"].get(u["role"], {})
        age = (now - c["changed_at"]) // 86400 if c.get("changed_at") else None
        out.append({"id": u["id"], "name": u["name"], "role": u["role"], "role_name": role.get("name", u["role"]), "dept": u.get("dept", ""),
                    "enabled": u.get("enabled", True), "has_password": bool(c.get("hash")), "must_change": bool(c.get("must_change")),
                    "locked_minutes": max(0, -(-(c.get("locked_until", 0) - now) // 60)) if c.get("locked_until", 0) > now else 0,
                    "fails": c.get("fails", 0), "password_days": age,
                    "password_expired": bool(pol["max_age_days"] and age is not None and age > pol["max_age_days"]),
                    "last_login": time.strftime("%Y-%m-%d %H:%M", time.localtime(c["last_login"])) if c.get("last_login") else "", "last_ip": c.get("last_ip", ""),
                    "sessions": live.get(u["id"], 0)})
    return out


def first_admin(cfg):
    return next((u for u in cfg["users"].values() if u.get("enabled", True) and cfg["roles"][u["role"]].get("admin")), None)


def bootstrap(store, cfg, force=False):
    """帳號密碼模式下還沒有任何人有密碼（或忘了管理員密碼，force=True）：替第一位系統管理員產生臨時密碼。
    回傳 (帳號, 臨時密碼)，由呼叫端印在伺服器主控台；不寫進稽核內容。沒事可做回傳 None。"""
    if not force and (mode(store) != "accounts" or store.q("SELECT 1 FROM credentials WHERE hash IS NOT NULL AND hash != '' LIMIT 1")):
        return None
    admin = first_admin(cfg)
    if not admin:
        return None
    pw = issue_temp(store, cfg, admin["id"])
    store.audit("system", "產生管理員臨時密碼", admin["id"], "由伺服器主控台產生；首次登入須變更")
    return admin["id"], pw
