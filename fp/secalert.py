"""資安告警：寫進稽核紀錄（雜湊鏈）＋直接推送給行內資安值班（Webhook／郵件）。

原本平台的資安告警（短時間查看多位客戶、一次列出大量對話、稽核紀錄驗證失敗…）只寫進稽核表，
要靠監控平台抓 `/metrics` 才會叫人；監控沒接好、或要等下一輪抓取，就沒人知道。這裡補上「平台自己送出去」：

- `raise_alert()` 是唯一的入口：先寫稽核（動作「告警：…」），再把要送的訊息放進待送清單（alert_out 表）。
- 背景送出：每 5 秒撿待送的，送不出去就等一下再試（10、20、40、80 秒），試 5 次還不行標「送不出去」，
  `/metrics` 與告警規則 FinPulseAlertPushFailed 會叫人。待送清單在資料庫，伺服器重啟不會丟；多台共用資料庫時用「搶單」避免重複送。
- 送出的內容只有：哪一種告警、時間、環境、稽核序號、不含個資的摘要。**不放客戶代號、員工姓名、客戶原話**——
  值班人員照稽核序號到平台的稽核紀錄看細節（那裡有權限控管與查看紀錄）。
- 去處由環境變數決定（預設都沒有）：FP_ALERT_WEBHOOK（https，逗號分隔可多個；送 JSON，含 `text` 欄位，
  Teams／Slack 的 incoming webhook 也吃）、FP_ALERT_WEBHOOK_TOKEN（Bearer）、FP_ALERT_SMTP（主機:埠）＋FP_ALERT_MAIL_TO／FP_ALERT_MAIL_FROM。
- 示範模式一律送進「模擬收件匣」（只在這台伺服器記憶體、不送出去；示範模式任何人都能冒充別人，不能讓人拿真的去處發訊息）。
- 防灌爆：同一種告警＋同一個人 10 分鐘內只推一則、全平台每小時最多推 PER_HOUR 則；其餘照樣寫稽核，推送標「已合併」，
  下一則推送附「另有 N 則同類告警已合併」。
- 憑證：Webhook 與郵件（STARTTLS）都驗對方憑證；行內 CA 用 FP_ALERT_CA_FILE。
"""
import hashlib
import json
import os
import smtplib
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from email.message import EmailMessage

DDL = """CREATE TABLE IF NOT EXISTS alert_out(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, title TEXT, audit_id INTEGER, channel TEXT,
  status TEXT, tries INTEGER DEFAULT 0, next_at REAL DEFAULT 0, claimed_at REAL DEFAULT 0, last_error TEXT DEFAULT '', sent_at TEXT DEFAULT '', body TEXT,
  who_key TEXT DEFAULT '', test INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS alert_out_status ON alert_out(status, next_at);"""

PENDING, SENDING, SENT, GAVE_UP, MOCK, MERGED = "待送", "送出中", "已送", "送不出去", "模擬收件匣", "已合併"
MAX_TRIES = 5  # 總共試幾次（第一次＋重試 4 次）
SAME_WINDOW_S = 600  # 同一種告警＋同一個人：這段時間內只推一則
PER_HOUR = 30  # 全平台每小時最多推幾則（不含測試）
EVERY_S = 5
KEEP_DAYS = 180  # 送出紀錄保留天數（稽核紀錄另有自己的保存期限）
INBOX = deque(maxlen=20)  # 模擬收件匣（示範模式、沒設任何去處時）
_kick = threading.Event()
_started = {"on": False}
_store = {"s": None}


def _ensure(store):
    """建表（伺服器啟動時 attach 會建；單元測試或工具直接開的資料庫第一次用到時補建）。"""
    if getattr(store, "_secalert_ok", False):
        return
    with store.lock:
        store.db.executescript(DDL)
        store.db.commit()
    store._secalert_ok = True


def attach(store):
    _ensure(store)
    _store["s"] = store


def _webhooks():
    return [u.strip() for u in os.environ.get("FP_ALERT_WEBHOOK", "").split(",") if u.strip()]


def _url_ok(u):
    p = urllib.parse.urlparse(u)
    return p.scheme == "https" or (p.scheme == "http" and p.hostname in ("127.0.0.1", "localhost"))  # 本機只給測試用


