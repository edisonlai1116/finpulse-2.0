"""App 嵌入（主線 6）：永豐 App 用 WebView 開一頁 FinPulse 對話，不用自己做聊天畫面。

流程（和主流做法相同：後端換短效一次性票、前端只拿記憶體裡的工作階段代碼，不用 Cookie）：
  1. App 後端（伺服器對伺服器，帶 API 金鑰＋客戶身分權杖）呼叫 POST /v1/embed/sessions，
     拿到一次性「開啟票」（60 秒內有效、只能用一次，綁用戶端、客戶、通路）。
  2. App 用 WebView 開 https://<平台>/embed#t=<開啟票>。票放在網址「#」後面：瀏覽器不會把它送到伺服器，
     也不會出現在存取紀錄與 Referer；頁面一載入就把它從網址列拿掉。
  3. 嵌入頁拿票換「工作階段代碼」（POST /embed/api/start），之後每次呼叫都帶 Authorization: Bearer <代碼>。
     代碼只放在頁面記憶體（不寫 Cookie、不寫 localStorage）：別的網站騙不到（沒有 CSRF），關掉 WebView 就沒了。
  4. 對話、代辦（兩段式同意）、回饋走的是和 /v1 完全相同的流程與回應格式：
     客戶是誰只看票裡的客戶，請求內容裡的客戶代號一律不收；對話歸在發票的 App 用戶端底下（用量、轉真人交接、稽核都同一套）。

資料庫只存票與代碼的雜湊（比照 API 金鑰），票用過即作廢；工作階段有絕對到期（預設 30 分鐘）＋閒置到期（預設 10 分鐘），
App 可隨時結束（POST /embed/api/end）。多台部署時狀態都在資料庫，任何一台都能接。
只用 Python 標準函式庫。
"""
import hashlib
import secrets
import time

from .store import now

DDL = """
CREATE TABLE IF NOT EXISTS embed_tickets(hash TEXT PRIMARY KEY, client_id TEXT, customer_id TEXT, channel TEXT, exp REAL, used_at TEXT, demo INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS embed_sessions(hash TEXT PRIMARY KEY, client_id TEXT, customer_id TEXT, channel TEXT, created REAL, exp REAL, seen REAL,
  session_id TEXT DEFAULT '', ended INTEGER DEFAULT 0, demo INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS embed_tickets_exp ON embed_tickets(exp);
CREATE INDEX IF NOT EXISTS embed_sessions_exp ON embed_sessions(exp);
CREATE INDEX IF NOT EXISTS embed_sessions_created ON embed_sessions(created);
"""
_SWEPT = [0.0]  # 上次清過期資料的時間：每 10 分鐘最多清一次，不要每發一張票就清
DEFAULTS = {"ticket_s": 60, "session_min": 30, "idle_min": 10}
# 通路設定沒有寫時用這兩個（通路可設 embed_greeting、suggestions 覆蓋）
GREETING = "{name}您好，我可以幫您看信用卡的帳單、額度、回饋、活動與權益，也可以先幫您暫停遺失的卡片。直接問我就可以。"
SUGGESTIONS = ["下週去東京，刷哪張卡最划算？", "這期帳單多少？什麼時候要繳？", "機場貴賓室怎麼用？", "我的卡好像不見了"]


class EmbedError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message

    def body(self):
        return {"error": {"code": self.code, "message": self.message}}


def attach(store):
    with store.lock:
        store.db.executescript(DDL)
        store.db.commit()


def policy(cfg):
    p = dict(DEFAULTS)
    p.update({k: v for k, v in ((cfg.get("settings", {}).get("limits") or {}).get("embed") or {}).items() if k in DEFAULTS})
    return p


def _h(s):
    return hashlib.sha256(str(s).encode()).hexdigest()


def issue_ticket(store, cfg, client_id, cid, channel, demo=False):
    """發一張一次性開啟票。回傳 (票, 幾秒內有效)。只存雜湊。順手清掉過期很久的票與工作階段。"""
    ttl = int(policy(cfg)["ticket_s"])
    t = "et_" + secrets.token_urlsafe(24)
    store.x("INSERT INTO embed_tickets(hash,client_id,customer_id,channel,exp,used_at,demo) VALUES(?,?,?,?,?,NULL,?)",
            (_h(t), client_id, str(cid), channel, time.time() + ttl, 1 if demo else 0))
    _sweep(store)
    return t, ttl


