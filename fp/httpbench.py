"""HTTP 實測：真的另外開一個伺服器程序、真的建連線，量「網路層＋引擎」在 20／50／100 人同時使用時的表現，
並用幾種常見的占住連線手法打它，確認會被擋下而且服務不中斷（審查 R7）。

- 開在 127.0.0.1 的隨機連接埠、全新的暫存資料庫與知識庫資料夾，跑完就關掉刪除，不碰營運紀錄。
- 子程序拿掉所有 FP_ 開頭的環境變數（不帶存取密碼、模型金鑰、雲端設定），一律是規則模式。
- 產生負載的執行緒和伺服器在同一台機器上搶 CPU，數字偏保守；IT 要測正式環境用 tools/loadtest.py。

負載產生（http_load）也給 tools/loadtest.py 用，兩邊算法一致。
"""
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

QUESTIONS = ["這期卡費多少？", "上個月刷了多少？", "額度還剩多少？可以調高嗎？", "有沒有更適合我的卡？", "下週去東京，刷哪張卡最划算？",
             "幣倍卡機場貴賓室可以用幾次", "日本加碼要登錄嗎？", "點數可以換什麼？", "有機場接送嗎", "房貸利率現在多少"]
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LEVELS = (20, 50, 100)
BENCH_TIMEOUT = 3  # 子程序的連線逾時（正式預設 20 秒；測試用 3 秒才不用等太久）
BENCH_DEADLINE = 4  # 子程序的整個請求總時限（正式預設 30 秒）
COOLDOWN_S = 300  # 兩次實測至少隔幾秒（會吃這台機器的 CPU，不能被一直按）
LAST = {}
_LOCK = threading.Lock()


def http_load(base, users=10, seconds=20.0, key=None, token_secret=b"", customers=("C001", "C002", "C003"), seed=0, identity=None, signer=None):
    """users 個執行緒同時連續發問 seconds 秒。回傳每秒則數、P50／P95／P99、錯誤率與各狀態碼次數。"""
    base = base.rstrip("/")
    lat, errs, codes, lock = [], [], {}, threading.Lock()
    stop = time.perf_counter() + seconds

    def one(rnd):
        cid, q = rnd.choice(customers), rnd.choice(QUESTIONS)
        if key:
            who = ({"customer_token": signer(cid)} if signer else  # RS256：像行內 IdP 一樣用私鑰簽（正式模式只收這種）
                   {"customer_token": identity.sign(cid, ttl=300, secret=token_secret)} if token_secret and identity else {"customer_id": cid})
            url, body, h = base + "/v1/chat", dict(who, text=q, channel="cust"), {"Authorization": "Bearer " + key}
        else:
            url, body, h = base + "/api/chat", {"customer": cid, "text": q, "channel": "cust"}, {"X-User": "u_data", "X-FP-Request": "1"}
        h["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=h, method="POST")
        with urllib.request.urlopen(req, timeout=60) as r:
            r.read()
            return r.status

    def worker(i):
        rnd = random.Random(seed * 1000 + i)
        while time.perf_counter() < stop:
            t0 = time.perf_counter()
            try:
                code = one(rnd)
                with lock:
                    lat.append(time.perf_counter() - t0)
                    codes[code] = codes.get(code, 0) + 1
            except urllib.error.HTTPError as e:
                with lock:
                    errs.append(f"HTTP {e.code}")
                    codes[e.code] = codes.get(e.code, 0) + 1
            except Exception as e:
                with lock:
                    errs.append(type(e).__name__)
                    codes[type(e).__name__] = codes.get(type(e).__name__, 0) + 1

    t0 = time.perf_counter()
    ths = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(users)]
    for t in ths:
        t.start()
    for t in ths:
        t.join(seconds + 90)
    wall = time.perf_counter() - t0
    lat.sort()
    pick = lambda q: round(lat[min(len(lat) - 1, int(len(lat) * q))] * 1000) if lat else 0
    return {"target": base, "api": "/v1/chat" if key else "/api/chat", "users": users, "seconds": round(wall, 1), "ok": len(lat), "errors": len(errs),
            "error_rate_pct": round(len(errs) / max(1, len(lat) + len(errs)) * 100, 2), "rps": round(len(lat) / wall, 1) if wall else 0,
            "p50_ms": pick(0.5), "p95_ms": pick(0.95), "p99_ms": pick(0.99), "status_codes": {str(k): v for k, v in codes.items()}}


