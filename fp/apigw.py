"""對外 API（/v1）：讓行內的 App 後端、客服系統、其他通路用程式呼叫平台。

和管理畫面用的 /api 分開：
  - /api 給「人」用，靠登入身分；/v1 給「系統」用，靠 API 金鑰，不吃 Cookie
  - /v1 的回應格式是對外承諾，只給回覆內容與必要欄位，不給執行軌跡與內部欄位；要改格式就出 /v2

誰能呼叫（API 用戶端）是設定庫的 api_clients 集合：名稱、負責單位、可用通路、每分鐘上限、每日配額。
新增或調整屬高風險變更，要覆核；金鑰另外由管理員產生，只顯示一次，資料庫只存雜湊。

客戶身分（審查 R4）：用戶端設定 identity="token" 時，客戶是誰由 App 登入系統簽的權杖（customer_token，見 fp/identity.py）決定，
不信任 body 裡的 customer_id；identity="trusted"（例如客服系統）才沿用呼叫端帶來的客戶代號，信任由呼叫端負責。
轉真人交接：回覆轉真人時發一次性交接代碼（handoff_code），只有設定裡指定的客服用戶端（handoff_to）能用它讀一次交接內容；
其他情況只能讀「自己這個用戶端建立的」對話。
"""
import collections
import hashlib
import json
import hmac
import secrets
import threading
import time

from . import identity
from .store import now

DDL = """
CREATE TABLE IF NOT EXISTS api_keys(prefix TEXT PRIMARY KEY, client_id TEXT, hash TEXT, created TEXT, created_by TEXT, last_used TEXT, expires TEXT DEFAULT '', retire_at TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS handoff_codes(hash TEXT PRIMARY KEY, conv_id INTEGER, from_client TEXT, to_client TEXT, at TEXT, exp REAL, used_at TEXT);
CREATE TABLE IF NOT EXISTS api_usage(client_id TEXT, day TEXT, calls INTEGER DEFAULT 0, errors INTEGER DEFAULT 0, limited INTEGER DEFAULT 0, PRIMARY KEY(client_id, day));
"""
_hits, _lock = {}, threading.Lock()


class ApiError(Exception):
    def __init__(self, status, code, message, retry_after=None, extra=None):
        self.status, self.code, self.message, self.retry_after, self.extra = status, code, message, retry_after, extra or {}

    def body(self):
        return {"error": dict({"code": self.code, "message": self.message}, **self.extra)}  # extra：後來加的欄位（只加不改）


def attach(store):
    with store.lock:
        cols = [r[1] for r in store.db.execute("PRAGMA table_info(api_keys)").fetchall()]
        upgraded = 0
        if cols and "expires" not in cols:
            # 舊版：一個用戶端只能有一把（client_id 是主鍵）→ 改成每把金鑰一列，才能新舊並存。
            # 既有金鑰的到期日從「升級這天」起算（不能從產生日算，否則升級當下舊金鑰可能全部過期、App 斷線）；整段同一個交易，中斷就整段不做。
            exp = _at(KEY_DEFAULTS["days"])
            store.db.executescript("BEGIN; ALTER TABLE api_keys RENAME TO api_keys_v0;"
                                   "CREATE TABLE api_keys(prefix TEXT PRIMARY KEY, client_id TEXT, hash TEXT, created TEXT, created_by TEXT, last_used TEXT, expires TEXT DEFAULT '', retire_at TEXT DEFAULT '');"
                                   "INSERT INTO api_keys(prefix,client_id,hash,created,created_by,last_used,expires,retire_at) "
                                   f"SELECT prefix,client_id,hash,created,created_by,COALESCE(last_used,''),'{exp}','' FROM api_keys_v0;"
                                   "DROP TABLE api_keys_v0; COMMIT;")
            upgraded = store.db.execute("SELECT COUNT(*) FROM api_keys").fetchone()[0]
        store.db.executescript(DDL)
        store.db.commit()
    if upgraded:
        try:
            store.audit("system", "API 金鑰升級補上到期日", f"{upgraded} 把", f"既有金鑰保留，到期日從今天起算 {KEY_DEFAULTS['days']} 天")
        except Exception:  # noqa: BLE001  稽核表還沒建好（極舊的資料庫）：不擋啟動
            pass


def clients(cfg):
    return cfg.get("api_clients") or {}


HANDOFF_TTL = 1800  # 交接代碼幾秒內有效


def customer_of(client, body, headers):
    """這次呼叫代表哪位客戶。identity=token 時只認簽章權杖裡的客戶代號（審查 R4）。"""
    given = str(body.get("customer_id") or "")
    if client.get("identity", "trusted") != "token":
        return given
    tok = body.get("customer_token") or headers.get("X-Customer-Token") or ""
    if not tok:
        raise ApiError(401, "customer_token_required", "這個用戶端要帶 App 登入系統簽發的客戶身分權杖（customer_token），不接受只給 customer_id")
    try:
        cid = identity.verify(tok)
    except identity.TokenError as e:
        raise ApiError(401, "customer_token_invalid", str(e))
    if given and given != cid:
        raise ApiError(403, "customer_mismatch", "customer_id 和客戶身分權杖不是同一位")
    return cid


def handoff_issue(store, cfg, conv_id, client):
    """轉真人時發一次性交接代碼，給設定裡指定的客服用戶端。只存雜湊。"""
    to = client.get("handoff_to")
    if not to or to not in clients(cfg):
        return None
    code = "ho_" + secrets.token_urlsafe(18)
    store.x("INSERT INTO handoff_codes(hash,conv_id,from_client,to_client,at,exp,used_at) VALUES(?,?,?,?,?,?,NULL)",
            (hashlib.sha256(code.encode()).hexdigest(), int(conv_id), client["id"], to, now(), time.time() + HANDOFF_TTL))
    return code


def conv_ref(store, conv_id):
    """對外的對話代號（審查 U4）：隨機、猜不到；內部仍用流水號。同一則對話固定同一個代號。"""
    with store.lock:
        r = store.db.execute("SELECT ref FROM conv_refs WHERE conv_id=?", (int(conv_id),)).fetchone()
        if r:
            return r["ref"]
        ref = "cv_" + secrets.token_urlsafe(16)
        store.db.execute("INSERT INTO conv_refs(ref,conv_id) VALUES(?,?)", (ref, int(conv_id)))
        store.db.commit()
        return ref


def resolve_conv(store, ref):
    """conversation_ref（cv_…）或舊的數字編號 → 內部對話編號；認不得回 None。數字編號照收（/v1 只加不改），但一律再驗擁有者與客戶。"""
    ref = str(ref or "").strip()
    if ref.isdigit():
        return int(ref)
    if ref.startswith("cv_") and len(ref) <= 64:
        r = store.q("SELECT conv_id FROM conv_refs WHERE ref=?", (ref,))
        return r[0]["conv_id"] if r else None
    return None


def _own(store, conv_id, client):
    return bool(store.q("SELECT 1 FROM events WHERE conv_id=? AND type='api' AND data=?", (int(conv_id), json.dumps({"client": client["id"]}, ensure_ascii=False))))


def owns(store, conv_id, client):
    return _own(store, conv_id, client)


def _use_code(store, conv_id, client, code):
    """交接代碼：對話、收件的用戶端都要對，沒過期，只能用一次（兩個請求同時用也只有一個成功）。"""
    h = hashlib.sha256(str(code).encode()).hexdigest()
    with store.lock:
        cur = store.db.execute("UPDATE handoff_codes SET used_at=? WHERE hash=? AND conv_id=? AND to_client=? AND used_at IS NULL AND exp>=?",
                               (now(), h, int(conv_id), client["id"], time.time()))
        store.db.commit()
        return cur.rowcount == 1


