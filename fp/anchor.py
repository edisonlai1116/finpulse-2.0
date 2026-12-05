"""稽核鏈的外部錨點（主線 7，審查 V11／T5）。

雜湊鏈抓得到「中間被改、被刪、被插入」，但抓不到「最後幾筆被整段刪掉」——剩下的鏈照樣接得起來；
沒有簽章金鑰時，拿到資料庫的人還能改完一筆後整條重算。業界的做法（憑證透明度的簽章樹頭、WORM 儲存、SIEM）
是定期把「鏈尾的序號＋指紋＋筆數」送到平台自己改不到的地方，之後拿外面那份回來對：
- 錨點記到第 500 筆、資料庫只剩 498 筆 → 鏈尾被刪；
- 第 500 筆還在但指紋不同 → 之前有紀錄被改過後整條重算；
- 第一筆的指紋不同 → 整條被換掉（示範重置會先送一個「重置」錨點說明）。

送到哪裡（環境變數 FP_AUDIT_ANCHOR，逗號分隔，可同時多個）：
- log          標準輸出一行 JSON（容器平台收進行內日誌平台；正式環境範本預設）
- file:/路徑   附加寫入檔案（請掛另一個磁碟，設成只能附加或 WORM）；平台讀得回來，驗證時自動比對
- https://…    POST 給 SIEM／日誌收集器（FP_AUDIT_ANCHOR_TOKEN 當 Bearer）
不論設不設，平台資料庫的 audit_anchors 也留一份給畫面看歷史——但同一個資料庫裡的錨點擋不住有資料庫權限的人，不算「外部」。

什麼時候送：有新紀錄後 MIN_GAP 秒內、沒有新紀錄也每小時一次（心跳，監控才分得出「沒事」和「送不出去」）、
啟動、關機、示範重置前。錨點本身用 FP_AUDIT_KEY 簽章。錨點只有序號、筆數、指紋與時間，不含稽核內容。

離線比對（稽核單位不用信任平台）：python tools/audit_anchor_check.py 資料庫檔 日誌平台匯出的錨點檔
"""
import copy
import hashlib
import hmac
import json
import os
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request

EVERY = 300        # 背景檢查間隔（秒）；FP_AUDIT_ANCHOR_EVERY 可改
MIN_GAP = 15       # 有新紀錄後最慢幾秒送出錨點（也是兩次錨點的最短間隔）
HEARTBEAT = 3600   # 沒有新紀錄時，多久送一次心跳
FULL_EVERY = 12    # 每幾次背景檢查從頭驗一次整條鏈（其餘只驗新增的部分）
TYPE = "finpulse.audit_anchor"
FIELDS = ("v", "at", "seq", "count", "head", "genesis", "event")

_lock = threading.Lock()
_evt = threading.Event()


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _key():
    return os.environ.get("FP_AUDIT_KEY", "")


def every(env=None):
    env = os.environ if env is None else env
    try:
        return max(30, min(3600, int(env.get("FP_AUDIT_ANCHOR_EVERY") or EVERY)))
    except ValueError:
        return EVERY


