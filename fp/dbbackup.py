"""正式資料庫的備份與還原演練（審查 V10；IT 一定問「機器壞了、資料庫毀了，怎麼救回來？要多久？會掉多少？」）。

和 fp/backup.py 不同：那個只給雲端示範站，把同仁的測試對話存到 GitHub；這裡是整個資料庫（設定、對話、稽核、同意紀錄）。

- 線上備份：另開一條唯讀連線、用 SQLite 備份 API 一次複製完（WAL 模式下讀不擋寫，備份時客戶照常發問）；備份檔改回一般模式（不帶 -wal）；
  先寫到暫存檔、做完整性檢查、算指紋，才改名成正式檔名，旁邊放一份說明檔（.json：時間、大小、指紋、各表筆數、稽核鏈尾）。
- 排程：設 FP_DB_BACKUP_DIR 才開；每天台北時間 FP_DB_BACKUP_HOUR 點（預設 2 點，在保存期限清理之前）備份一次，
  只留最近 FP_DB_BACKUP_KEEP 份（預設 7；備份檔的保存不能比個資保存期限長，否則還原會把清掉的個資帶回來）。
  多台共用一個資料庫時用 sysmeta 的鎖，一天只備份一次。
- 還原演練：把備份檔讀進記憶體，檢查指紋、完整性、稽核鏈能不能從頭驗到尾、各表筆數和說明檔一致，
  再用還原出來的資料試答一題——全部過了才算「這份備份救得回來」，並量出要花多久（RTO 的依據）。
- 真正還原（換掉正式資料庫）只能在伺服器停機時用指令做：python tools/db_backup.py restore 備份檔 --to 新路徑（不覆蓋既有檔案）。
- 備份檔含個資：目錄要放在加密的磁碟、權限只給程式帳號（建立時設 0600）。
"""
import glob
import hashlib
import json
import os
import pathlib
import sqlite3
import threading
import time

TZ_OFFSET_S = 8 * 3600
PREFIX = "finpulse-"
COUNT_TABLES = ("docs", "versions", "changes", "audit", "conversations", "traces", "events", "consents", "nudges_sent")
STATE = {"last": None, "drill": None, "running": False}
_lock = threading.Lock()
DRILL_MAX_MB = 300  # 畫面演練要把備份讀進記憶體；更大的請在主機上用指令做（tools/db_backup.py verify）


def _ro_uri(path, immutable=False):
    """唯讀開檔的 URI：路徑轉成標準 file:// 網址（Windows 磁碟代號、空白、# 都不會出錯）。
    immutable＝備份檔不會再變：不建 -shm／-wal，備份目錄唯讀也打得開。"""
    return pathlib.Path(os.path.abspath(path)).as_uri() + "?mode=ro" + ("&immutable=1" if immutable else "")


def config(env=None):
    env = os.environ if env is None else env
    d = (env.get("FP_DB_BACKUP_DIR") or "").strip()

    def num(k, dflt, lo, hi):
        try:
            return max(lo, min(hi, int(env.get(k) or dflt)))
        except ValueError:
            return dflt
    return {"dir": d, "on": bool(d), "keep": num("FP_DB_BACKUP_KEEP", 7, 1, 90), "hour": num("FP_DB_BACKUP_HOUR", 2, 0, 23)}


def _sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _counts(db):
    out = {}
    for t in COUNT_TABLES:
        try:
            out[t] = db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        except sqlite3.Error:
            out[t] = None
    return out


def _audit_head(db):
    try:
        r = db.execute("SELECT id, hash FROM audit ORDER BY id DESC LIMIT 1").fetchone()
        return {"seq": r[0], "hash": r[1]} if r else {"seq": 0, "hash": ""}
    except sqlite3.Error:
        return {"seq": 0, "hash": ""}