# ---------------------------------------------------------------- 占住連線的手法

def _raw(port, head, body=b"", wait=8.0, then_sleep=0.0):
    """送一段原始 HTTP，回傳（狀態碼或 None、花了幾秒、伺服器是否主動關閉）。"""
    t0 = time.perf_counter()
    s = socket.create_connection(("127.0.0.1", port), timeout=wait)
    try:
        s.sendall(head + body)
        if then_sleep:
            time.sleep(then_sleep)
        data = b""
        while True:
            try:
                chunk = s.recv(4096)
            except socket.timeout:
                return None, round(time.perf_counter() - t0, 1), False
            except OSError:
                return None, round(time.perf_counter() - t0, 1), True
            if not chunk:
                break
            data += chunk
        line = data.split(b"\r\n", 1)[0].split()
        return (int(line[1]) if len(line) > 1 and line[1].isdigit() else None), round(time.perf_counter() - t0, 1), True
    finally:
        s.close()


def _post_head(port, length, extra=b""):
    return (b"POST /api/chat HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nX-User: u_data\r\nContent-Type: application/json\r\nContent-Length: " % port) + length + b"\r\n" + extra + b"\r\n"


def _normal(port, user="u_data", with_headers=False):
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/chat", data=json.dumps({"customer": "C001", "text": "這期卡費多少？"}).encode(),
                                     headers={"X-User": user, "Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            return (r.status, r.headers) if with_headers else r.status
    except urllib.error.HTTPError as e:
        return (e.code, e.headers) if with_headers else e.code
    except Exception:
        return (None, {}) if with_headers else None


def flood_check(port, n=40, burst=None):
    """同一位使用者連續狂送 n 則對話：前面幾則（桶子容量）過、其餘回 429＋Retry-After；另一位使用者不受影響。"""
    codes, retry = {}, ""
    for _ in range(n):
        code, h = _normal(port, with_headers=True)
        codes[code] = codes.get(code, 0) + 1
        retry = retry or (h.get("Retry-After") if code == 429 else "")
    other = _normal(port, user="u_mgr")
    ok = codes.get(429, 0) > 0 and (burst is None or codes.get(200, 0) <= burst + 2) and bool(retry) and other == 200
    return {"what": "同一位使用者連續狂送對話", "how": f"同一身分、同一來源連送 {n} 則",
            "expect": "前面幾則照常回覆、之後回 429 並告知幾秒後再試；其他使用者照常",
            "got": f"{codes.get(200, 0)} 則回覆、{codes.get(429, 0)} 則 429（Retry-After {retry or '—'} 秒）；另一位使用者 {other or '失敗'}", "ok": ok,
            "note": "這是應用程式內每位使用者的上限（門檻在 settings/limits）；依來源 IP 的總量與連線數放在前端閘道或 WAF。"}


def abuse_checks(port, timeout=BENCH_TIMEOUT, max_conn=None, deadline=None):
    deadline = deadline or BENCH_DEADLINE
    rows = []

    def add(what, how, expect, got, ok, note=""):
        rows.append({"what": what, "how": how, "expect": expect, "got": got, "ok": bool(ok), "note": note})

    code, sec, _ = _raw(port, _post_head(port, b"-1"))
    add("內容長度是負數", "Content-Length: -1", "立刻拒絕（400）", f"{code or '沒有回應'}・{sec} 秒", code == 400 and sec < 2)
    code, sec, _ = _raw(port, _post_head(port, b"abc"))
    add("內容長度不是數字", "Content-Length: abc", "立刻拒絕（400）", f"{code or '沒有回應'}・{sec} 秒", code == 400 and sec < 2)
    code, sec, _ = _raw(port, _post_head(port, b"999999999999"))
    add("宣稱要送 1 TB", "Content-Length: 999999999999", "立刻拒絕（413）", f"{code or '沒有回應'}・{sec} 秒", code == 413 and sec < 2)
    deep = b"[" * 50000 + b"]" * 50000
    code, sec, _ = _raw(port, _post_head(port, str(len(deep)).encode()), deep)
    add("巢狀五萬層的 JSON", "[[[[…]]]]（100 KB）", "拒絕（400），連線不中斷", f"{code or '連線中斷'}・{sec} 秒", code == 400)

    # 宣告 1000 位元組只送 2 個就停：同時再發一個正常請求，確認不受影響；占住的連線要在逾時後被關掉
    holder = {}
    th = threading.Thread(target=lambda: holder.update(r=_raw(port, _post_head(port, b"1000"), b"{}", wait=timeout + 6)))
    th.start()
    time.sleep(0.3)
    normal = _normal(port)
    th.join(timeout + 8)
    code, sec, closed = holder.get("r", (None, 0, False))
    add("送一半就停（慢速攻擊）", "宣告 1000 位元組、只送 2 個", f"{timeout} 秒逾時關閉；同時間正常請求照常",
        f"{'已關閉' if closed else '仍占住'}・{sec} 秒；正常請求 {normal or '失敗'}", closed and sec <= timeout + 2 and normal == 200)

    # 每秒送一行標頭、永遠不送完：每次讀取都沒有逾時，要靠「整個請求的總時限」切斷
    t0 = time.perf_counter()
    closed = False
    try:
        sk = socket.create_connection(("127.0.0.1", port), timeout=deadline + 6)
        sk.sendall(b"POST /api/chat HTTP/1.1\r\nHost: x\r\n")
        for k in range(int(deadline) + 6):
            time.sleep(1)
            try:
                sk.sendall(b"X-Slow-%d: 1\r\n" % k)
            except OSError:
                closed = True
                break
            sk.setblocking(False)
            try:
                if sk.recv(16) == b"":
                    closed = True
                    break
            except BlockingIOError:
                pass
            except OSError:
                closed = True
                break
            sk.setblocking(True)
        sk.close()
    except OSError:
        closed = True
    sec = round(time.perf_counter() - t0, 1)
    add("慢慢送標頭（每秒一行）", "標頭永遠送不完", f"整個請求 {deadline:g} 秒內沒送完就切斷", f"{'已切斷' if closed else '仍占住'}・{sec} 秒", closed and sec <= deadline + 3)

    # 一次開很多條不送資料的連線：超過上限的立刻收到 503，逾時後釋放、服務恢復
    if max_conn:
        n = max_conn + 40
        socks, busy = [], 0
        for _ in range(n):
            try:
                socks.append(socket.create_connection(("127.0.0.1", port), timeout=5))
            except OSError:
                busy += 1
        time.sleep(0.5)
        for s in socks:
            s.setblocking(False)
            try:
                if s.recv(64).startswith(b"HTTP/1.1 503"):
                    busy += 1
            except (BlockingIOError, OSError):
                pass
        time.sleep(timeout + 1.5)
        for s in socks:
            s.close()
        time.sleep(0.3)
        after = _normal(port)
        add("一次開很多條閒置連線", f"{n} 條連線都不送資料", f"超過上限 {max_conn} 的立刻回 503（伺服器不被拖垮）；{timeout} 秒後釋放、服務恢復",
            f"{busy} 條收到 503；之後正常請求 {after or '失敗'}", busy >= 30 and after == 200,
            note="攻擊進行中，正常客戶也可能拿到「請稍後再試」。依來源限流要放在前端閘道或 WAF（每個 IP 的連線數與速率），應用程式本身只負責不被拖垮、能自動恢復。")
    return rows


# ---------------------------------------------------------------- 開子程序實測

def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _wait_up(port, proc, limit=40.0):
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < limit:
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.3)
    return False