def _url_ok(v):
    u = urllib.parse.urlsplit(v)
    return bool(u.hostname) and (u.scheme == "https" or (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1")))


def sinks(env=None):
    """解析 FP_AUDIT_ANCHOR → [(種類, 目標)]。看不懂的項目放進 bad（畫面與上線檢查會列出來）。"""
    env = os.environ if env is None else env
    out, bad = [], []
    for raw in (env.get("FP_AUDIT_ANCHOR") or "").split(","):
        s = raw.strip()
        if not s:
            continue
        if s.lower() in ("log", "stdout"):
            out.append(("log", ""))
        elif s.lower().startswith("file:") and len(s) > 5 and "<" not in s:
            out.append(("file", s[5:]))
        elif s.lower().startswith(("http://", "https://")) and "<" not in s and _url_ok(s):
            out.append(("http", s))
        else:
            bad.append(s[:8] + "…")
    return out, bad


def describe(env=None):
    """白話列出送到哪裡（不顯示網址與完整路徑）。"""
    names = {"log": "行內日誌平台（標準輸出）", "file": "外部檔案", "http": "SIEM／日誌收集器（網址）"}
    out, _ = sinks(env)
    return [names[k] + (f"：…/{os.path.basename(t)}" if k == "file" else "") for k, t in out]


def external(env=None):
    return bool(sinks(env)[0])


def readable(env=None):
    """平台自己讀得回來的外部錨點（file）。log／SIEM 送出去就讀不回來，要靠稽核單位匯出後離線比對。"""
    return any(k == "file" for k, _ in sinks(env)[0])


# ---------------------------------------------------------------- 錨點本身

def _canon(a):
    return "|".join(str(a.get(k, "")) for k in FIELDS)


def sign(a, key=None):
    key = _key() if key is None else key
    return hmac.new(key.encode("utf-8"), _canon(a).encode("utf-8"), hashlib.sha256).hexdigest() if key else ""


def tail(store):
    """目前鏈的狀態：最後一筆的序號與指紋、總筆數、第一筆的指紋（分辨是不是同一條鏈）。"""
    with store.lock:
        last = store.db.execute("SELECT id, hash FROM audit ORDER BY id DESC LIMIT 1").fetchone()
        first = store.db.execute("SELECT hash FROM audit ORDER BY id LIMIT 1").fetchone()
        n = store.db.execute("SELECT COUNT(*) FROM audit").fetchone()[0]
    return {"seq": last["id"] if last else 0, "head": (last["hash"] if last else "") or "", "count": n,
            "genesis": (first["hash"] if first else "") or ""}


def _state(store):
    st = getattr(store, "_anchor", None)
    if st is None:
        st = {"sent": {}, "errors": 0, "last_emit": 0.0, "last_ext_ok": 0.0, "verified": None, "chain_ok": True,
              "problems": [], "checked_at": "", "alarmed": {}, "ticks": 0}
        store._anchor = st
    return st


def _send(kind, target, line):
    if kind == "log":
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
    elif kind == "file":
        d = os.path.dirname(os.path.abspath(target))
        if d and not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
        with open(target, "a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
    else:
        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        h = {"Content-Type": "application/json"}
        tok = os.environ.get("FP_AUDIT_ANCHOR_TOKEN", "")
        if tok:
            h["Authorization"] = "Bearer " + tok
        req = urllib.request.Request(target, data=line.encode("utf-8"), headers=h, method="POST")
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=5) as r:
            if r.status >= 300:
                raise OSError(f"HTTP {r.status}")


def emit(store, event="periodic", force=False, env=None):
    """送一個錨點。鏈尾沒變、也還沒到心跳時間就不送（force 例外）。回傳錨點或 None。"""
    st = _state(store)
    with _lock:
        t = tail(store)
        if not t["count"]:
            return None
        last = store.q("SELECT seq, head, at FROM audit_anchors ORDER BY id DESC LIMIT 1")
        same = bool(last) and last[0]["seq"] == t["seq"] and last[0]["head"] == t["head"]
        if same and not force and time.time() - st["last_emit"] < HEARTBEAT:
            return None
        a = {"type": TYPE, "v": 1, "at": _now(), "seq": t["seq"], "count": t["count"], "head": t["head"], "genesis": t["genesis"],
             "event": event, "host": socket.gethostname()[:63]}
        a["sig"] = sign(a)
        line = json.dumps(a, ensure_ascii=False, sort_keys=True)
        res = {}
        for kind, target in sinks(env)[0]:
            try:
                _send(kind, target, line)
                res[kind] = "ok"
                st["last_ext_ok"] = time.time()
            except Exception as e:  # noqa: BLE001  送不出去不能擋住平台；記下來給監控告警
                res[kind] = type(e).__name__
                st["errors"] += 1
            st["sent"][kind] = {"at": a["at"], "result": res[kind]}
        store.x("INSERT INTO audit_anchors(at, seq, count, head, genesis, event, sig, sinks) VALUES(?,?,?,?,?,?,?,?)",
                (a["at"], a["seq"], a["count"], a["head"], a["genesis"], event, a["sig"], json.dumps(res, ensure_ascii=False)))
        st["last_emit"] = time.time()
        return a


def before_reset(store):
    """示範重置（清空稽核）之前：送出舊鏈最後的狀態並標「重置」，背景檢查從新鏈重新開始。"""
    try:
        emit(store, "reset", force=True)
    except Exception as e:  # noqa: BLE001  送不出去也要能重置（錨點本身也記在資料庫）
        print(f"稽核錨點：重置前送出失敗 {type(e).__name__}", flush=True)
    st = _state(store)
    st["verified"], st["problems"], st["chain_ok"] = None, [], True


def nudge():
    """有新的稽核紀錄：讓背景執行緒在 MIN_GAP 秒內送錨點（不在寫稽核的當下做網路呼叫）。"""
    _evt.set()


# ---------------------------------------------------------------- 比對

def parse_line(line):
    """日誌平台匯出的一行（前面可能有時間、主機等前綴）→ 錨點 dict 或 None。"""
    i = line.find("{")
    if i < 0 or TYPE not in line:
        return None
    try:
        a = json.loads(line[i:])
    except ValueError:
        return None
    return a if isinstance(a, dict) and a.get("type") == TYPE else None


def load_file(path, limit_bytes=512 * 1024):
    """讀錨點檔最後一段（檔案只會越來越長，只看最近的）。"""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - limit_bytes))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    lines = data.splitlines()[1:] if size > limit_bytes else data.splitlines()
    return [a for a in (parse_line(x) for x in lines) if a]