def channels():
    """目前設定的去處：[(代號, 給畫面看的說明)]。只露主機名稱，不露完整網址（網址常帶權杖）與金鑰。"""
    out = []
    for i, u in enumerate(_webhooks()):
        host = urllib.parse.urlparse(u).hostname or "（網址格式不對）"
        out.append((f"webhook:{i}", f"Webhook → {host}" + ("" if _url_ok(u) else "（不是 https，不會送）")))
    if os.environ.get("FP_ALERT_SMTP") and os.environ.get("FP_ALERT_MAIL_TO"):
        n = len([x for x in os.environ["FP_ALERT_MAIL_TO"].split(",") if x.strip()])
        out.append(("mail", f"郵件 → {n} 個收件人（經 {os.environ['FP_ALERT_SMTP'].split(':')[0]}）"))
    return out


def configured():
    return bool(channels())


def _env_name():
    return os.environ.get("FP_ENV", "") or "示範／測試"


def message(title, audit_id, summary, at, test=False):
    """送出去的內容（不含個資）。text 欄位給 Teams／Slack 的 incoming webhook 直接顯示。"""
    env = _env_name()
    text = (f"【FinPulse 資安告警{'（測試）' if test else ''}】{title}\n環境：{env}・時間：{at}・稽核序號：{audit_id}\n{summary}\n"
            f"請到 FinPulse 管理平台「稽核紀錄」查第 {audit_id} 筆的細節（推送內容不含客戶與員工資料）。")
    return {"source": "FinPulse", "severity": "info" if test else "critical", "title": title, "env": env, "at": at,
            "audit_seq": audit_id, "summary": summary, "test": bool(test), "text": text}


def raise_alert(store, user, title, target="", detail="", summary="", test=False):
    """寫一筆資安告警（稽核動作「告警：title」）並排入推送。summary：要送出去的白話摘要，不能含客戶代號、員工姓名或客戶原話。
    test=True 是「送測試告警」：稽核動作改成「資安告警推送測試」，不算進資安告警次數。回傳稽核序號。"""
    action = ("資安告警推送測試：" if test else "告警：") + title
    aid = store.audit(user, action, target, detail)
    who = user.get("id") or user.get("name", "") if isinstance(user, dict) else str(user)
    enqueue(store, title, aid, summary or title, test=test, who=who)
    return aid


def _ts(sec_ago):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - sec_ago))


def enqueue(store, title, audit_id, summary, test=False, who=""):
    if store is not _store["s"]:  # 演練用的資料庫副本（交易驗證演練、權限實測…）：稽核照寫在副本裡，但不推送、不進模擬收件匣
        return 0
    _ensure(store)
    at = time.strftime("%Y-%m-%d %H:%M:%S")
    wk = hashlib.sha256(str(who).encode("utf-8")).hexdigest()[:12]  # 只用來判斷「同一個人」，不是可回推的代號
    from . import accounts
    demo = accounts.mode(store) == "demo"
    chans = [("mock", "")] if demo else channels()  # 示範模式一律進模擬收件匣（任何人都能冒充別人，不能拿真的去處發訊息）
    if not chans:
        return 0
    why = ""
    if not test:
        with store.lock:
            same = store.db.execute(f"SELECT 1 FROM alert_out WHERE title=? AND who_key=? AND test=0 AND status!='{MERGED}' AND at>=? LIMIT 1",
                                    (title, wk, _ts(SAME_WINDOW_S))).fetchone()
            hour = store.db.execute(f"SELECT COUNT(DISTINCT audit_id) FROM alert_out WHERE test=0 AND status!='{MERGED}' AND at>=?", (_ts(3600),)).fetchone()[0]
            merged = store.db.execute(f"SELECT COUNT(DISTINCT audit_id) FROM alert_out WHERE title=? AND status='{MERGED}' AND at>=?", (title, _ts(3600))).fetchone()[0]
        why = "同一個人 10 分鐘內已推過同一種告警" if same else (f"全平台這一小時已推 {PER_HOUR} 則" if hour >= PER_HOUR else "")
        if not why and merged:
            summary += f"（這一小時另有 {merged} 則同類告警已合併、未逐則推送，見稽核紀錄）"
    body = json.dumps(message(title, audit_id, summary, at, test), ensure_ascii=False)
    status = MERGED if why else (MOCK if demo else PENDING)
    rows = [(at, title, audit_id, c, status, body, wk, int(bool(test)), why) for c, _ in chans]
    with store.lock:
        store.db.executemany("INSERT INTO alert_out(at,title,audit_id,channel,status,body,who_key,test,last_error) VALUES(?,?,?,?,?,?,?,?,?)", rows)
        store.db.commit()
    if status == MOCK:
        INBOX.appendleft(json.loads(body))
    if status == PENDING:
        _kick.set()
    return 0 if why else len(rows)