# ---------------------------------------------------------------- 金鑰
# 生命週期（雷達 2026-12-01：金管會資安強化措施「嚴管身分與 API 金鑰」）：
#   - 每把金鑰有有效期限（settings/limits.api_keys.days，走高風險變更單），到期回 401 key_expired
#   - 輪替：先發新的，舊的再用 overlap_days 天才停用（App 換金鑰不用停機）；「重新產生」則舊的立刻失效（金鑰外洩時用）
#   - 到期前 warn_days 天起，每個 /v1 回應帶 X-Key-Expires-At，管理畫面也提醒；從沒用過或很久沒用的金鑰標出來
#   - 稽核記發行、輪替、撤銷與「過期仍被使用」，不記金鑰本身

KEY_DEFAULTS = {"days": 90, "overlap_days": 7, "warn_days": 14, "idle_days": 30}
KEY_LIMITS = {"days": (7, 730), "overlap_days": (0, 30), "warn_days": (1, 60), "idle_days": (1, 365)}
KEY_LABELS = {"days": "金鑰有效天數", "overlap_days": "輪替時舊金鑰再用幾天", "warn_days": "到期前幾天開始提醒", "idle_days": "幾天沒用算長期未使用"}


def key_policy(cfg):
    pol = dict(KEY_DEFAULTS)
    for k, v in (((cfg or {}).get("settings", {}).get("limits") or {}).get("api_keys") or {}).items():
        if k in pol and isinstance(v, int) and KEY_LIMITS[k][0] <= v <= KEY_LIMITS[k][1]:
            pol[k] = v
    return pol


def check_key_policy(v):
    """變更單送出時檢查（governance 呼叫）。回傳錯誤訊息或空字串。"""
    if v is None:
        return ""
    if not isinstance(v, dict):
        return "金鑰設定格式不對"
    for k, (lo, hi) in KEY_LIMITS.items():
        if k in v and (not isinstance(v[k], int) or not lo <= v[k] <= hi):
            return f"「{KEY_LABELS[k]}」要是 {lo} 到 {hi} 的整數"
    if v.get("overlap_days", 0) >= v.get("days", KEY_DEFAULTS["days"]):
        return "舊金鑰再用的天數要比有效天數短"
    return ""


def _at(days=0):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + days * 86400))


def issue(store, cfg, client_id, by):
    """產生（或重新產生）金鑰；舊金鑰立刻失效。回傳完整金鑰，只有這一次看得到。"""
    return issue_ex(store, cfg, client_id, by)[0]


def issue_ex(store, cfg, client_id, by, rotate=False):
    """產生金鑰，回傳 (完整金鑰, 舊金鑰停用時間)。完整金鑰只有這一次看得到。
    rotate=False（重新產生）：舊金鑰立刻失效；rotate=True（輪替）：舊金鑰再用 overlap_days 天，期間新舊都能用。"""
    if client_id not in clients(cfg):
        raise ApiError(404, "not_found", "沒有這個 API 用戶端")
    pol = key_policy(cfg)
    prefix, secret = secrets.token_hex(4), secrets.token_urlsafe(30)
    key = f"fp_{prefix}_{secret}"
    retire = ""
    with store.lock:  # 整段一起做：兩個人同時按「重新產生」也只會留下一把有效的
        live = store.q("SELECT 1 FROM api_keys WHERE client_id=? AND (expires='' OR expires>?) AND (retire_at='' OR retire_at>?)", (client_id, now(), now()))
        if rotate and pol["overlap_days"] > 0 and live:
            retire = _at(pol["overlap_days"])
            store.x("DELETE FROM api_keys WHERE client_id=? AND ((retire_at<>'' AND retire_at<=?) OR (expires<>'' AND expires<=?))", (client_id, now(), now()))  # 已失效的順手清掉
            store.x("UPDATE api_keys SET retire_at=? WHERE client_id=? AND (retire_at='' OR retire_at>?)", (retire, client_id, retire))
        else:
            store.x("DELETE FROM api_keys WHERE client_id=?", (client_id,))
        store.x("INSERT INTO api_keys(prefix,client_id,hash,created,created_by,last_used,expires,retire_at) VALUES(?,?,?,?,?,'',?,'')",
                (prefix, client_id, hashlib.sha256(key.encode()).hexdigest(), now(), by, _at(pol["days"])))
    return key, retire


def revoke(store, client_id, prefix=None):
    """撤銷這個用戶端的一把（prefix）或全部金鑰，回傳撤銷了幾把（0＝沒有這把，呼叫端不要寫成功的稽核）。"""
    with store.lock:
        cur = store.db.execute("DELETE FROM api_keys WHERE client_id=? AND prefix=?", (client_id, prefix)) if prefix \
            else store.db.execute("DELETE FROM api_keys WHERE client_id=?", (client_id,))
        store.db.commit()
        return cur.rowcount


_expired_noted, _noted_lock = {}, threading.Lock()


def _note_expired(store, row, why):
    """過期或已停用的金鑰還有人在用：寫一次稽核（同一把一天一次），表示對方系統還沒換金鑰。"""
    k, day = row["prefix"], now()[:10]
    with _noted_lock:
        if _expired_noted.get(k) == day:
            return
        _expired_noted[k] = day
    store.audit("system", "過期 API 金鑰仍被使用", row["client_id"], f"fp_{k}_…（{why}）；對方系統要換成新金鑰")


def _bump(store, client_id, col):
    day = now()[:10]
    with store.lock:
        if not store.db.execute("SELECT 1 FROM api_usage WHERE client_id=? AND day=?", (client_id, day)).fetchone():
            store.db.execute("INSERT INTO api_usage(client_id,day) VALUES(?,?)", (client_id, day))
        store.db.execute(f"UPDATE api_usage SET {col}={col}+1 WHERE client_id=? AND day=?", (client_id, day))
        store.db.commit()


def authenticate(store, cfg, header):
    """驗金鑰、看用戶端是否啟用、檢查每分鐘上限與每日配額。通過回傳用戶端設定。"""
    scheme, _, key = (header or "").partition(" ")
    key = key.strip()
    parts = key.split("_")
    if scheme.lower() != "bearer" or len(parts) < 3 or parts[0] != "fp":
        raise ApiError(401, "unauthorized", "需要 API 金鑰：Authorization: Bearer <金鑰>")
    rows = store.q("SELECT * FROM api_keys WHERE prefix=?", (parts[1],))
    if not rows or not hmac.compare_digest(rows[0]["hash"], hashlib.sha256(key.encode()).hexdigest()):
        raise ApiError(401, "unauthorized", "API 金鑰不正確或已失效")
    row, t_now = rows[0], now()
    if row["expires"] and row["expires"] <= t_now:
        _note_expired(store, row, f"{row['expires'][:10]} 到期")
        raise ApiError(401, "key_expired", "API 金鑰已過期，請向平台管理者申請新的金鑰")
    if row["retire_at"] and row["retire_at"] <= t_now:
        _note_expired(store, row, f"輪替後 {row['retire_at'][:16]} 停用")
        raise ApiError(401, "key_retired", "這把 API 金鑰已被新金鑰取代並停用，請改用新的金鑰")
    client = clients(cfg).get(row["client_id"])
    if not client or not client.get("enabled", True):
        raise ApiError(403, "client_disabled", "這個 API 用戶端已停用")
    cid, t = client["id"], time.time()
    with _lock:
        q = _hits.setdefault(cid, collections.deque())
        while q and t - q[0] >= 60:
            q.popleft()
        if len(q) >= int(client.get("rate_per_min", 60)):
            wait = max(1, int(60 - (t - q[0])) + 1)
            over = True
        else:
            q.append(t)
            over = False
    if over:
        _bump(store, cid, "limited")
        raise ApiError(429, "rate_limited", f"超過每分鐘 {client.get('rate_per_min', 60)} 次的上限", wait)
    used = store.q("SELECT calls FROM api_usage WHERE client_id=? AND day=?", (cid, now()[:10]))
    if used and used[0]["calls"] >= int(client.get("daily_quota", 10000)):
        _bump(store, cid, "limited")
        raise ApiError(429, "quota_exceeded", f"超過每日 {client.get('daily_quota', 10000)} 次的配額", 3600)
    _bump(store, cid, "calls")
    store.x("UPDATE api_keys SET last_used=? WHERE prefix=?", (now(), row["prefix"]))
    return dict(client, _key={"expires": row["expires"], "retire_at": row["retire_at"]})


