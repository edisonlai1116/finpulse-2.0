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
- 都沒設、而且是示範模式：送進「模擬收件匣」（只在這台伺服器記憶體、不送出去），示範時看得到值班人員會收到什麼。
"""
import json
import os
import smtplib
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from email.message import EmailMessage

DDL = """CREATE TABLE IF NOT EXISTS alert_out(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, title TEXT, audit_id INTEGER, channel TEXT,
  status TEXT, tries INTEGER DEFAULT 0, next_at REAL DEFAULT 0, claimed_at REAL DEFAULT 0, last_error TEXT DEFAULT '', sent_at TEXT DEFAULT '', body TEXT);
CREATE INDEX IF NOT EXISTS alert_out_status ON alert_out(status, next_at);"""

PENDING, SENDING, SENT, GAVE_UP, MOCK = "待送", "送出中", "已送", "送不出去", "模擬收件匣"
MAX_TRIES = 5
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
            "audit_seq": audit_id, "summary": summary, "test": bool(test), "host": socket.gethostname()[:40], "text": text}


def raise_alert(store, user, title, target="", detail="", summary="", test=False):
    """寫一筆資安告警（稽核動作「告警：title」）並排入推送。summary：要送出去的白話摘要，不能含客戶代號、員工姓名或客戶原話。
    test=True 是「送測試告警」：稽核動作改成「資安告警推送測試」，不算進資安告警次數。回傳稽核序號。"""
    action = ("資安告警推送測試：" if test else "告警：") + title
    aid = store.audit(user, action, target, detail)
    enqueue(store, title, aid, summary or title, test=test)
    return aid


def enqueue(store, title, audit_id, summary, test=False):
    if store is not _store["s"]:  # 演練用的資料庫副本（交易驗證演練、權限實測…）：稽核照寫在副本裡，但不推送、不進模擬收件匣
        return 0
    at = time.strftime("%Y-%m-%d %H:%M:%S")
    body = json.dumps(message(title, audit_id, summary, at, test), ensure_ascii=False)
    chans = channels()
    from . import accounts
    rows = []
    if chans:
        rows = [(at, title, audit_id, c, PENDING, body) for c, _ in chans]
    elif accounts.mode(store) == "demo":  # 示範：沒設去處 → 模擬收件匣（不送出去）
        rows = [(at, title, audit_id, "mock", MOCK, body)]
        INBOX.appendleft(json.loads(body))
    if not rows:
        return 0
    with store.lock:
        store.db.executemany("INSERT INTO alert_out(at,title,audit_id,channel,status,body) VALUES(?,?,?,?,?,?)", rows)
        store.db.commit()
    _kick.set()
    return len(rows)


# ---------------------------------------------------------------- 送出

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
    op = urllib.request.build_opener(_NoRedirect)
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
            s.starttls()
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
    if isinstance(e, urllib.error.HTTPError):
        return f"對方回 HTTP {e.code}"
    if isinstance(e, (urllib.error.URLError, socket.timeout, ConnectionError, OSError)):
        return "連不上或逾時"
    return str(e)[:80] or type(e).__name__


def send_due(store, now=None):
    """送一輪：撿到期的待送（和卡在「送出中」超過 2 分鐘的），先搶單再送。回傳 (送出, 失敗) 筆數。"""
    _ensure(store)
    now = now or time.time()
    with store.lock:
        rows = store.db.execute(f"SELECT * FROM alert_out WHERE (status='{PENDING}' AND next_at<=?) OR (status='{SENDING}' AND claimed_at<?) ORDER BY id LIMIT 20",
                                (now, now - 120)).fetchall()
    ok = bad = 0
    for r in rows:
        with store.lock:  # 搶單：多台共用資料庫時只有一台送
            cur = store.db.execute(f"UPDATE alert_out SET status='{SENDING}', claimed_at=? WHERE id=? AND status=? AND claimed_at=?",
                                   (now, r["id"], r["status"], r["claimed_at"]))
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
                                 (st, tries, now + 10 * 2 ** (tries - 1), _err_text(e), r["id"]))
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
        store.db.execute(f"DELETE FROM alert_out WHERE at < ? AND status IN ('{SENT}','{MOCK}','{GAVE_UP}')", (cut,))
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
            "counts": {k: cnt.get(k, 0) for k in (PENDING, SENDING, SENT, GAVE_UP, MOCK)},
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