def backup(store, dest_dir, version=""):
    """線上備份到 dest_dir。回傳說明檔內容（含 path、ms、ok）。"""
    os.makedirs(dest_dir, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(time.time() + TZ_OFFSET_S))
    final = os.path.join(dest_dir, f"{PREFIX}{stamp}.db")
    n = 1
    while os.path.exists(final):  # 同一秒按兩次：不要互相覆蓋
        n += 1
        final = os.path.join(dest_dir, f"{PREFIX}{stamp}-{n}.db")
    tmp = final + ".part"
    t0 = time.perf_counter()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # 含個資：只給程式帳號讀寫
    os.close(fd)
    dst = sqlite3.connect(tmp)
    try:
        if store.path == ":memory:":
            with store.lock:
                store.db.backup(dst)
        else:
            # 另開一條唯讀連線、一次複製完：WAL 模式下讀不擋寫，客戶照常發問；
            # 不分段——分段時別的連線一寫入就要從頭來，寫入不斷時永遠做不完（獨立審查實測）
            src = sqlite3.connect(_ro_uri(store.path), uri=True, timeout=30)
            try:
                src.backup(dst)
            finally:
                src.close()
        dst.execute("PRAGMA journal_mode=DELETE")  # 備份檔自己不帶 WAL：之後唯讀打開不會在備份目錄留下 -wal／-shm
        ok = dst.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        counts, head = _counts(dst), _audit_head(dst)
    finally:
        dst.close()
    ms = round((time.perf_counter() - t0) * 1000)
    if not ok:
        os.remove(tmp)
        raise RuntimeError("備份檔完整性檢查沒過")
    os.replace(tmp, final)
    man = {"kind": "finpulse-db-backup", "format": 1, "version": version, "at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + TZ_OFFSET_S)),
           "file": os.path.basename(final), "size": os.path.getsize(final), "sha256": _sha(final), "integrity": "ok",
           "counts": counts, "audit_head": head, "ms": ms}
    with open(final[:-3] + ".json", "w", encoding="utf-8") as f:
        json.dump(man, f, ensure_ascii=False, indent=1)
    os.chmod(final[:-3] + ".json", 0o600)
    return dict(man, path=final, ok=True)


def listing(dest_dir):
    out = []
    for p in sorted(glob.glob(os.path.join(dest_dir, PREFIX + "*.db"))):
        man = {}
        try:
            with open(p[:-3] + ".json", encoding="utf-8") as f:
                man = json.load(f)
        except (OSError, ValueError):
            pass
        out.append({"file": os.path.basename(p), "path": p, "size": os.path.getsize(p), "at": man.get("at", ""), "has_manifest": bool(man)})
    return out


def prune(dest_dir, keep):
    """只留最近 keep 份（檔名有時間，照名字排序）。只刪本平台產生的備份檔與它的說明檔。"""
    items = listing(dest_dir)
    gone = []
    for it in items[:-keep] if keep and len(items) > keep else []:
        for p in (it["path"], it["path"][:-3] + ".json"):
            try:
                os.remove(p)
            except OSError:
                pass
        gone.append(it["file"])
    return gone