def key_headers(cfg, client):
    """快到期或輪替中：每個回應帶到期時間，讓對方系統的監控自動發現（只加標頭，不改回應內容）。"""
    k = (client or {}).get("_key") or {}
    warn = _at(key_policy(cfg)["warn_days"])
    end = min([x for x in (k.get("expires"), k.get("retire_at")) if x] or [""])
    return [("X-Key-Expires-At", end.replace(" ", "T") + _tz())] if end and end <= warn else []


def _tz():
    """本機時區，寫成 +08:00 的樣子（標頭要帶時區，對方系統才不會誤判）。"""
    z = time.strftime("%z") or "+0000"
    return z[:3] + ":" + z[3:]


def refund(store, client, limited=True):
    """這一則被更細的上限（每位客戶）擋下：退回剛記的用戶端次數與當日配額，改記成被限流。
    否則一位客戶狂送，被擋下的請求照樣吃掉整個 App 用戶端的額度（2026-12-01 審查）。"""
    cid = client["id"]
    with _lock:
        q = _hits.get(cid)
        if q:
            q.pop()
    day = now()[:10]
    with store.lock:
        store.db.execute("UPDATE api_usage SET calls=MAX(calls-1,0), limited=limited+? WHERE client_id=? AND day=?", (1 if limited else 0, cid, day))
        store.db.commit()


def failed(store, client):
    if client:
        _bump(store, client["id"], "errors")