def run(levels=LEVELS, seconds=5.0, max_conn=256, backlog=512, force=False):
    """另開一個伺服器程序實測。同一時間只跑一份。"""
    if not _LOCK.acquire(blocking=False):
        raise RuntimeError("已經有一份 HTTP 實測在跑，請稍候")
    wait = COOLDOWN_S - (time.time() - LAST.get("ts", 0))
    if wait > 0 and not force:
        _LOCK.release()
        raise RuntimeError(f"剛跑過 HTTP 實測，請 {int(wait // 60) + 1} 分鐘後再試（實測會占用這台機器的運算資源）")
    tmp = tempfile.mkdtemp(prefix="fp_httpbench_")
    proc = proc2 = None

    def spawn(name, **extra):
        port = _free_port()
        env = {k: v for k, v in os.environ.items() if not k.startswith("FP_") and k not in ("RENDER", "PORT")}
        env.update(FP_POP_N="2000", FP_AUTOLEARN="0", FP_FREE_LLM="0", FP_VAULT=os.path.join(tmp, name + "_vault"), FP_SOCKET_TIMEOUT=str(BENCH_TIMEOUT), FP_REQUEST_DEADLINE=str(BENCH_DEADLINE),
                   FP_MAX_CONN=str(max_conn), FP_BACKLOG=str(backlog), PYTHONIOENCODING="utf-8", **extra)
        p = subprocess.Popen([sys.executable, os.path.join(ROOT, "server.py"), "--db", os.path.join(tmp, name + ".db"), "--reset", "--host", "127.0.0.1", "--port", str(port)],
                             cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return port, p
    try:
        # 量容量的那一份關掉使用者層限流（負載程式全部用同一個身分，開著會全被擋）；限流另開一份、照正式預設檢查
        port, proc = spawn("bench", FP_RATE_LIMIT="0")
        port2, proc2 = spawn("limit")
        if not _wait_up(port, proc):
            raise RuntimeError("實測用的伺服器沒有啟動成功")
        base = f"http://127.0.0.1:{port}"
        http_load(base, users=4, seconds=1.0)  # 暖機：第一次會建知識索引
        rows = []
        for i, u in enumerate(levels):
            r = http_load(base, users=u, seconds=seconds, seed=i)
            rows.append({k: r[k] for k in ("users", "rps", "p50_ms", "p95_ms", "p99_ms", "ok", "errors", "error_rate_pct", "status_codes")})
        checks = abuse_checks(port, BENCH_TIMEOUT, max_conn, BENCH_DEADLINE)
        if _wait_up(port2, proc2):
            from . import ratelimit
            checks.append(flood_check(port2, 40, ratelimit.DEFAULTS["chat"]["burst"]))
        alive = _normal(port) == 200 and proc.poll() is None
        res = {"rows": rows, "checks": checks, "alive": alive, "at": time.strftime("%Y-%m-%d %H:%M:%S"), "seconds_each": seconds, "cores": os.cpu_count(),
               "settings": {"backlog": backlog, "max_conn": max_conn, "timeout_s": BENCH_TIMEOUT, "prod_timeout_s": 20, "deadline_s": BENCH_DEADLINE, "prod_deadline_s": 30, "body_mb": 6, "v1_body_kb": 64, "json_depth": 32},
               "python": sys.version.split()[0]}
        LAST["http"], LAST["ts"] = res, time.time()
        return res
    finally:
        for p in (proc, proc2):
            if p and p.poll() is None:
                p.terminate()
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()
        shutil.rmtree(tmp, ignore_errors=True)
        _LOCK.release()