# ---------------------------------------------------------------- 送出

def _tls():
    """驗對方憑證的 TLS 設定；行內 CA 用 FP_ALERT_CA_FILE。"""
    return ssl.create_default_context(cafile=os.environ.get("FP_ALERT_CA_FILE") or None)


def _send_webhook(url, body, aid):
    if not _url_ok(url):
        raise ValueError("只送 https 網址")
    req = urllib.request.Request(url, data=body.encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json; charset=utf-8", "Idempotency-Key": f"finpulse-alert-{aid}",
                                          "User-Agent": "FinPulse-Alert"})
    tok = os.environ.get("FP_ALERT_WEBHOOK_TOKEN")
    if tok:
        req.add_header("Authorization", "Bearer " + tok)

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None  # 不跟轉址（權杖不會被帶到別的地方）
    op = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=_tls()))
    with op.open(req, timeout=5) as r:
        if r.status >= 300:
            raise RuntimeError(f"HTTP {r.status}")


def _send_mail(body):
    m = json.loads(body)
    host, _, port = os.environ["FP_ALERT_SMTP"].partition(":")
    msg = EmailMessage()
    msg["Subject"] = m["text"].split("\n")[0][:120]
    msg["From"] = os.environ.get("FP_ALERT_MAIL_FROM", "finpulse-alert@localhost")
    msg["To"] = ", ".join(x.strip() for x in os.environ["FP_ALERT_MAIL_TO"].split(",") if x.strip())
    msg.set_content(m["text"])
    with smtplib.SMTP(host, int(port or 25), timeout=5) as s:
        if os.environ.get("FP_ALERT_SMTP_TLS", "1") != "0":
            s.starttls(context=_tls())  # 不只加密，也驗郵件主機的憑證（沒帶 context 時 Python 不驗）
        s.send_message(msg)


def _deliver(row):
    ch = row["channel"]
    if ch.startswith("webhook:"):
        hooks = _webhooks()
        i = int(ch.split(":")[1])
        if i >= len(hooks):
            raise RuntimeError("這個去處已經從設定拿掉了")
        _send_webhook(hooks[i], row["body"], row["audit_id"])
    elif ch == "mail":
        if not (os.environ.get("FP_ALERT_SMTP") and os.environ.get("FP_ALERT_MAIL_TO")):
            raise RuntimeError("郵件設定已經拿掉了")
        _send_mail(row["body"])
    else:
        raise RuntimeError("不認得的去處")


def _err_text(e):
    if isinstance(e, smtplib.SMTPException):  # 要放在 OSError 前面（它是 OSError 的子類別）：連得上、但郵件主機拒絕或不支援 STARTTLS
        return "郵件主機拒絕（" + type(e).__name__ + "）"
    if isinstance(e, ssl.SSLError):
        return "憑證驗證不過（行內 CA 請設 FP_ALERT_CA_FILE）"
    if isinstance(e, urllib.error.HTTPError):
        return f"對方回 HTTP {e.code}"
    if isinstance(e, (urllib.error.URLError, socket.timeout, ConnectionError, OSError)):
        return "連不上或逾時"
    return str(e)[:80] or type(e).__name__