def verify(path, cfg=None, try_answer=True):
    """還原演練：讀進記憶體逐項檢查。回傳 {ok, steps: [{what, ok, detail, ms}], rto_ms}。不動備份檔與正式資料庫。"""
    from .store import Store
    steps, t_all = [], time.perf_counter()

    def step(what, fn):
        t = time.perf_counter()
        try:
            ok, detail = fn()
        except Exception as e:  # noqa: BLE001  演練要把每一步的結果都列出來
            ok, detail = False, f"出錯：{type(e).__name__}"
        steps.append({"what": what, "ok": bool(ok), "detail": detail, "ms": round((time.perf_counter() - t) * 1000)})
        return ok

    man = {}
    mp = path[:-3] + ".json" if path.endswith(".db") else path + ".json"
    if os.path.isfile(mp):
        with open(mp, encoding="utf-8") as f:
            man = json.load(f)
    step("備份檔指紋和說明檔一致（檔案沒有被換掉或損壞）",
         lambda: ((lambda ok: (ok, "一致" if ok else "不一致：檔案被改過或損壞，不能拿來還原"))(_sha(path) == man.get("sha256"))) if man else (False, "沒有說明檔，無法比對指紋"))
    mem = Store(":memory:")
    try:
        def load():
            src = sqlite3.connect(_ro_uri(path, immutable=True), uri=True)
            try:
                src.backup(mem.db)
            finally:
                src.close()
            mem._snap = None
            return True, f"{os.path.getsize(path) / 1048576:.1f} MB 讀進記憶體"
        if not step("讀得進來", load):
            return {"ok": False, "steps": steps, "rto_ms": round((time.perf_counter() - t_all) * 1000), "manifest": man}
        step("資料庫完整性檢查（PRAGMA integrity_check）", lambda: (mem.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "ok"))

        def chain():
            v = mem.audit_verify()
            return v["ok"] and (not man or v["head"] == (man.get("audit_head") or {}).get("hash", v["head"])), \
                f"{v['count']:,} 筆從頭驗到尾" + ("、鏈尾和備份當時一致" if man else "") if v["ok"] else f"第 {v['broken_at']} 筆：{v['reason']}"
        step("稽核紀錄的指紋鏈完整", chain)

        def counts():
            c = _counts(mem.db)
            want = man.get("counts") or {}
            bad = [t for t in want if want[t] != c.get(t)]
            return not bad, ("各表筆數和備份當時一致（" + "、".join(f"{t} {c[t]:,}" for t in ("docs", "conversations", "audit", "consents") if c.get(t) is not None) + "）") if not bad else "筆數不一致：" + "、".join(bad)
        if man:
            step("各表筆數和備份當時一致", counts)

        def answer():
            from . import connectors, runtime
            snap = mem.snapshot()
            demo = list(snap.get("mock_customers") or {})
            if not demo:
                return True, "沒有示範客戶，跳過"
            r = runtime.turn(mem, demo[0], "刷哪張卡回饋最高", channel="cust", log=False, bank=connectors.MockBank(snap))
            return bool(r["meta"].get("ok") and r["reply"].get("blocks")), "還原出來的設定可以照常回答（用模擬客戶試答一題）"
        if try_answer:
            step("還原後能接客（試答一題）", answer)
    finally:
        mem.close()
    ok = all(s["ok"] for s in steps)
    return {"ok": ok, "steps": steps, "rto_ms": round((time.perf_counter() - t_all) * 1000), "manifest": man, "file": os.path.basename(path)}


def drill(store, version="", dest_dir=None):
    """畫面上的「備份並做還原演練」：有設備份目錄就備份到那裡；沒有就備份到暫存資料夾，演練完刪掉。"""
    import tempfile
    if store.path != ":memory:":
        size = sum(os.path.getsize(f) for f in (store.path, store.path + "-wal") if os.path.isfile(f))
        if size > DRILL_MAX_MB * 1048576:
            raise ValueError(f"資料庫超過 {DRILL_MAX_MB} MB：請在主機上用 python tools/db_backup.py backup／verify 做")
    if not _lock.acquire(blocking=False):
        return None
    try:
        tmpdir = None
        d = dest_dir or config()["dir"]
        if not d:
            tmpdir = tempfile.mkdtemp(prefix="fp-dbbk-")
            d = tmpdir
        try:
            b = backup(store, d, version)
            v = verify(b["path"])
            res = {"at": b["at"], "size": b["size"], "backup_ms": b["ms"], "verify": v, "kept": bool(not tmpdir), "file": b["file"],
                   "where": "暫存（演練完已刪除）" if tmpdir else "備份目錄"}
            if not tmpdir:
                res["pruned"] = len(prune(d, config()["keep"]))  # 演練產生的也算一份：一樣只留最近幾份
                STATE["last"] = {"at": b["at"], "ts": time.time(), "ok_ts": time.time(), "file": b["file"], "size": b["size"], "ms": b["ms"], "ok": True}
            STATE["drill"] = dict(res, ts=time.time())
            return res
        finally:
            if tmpdir:
                for p in glob.glob(os.path.join(tmpdir, "*")):
                    os.remove(p)
                os.rmdir(tmpdir)
    finally:
        _lock.release()


def status(store=None):
    c = config()
    last = STATE.get("last")
    if store is not None:
        try:
            r = store.q("SELECT v FROM sysmeta WHERE k='db_backup_last'")
            if r:
                last = json.loads(r[0]["v"])
        except (sqlite3.Error, ValueError):
            pass
    files = listing(c["dir"]) if c["on"] and os.path.isdir(c["dir"]) else []
    return {"on": c["on"], "keep": c["keep"], "hour": c["hour"], "last": last, "drill": STATE.get("drill"), "files": len(files),
            "newest": files[-1]["at"] if files else "", "wal": _wal(store) if store is not None else ""}