def external_anchors(env=None):
    out = []
    for kind, target in sinks(env)[0]:
        if kind == "file":
            out += load_file(target)
    return out


def db_anchors(store, limit=500):
    rows = store.q("SELECT * FROM audit_anchors ORDER BY id DESC LIMIT ?", (limit,))
    return [dict(r, v=1, type=TYPE) for r in reversed(rows)]


def check_anchors(get_row, cur, anchors, count_upto=None, key=None):
    """拿錨點對目前的鏈。get_row(seq)→{id,hash}或None；cur＝tail()；count_upto(seq)→目前序號≤seq 的筆數。
    回傳 (problems, checked, explained)。problems 每筆 {at, seq, what}。"""
    key = _key() if key is None else key
    problems, checked, explained = [], 0, 0
    valid = lambda a: not key or (a.get("sig") and a.get("sig") == sign(a, key))  # noqa: E731  有金鑰時，沒簽章或簽章錯的錨點不採信
    resets = [a for a in anchors if a.get("event") == "reset" and valid(a)]  # 只有簽章正確的「重置」錨點能拿來解釋
    latest = {}
    for a in anchors:
        latest[a.get("genesis")] = a
    for a in anchors:
        checked += 1
        try:
            seq = int(a.get("seq") or 0)
        except (TypeError, ValueError):
            problems.append({"at": a.get("at", ""), "seq": 0, "what": "錨點格式不對"})
            continue
        if not valid(a):
            problems.append({"at": a.get("at", ""), "seq": seq, "what": "錨點沒有簽章或簽章對不上（錨點被偽造或改過，或簽章金鑰換過）"})
            continue
        if a.get("genesis") != cur["genesis"]:
            if any(r.get("genesis") == a.get("genesis") and int(r.get("seq") or 0) >= seq for r in resets):
                explained += 1  # 示範重置前的舊紀錄：重置前已經送過「重置」錨點
                continue
            problems.append({"at": a.get("at", ""), "seq": seq, "what": "整條紀錄被換掉：第一筆的指紋和錨點記的不同（而且沒有重置紀錄）"})
            continue
        r = get_row(seq)
        if r is None:
            if cur["seq"] < seq:
                problems.append({"at": a.get("at", ""), "seq": seq, "what": f"鏈尾被刪：錨點記到第 {seq} 筆，現在只到第 {cur['seq']} 筆"})
            else:
                problems.append({"at": a.get("at", ""), "seq": seq, "what": f"第 {seq} 筆不見了（錨點記過這一筆）"})
            continue
        if (r["hash"] or "") != a.get("head"):
            problems.append({"at": a.get("at", ""), "seq": seq, "what": f"第 {seq} 筆的指紋和錨點不同：之前有紀錄被改過後整條重算"})
            continue
        if count_upto and latest.get(a.get("genesis")) is a:
            n = count_upto(seq)
            if n != int(a.get("count") or 0):
                problems.append({"at": a.get("at", ""), "seq": seq, "what": f"到第 {seq} 筆為止應有 {a.get('count')} 筆，現在 {n} 筆（中間有紀錄被刪）"})
    seen, uniq = set(), []
    for p in problems:
        if p["what"] not in seen:
            seen.add(p["what"])
            uniq.append(p)
    return uniq[:20], checked, explained