def _sweep(store):
    if time.time() - _SWEPT[0] < 600:
        return
    _SWEPT[0] = time.time()
    old = time.time() - 86400
    store.x("DELETE FROM embed_tickets WHERE exp < ?", (old,))
    store.x("DELETE FROM embed_sessions WHERE exp < ?", (old,))


def start(store, cfg, ticket):
    """拿開啟票換工作階段代碼。票不對、過期、用過都回同一種錯誤（不透露是哪一種）。"""
    ticket = str(ticket or "")
    if not ticket.startswith("et_") or len(ticket) > 80:
        raise EmbedError(401, "ticket_invalid", "開啟連結無效或已過期，請回到 App 重新開啟")
    h, t = _h(ticket), time.time()
    with store.lock:  # 讀＋作廢在同一把鎖裡：同一張票同時送兩次，只有一次成功
        r = store.db.execute("SELECT * FROM embed_tickets WHERE hash=?", (h,)).fetchone()
        if not r or r["used_at"] or r["exp"] < t:
            raise EmbedError(401, "ticket_invalid", "開啟連結無效或已過期，請回到 App 重新開啟")
        store.db.execute("UPDATE embed_tickets SET used_at=? WHERE hash=?", (now(), h))
        p = policy(cfg)
        tok = "es_" + secrets.token_urlsafe(32)
        store.db.execute("INSERT INTO embed_sessions(hash,client_id,customer_id,channel,created,exp,seen,session_id,ended,demo) VALUES(?,?,?,?,?,?,?,'',0,?)",
                         (_h(tok), r["client_id"], r["customer_id"], r["channel"], t, t + 60 * float(p["session_min"]), t, r["demo"]))
        store.db.commit()
    return tok, {"client_id": r["client_id"], "customer_id": r["customer_id"], "channel": r["channel"], "demo": bool(r["demo"]),
                 "expires_in": int(60 * float(p["session_min"])), "idle_s": int(60 * float(p["idle_min"]))}


def session(store, cfg, header):
    """驗 Authorization: Bearer es_… ，回傳工作階段（客戶、通路、用戶端、對話編號）。閒置超過上限也算過期。"""
    scheme, _, tok = (header or "").partition(" ")
    tok = tok.strip()
    if scheme.lower() != "bearer" or not tok.startswith("es_") or len(tok) > 80:
        raise EmbedError(401, "session_required", "請從 App 重新開啟對話")
    h, t = _h(tok), time.time()
    r = store.q("SELECT * FROM embed_sessions WHERE hash=?", (h,))
    if not r:
        raise EmbedError(401, "session_invalid", "對話已結束，請從 App 重新開啟")
    r = dict(r[0])
    idle = 60 * float(policy(cfg)["idle_min"])
    if r["ended"]:
        raise EmbedError(401, "session_ended", "這段對話已結束，請從 App 重新開啟")
    if r["exp"] < t or r["seen"] + idle < t:
        raise EmbedError(401, "session_expired", "對話閒置太久已結束，請從 App 重新開啟")
    store.x("UPDATE embed_sessions SET seen=? WHERE hash=?", (t, h))
    r["_hash"] = h
    return r


def remember(store, s, session_id):
    """記下這個工作階段目前的對話編號（同一個 WebView 裡接著問要接得上）。"""
    if session_id and session_id != s.get("session_id"):
        store.x("UPDATE embed_sessions SET session_id=? WHERE hash=?", (str(session_id), s["_hash"]))


def end(store, s):
    store.x("UPDATE embed_sessions SET ended=1 WHERE hash=?", (s["_hash"],))


def stats(store):
    """管理畫面：今天開過幾次、目前還開著幾個（只看數量，不列客戶）。"""
    t = time.time()
    day0 = time.mktime(time.strptime(now()[:10], "%Y-%m-%d"))
    opened = store.q("SELECT COUNT(*) n FROM embed_sessions WHERE created >= ?", (day0,))[0]["n"]
    live = store.q("SELECT COUNT(*) n FROM embed_sessions WHERE ended=0 AND exp >= ? AND seen >= ?", (t, t - 600))[0]["n"]
    return {"opened_today": opened, "live": live}
