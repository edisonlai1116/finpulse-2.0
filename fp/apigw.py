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
CREATE TABLE IF NOT EXISTS api_keys(client_id TEXT PRIMARY KEY, prefix TEXT, hash TEXT, created TEXT, created_by TEXT, last_used TEXT);
CREATE TABLE IF NOT EXISTS handoff_codes(hash TEXT PRIMARY KEY, conv_id INTEGER, from_client TEXT, to_client TEXT, at TEXT, exp REAL, used_at TEXT);
CREATE TABLE IF NOT EXISTS api_usage(client_id TEXT, day TEXT, calls INTEGER DEFAULT 0, errors INTEGER DEFAULT 0, limited INTEGER DEFAULT 0, PRIMARY KEY(client_id, day));
"""
_hits, _lock = {}, threading.Lock()


class ApiError(Exception):
    def __init__(self, status, code, message, retry_after=None):
        self.status, self.code, self.message, self.retry_after = status, code, message, retry_after

    def body(self):
        return {"error": {"code": self.code, "message": self.message}}


def attach(store):
    with store.lock:
        store.db.executescript(DDL)
        store.db.commit()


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


def _own(store, conv_id, client):
    return bool(store.q("SELECT 1 FROM events WHERE conv_id=? AND type='api' AND data=?", (int(conv_id), json.dumps({"client": client["id"]}, ensure_ascii=False))))


def _use_code(store, conv_id, client, code):
    """交接代碼：對話、收件的用戶端都要對，沒過期，只能用一次（兩個請求同時用也只有一個成功）。"""
    h = hashlib.sha256(str(code).encode()).hexdigest()
    with store.lock:
        cur = store.db.execute("UPDATE handoff_codes SET used_at=? WHERE hash=? AND conv_id=? AND to_client=? AND used_at IS NULL AND exp>=?",
                               (now(), h, int(conv_id), client["id"], time.time()))
        store.db.commit()
        return cur.rowcount == 1


# ---------------------------------------------------------------- 金鑰

def issue(store, cfg, client_id, by):
    """產生（或重新產生）金鑰。舊金鑰立刻失效。回傳完整金鑰，只有這一次看得到。"""
    if client_id not in clients(cfg):
        raise ApiError(404, "not_found", "沒有這個 API 用戶端")
    prefix, secret = secrets.token_hex(4), secrets.token_urlsafe(30)
    key = f"fp_{prefix}_{secret}"
    store.x("DELETE FROM api_keys WHERE client_id=?", (client_id,))
    store.x("INSERT INTO api_keys(client_id,prefix,hash,created,created_by,last_used) VALUES(?,?,?,?,?,'')",
            (client_id, prefix, hashlib.sha256(key.encode()).hexdigest(), now(), by))
    return key


def revoke(store, client_id):
    store.x("DELETE FROM api_keys WHERE client_id=?", (client_id,))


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
    client = clients(cfg).get(rows[0]["client_id"])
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
    store.x("UPDATE api_keys SET last_used=? WHERE client_id=?", (now(), cid))
    return client


def refund(store, client):
    """這一則被更細的上限（每位客戶）擋下：退回剛記的用戶端次數與當日配額，改記成被限流。
    否則一位客戶狂送，被擋下的請求照樣吃掉整個 App 用戶端的額度（2026-12-01 審查）。"""
    cid = client["id"]
    with _lock:
        q = _hits.get(cid)
        if q:
            q.pop()
    day = now()[:10]
    with store.lock:
        store.db.execute("UPDATE api_usage SET calls=MAX(calls-1,0), limited=limited+1 WHERE client_id=? AND day=?", (cid, day))
        store.db.commit()


def failed(store, client):
    if client:
        _bump(store, client["id"], "errors")


def status(store, cfg):
    """管理畫面用：每個用戶端的金鑰狀態與用量（不含金鑰本身）。"""
    keys = {r["client_id"]: r for r in store.q("SELECT client_id,prefix,created,created_by,last_used FROM api_keys")}
    day = now()[:10]
    today = {r["client_id"]: r for r in store.q("SELECT * FROM api_usage WHERE day=?", (day,))}
    week = {r["client_id"]: r for r in store.q("SELECT client_id, SUM(calls) calls, SUM(errors) errors, SUM(limited) limited FROM api_usage WHERE day>=date(?, '-6 day') GROUP BY client_id", (day,))}
    out = []
    for c in clients(cfg).values():
        k, t, w = keys.get(c["id"]), today.get(c["id"]) or {}, week.get(c["id"]) or {}
        out.append({"id": c["id"], "has_key": bool(k), "key_hint": f"fp_{k['prefix']}_…" if k else "", "created": k["created"] if k else "", "created_by": k["created_by"] if k else "",
                    "last_used": k["last_used"] if k else "", "today": t.get("calls", 0), "today_errors": t.get("errors", 0), "today_limited": t.get("limited", 0),
                    "week": w.get("calls") or 0, "week_limited": w.get("limited") or 0})
    return out


# ---------------------------------------------------------------- 對外格式

KINDS = {"p": "text", "greet": "greeting", "note": "note", "offer": "offer"}


def public_reco(p):
    """對外的推薦格式。offer_id 讓 App 回報看到與點擊（/v1/events）。"""
    if not p:
        return None
    return {"title": p.get("offer", ""), "text": p.get("text", ""), "call_to_action": p.get("cta", ""), "reason": p.get("why", ""), "offer_id": p.get("offer_id", "")}


def public_reply(res, channel, model_on=None):
    """把內部的回合結果轉成對外格式。內部的執行軌跡、成本、規則代號不外流。"""
    rp, meta = res["reply"], res["meta"]
    out = {"conversation_id": res["conv_id"], "session_id": res["session_id"], "answered": bool(meta.get("ok")), "handoff": bool(meta.get("handoff")),
           "risk": meta.get("risk", ""), "format": "markdown",
           "messages": [{"type": KINDS.get(b.get("kind"), "text"), "text": b.get("text", "")} for b in rp.get("blocks", []) if b.get("text")],
           "actions": rp.get("actions", []), "sources": rp.get("sources", []), "agents": meta.get("agents", []),
           "generated_by": "model" if rp.get("made_by") == "model" else "rules",
           "marketing_paused": bool(rp.get("quiet")),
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


def handoff_context(store, cfg, conv_id, client, code=None):
    """轉真人時交給客服系統的內容：這段對話的來回、轉接原因、觸發的護欄。專員不用請客戶再說一次。
    只有兩種人讀得到：建立這段對話的用戶端本身，或拿著一次性交接代碼、而且是指定收件的客服用戶端。"""
    try:
        conv_id = int(conv_id)
    except (TypeError, ValueError):
        raise ApiError(404, "not_found", "找不到這則對話")
    rows = store.q("SELECT * FROM conversations WHERE id=?", (conv_id,))
    if not rows or not (_own(store, conv_id, client) or (code and _use_code(store, conv_id, client, code))):
        raise ApiError(404, "not_found", "找不到這則對話（或交接代碼無效、已用過、已過期）")
    c = rows[0]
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


def openapi(version, channels):
    """OpenAPI 3 規格：交給行內的 API 管理平台或開發團隊。"""
    err = {"description": "錯誤", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}}
    return {
        "openapi": "3.0.3", "info": {"title": "FinPulse Agent Platform API", "version": "v1", "description": f"平台版本 {version}。以 API 金鑰驗證；每個用戶端有每分鐘上限與每日配額。PoC：只使用模擬資料。"},
        "servers": [{"url": "/"}], "security": [{"bearer": []}],
        "paths": {
            "/v1/health": {"get": {"summary": "服務狀態（不需金鑰）", "security": [], "responses": {"200": {"description": "正常"}}}},
            "/v1/chat": {"post": {"summary": "送出一則客戶訊息，取得回覆",
                                  "requestBody": {"required": True, "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ChatRequest"}}}},
                                  "responses": {"200": {"description": "回覆", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ChatResponse"}}}},
                                                "400": err, "401": err, "403": err, "404": err, "409": err, "429": err}}},
            "/v1/feedback": {"post": {"summary": "回報客戶對某則回覆的評價",
                                      "requestBody": {"required": True, "content": {"application/json": {"schema": {"type": "object", "required": ["conversation_id", "value"], "properties": {
                                          "conversation_id": {"type": "integer"}, "value": {"type": "string", "enum": ["up", "down"]}}}}}},
                                      "responses": {"200": {"description": "已記錄"}, "401": err, "404": err}}},
            "/v1/recommendation": {"get": {"summary": "App 首頁要顯示的個人化推薦（已套用分批上線的分組；沒有合適或客戶未同意行銷時為 null）",
                                           "parameters": [{"name": "customer_id", "in": "query", "required": False, "schema": {"type": "string"}, "description": "identity=trusted 的用戶端才用"},
                                                          {"name": "customer_token", "in": "query", "required": False, "schema": {"type": "string"}, "description": "建議改放標頭 X-Customer-Token，避免被代理記進網址日誌"}, {"name": "X-Customer-Token", "in": "header", "required": False, "schema": {"type": "string"}, "description": "客戶身分權杖（也可放 body 的 customer_token）"}],
                                           "responses": {"200": {"description": "推薦", "content": {"application/json": {"schema": {"type": "object", "properties": {
                                               "recommendation": {"$ref": "#/components/schemas/Recommendation"}}}}}}, "401": err, "403": err, "404": err}}},
            "/v1/events": {"post": {"summary": "回報推薦被看到（impression）或被點擊（click）；分批上線用來比較新舊兩版。同一位客戶重複回報只算一次",
                                    "requestBody": {"required": True, "content": {"application/json": {"schema": {"type": "object", "required": ["offer_id", "type"], "properties": {
                                        "customer_id": {"type": "string"}, "customer_token": {"type": "string", "description": "identity=token 的用戶端必填"}, "offer_id": {"type": "string", "description": "推薦裡的 offer_id"}, "type": {"type": "string", "enum": ["impression", "click"]}}}}}},
                                    "responses": {"200": {"description": "已記錄（recorded＝記進幾項比較；沒有在試用中的推薦是 0）"}, "400": err, "401": err, "403": err}}},
            "/v1/conversations/{id}/handoff": {"get": {"summary": "轉真人時取得交接內容（對話來回、轉接原因）。建立這段對話的用戶端可以直接讀；指定的客服用戶端要帶一次性交接代碼（30 分鐘內、只能用一次）",
                                                       "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}},
                                                                      {"name": "code", "in": "query", "required": False, "schema": {"type": "string"}, "description": "/v1/chat 回應裡的 handoff_code（也可放標頭 X-Handoff-Code）"}],
                                                       "responses": {"200": {"description": "交接內容"}, "401": err, "404": err}}},
        },
        "components": {
            "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer", "description": "管理平台「對外 API」頁產生的金鑰（識別呼叫的系統）。客戶是誰另由 customer_token 決定"}},
            "schemas": {
                "ChatRequest": {"type": "object", "required": ["text"], "properties": {
                    "customer_token": {"type": "string", "description": "App 登入系統簽發的客戶身分權杖（JWT HS256：sub＝客戶代號、aud＝finpulse、exp 最長 1 小時）。identity=token 的用戶端必填，客戶以權杖為準"},
                    "customer_id": {"type": "string", "description": "identity=trusted 的用戶端（例如客服系統）才用：呼叫端已驗證身分的客戶代號。和權杖一起帶時必須相同"}, "text": {"type": "string", "maxLength": 500},
                    "channel": {"type": "string", "enum": channels, "description": "不填就用這個用戶端的第一個可用通路"},
                    "session_id": {"type": "string", "description": "同一段對話請帶回上一次回應的 session_id，才能接續追問"}}},
                "ChatResponse": {"type": "object", "properties": {
                    "conversation_id": {"type": "integer"}, "session_id": {"type": "string"}, "answered": {"type": "boolean", "description": "false＝這題答不了，已給預設說明"},
                    "handoff": {"type": "boolean", "description": "true＝請轉接真人；可再呼叫 /v1/conversations/{id}/handoff 取交接內容"},
                    "handoff_code": {"type": "string", "description": "轉真人時才有：一次性交接代碼，交給客服系統（設定裡的 handoff_to）讀交接內容用"}, "risk": {"type": "string", "enum": ["低", "中", "高"]},
                    "format": {"type": "string", "description": "messages 內文字的格式，目前固定 markdown（只會出現 **粗體**）"},
                    "messages": {"type": "array", "items": {"type": "object", "properties": {"type": {"type": "string", "enum": ["greeting", "text", "note", "offer"]}, "text": {"type": "string"}}}},
                    "actions": {"type": "array", "items": {"type": "string"}, "description": "建議顯示的按鈕文字"}, "sources": {"type": "array", "items": {"type": "string"}},
                    "agents": {"type": "array", "items": {"type": "string"}}, "disclosure": {"type": "string", "description": "這個通路的 AI 揭露文字，對話開場請顯示；依平台目前有沒有接模型而定（沒接模型時說明依核准規則自動產生），同一段對話固定"},
                    "marketing_paused": {"type": "boolean", "description": "true＝這段對話處理過盜刷、遺失、客訴或繳款困難等事，之後都不推薦；App 請一併收起首頁的推薦版位"},
                    "generated_by": {"type": "string", "enum": ["model", "rules"], "description": "這一則的文字由誰寫：model＝AI 模型撰寫或潤飾；rules＝依核准規則與系統資料組成（未使用模型）。App 可據此標示"},
                    "recommendation": {"$ref": "#/components/schemas/Recommendation"}, "customer_insight": {"type": "object", "description": "只有行員通路才會出現"}}},
                "Recommendation": {"type": "object", "description": "有合適且客戶同意行銷時才會出現", "properties": {
                    "title": {"type": "string"}, "text": {"type": "string"}, "call_to_action": {"type": "string"}, "reason": {"type": "string"},
                    "offer_id": {"type": "string", "description": "回報看到與點擊時帶回（/v1/events）"}}},
                "Error": {"type": "object", "properties": {"error": {"type": "object", "properties": {"code": {"type": "string"}, "message": {"type": "string"}}}}},
            }},
    }