def check(store, env=None):
    """拿資料庫裡的錨點＋外部檔案的錨點對目前的鏈。"""
    cur = tail(store)

    def get_row(seq):
        with store.lock:
            r = store.db.execute("SELECT id, hash FROM audit WHERE id=?", (seq,)).fetchone()
        return dict(r) if r else None

    def count_upto(seq):
        with store.lock:
            return store.db.execute("SELECT COUNT(*) FROM audit WHERE id<=?", (seq,)).fetchone()[0]
    dbp, dbn, dbx = check_anchors(get_row, cur, db_anchors(store), count_upto)
    ext = external_anchors(env)
    exp, exn, exx = check_anchors(get_row, cur, ext, count_upto)
    probs = exp + [p for p in dbp if p["what"] not in {x["what"] for x in exp}]
    return {"ok": not probs, "problems": probs[:20], "db_checked": dbn, "external_checked": exn, "explained": dbx + exx,
            "external_readable": any(k == "file" for k, _ in sinks(env)[0])}


def _verify_rows(rows, prev, digest):
    """一段連續的稽核紀錄：每筆都要接上一筆、指紋要對。回傳第一筆壞掉的序號或 None。"""
    for r in rows:
        if (r["prev"] or "") != (prev or ""):
            return r["id"], "與上一筆接不起來（中間有紀錄被刪除或插入）"
        if r["hash"] != digest(prev, r):
            return r["id"], "內容與指紋不符（這一筆被改過）"
        prev = r["hash"]
    return None


# ---------------------------------------------------------------- 背景檢查

def verify_chunked(store, batch=5000):
    """從頭驗整條鏈，每次讀 batch 筆、讀完放開資料庫鎖（50 萬筆時不會讓發問排隊兩秒）。回傳 (壞掉的(序號,原因) 或 None, (最後序號, 指紋))。"""
    seq, prev = 0, ""
    while True:
        with store.lock:
            rows = [dict(r) for r in store.db.execute("SELECT * FROM audit WHERE id > ? ORDER BY id LIMIT ?", (seq, batch)).fetchall()]
        if not rows:
            return None, (seq, prev)
        bad = _verify_rows(rows, prev, store._digest)
        if bad:
            return bad, (seq, prev)
        seq, prev = rows[-1]["id"], rows[-1]["hash"]


def tick(store, full=False, env=None):
    """背景檢查一次：送錨點（有變才送）、驗新增的部分、拿錨點對鏈尾。發現問題寫一筆資安告警（同一個問題一小時一次）。"""
    st = _state(store)
    st["ticks"] += 1
    problems = []
    if full or st["verified"] is None or st["ticks"] % FULL_EVERY == 0:
        bad, last = verify_chunked(store)
        if bad:
            problems.append({"at": _now(), "seq": bad[0], "what": f"第 {bad[0]} 筆：{bad[1]}"})
        else:
            st["verified"] = last
    else:
        seq, head = st["verified"]
        with store.lock:
            r0 = store.db.execute("SELECT hash FROM audit WHERE id=?", (seq,)).fetchone() if seq else None
            rows = [dict(r) for r in store.db.execute("SELECT * FROM audit WHERE id > ? ORDER BY id LIMIT 20000", (seq,)).fetchall()]
        if seq and (r0 is None or (r0["hash"] or "") != head):
            problems.append({"at": _now(), "seq": seq, "what": f"上次驗過的第 {seq} 筆不見了或被改過"})
        else:
            bad = _verify_rows(rows, head, store._digest)
            if bad:
                problems.append({"at": _now(), "seq": bad[0], "what": f"第 {bad[0]} 筆：{bad[1]}"})
            elif rows:
                st["verified"] = (rows[-1]["id"], rows[-1]["hash"])
    ck = check(store, env)
    seqs = {p["seq"] for p in ck["problems"]}
    problems = ck["problems"] + [p for p in problems if p["seq"] not in seqs]  # 同一筆以錨點的說法為準
    st["chain_ok"], st["problems"], st["checked_at"] = not problems, problems[:20], _now()
    for p in problems:
        if time.time() - st["alarmed"].get(p["what"], 0) > 3600:
            st["alarmed"][p["what"]] = time.time()
            from . import secalert
            secalert.raise_alert(store, "system", "稽核紀錄驗證失敗", f"第 {p['seq']} 筆", p["what"],
                                 summary=f"稽核紀錄第 {p['seq']} 筆驗證失敗：{p['what']}。可能有紀錄被刪除或竄改，請資安與稽核立即處理。")
    if not problems:
        emit(store, "periodic", env=env)
    return problems