def send_due(store, now=None, audit_id=None):
    """送一輪：撿到期的待送（和卡在「送出中」超過 2 分鐘的），先搶單再送。回傳 (送出, 失敗) 筆數。
    audit_id：只送這一則（畫面上的「送測試告警」，不順手送別人排著的）。now 只給單元測試模擬時間用。"""
    _ensure(store)
    clock = (lambda: now) if now else time.time
    t0 = clock()
    extra, args = ("AND audit_id=?", (int(audit_id),)) if audit_id else ("", ())
    with store.lock:
        rows = store.db.execute(f"SELECT * FROM alert_out WHERE ((status='{PENDING}' AND next_at<=?) OR (status='{SENDING}' AND claimed_at<?)) {extra} ORDER BY id LIMIT 20",
                                (t0, t0 - 120) + args).fetchall()
    ok = bad = 0
    for r in rows:
        with store.lock:  # 搶單：多台共用資料庫時只有一台送
            cur = store.db.execute(f"UPDATE alert_out SET status='{SENDING}', claimed_at=? WHERE id=? AND status=? AND claimed_at=?",
                                   (clock(), r["id"], r["status"], r["claimed_at"]))  # 搶到的當下才記時間（前面幾筆可能各等了 5 秒）
            store.db.commit()
        if cur.rowcount != 1:
            continue
        try:
            _deliver(r)
        except Exception as e:  # noqa: BLE001 —— 任何送不出去都記原因、排下一次
            tries = r["tries"] + 1
            st = GAVE_UP if tries >= MAX_TRIES else PENDING
            with store.lock:
                store.db.execute("UPDATE alert_out SET status=?, tries=?, next_at=?, last_error=? WHERE id=?",
                                 (st, tries, clock() + 10 * 2 ** (tries - 1), _err_text(e), r["id"]))
                store.db.commit()
            bad += 1
            continue
        with store.lock:
            store.db.execute("UPDATE alert_out SET status=?, tries=tries+1, sent_at=?, last_error='' WHERE id=?",
                             (SENT, time.strftime("%Y-%m-%d %H:%M:%S"), r["id"]))
            store.db.commit()
        ok += 1
    return ok, bad


def _prune(store):
    _ensure(store)
    cut = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - KEEP_DAYS * 86400))
    with store.lock:
        store.db.execute(f"DELETE FROM alert_out WHERE at < ? AND status IN ('{SENT}','{MOCK}','{GAVE_UP}','{MERGED}')", (cut,))
        store.db.commit()


def start(store):
    """背景送出（伺服器啟動時呼叫一次）。"""
    if _started["on"]:
        return
    _started["on"] = True

    def loop():
        n = 0
        while True:
            _kick.wait(EVERY_S)
            _kick.clear()
            try:
                send_due(store)
                n += 1
                if n % 720 == 0:
                    _prune(store)
            except Exception:  # noqa: BLE001 —— 背景迴圈不能死；下一輪再試
                pass
    threading.Thread(target=loop, name="secalert", daemon=True).start()


def status(store, limit=15):
    """畫面與 /metrics 用：去處、各狀態筆數、最近幾筆送出紀錄（不含內容以外的個資；內容本來就不含）。"""
    _ensure(store)
    with store.lock:
        cnt = {r["status"]: r["n"] for r in store.db.execute("SELECT status, COUNT(*) n FROM alert_out GROUP BY status").fetchall()}
        rows = store.db.execute("SELECT id, at, title, audit_id, channel, status, tries, last_error, sent_at FROM alert_out ORDER BY id DESC LIMIT ?",
                                (limit,)).fetchall()
    names = dict(channels())
    from . import accounts
    return {"demo": accounts.mode(store) == "demo", "channels": [{"id": c, "what": w} for c, w in channels()], "configured": configured(),
            "counts": {k: cnt.get(k, 0) for k in (PENDING, SENDING, SENT, GAVE_UP, MOCK, MERGED)}, "same_window_min": SAME_WINDOW_S // 60, "per_hour": PER_HOUR,
            "recent": [dict(dict(r), channel_name=names.get(r["channel"], "模擬收件匣（不送出去）" if r["channel"] == "mock" else r["channel"])) for r in rows],
            "inbox": list(INBOX)[:5], "max_tries": MAX_TRIES}


def metrics(store):
    """/metrics 與告警規則用的數字（資料庫共用，多台一樣）。"""
    _ensure(store)
    now = time.time()
    since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - 1800))
    with store.lock:
        failed = store.db.execute(f"SELECT COUNT(*) FROM alert_out WHERE status='{GAVE_UP}'").fetchone()[0]
        failed_recent = store.db.execute(f"SELECT COUNT(*) FROM alert_out WHERE status='{GAVE_UP}' AND at>=?", (since,)).fetchone()[0]
        pend = store.db.execute(f"SELECT COUNT(*), MIN(at) FROM alert_out WHERE status IN ('{PENDING}','{SENDING}')").fetchone()
    oldest = 0
    if pend[1]:
        try:
            oldest = max(0, now - time.mktime(time.strptime(pend[1], "%Y-%m-%d %H:%M:%S")))
        except ValueError:
            oldest = 0
    return {"failed": failed, "failed_recent": failed_recent, "pending": pend[0], "oldest_s": oldest, "configured": configured()}