def status(store, cfg):
    """管理畫面用：每個用戶端的金鑰狀態與用量（不含金鑰本身）。"""
    pol, t_now = key_policy(cfg), now()
    warn, idle = _at(pol["warn_days"]), _at(-pol["idle_days"])
    allk = {}
    for r in store.q("SELECT client_id,prefix,created,created_by,last_used,expires,retire_at FROM api_keys ORDER BY created DESC"):
        r = dict(r)
        end = min([x for x in (r["expires"], r["retire_at"]) if x] or [""])
        r["state"] = ("已過期" if r["expires"] and r["expires"] <= t_now else "已停用" if r["retire_at"] and r["retire_at"] <= t_now
                      else "輪替中，即將停用" if r["retire_at"] else "即將到期" if end and end <= warn else "有效")
        r["days_left"] = max(0, int((time.mktime(time.strptime(end, "%Y-%m-%d %H:%M:%S")) - time.time() + 86399) // 86400)) if end else None  # 不足一天算一天
        r["idle"] = (not r["last_used"] and r["created"] <= idle) or bool(r["last_used"] and r["last_used"] <= idle)
        r["hint"] = f"fp_{r['prefix']}_…"
        allk.setdefault(r["client_id"], []).append(r)
    keys = {c: next((k for k in ks if k["state"] in ("有效", "即將到期")), ks[0]) for c, ks in allk.items()}
    day = now()[:10]
    today = {r["client_id"]: r for r in store.q("SELECT * FROM api_usage WHERE day=?", (day,))}
    week = {r["client_id"]: r for r in store.q("SELECT client_id, SUM(calls) calls, SUM(errors) errors, SUM(limited) limited FROM api_usage WHERE day>=date(?, '-6 day') GROUP BY client_id", (day,))}
    out = []
    for c in clients(cfg).values():
        k, t, w = keys.get(c["id"]), today.get(c["id"]) or {}, week.get(c["id"]) or {}
        out.append({"id": c["id"], "has_key": bool(k) and k["state"] not in ("已過期", "已停用"), "key_hint": f"fp_{k['prefix']}_…" if k else "", "created": k["created"] if k else "", "created_by": k["created_by"] if k else "",
                    "last_used": k["last_used"] if k else "", "today": t.get("calls", 0), "today_errors": t.get("errors", 0), "today_limited": t.get("limited", 0),
                    "week": w.get("calls") or 0, "week_limited": w.get("limited") or 0,
                    "keys": [{x: r[x] for x in ("hint", "prefix", "created", "created_by", "last_used", "expires", "retire_at", "state", "days_left", "idle")} for r in allk.get(c["id"], [])],
                    "key_state": k["state"] if k else "", "key_expires": k["expires"] if k else "", "key_days_left": k["days_left"] if k else None})
    return out


# ---------------------------------------------------------------- 對外格式

KINDS = {"p": "text", "greet": "greeting", "note": "note", "offer": "offer"}


def public_reco(p):
    """對外的推薦格式。offer_id 讓 App 回報看到與點擊（/v1/events）。"""
    if not p:
        return None
    return {"title": p.get("offer", ""), "text": p.get("text", ""), "call_to_action": p.get("cta", ""), "reason": p.get("why", ""), "offer_id": p.get("offer_id", "")}


def public_insights(items):
    """對外的「為您整理」格式：App 首頁顯示 text；ask 不是空的就做成按鈕，點了把 ask 當客戶的話送 /v1/chat，並回報 insight_click。"""
    return [{"insight_id": x["id"], "text": x["text"], "ask": x.get("ask", ""), "kind": x.get("kind", "tip"), "source": x.get("source", "")} for x in (items or [])]


HANDOFF_ACTIONS = ("轉接專員", "轉接客服")


# App 按鈕的穩定代號（審查：open_feature 原本只送中文按鈕字，改字 App 就對不上）。
# 業務改按鈕文字不影響代號；settings/actions.links 可覆蓋或新增，沒列到的照這張表。
ACT_CODES = {"mute_nudges": "notify.mute", "unmute_nudges": "notify.unmute", "set_ebill": "ebill.enable", "freeze_card": "card.freeze", "unfreeze_card": "card.unfreeze"}
LINK_CODES = {"前往掛失": "card.lost", "查看活動入口": "campaign.register", "看兌換商品": "points.redeem", "前往投資理財": "wealth.home",
              "前往換匯": "fx.exchange", "查看使用方式": "benefit.howto", "申請分期": "installment.apply", "申請臨時調額": "limit.temp_raise",
              "申請額度調整": "limit.adjust", "看全部信用卡": "card.catalog", "設定自動扣繳": "autopay.setup", "預約機場接送": "benefit.airport_pickup",
              "前往繳卡費": "bill.pay", "前往存款與貸款服務": "bank.services"}


def feature_code(n, cat, acfg=None, cfg=None):
    """一顆按鈕的 (種類, 代號, 參數)。代號是英文小寫與點，App 用它對應原生功能頁；參數帶商品或推薦代號。"""
    acfg = acfg or {}
    if n in cat:
        it = cat[n]
        code = it.get("code") or ACT_CODES.get(it.get("tool"), "")
        return "act", code, ({"scope": "all"} if "全部" in n and it.get("tool") in ("freeze_card", "unfreeze_card") else {})
    if n in set(acfg.get("handoff") or HANDOFF_ACTIONS):
        return "handoff", "handoff.agent", {}
    links = dict(LINK_CODES, **(acfg.get("links") or {}))
    if links.get(n):
        return "link", str(links[n]), {}
    cfg = cfg or {}
    if n.startswith("申辦"):  # 「申辦幣倍卡」：哪一張卡放在參數裡
        nm = n[2:].strip()
        pid = next((p["id"] for p in (cfg.get("products") or {}).values() if nm in (p.get("short"), p.get("name"))), "")
        return "link", "card.apply", ({"product": pid} if pid else {"name": nm})
    oid = next((o["id"] for o in (cfg.get("offers") or {}).values() if o.get("cta") == n), "")
    if oid:  # 推薦文案上的按鈕（「了解幣倍卡」）：開推薦的介紹頁
        return "link", "offer.open", {"offer_id": oid}
    return "link", "", {}


def feature_catalog(cfg):
    """App 團隊要對應的全部按鈕：從現行設定列出來（情境回覆、代辦動作、轉真人、推薦文案、每張卡的申辦）。"""
    acfg = (cfg.get("settings") or {}).get("actions") or {}
    cat = acfg.get("items") or {}
    names = list(cat) + list(acfg.get("handoff") or HANDOFF_ACTIONS) + list(dict(LINK_CODES, **(acfg.get("links") or {})))
    for sk in (cfg.get("skills") or {}).values():
        names += [it["action"] for it in sk.get("reply", []) if it.get("action") and "{" not in it["action"]]
    names += [o["cta"] for o in (cfg.get("offers") or {}).values() if o.get("cta")]
    names += ["申辦" + (p.get("short") or p["name"]) for p in (cfg.get("products") or {}).values()]
    out = []
    for n in dict.fromkeys(names):
        kind, code, params = feature_code(n, cat, acfg, cfg)
        out.append({"label": n, "type": kind, "code": code, "params": params, "needs_consent": kind == "act"})
    return out


def action_items(names, cat, acfg=None, cfg=None, offers=None):
    """按鈕的結構化說明（審查 U3）：App 依 type 決定按下去做什麼。種類由設定決定（settings/actions），不靠比對按鈕文字。
    act＝代客戶辦理：先呼叫 /v1/act 取確認內容，客戶在 App 按同意後再送一次才執行；
    handoff＝轉真人（settings/actions.handoff）；link＝開 App 既有的功能頁（settings/actions.links 給頁面代號，沒設定的由 App 依 id 對應）。"""
    out = []
    for n in names or []:
        kind, code, params = feature_code(n, cat, acfg, cfg)
        it = {"id": n, "label": n, "type": kind, "needs_consent": kind == "act", "code": code, "params": params}  # code、params 是後來加的欄位（只加不改）
        if kind == "link":
            it["target"] = code
        it["offer_id"] = ((offers or {}).get(n) or {}).get("offer", "")  # 這顆按鈕也是推薦（例如「前往換匯」）：App 回報點擊、完成時帶它（/v1/events），算進推薦成效
        out.append(it)
    return out


def public_reply(res, channel, model_on=None, cat=None, ref=None, acfg=None, cfg=None):
    """把內部的回合結果轉成對外格式。內部的執行軌跡、成本、規則代號不外流。"""
    rp, meta = res["reply"], res["meta"]
    cat = cat or {}
    out = {"conversation_id": res["conv_id"], "conversation_ref": ref or "", "session_id": res["session_id"], "answered": bool(meta.get("ok")), "handoff": bool(meta.get("handoff")),
           "risk": meta.get("risk", ""), "format": "markdown",
           "messages": [{"type": KINDS.get(b.get("kind"), "text"), "text": b.get("text", "")} for b in rp.get("blocks", []) if b.get("text")],
           "actions": rp.get("actions", []), "action_items": action_items(rp.get("actions", []), cat, acfg, cfg, rp.get("action_offers")),
           "sources": rp.get("sources", []), "agents": meta.get("agents", []),
           "generated_by": "model" if rp.get("made_by") == "model" else "rules",
           "marketing_paused": bool(rp.get("quiet")),
           "suggestions": list(rp.get("asks") or []),  # 「您也可以問」：App 做成小按鈕，點了把這句當客戶的話送 /v1/chat（後來加的欄位，只加不改）
           "speech": rp.get("speech", ""),  # 語音對話用：適合唸出來的口語版（App 接自己的語音合成即可）
           # 開場揭露依「這個通路＋目前有沒有接模型」決定，整段對話固定；逐則由誰寫看 generated_by
           "disclosure": (channel.get("disclosure", "") if (model_on if model_on is not None else rp.get("made_by") == "model")
                          else channel.get("disclosure_rules") or channel.get("disclosure", ""))}
    p = rp.get("proactive")
    if p:
        out["recommendation"] = public_reco(p)
    if channel.get("show_insight") and rp.get("insight"):
        i = rp["insight"]
        out["customer_insight"] = {"segment": i.get("segment", ""), "personas": i.get("personas", []), "suggestions": [{"title": t.get("offer", ""), "reason": t.get("why", "")} for t in i.get("top", [])]}
    return out


_READ_NOTED = {}


def handoff_context(store, cfg, conv_id, client, code=None, customer=None, audit=True, check_customer=True):
    """轉真人時交給客服系統的內容：這段對話的來回、轉接原因、觸發的護欄。專員不用請客戶再說一次。
    只有兩種人讀得到：建立這段對話的用戶端本身（用權杖驗客戶的用戶端，還要帶同一位客戶的權杖：customer），
    或拿著一次性交接代碼、而且是指定收件的客服用戶端。讀到逐字稿寫稽核（同一用戶端、同一段對話 10 分鐘記一次）。"""
    conv_id = resolve_conv(store, conv_id)
    if conv_id is None:
        raise ApiError(404, "not_found", "找不到這則對話")
    rows = store.q("SELECT * FROM conversations WHERE id=?", (conv_id,))
    by_code = bool(code) and bool(rows) and _use_code(store, conv_id, client, code)
    owner = bool(rows) and not by_code and _own(store, conv_id, client) and (
        client.get("identity", "trusted") != "token" or not check_customer or (customer is not None and customer == rows[0]["customer_id"]))  # 審查 U4：只有 App 金鑰讀不到別人的對話
    if not (by_code or owner):
        raise ApiError(404, "not_found", "找不到這則對話（或交接代碼無效、已用過、已過期，或不是這位客戶的對話）")
    c = rows[0]
    if audit:
        k = (client["id"], conv_id)
        if time.time() - _READ_NOTED.get(k, 0) > 600:
            if len(_READ_NOTED) > 5000:
                _READ_NOTED.clear()
            _READ_NOTED[k] = time.time()
            store.audit({"name": f"API：{client.get('name', client['id'])}", "role_name": "對外 API"}, "讀取轉真人交接內容", f"對話 #{conv_id}",
                        f"{'一次性交接代碼' if by_code else '客戶本人權杖' if client.get('identity') == 'token' else '建立對話的用戶端'}；客戶 {c['customer_id']}")
    turns = store.q("SELECT id,at,text,reply,risk,handoff,guards FROM conversations WHERE session_id=? ORDER BY id", (c["session_id"],))

    def said(reply):
        try:
            return " ".join(b.get("text", "") for b in json.loads(reply).get("blocks", []))
        except (ValueError, AttributeError):
            return str(reply or "")

    def items(v):
        try:
            out = json.loads(v or "[]")
            return out if isinstance(out, list) else [str(out)]
        except ValueError:
            return [x for x in str(v).replace("、", ",").split(",") if x.strip()]
    skills = {s["id"]: s["name"] for s in cfg["skills"].values()}
    return {"conversation_id": c["id"], "session_id": c["session_id"], "customer_id": c["customer_id"], "channel": c["channel"], "handoff": bool(c["handoff"]), "risk": c["risk"],
            "topics": [skills.get(s, s) for s in items(c["skills"])], "guards": items(c["guards"]),
            "transcript": [{"at": t["at"], "customer": t["text"], "assistant": said(t["reply"]), "handoff": bool(t["handoff"])} for t in turns]}


def openapi(version, channels, cfg=None):
    """OpenAPI 3 規格：交給行內的 API 管理平台或開發團隊。"""
    doc = _openapi(version, channels)
    rpc = {"type": "object", "required": ["jsonrpc", "id", "method"], "properties": {"jsonrpc": {"type": "string", "enum": ["2.0"]}, "id": {}, "method": {"type": "string"}, "params": {"type": "object"}}}
    rpc_body = {"required": True, "content": {"application/json": {"schema": rpc}}}
    rpc_ok = {"200": {"description": "JSON-RPC 回應（result 或 error）", "content": {"application/json": {"schema": {"type": "object"}}}},
              "400": {"description": "JSON-RPC 錯誤：標頭與內容不符（-32020）、不支援的協定版本（-32022，data.supported 列出支援的版本）"},
              "401": {"description": "API 金鑰不對或過期（JSON-RPC 錯誤，data.code 同 /v1）"}, "404": {"description": "沒有這個方法（-32601）"},
              "405": {"description": "只接受 POST（無狀態版，沒有 GET 串流與 session）"}, "429": {"description": "超過流量上限（標頭 Retry-After）"}}
    doc["paths"]["/v1/mcp"] = {"post": {"summary": "MCP（Model Context Protocol 2026-07-28 無狀態版）：行內其他 AI 平台叫用 Agent 的查詢類工具",
                                        "description": "方法：server/discover、tools/list、tools/call。每個請求自帶 params._meta（io.modelcontextprotocol/protocolVersion＝2026-07-28），"
                                                       "標頭要帶 MCP-Protocol-Version、Mcp-Method，tools/call 另帶 Mcp-Name（要和內容相同）。只開放查詢類工具（和模型規劃模式同一份清單與參數檢查），"
                                                       "代客戶辦理請用 /v1/act。客戶：identity=token 用戶端帶 X-Customer-Token；呼叫端負責驗證的用戶端在 _meta 帶 com.sinopac.finpulse/customerId。"
                                                       "只回 application/json（不開 SSE）；用戶端用哪個 Agent 的工具由用戶端設定 mcp_agent 決定。",
                                        "parameters": [{"name": h, "in": "header", "required": r, "schema": {"type": "string"}} for h, r in (("MCP-Protocol-Version", True), ("Mcp-Method", True), ("Mcp-Name", False), ("X-Customer-Token", False))],
                                        "requestBody": rpc_body, "responses": rpc_ok}}
    doc["paths"]["/v1/a2a"] = {"post": {"summary": "A2A（Agent2Agent v1.0，相容 v0.3）：別的 Agent 把客戶的一句話交給 FinPulse",
                                        "description": "方法：SendMessage、GetTask（v0.3：message/send、tasks/get）；標頭 A2A-Version: 1.0 用 v1.0 格式。流程與 /v1/chat 完全相同（護欄、工具閘道、審核、紀錄），"
                                                       "回 Task：artifacts 是回覆（markdown）、metadata 是 answered、handoff、action_items 等；contextId 帶回去可接續同一段對話。"
                                                       "Agent 名片在 /.well-known/agent-card.json（不需金鑰）。客戶：X-Customer-Token 標頭，或（呼叫端負責驗證的用戶端）message.metadata.customerId。",
                                        "parameters": [{"name": "A2A-Version", "in": "header", "required": False, "schema": {"type": "string", "enum": ["1.0", "0.3"]}},
                                                       {"name": "X-Customer-Token", "in": "header", "required": False, "schema": {"type": "string"}}],
                                        "requestBody": rpc_body, "responses": rpc_ok}}
    if cfg is not None:  # App 團隊要對應的全部按鈕代號（從現行設定產生）
        doc["x-feature-codes"] = feature_catalog(cfg)
    err = {"description": "錯誤", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}}
    common = {"413": "請求內容太大（too_large）", "500": "伺服器內部錯誤（internal_error，訊息附錯誤代碼，不含細節）",
              "503": "忙碌或行內系統暫時無法回應（core_unavailable 等），回應標頭帶 Retry-After"}
    for path, ops in doc["paths"].items():  # 每個端點都可能回的錯誤（審查 V13）
        for m, op in ops.items():
            if path in ("/v1/health", "/v1/mcp", "/v1/a2a"):  # JSON-RPC 的兩個端點錯誤格式不同，已各自列出
                continue
            for code, why in common.items():
                if code == "413" and m != "post":
                    continue
                op["responses"].setdefault(code, dict(err, description=why))
    return doc


def _openapi(version, channels):
    err = {"description": "錯誤", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}}
    return {
        "openapi": "3.0.3", "info": {"title": "FinPulse Agent Platform API", "version": "v1", "description": f"平台版本 {version}。以 API 金鑰驗證；每個用戶端有每分鐘上限與每日配額。"
                                                                             "金鑰有有效期限：快到期或輪替中時，回應標頭帶 X-Key-Expires-At（ISO 8601，含時區）；過期回 401 key_expired，輪替後舊金鑰停用回 401 key_retired。PoC：只使用模擬資料。"},
        "servers": [{"url": "/"}], "security": [{"bearer": []}],
        "paths": {
            "/v1/health": {"get": {"summary": "服務狀態（不需金鑰）", "security": [], "responses": {"200": {"description": "正常"}}}},
            "/v1/openapi.json": {"get": {"summary": "這份規格本身（不需金鑰），可匯入行內的 API 管理平台", "security": [], "responses": {"200": {"description": "OpenAPI 3 文件"}}}},
            "/v1/chat/pending/{id}": {"get": {"summary": "先回後補：拿背景那一則（模型寫的完整回答）。/v1/chat 帶 progressive=true 而且回應有 pending 時才用；"
                                                         "還在跑回 status=running（retry_after_ms 毫秒後再來），完成回 status=done 與完整的 ChatResponse（replaces_preview=true，請整則換掉預覽）。"
                                                         "只有同一個用戶端、同一位客戶拿得到；拿過一次或超過 5 分鐘就沒了",
                                              "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}, "description": "pending.id"},
                                                             {"name": "X-Customer-Token", "in": "header", "required": False, "schema": {"type": "string"}, "description": "identity=token 的用戶端必填，要和發問時同一位客戶"}],
                                              "description": "輪詢不算進用戶端的每分鐘上限與每日配額（一則對話只算發問那一次）",
                                              "responses": {"200": {"description": "還在跑：status=running＋retry_after_ms；完成：status=done＋完整回答（ChatResponse）；背景失敗：status=error",
                                                                    "content": {"application/json": {"schema": {"oneOf": [{"$ref": "#/components/schemas/PendingStatus"}, {"$ref": "#/components/schemas/ChatResponse"}]}}}},
                                                            "401": err, "404": err}}},
            "/v1/chat": {"post": {"summary": "送出一則客戶訊息，取得回覆",
                                  "parameters": [{"name": "traceparent", "in": "header", "required": False, "schema": {"type": "string"},
                                                  "description": "W3C Trace Context（選用）。App 帶來時，平台這一段追蹤接在 App 的追蹤底下；回應標頭 traceparent 是平台這一則的節點"}],
                                  "requestBody": {"required": True, "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ChatRequest"}}}},
                                  "responses": {"200": {"description": "回覆", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ChatResponse"}}},
                                                        "headers": {"traceparent": {"schema": {"type": "string"}, "description": "W3C Trace Context：平台這一則的追蹤節點，可在行內監控用它找到同一條追蹤"}}},
                                                "400": err, "401": err, "403": err, "404": err, "409": err, "429": err}}},
            "/v1/feedback": {"post": {"summary": "回報客戶對某則回覆的評價",
                                      "requestBody": {"required": True, "content": {"application/json": {"schema": {"type": "object", "required": ["value"], "properties": {
                                          "conversation_id": {"type": "integer"}, "conversation_ref": {"type": "string", "description": "可用來代替 conversation_id"},
                                          "customer_token": {"type": "string", "description": "有帶就核對是同一位客戶"}, "value": {"type": "string", "enum": ["up", "down"]}}}}}},
                                      "responses": {"200": {"description": "已記錄"}, "401": err, "404": err}}},
            "/v1/recommendation": {"get": {"summary": "App 首頁要顯示的個人化推薦（已套用分批上線的分組；沒有合適或客戶未同意行銷時為 null）",
                                           "parameters": [{"name": "customer_id", "in": "query", "required": False, "schema": {"type": "string"}, "description": "identity=trusted 的用戶端才用"},
                                                          {"name": "customer_token", "in": "query", "required": False, "schema": {"type": "string"}, "description": "建議改放標頭 X-Customer-Token，避免被代理記進網址日誌"}, {"name": "X-Customer-Token", "in": "header", "required": False, "schema": {"type": "string"}, "description": "客戶身分權杖（也可放 body 的 customer_token）"}],
                                           "responses": {"200": {"description": "推薦", "content": {"application/json": {"schema": {"type": "object", "properties": {
                                               "recommendation": {"$ref": "#/components/schemas/Recommendation"},
                                               "insights": {"type": "array", "description": "首頁「為您整理」：依客戶自己的資料與 Persona 算出的小提醒（活動快到期、出國前、額度、點數、市場資訊…），最多 3 則；客戶未同意行銷時只有額度與繳款這類服務資訊",
                                                            "items": {"type": "object", "properties": {
                                                                "insight_id": {"type": "string", "description": "點了回報 /v1/events（type=insight_click）時帶回"},
                                                                "text": {"type": "string", "description": "顯示給客戶的字"},
                                                                "ask": {"type": "string", "description": "不是空的就做成按鈕：點了把這句當客戶的話送 /v1/chat；空的＝只顯示"},
                                                                "kind": {"type": "string", "enum": ["tip", "market"], "description": "market＝市場資訊，畫面要標「僅供參考，不構成投資建議」與來源"},
                                                                "source": {"type": "string", "description": "市場資訊的來源"}}}}}}}}}, "401": err, "403": err, "404": err}}},
            "/v1/events": {"post": {"summary": "回報推薦被看到（impression）、被點擊（click），或客戶在 App 完成申辦／登錄／預約（conversion）；分批上線用來比較新舊兩版，推薦成效漏斗用來算哪條規則有效。同一位客戶重複回報只算一次（conversion 在歸因期內只算一次，點擊後 7 天內完成才算推薦帶來的）。首頁「為您整理」被點了回報 insight_click（帶 insight_id，不用 offer_id）",
                                    "requestBody": {"required": True, "content": {"application/json": {"schema": {"type": "object", "required": ["type"], "properties": {
                                        "customer_id": {"type": "string"}, "customer_token": {"type": "string", "description": "identity=token 的用戶端必填"}, "offer_id": {"type": "string", "description": "推薦裡的 offer_id（impression、click、conversion 必填）"},
                                        "insight_id": {"type": "string", "description": "「為您整理」的 insight_id（insight_click 必填）"}, "type": {"type": "string", "enum": ["impression", "click", "conversion", "insight_click"]}}}}}},
                                    "responses": {"200": {"description": "已記錄（recorded＝記進幾項比較；沒有在試用中的推薦是 0；conversion 時 1＝算進成效、0＝歸因期內已算過）"}, "400": err, "401": err, "403": err}}},
            "/v1/act": {"post": {"summary": "代客戶辦理（暫停／恢復卡片、改電子帳單…）。兩段式：先取確認內容與一次性同意代碼，客戶在 App 按同意後再帶代碼送一次才執行",
                                 "requestBody": {"required": True, "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ActRequest"}}}},
                                 "description": "錯誤碼：customer_token_required／customer_token_invalid（401）、insufficient_user_authentication（401：這個動作要交易驗證，沒帶 step_up_token 或驗證方式不夠強；名稱同 RFC 9470）、"
                                                "step_up_invalid（401：交易驗證無效、過期、已用過、不是這位客戶，或 txn 和這次要辦的內容不一樣——通常同意代碼還有效，重新驗證後再送即可；但同一次同意累計 3 次「不是本人、內容不符、簽章或型別不對」就作廢，這時 error.consent_void＝true，App 要收起確認畫面、請客戶重新按一次動作按鈕取新的同意代碼）、"
                                                "unknown_action、action_failed（400：同意代碼無效、過期、已用過或與辦理內容不符）、not_found（404：不是這位客戶在這個用戶端的對話）、rate_limited（429）。"
                                                "交易驗證（step-up）：恢復卡片這類會打開風險的動作，第一次回應的 verification.required 為 true。App 讓客戶按同意後，用 App 自己的交易驗證（裝置金鑰＋指紋／臉部；"
                                                "level=otp 時動態密碼也可），由 App 登入系統（和 customer_token 同一把簽章金鑰）簽 step_up_token：JWT，標頭 typ＝fp-stepup+jwt（和客戶身分權杖分開，互相不能冒用）、sub＝客戶代號、aud＝finpulse、txn＝verification.txn_digest、"
                                                "amr＝驗證方式（RFC 8176；level=device 要有 hwk 裝置金鑰＋fpt／face／iris 其中一個生物辨識；level=otp 要 otp 或 sms，或同前）、iat／exp（5 分鐘內）、jti（一次性）。"
                                                "txn_digest 綁定客戶、動作、確認文字原文、這次同意代碼與要辦的卡片（動態連結）：確認畫面顯示的就是要執行的，換了內容或確認後卡片狀態變了都辦不了。"
                                                "算法（App／IdP 可自行重算核對）：base64url 不補等號( SHA-256( UTF-8( JSON 陣列 [customer_id, action, confirm_text, consent_hash, targets] ) ) )，"
                                                "JSON 逗號冒號後不留空白、中文不跳脫；consent_hash＝SHA-256(\"fp-consent:\"＋consent_token) 的小寫 16 進位；targets＝卡片代號清單（不是卡片類動作為 null）。平台永遠拿不到指紋、密碼與卡號。",
                                 "responses": {"200": {"description": "confirm 為 false：回確認內容與同意代碼；confirm 為 true：回辦理結果",
                                                       "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ActResponse"}}}},
                                               "400": err, "401": err, "403": err, "404": err, "429": err}}},
            "/v1/embed/sessions": {"post": {"summary": "App 用 WebView 開平台的對話畫面（不用自己做聊天畫面）：換一次性開啟票（60 秒內、只能用一次，綁這個用戶端、客戶與通路），"
                                                      "App 用 WebView 開「平台網址＋launch_path」。票放在網址 # 後面，不會送到伺服器；嵌入頁拿票換工作階段代碼（只放記憶體、不用 Cookie，30 分鐘到期、閒置 10 分鐘結束）",
                                           "requestBody": {"required": True, "content": {"application/json": {"schema": {"$ref": "#/components/schemas/EmbedRequest"}}}},
                                           "description": "錯誤碼：customer_token_required／customer_token_invalid（401）、channel_not_allowed（403）、customer_not_found（404）、rate_limited（429）。"
                                                          "嵌入頁會用 postMessage 告訴 App：ready、handoff（帶 conversation_ref 與 handoff_code）、open_feature、open_offer、open_url、action_done、session_ended、close"
                                                          "（iOS：messageHandlers.finpulse；Android：FinPulseAndroid.postMessage）",
                                           "responses": {"200": {"description": "開啟票", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/EmbedResponse"}}}},
                                                         "400": err, "401": err, "403": err, "404": err, "429": err}}},
            "/v1/conversations/{id}/handoff": {"get": {"summary": "轉真人時取得交接內容（對話來回、轉接原因）。指定的客服用戶端帶一次性交接代碼（30 分鐘內、只能用一次）；"
                                                                  "建立這段對話的用戶端自己讀時，identity=token 的用戶端要在標頭 X-Customer-Token 帶同一位客戶的權杖。讀取寫稽核（同一用戶端同一段對話 10 分鐘記一筆）",
                                                       "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}, "description": "conversation_ref（建議，猜不到）或舊的 conversation_id"},
                                                                      {"name": "code", "in": "query", "required": False, "schema": {"type": "string"}, "description": "/v1/chat 回應裡的 handoff_code（也可放標頭 X-Handoff-Code）"},
                                                                      {"name": "X-Customer-Token", "in": "header", "required": False, "schema": {"type": "string"}, "description": "identity=token 的用戶端不帶交接代碼時必填"}],
                                                       "responses": {"200": {"description": "交接內容"}, "401": err, "404": err}}},
        },
        "components": {
            "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer", "description": "管理平台「對外 API」頁產生的金鑰（識別呼叫的系統）。客戶是誰另由 customer_token 決定"}},
            "schemas": {
                "ChatRequest": {"type": "object", "required": ["text"], "properties": {
                    "customer_token": {"type": "string", "description": "App 登入系統簽發的客戶身分權杖（JWT HS256：sub＝客戶代號、aud＝finpulse、exp 最長 1 小時）。identity=token 的用戶端必填，客戶以權杖為準"},
                    "customer_id": {"type": "string", "description": "identity=trusted 的用戶端（例如客服系統）才用：呼叫端已驗證身分的客戶代號。和權杖一起帶時必須相同"}, "text": {"type": "string", "maxLength": 500},
                    "channel": {"type": "string", "enum": channels, "description": "不填就用這個用戶端的第一個可用通路"},
                    "session_id": {"type": "string", "description": "同一段對話請帶回上一次回應的 session_id，才能接續追問"},
                    "progressive": {"type": "boolean", "description": "先回後補（選用）：true＝平台有接模型時，先回規則模式的答案（preview=true，沒有按鈕），模型答完再用 pending.poll_url 拿完整回答。"
                                                                     "沒接模型、高風險或轉真人的問題照常一次回完整答案（沒有 pending）。客戶不用盯著空白等模型"}}},
                "EmbedRequest": {"type": "object", "properties": {
                    "customer_token": {"type": "string", "description": "identity=token 的用戶端必填，客戶以權杖為準"}, "customer_id": {"type": "string", "description": "identity=trusted 的用戶端才用"},
                    "channel": {"type": "string", "enum": channels, "description": "不填就用這個用戶端的第一個可用通路"}}},
                "EmbedResponse": {"type": "object", "required": ["ticket", "expires_in", "launch_path"], "properties": {
                    "ticket": {"type": "string", "description": "一次性開啟票（et_ 開頭）"}, "expires_in": {"type": "integer", "description": "幾秒內要開啟"},
                    "launch_path": {"type": "string", "description": "接在平台網址後面給 WebView 開，例如 /embed#t=et_…"}, "next": {"type": "string"}}},
                "ActRequest": {"type": "object", "required": ["action"], "properties": {
                    "customer_token": {"type": "string", "description": "identity=token 的用戶端必填"}, "customer_id": {"type": "string", "description": "identity=trusted 的用戶端才用"},
                    "conversation_ref": {"type": "string", "description": "提出這個動作的那一則 /v1/chat 回應的 conversation_ref（或 conversation_id）"},
                    "conversation_id": {"type": "integer"}, "action": {"type": "string", "description": "action_items 裡 type=act 的 id"},
                    "confirm": {"type": "boolean", "description": "false（預設）＝取確認內容；true＝客戶已按同意，執行"},
                    "consent_token": {"type": "string", "description": "confirm=true 時必填：第一次呼叫回的同意代碼（幾分鐘內有效、只能用一次）"},
                    "step_up_token": {"type": "string", "description": "verification.required 為 true 時，confirm=true 必帶：App 登入系統簽的交易驗證權杖（txn＝txn_digest）。也可放在標頭 X-Step-Up-Token"}}},
                "ActResponse": {"type": "object", "properties": {
                    "action": {"type": "string"}, "confirm_text": {"type": "string", "description": "請原文顯示給客戶確認"}, "consent_token": {"type": "string"},
                    "expires_in": {"type": "integer", "description": "同意代碼幾秒內有效"}, "done": {"type": "boolean"}, "message": {"type": "string", "description": "辦好後顯示給客戶的文字"},
                    "undo": {"type": "string", "description": "之後怎麼改回來"}, "next": {"type": "string", "description": "第一次呼叫時的下一步說明"},
                    "verification": {"type": "object", "description": "第一次呼叫時回：這個動作要不要交易驗證（後來加的欄位）", "required": ["required"], "properties": {
                        "required": {"type": "boolean"}, "level": {"type": "string", "enum": ["device", "otp"], "description": "device＝裝置綁定＋生物辨識；otp＝動態密碼（裝置綁定也算）"},
                        "acr_values": {"type": "string", "description": "要求的驗證等級代號，例如 urn:finpulse:acr:device"},
                        "txn_digest": {"type": "string", "description": "這一筆的指紋（客戶、動作、確認文字、同意代碼）；step_up_token 的 txn 要一字不差"}}}}},
                "ActionItem": {"type": "object", "properties": {
                    "id": {"type": "string"}, "label": {"type": "string", "description": "按鈕文字"},
                    "type": {"type": "string", "enum": ["act", "handoff", "link"], "description": "act＝代客戶辦理，按下去呼叫 /v1/act；handoff＝轉真人（用 handoff_code 交給客服系統）；link＝開 App 既有的功能頁（掛失、活動登錄、申辦…）"},
                    "target": {"type": "string", "description": "type=link 時 App 內的頁面代號（平台設定 settings/actions.links）；空字串表示由 App 依 id 自行對應"},
                    "needs_consent": {"type": "boolean", "description": "true＝執行前一定要讓客戶看確認內容並按同意"},
                    "code": {"type": "string", "description": "穩定代號（英文小寫與點，例如 card.lost、card.apply、card.freeze、handoff.agent）：業務改按鈕文字不會變，App 用它對應原生功能頁。"
                                                             "完整清單見 x-feature-codes；空字串＝平台沒有對應，App 依 id 自行處理"},
                    "params": {"type": "object", "description": "代號的參數，例如 card.apply 的 product（商品代號）、offer.open 的 offer_id、card.freeze 的 scope=all（全部卡片）"},
                    "offer_id": {"type": "string", "description": "這顆按鈕同時是推薦（例如外匯／理財回覆裡的「前往換匯」）時的推薦內容代號；客戶點了、完成了，用 /v1/events 的 click／conversion 帶它回報（看到由平台在回覆時記）。空字串＝不是推薦"}}},
                "EmbedMessage": {"type": "object", "required": ["source", "type", "at"], "description": "嵌入頁用 postMessage 送給 App 的訊息（iOS：webkit.messageHandlers.finpulse；Android：FinPulseAndroid.postMessage 收 JSON 字串；"
                                                                                                      "React Native：onMessage 收 JSON 字串）。只送事件、不收 App 指令", "properties": {
                    "source": {"type": "string", "enum": ["finpulse"]}, "at": {"type": "string", "description": "ISO 8601 時間"},
                    "type": {"type": "string", "enum": ["ready", "handoff", "open_feature", "open_offer", "open_url", "action_done", "session_ended", "close", "step_up_required"],
                             "description": "ready＝畫面好了；handoff＝要轉真人（conversation_ref、handoff_code）；open_feature＝開 App 功能頁（code、params、id、target）；"
                                            "open_offer＝客戶點了推薦（offer_id、title）；open_url＝開官網（url，只會是本行網域）；action_done＝代辦完成（action、code）；session_ended＝對話結束（reason）；close＝客戶按關閉；"
                                            "step_up_required＝要交易驗證（action、code、level、acr_values、txn_digest、confirm_text＝驗證畫面要顯示的確認內容）：App 驗完呼叫 window.FinPulseEmbed.stepUp(step_up_token) 交回嵌入頁，客戶取消傳 null。這是唯一一個 App 要回呼的訊息"},
                    "conversation_ref": {"type": "string"}, "handoff_code": {"type": "string"}, "code": {"type": "string", "description": "同 ActionItem.code"},
                    "params": {"type": "object"}, "id": {"type": "string", "description": "按鈕文字（舊欄位，請改用 code）"}, "target": {"type": "string", "description": "同 code（舊欄位）"},
                    "offer_id": {"type": "string"}, "title": {"type": "string"}, "url": {"type": "string"}, "action": {"type": "string"}, "reason": {"type": "string"},
                    "level": {"type": "string"}, "acr_values": {"type": "string"}, "txn_digest": {"type": "string"}, "confirm_text": {"type": "string"}}},
                "ChatResponse": {"type": "object", "required": ["session_id", "answered", "handoff", "risk", "format", "messages", "actions", "action_items", "sources", "generated_by", "disclosure"], "properties": {
                    "preview": {"type": "boolean", "description": "true＝先回後補的預覽（規則模式答案，沒有按鈕與推薦，conversation_id 為 null）；完整回答請用 pending.poll_url 拿"},
                    "pending": {"type": "object", "description": "先回後補時才有", "properties": {"id": {"type": "string"}, "poll_url": {"type": "string"},
                                                                                          "retry_after_ms": {"type": "integer"}, "expires_in": {"type": "integer", "description": "幾秒內要拿"}}},
                    "replaces_preview": {"type": "boolean", "description": "true＝這是先回後補的完整回答，請整則換掉預覽"},
                    "status": {"type": "string", "enum": ["done"], "description": "只有 /v1/chat/pending 的回應有"},
                    "fallback": {"type": "boolean", "description": "true＝模型那一則沒成功，這是規則模式的完整回答（只有 /v1/chat/pending 的回應有）"},
                    "conversation_id": {"type": "integer", "nullable": True}, "conversation_ref": {"type": "string", "description": "對外的對話代號（隨機、猜不到）；之後讀交接內容、代辦、回報評價請優先用它"}, "session_id": {"type": "string"}, "answered": {"type": "boolean", "description": "false＝這題答不了，已給預設說明"},
                    "handoff": {"type": "boolean", "description": "true＝請轉接真人；可再呼叫 /v1/conversations/{id}/handoff 取交接內容"},
                    "handoff_code": {"type": "string", "description": "轉真人時才有：一次性交接代碼，交給客服系統（設定裡的 handoff_to）讀交接內容用"}, "risk": {"type": "string", "enum": ["低", "中", "高"]},
                    "format": {"type": "string", "description": "messages 內文字的格式，目前固定 markdown（只會出現 **粗體**）"},
                    "messages": {"type": "array", "items": {"type": "object", "properties": {"type": {"type": "string", "enum": ["greeting", "text", "note", "offer"]}, "text": {"type": "string"}}}},
                    "actions": {"type": "array", "items": {"type": "string"}, "description": "建議顯示的按鈕文字"},
                    "action_items": {"type": "array", "items": {"$ref": "#/components/schemas/ActionItem"}, "description": "和 actions 一一對應，多了按下去要做什麼"}, "sources": {"type": "array", "items": {"type": "string"}, "description": "這則回覆用到的資料，客戶看得懂的名稱（例如「您的帳單與交易」），不含系統代號"},
                    "agents": {"type": "array", "items": {"type": "string"}},
                    "suggestions": {"type": "array", "items": {"type": "string"}, "description": "「您也可以問」：建議的下一個問題（最多 3 句）。App 做成小按鈕，點了就把這句當客戶的話送 /v1/chat；高風險、轉真人、代辦確認時是空的"},
                    "speech": {"type": "string", "description": "語音對話用的口語版：去掉粗體、條列與來源，金額、百分比、日期改成好唸的寫法，太長只唸前幾句。App 有語音模式時拿它去唸；畫面仍顯示 messages。只做格式整理，不改核准文案的內容"},
                    "disclosure": {"type": "string", "description": "這個通路的 AI 揭露文字，對話開場請顯示；依平台目前有沒有接模型而定（沒接模型時說明依核准規則自動產生），同一段對話固定"},
                    "marketing_paused": {"type": "boolean", "description": "true＝這段對話處理過盜刷、遺失、客訴或繳款困難等事，之後都不推薦；App 請一併收起首頁的推薦版位"},
                    "generated_by": {"type": "string", "enum": ["model", "rules"], "description": "這一則的文字由誰寫：model＝AI 模型撰寫或潤飾；rules＝依核准規則與系統資料組成（未使用模型）。App 可據此標示"},
                    "recommendation": {"$ref": "#/components/schemas/Recommendation"}, "customer_insight": {"type": "object", "description": "只有行員通路才會出現"}}},
                "PendingStatus": {"type": "object", "required": ["status"], "properties": {
                    "status": {"type": "string", "enum": ["running", "error"], "description": "running＝還在跑，retry_after_ms 毫秒後再來；error＝背景那一則失敗，請保留預覽或重新發問"},
                    "retry_after_ms": {"type": "integer"}}},
                "Recommendation": {"type": "object", "description": "有合適且客戶同意行銷時才會出現", "properties": {
                    "title": {"type": "string"}, "text": {"type": "string"}, "call_to_action": {"type": "string"}, "reason": {"type": "string"},
                    "offer_id": {"type": "string", "description": "回報看到與點擊時帶回（/v1/events）"}}},
                "Error": {"type": "object", "properties": {"error": {"type": "object", "properties": {"code": {"type": "string"}, "message": {"type": "string"},
                                                                                         "consent_void": {"type": "boolean", "description": "/v1/act：這次同意已作廢（同一次同意累計 3 次交易驗證不對），請客戶重新按一次動作按鈕取新的同意代碼；沒有這個欄位表示同意代碼還能用"}}}}},
            }},
    }