def start(store):
    """啟動背景執行緒：啟動時送一次、有新紀錄 MIN_GAP 秒內送、每 EVERY 秒檢查一次。"""
    store.on_audit = nudge
    gap = every()

    def loop():
        try:
            if not tick(store, full=True):
                emit(store, "start", force=True)
        except Exception as e:  # noqa: BLE001
            print(f"稽核錨點：啟動檢查失敗 {type(e).__name__}", flush=True)
        nxt = time.time() + gap
        while True:
            _evt.wait(max(1.0, nxt - time.time()))
            if _evt.is_set():
                _evt.clear()
                time.sleep(MIN_GAP)  # 一連串寫入只送一次
            try:
                if time.time() >= nxt:
                    tick(store)
                    nxt = time.time() + gap
                elif _state(store)["chain_ok"]:  # 發現竄改後不再送新的錨點（不替竄改後的鏈背書），直到有人處理、重新檢查通過
                    emit(store, "periodic")
            except Exception as e:  # noqa: BLE001  背景檢查出錯不能讓執行緒死掉
                print(f"稽核錨點：檢查失敗 {type(e).__name__}", flush=True)
                time.sleep(5)
    threading.Thread(target=loop, name="audit-anchor", daemon=True).start()


def status(store, env=None):
    """畫面與 /metrics 用：送到哪裡、最近一次、背景檢查結果。"""
    st = _state(store)
    last = store.q("SELECT at, seq, count, head, event, sinks FROM audit_anchors ORDER BY id DESC LIMIT 1")
    n = store.q("SELECT COUNT(*) n FROM audit_anchors")[0]["n"]
    _, bad = sinks(env)
    return {"sinks": describe(env), "bad": bad, "external": external(env), "signed": bool(_key()), "every": every(env), "min_gap": MIN_GAP,
            "last": last[0] if last else None, "anchors": n, "sent": st["sent"], "errors": st["errors"],
            "last_ext_ok": st["last_ext_ok"], "readable": readable(env), "chain_ok": st["chain_ok"], "problems": st["problems"], "checked_at": st["checked_at"]}


# ---------------------------------------------------------------- 竄改演練（在副本上做，不動正式紀錄）