def _wal(store):
    try:
        return store.q("PRAGMA journal_mode")[0]["journal_mode"]
    except (sqlite3.Error, IndexError, KeyError):
        return ""


def due_now(store, c, t=None):
    if not c["on"]:
        return False
    lt = time.gmtime((t or time.time()) + TZ_OFFSET_S)
    if lt.tm_hour < c["hour"]:
        return False
    r = store.q("SELECT v FROM sysmeta WHERE k='db_backup_last'")
    try:
        last = json.loads(r[0]["v"]) if r else {}
    except ValueError:
        last = {}
    if last.get("claim") and (t or time.time()) - float(last.get("ts") or 0) > 7200:
        return True  # 搶到之後兩小時還沒寫結果：那台中途掛了，今天再試
    return time.strftime("%Y-%m-%d", time.gmtime(float(last.get("ts") or 0) + TZ_OFFSET_S)) != time.strftime("%Y-%m-%d", lt)


def run_scheduled(store, version=""):
    """排程那一次：多台時先搶資料庫裡的鎖（比對舊值），一天只有一台備份。"""
    c = config()
    if not due_now(store, c):
        return None
    with store.lock:
        raw = (store.q("SELECT v FROM sysmeta WHERE k='db_backup_last'") or [{"v": None}])[0]["v"]
        try:
            prev_ok = float((json.loads(raw) if raw else {}).get("ok_ts") or 0)
        except ValueError:
            prev_ok = 0.0
        claim = json.dumps({"ts": time.time(), "claim": True, "ok_ts": prev_ok})  # 帶著上次成功時間：備份中途掛掉時監控不會變成 0
        if raw is None:
            cur = store.db.execute("INSERT OR IGNORE INTO sysmeta(k, v) VALUES('db_backup_last', ?)", (claim,))
        else:
            cur = store.db.execute("UPDATE sysmeta SET v=? WHERE k='db_backup_last' AND v=?", (claim, raw))
        store.db.commit()
        if cur.rowcount != 1:
            return None
    try:
        b = backup(store, c["dir"], version)
        gone = prune(c["dir"], c["keep"])
        rec = {"at": b["at"], "ts": time.time(), "ok_ts": time.time(), "file": b["file"], "size": b["size"], "ms": b["ms"], "ok": True, "pruned": len(gone)}
        store.audit("排程", "資料庫備份", b["file"], f"{b['size'] / 1048576:.1f} MB、{b['ms']:,} 毫秒、完整性 ok；只留最近 {c['keep']} 份（刪掉 {len(gone)} 份舊的）")
    except Exception as e:  # noqa: BLE001
        prev = json.loads(raw) if raw else {}
        rec = {"at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + TZ_OFFSET_S)), "ts": time.time(), "ok_ts": float(prev.get("ok_ts") or 0), "ok": False, "error": type(e).__name__}  # 今天不再重試（明天再來），告警看 ok_ts
        store.audit("排程", "資料庫備份失敗", "", type(e).__name__)
    store.x("INSERT OR REPLACE INTO sysmeta(k, v) VALUES('db_backup_last', ?)", (json.dumps(rec, ensure_ascii=False),))
    STATE["last"] = rec
    return rec


_thread = {"on": False}


def start(store, version="", every_s=600, first_s=45):
    if _thread["on"] or not config()["on"]:
        return False
    _thread["on"] = True

    def loop():
        time.sleep(first_s)
        while True:
            try:
                run_scheduled(store, version)
            except Exception:  # noqa: BLE001
                pass
            time.sleep(every_s)
    threading.Thread(target=loop, daemon=True, name="db-backup").start()
    return True


def last_ok_ts(store):
    try:
        r = store.q("SELECT v FROM sysmeta WHERE k='db_backup_last'")
        v = json.loads(r[0]["v"]) if r else {}
        return float(v.get("ok_ts") or 0)
    except (sqlite3.Error, ValueError, IndexError):
        return 0.0