def drill(store, n=2000):
    """把最近 n 筆稽核紀錄複製到記憶體，各做一種竄改，比較「只靠雜湊鏈」和「加上外部錨點」抓不抓得到。"""
    with store.lock:
        rows = [dict(r) for r in store.db.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (n,)).fetchall()][::-1]
    digest = store._digest
    nid = (rows[-1]["id"] if rows else 0) + 1
    while len(rows) < 6:  # 紀錄太少時在副本補幾筆演練用的
        rows.append({"id": nid, "at": _now(), "who": "演練", "role": "", "action": "演練用紀錄", "target": "", "detail": ""})
        nid += 1
    prev0 = p = rows[0].get("prev") or ""
    for r in rows:  # 副本用現在的金鑰重新串一次：演練的結果只看竄改手法，不受正式紀錄現況影響
        r["prev"], r["hash"] = p, digest(p, r)
        p = r["hash"]
    key = _key()
    an = {"v": 1, "at": _now(), "seq": rows[-1]["id"], "count": len(rows), "head": rows[-1]["hash"], "genesis": rows[0]["hash"], "event": "periodic"}
    an["sig"] = sign(an, key)
    mid = len(rows) // 2

    def run(rs):
        bad = _verify_rows(rs, prev0, digest)
        by_id = {r["id"]: r for r in rs}
        cur = {"seq": rs[-1]["id"], "head": rs[-1]["hash"], "count": len(rs), "genesis": rs[0]["hash"]}
        probs, _, _ = check_anchors(lambda s: by_id.get(s), cur, [an], lambda s: sum(1 for r in rs if r["id"] <= s), key)
        return bad, probs

    def append_new(rs):  # 竄改之後照常有人操作，又寫了一筆新的
        p = rs[-1]["hash"]
        r = {"id": max(nid, rs[-1]["id"] + 1), "at": _now(), "who": "黃經理", "role": "業務主管", "action": "核准變更", "target": "#99", "detail": "", "prev": p}
        r["hash"] = digest(p, r)
        return rs + [r]

    def recompute(rs, start):  # 沒有金鑰的人只能用一般雜湊重算
        p = rs[start - 1]["hash"] if start else prev0
        for r in rs[start:]:
            r["prev"] = p
            r["hash"] = hashlib.sha256("\x1f".join([p or ""] + [str(r[k] or "") for k in ("at", "who", "role", "action", "target", "detail")]).encode("utf-8")).hexdigest()
            p = r["hash"]
        return rs

    cases = []

    def case(name, how, rs, ext_needed=False):
        bad, probs = run(rs)
        chain = f"抓到（第 {bad[0]} 筆：{bad[1]}）" if bad else "抓不到（剩下的鏈仍然接得起來）"
        if ext_needed and not external():
            anc = "抓不到：錨點只存在同一個資料庫，會被一起改掉（要設 FP_AUDIT_ANCHOR 送到外部）"
            caught = bool(bad)
        elif ext_needed and not readable():
            anc = "平台背景檢查抓不到（送到日誌平台／SIEM 的錨點平台讀不回來）；稽核單位匯出錨點、用 tools/audit_anchor_check.py 離線比對才抓得到"
            caught = bool(bad)
        else:
            anc = "抓到（" + probs[0]["what"] + "）" if probs else ("抓到（雜湊鏈已抓到）" if bad else "抓不到")
            caught = bool(bad or probs)
        cases.append({"name": name, "how": how, "chain": chain, "chain_ok": bool(bad), "anchor": anc, "caught": caught})

    rs = copy.deepcopy(rows)
    rs[mid]["detail"] = (rs[mid]["detail"] or "") + "（被改）"
    case("改一筆內容", f"把第 {rs[mid]['id']} 筆的內容改掉", rs)
    rs = copy.deepcopy(rows)
    gone = rs.pop(mid)
    case("刪中間一筆", f"刪掉第 {gone['id']} 筆", rs)
    rs = append_new(copy.deepcopy(rows)[:-2])
    case("刪最後兩筆，之後照常寫入", f"刪掉第 {rows[-2]['id']}、{rows[-1]['id']} 筆（例如剛做的核准），之後又有人操作寫了一筆", rs)
    rs = copy.deepcopy(rows)
    rs[mid]["detail"] = (rs[mid]["detail"] or "") + "（被改）"
    recompute(rs, mid)
    case("改一筆後整條重算", f"改第 {rs[mid]['id']} 筆，再用一般雜湊把後面的指紋全部重算" + ("（沒有金鑰）" if key else "（目前沒設金鑰，重算得出來）"), rs)
    rs = append_new(copy.deepcopy(rows)[:-2])
    case("刪最後兩筆，連資料庫裡的錨點一起改", "有資料庫權限的人把 audit_anchors 也改成刪除後的樣子", rs, ext_needed=True)
    return {"rows": len(rows), "signed": bool(key), "external": external(), "readable": readable(), "sinks": describe(), "cases": cases, "every": every(),
            "note": f"在記憶體副本上做（最近 {len(rows)} 筆），不動正式紀錄。錨點在有新紀錄後 {MIN_GAP} 秒內送出；"
                    "寫入後還沒送出錨點就被刪的，要靠行內日誌平台的存取紀錄對照。"}
