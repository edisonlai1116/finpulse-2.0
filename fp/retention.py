"""個資保存期限：到期的對話內容去識別化、其他紀錄刪除（審查 V10；IT 與法遵一定會問「客戶講的話留多久、到期怎麼清」）。

- 規則（RULES）寫在程式裡、天數寫在設定 settings/retention（走高風險變更單：縮短等於提早刪資料，不可復原）。
- 對話分兩段：先「去識別化」（問題、回覆原文、執行軌跡、對外代號、客戶代號清掉，留下時間、通路、情境、答得出來與否），
  成效報告與監控數字不受影響；再過更久才把整列刪掉（0＝不刪）。
- 保全（legal hold）：settings/legal_hold 列的客戶（訴訟、爭議、主管機關調閱）一律不動；審核中的對話等審完再處理。
- 執行：每天 run_hour 點後跑一次（背景執行緒）；每批最多 BATCH 列、批與批之間放開資料庫鎖，客戶發問不用排隊。
  多台共用一個資料庫時用 sysmeta 的鎖，同一時間只有一台在跑。
- 稽核紀錄、設定與版本不在這裡刪：稽核依行內稽核保存年限、鏈尾送外部（fp/anchor.py）；設定只增版本。
- 演練（drill）：把資料庫複製到記憶體、假設「今天是某一天」跑一次，比對成效報告的數字去識別化前後一樣。不動營運資料。
"""
import datetime
import json
import re
import sqlite3
import threading
import time

from .store import Store, now

BATCH = 500
LOCK_STALE_S = 3600
DEID_TEXT = "（已逾保存期限，內容已清除）"
DRILL_MAX_MB = 300  # 演練要把資料庫複製到記憶體；太大就請到測試環境演練

# key, 名稱, 內容, 資料表, 時間欄, 動作（deid＝去識別化、delete＝刪除）, 預設天數, 最少, 最多（0＝不刪，只有 conv_row 允許）
RULES = [
    ("conv_content", "對話內容", "客戶問的話、回覆原文、處理過程紀錄、客戶代號（與同意、分組紀錄的對話連結一併拿掉）", "conversations", "at", "deid", 180, 7, 3650),
    ("conv_row", "對話統計列", "去識別化後剩下的時間、通路、情境、答得出來與否、回覆時間（成效報告用）", "conversations", "at", "delete", 1825, 0, 7300),
    ("sessions", "多輪對話狀態", "追問與上一題的暫存", "sessions", "updated_at", "delete", 1, 1, 30),
    ("events", "回饋與事件", "👍👎、推薦曝光與點擊、模型規劃紀錄", "events", "at", "delete", 365, 30, 3650),
    ("nudges", "主動提醒紀錄", "送出或擋下的提醒、對象與原因", "nudges_sent", "at", "delete", 365, 30, 3650),
    ("gaps", "答不出來的問題、沒聽懂的說法", "給知識庫與詞庫補缺口用的原句（從同一句最後一次被問到起算；記的是最後一位問的客戶）", "kb_gaps,unmatched", "at", "delete", 180, 30, 3650),
    ("ab", "分批上線的分組與曝光", "哪位客戶看到哪一版、點了沒", "ab_log", "at", "delete", 365, 30, 3650),
    ("funnel", "推薦成效紀錄", "哪位客戶看到、點了、完成申辦或登錄哪則推薦", "reco_funnel", "at", "delete", 365, 30, 3650),
    ("prefs", "客戶偏好（跨對話記住）", "客戶說過不要再提醒哪類事（從最後一次設定或恢復起算；到期刪除後就會恢復提醒，天數要比行銷名單保存期限長）", "cust_prefs", "at", "delete", 1825, 365, 7300),
    ("consents", "客戶同意代辦紀錄", "同意的文字、時間、通路（代辦的證據）", "consents", "at", "delete", 1825, 365, 7300),
    ("shadow", "影子試跑紀錄", "新 Agent 不給客戶看的試答內容與人工評比（客戶原話在對話紀錄，不另存）", "shadow_runs", "at", "delete", 180, 7, 3650),
    ("consent_asks", "代辦確認畫面", "一次性同意代碼（只存雜湊）與顯示的文字", "consent_asks", "at", "delete", 7, 1, 90),
]
KEYS = [r[0] for r in RULES]
NOT_HERE = [("稽核紀錄", "依行內稽核保存年限；只增不改，鏈尾定期送外部（日誌平台／WORM），平台不刪。注意：裡面記著誰查看過哪位客戶的哪一則對話、處理知識缺口時的問題原句，這部分隨稽核年限保存"),
            ("設定、版本、變更單", "永久保存（可回到任一版、查得到誰核准）"),
            ("登入、嵌入頁、交接代碼等一次性憑證", "各自到期即清（只存雜湊）")]
HOLD_CUSTOMER_TABLES = ("conversations", "consents", "nudges_sent", "cust_prefs", "ab_log", "reco_funnel")  # 有客戶代號、保全名單要跳過的表

DEFAULT = {"id": "retention", "name": "資料保存期限", "enabled": True, "run_hour": 3, "days": {r[0]: r[6] for r in RULES},
           "note": "天數為示意值，正式上線前由法遵依行內個資保存規範核定"}

_running = threading.Lock()
_drilling = threading.Lock()
TZ_OFFSET_S = 8 * 3600  # 每天幾點執行一律用台北時間（主機時區常是 UTC）
EVENT_KEEP = ("value", "offer", "cta", "rule", "client", "used", "error", "ms", "tokens", "steps", "why", "arm", "exp")  # 事件去識別化後留下的欄位（都不是客戶講的話）


# ---------------------------------------------------------------- 設定

def policy(cfg):
    p = dict(DEFAULT, **((cfg.get("settings") or {}).get("retention") or {}))
    p["days"] = dict(DEFAULT["days"], **(p.get("days") or {}))
    return p


def hold(cfg):
    return [str(c) for c in (((cfg.get("settings") or {}).get("legal_hold") or {}).get("customers") or [])]


def check(body):
    """變更單送出時檢查 settings/retention；回傳錯誤訊息或空字串。"""
    if not isinstance(body.get("enabled", True), bool):
        return "「啟用」只能是 是／否"
    h = body.get("run_hour", 3)
    if not isinstance(h, int) or isinstance(h, bool) or not 0 <= h <= 23:
        return "「每天幾點執行」要是 0 到 23 的整數"
    d = body.get("days") or {}
    if not isinstance(d, dict):
        return "「保存天數」格式不對"
    for k in d:
        if k not in KEYS:
            return f"不認得的保存項目「{k}」"
    for key, name, _, _, _, _, dflt, lo, hi in RULES:
        v = d.get(key, dflt)
        if not isinstance(v, int) or isinstance(v, bool) or not (lo <= v <= hi or (key == "conv_row" and v == 0)):
            return f"「{name}」的保存天數要是 {lo} 到 {hi} 的整數" + ("（0＝不刪）" if key == "conv_row" else "")
    c, r = d.get("conv_content", DEFAULT["days"]["conv_content"]), d.get("conv_row", DEFAULT["days"]["conv_row"])
    if r and r < c:
        return "「對話統計列」要比「對話內容」留得久（先去識別化、之後才刪整列），或填 0＝不刪"
    return ""


def check_hold(body):
    cs = body.get("customers")
    if not isinstance(cs, list) or len(cs) > 5000:
        return "保全名單要是客戶代號清單（最多 5,000 位）"
    for c in cs:
        if not isinstance(c, str) or not re.fullmatch(r"[A-Za-z0-9_\-]{1,40}", c):
            return f"客戶代號「{str(c)[:20]}」格式不對（只能英數字、底線、連字號）"
    return ""


# ---------------------------------------------------------------- 到期的範圍

def _cutoff(today, days):
    d = datetime.date(*map(int, today.split("-"))) if today else datetime.date.today()
    try:
        return (d - datetime.timedelta(days=days)).strftime("%Y-%m-%d 00:00:00")
    except OverflowError:
        return "0000-00-00 00:00:00"  # 比任何紀錄都早：什麼都不到期


def _load_hold(store, held):
    """保全名單放進這條連線的暫存表，用子查詢比對（不用一位一個參數：舊版 SQLite 最多 999 個參數）。"""
    with store.lock:
        store.db.execute("CREATE TEMP TABLE IF NOT EXISTS ret_hold(c TEXT PRIMARY KEY)")
        store.db.execute("DELETE FROM temp.ret_hold")
        store.db.executemany("INSERT OR IGNORE INTO temp.ret_hold(c) VALUES(?)", [(c,) for c in held])
        store.db.commit()


def _hold_sql(held, table):
    if not held:
        return "", ()
    if table in HOLD_CUSTOMER_TABLES:
        return " AND customer_id NOT IN (SELECT c FROM temp.ret_hold)", ()
    if table in ("events", "shadow_runs"):  # 事件、影子試跑沒有客戶代號：從對話對回去
        return " AND (conv_id IS NULL OR conv_id NOT IN (SELECT id FROM conversations WHERE customer_id IN (SELECT c FROM temp.ret_hold)))", ()
    return "", ()


def _pick(store, key, table, col, cut, held, limit):
    """這一批要處理的列（主鍵或唯一鍵）。"""
    hs, ha = _hold_sql(held, table)
    if key == "conv_content":
        return [r["id"] for r in store.q(f"SELECT id FROM conversations INDEXED BY conv_live WHERE purged=0 AND at < ? AND COALESCE(review_status,'')<>'待審'{hs} ORDER BY at LIMIT ?", (cut,) + ha + (limit,))]
    if key == "conv_row":
        return [r["id"] for r in store.q(f"SELECT id FROM conversations INDEXED BY conv_at WHERE at < ? AND purged=1{hs} ORDER BY at LIMIT ?", (cut,) + ha + (limit,))]
    if table == "sessions":
        return [r["id"] for r in store.q("SELECT id FROM sessions WHERE updated_at < ? LIMIT ?", (cut, limit))]
    if table in ("kb_gaps", "unmatched"):
        k = "question" if table == "kb_gaps" else "term"
        return [r[k] for r in store.q(f"SELECT {k} FROM {table} WHERE at < ? LIMIT ?", (cut, limit))]
    pk = "rowid" if table == "cust_prefs" else "id"  # 偏好表以（客戶、項目）為主鍵，沒有流水號
    return [r["id"] for r in store.q(f"SELECT {pk} AS id FROM {table} WHERE {col} < ?{hs} ORDER BY {col} LIMIT ?", (cut,) + ha + (limit,))]


def _count(store, key, table, col, cut, held):
    hs, ha = _hold_sql(held, table)
    if key == "conv_content":
        return store.q(f"SELECT COUNT(*) n, MIN(at) m FROM conversations INDEXED BY conv_live WHERE purged=0 AND at < ? AND COALESCE(review_status,'')<>'待審'{hs}", (cut,) + ha)[0]
    if key == "conv_row":
        return store.q(f"SELECT COUNT(*) n, MIN(at) m FROM conversations INDEXED BY conv_at WHERE at < ? AND purged=1{hs}", (cut,) + ha)[0]
    return store.q(f"SELECT COUNT(*) n, MIN({col}) m FROM {table} WHERE {col} < ?{hs}", (cut,) + ha)[0]


def _apply(store, key, table, ids):
    """處理一批（呼叫端已拿著 store.lock）。"""
    db = store.db
    marks = ",".join("?" * len(ids))
    if key == "conv_content":
        db.execute(f"UPDATE conversations SET text=?, reply='[]', customer_id='', review_note='', purged=1 WHERE id IN ({marks})", (DEID_TEXT,) + tuple(ids))
        db.execute(f"DELETE FROM traces WHERE conv_id IN ({marks})", ids)
        db.execute(f"DELETE FROM conv_refs WHERE conv_id IN ({marks})", ids)
        db.execute(f"DELETE FROM ab_conv WHERE conv_id IN ({marks})", ids)
        # 留著的紀錄不能再用對話編號對回客戶：同意紀錄、分組紀錄拿掉對話連結；事件只留不是客戶原話的欄位（例如範圍外問題的原句要清掉）
        db.execute(f"UPDATE consents SET conv_id=NULL WHERE conv_id IN ({marks})", ids)
        db.execute(f"UPDATE ab_log SET conv_id=NULL WHERE conv_id IN ({marks})", ids)
        db.execute(f"UPDATE reco_funnel SET conv_id=NULL WHERE conv_id IN ({marks})", ids)
        db.execute(f"UPDATE shadow_runs SET sh_reply=?, conv_id=NULL WHERE conv_id IN ({marks})", (DEID_TEXT,) + tuple(ids))  # 影子試答的回覆也是對這位客戶講的話
        for e in db.execute(f"SELECT id, data FROM events WHERE conv_id IN ({marks})", ids).fetchall():
            try:
                d = json.loads(e[1] or "{}")
            except ValueError:
                d = {}
            keep = {k: v for k, v in d.items() if k in EVENT_KEEP and (not isinstance(v, str) or len(v) <= 40)} if isinstance(d, dict) else {}
            if keep != d:
                db.execute("UPDATE events SET data=? WHERE id=?", (json.dumps(keep, ensure_ascii=False), e[0]))
    elif key == "conv_row":
        db.execute(f"DELETE FROM conversations WHERE id IN ({marks})", ids)
        db.execute(f"DELETE FROM traces WHERE conv_id IN ({marks})", ids)
        db.execute(f"DELETE FROM events WHERE conv_id IN ({marks})", ids)
    elif table == "kb_gaps":
        db.execute(f"DELETE FROM kb_gaps WHERE question IN ({marks})", ids)
    elif table == "unmatched":
        db.execute(f"DELETE FROM unmatched WHERE term IN ({marks})", ids)
    else:
        db.execute(f"DELETE FROM {table} WHERE {'rowid' if table == 'cust_prefs' else 'id'} IN ({marks})", ids)


def _rules(p):
    for key, name, what, tables, col, action, *_ in RULES:
        for t in tables.split(","):
            yield key, name, what, t, col, action, p["days"][key]


def preview(store, cfg, today=None):
    """每一項：保存多久、到期怎麼處理、（今天或假設的那天）有幾筆到期、最舊的是哪一天。只數、不動資料。"""
    p, held = policy(cfg), hold(cfg)
    _load_hold(store, held)
    out = {}
    for key, name, what, t, col, action, days in _rules(p):
        o = out.setdefault(key, {"key": key, "name": name, "what": what, "action": action, "days": days, "due": 0, "oldest": "", "tables": []})
        o["tables"].append(t)
        if key == "conv_row" and not days:
            continue
        cut = _cutoff(today, days)
        o["cutoff"] = cut[:10]
        r = _count(store, key, t, col, cut, held)
        o["due"] += r["n"]
        if r["m"] and (not o["oldest"] or r["m"] < o["oldest"]):
            o["oldest"] = r["m"][:10]
    c = out["conv_content"]
    cut = _cutoff(today, p["days"]["conv_content"])
    c["waiting_review"] = store.q("SELECT COUNT(*) n FROM conversations INDEXED BY conv_live WHERE purged=0 AND at < ? AND review_status='待審'", (cut,))[0]["n"]
    c["held"] = store.q("SELECT COUNT(*) n FROM conversations INDEXED BY conv_live WHERE purged=0 AND at < ? AND customer_id IN (SELECT c FROM temp.ret_hold)", (cut,))[0]["n"] if held else 0
    c["done"] = store.q("SELECT COUNT(*) n FROM conversations WHERE purged=1")[0]["n"]
    return [out[k] for k in KEYS]


# ---------------------------------------------------------------- 執行

def _meta(store, k, default=None):
    r = store.q("SELECT v FROM sysmeta WHERE k=?", (k,))
    try:
        return json.loads(r[0]["v"]) if r else default
    except ValueError:
        return default


def _lock(store, who):
    """多台共用資料庫時只讓一台跑：sysmeta 寫一筆鎖（帶這次的代號），超過一小時沒更新就當作那台掛了。
    搶過期的鎖用「UPDATE … WHERE v=剛剛讀到的舊值」：兩台同時搶只有一台改得到。回傳這次的代號，沒搶到回空字串。"""
    import uuid
    me = uuid.uuid4().hex
    t = time.time()
    v = json.dumps({"ts": t, "who": str(who)[:40], "id": me})
    with store.lock:
        cur = store.db.execute("INSERT OR IGNORE INTO sysmeta(k, v) VALUES('retention_lock', ?)", (v,))
        if cur.rowcount == 0:
            raw = (store.q("SELECT v FROM sysmeta WHERE k='retention_lock'") or [{"v": "{}"}])[0]["v"]
            try:
                old = json.loads(raw or "{}")
            except ValueError:
                old = {}
            if t - float(old.get("ts") or 0) < LOCK_STALE_S or \
                    store.db.execute("UPDATE sysmeta SET v=? WHERE k='retention_lock' AND v=?", (v, raw)).rowcount != 1:
                store.db.commit()
                return ""
        store.db.commit()
    return me


def _touch(store, me):
    """跑批時更新鎖的時間（量很大、跑超過一小時也不會被別台當成掛了）。"""
    with store.lock:
        row = store.q("SELECT v FROM sysmeta WHERE k='retention_lock'")
        try:
            cur = json.loads(row[0]["v"]) if row else {}
        except ValueError:
            cur = {}
        if cur.get("id") == me:
            store.db.execute("UPDATE sysmeta SET v=? WHERE k='retention_lock'", (json.dumps(dict(cur, ts=time.time())),))
            store.db.commit()


def _unlock(store, me):
    """只放自己的鎖。"""
    with store.lock:
        row = store.q("SELECT v FROM sysmeta WHERE k='retention_lock'")
        try:
            cur = json.loads(row[0]["v"]) if row else {}
        except ValueError:
            cur = {}
        if cur.get("id") == me:
            store.db.execute("DELETE FROM sysmeta WHERE k='retention_lock'")
            store.db.commit()


def run(store, cfg, by="排程", today=None, audit=True, record=True):
    """把到期的資料處理掉。回傳 {"ok", "counts": {key: n}, "ms", ...}；另一台正在跑就回 {"ok": False, "busy": True}。"""
    if not _running.acquire(blocking=False):
        return {"ok": False, "busy": True}
    try:
        me = _lock(store, by if isinstance(by, str) else "人員")
        if not me:
            return {"ok": False, "busy": True}
        try:
            return _run(store, cfg, by, today, audit, record, me)
        finally:
            _unlock(store, me)
    finally:
        _running.release()


def _run(store, cfg, by, today, audit, record, me=""):
    p, held = policy(cfg), hold(cfg)
    _load_hold(store, held)
    t0 = time.perf_counter()
    last_touch = time.time()
    counts, err = {k: 0 for k in KEYS}, ""
    try:
        for key, name, what, t, col, action, days in _rules(p):
            if key == "conv_row" and not days:
                continue
            cut = _cutoff(today, days)
            while True:
                ids = _pick(store, key, t, col, cut, held, BATCH)
                if not ids:
                    break
                with store.lock:
                    try:
                        _apply(store, key, t, ids)
                        store.db.commit()
                    except Exception:
                        store.db.rollback()
                        raise
                counts[key] += len(ids)
                if me and time.time() - last_touch > 60:
                    _touch(store, me)
                    last_touch = time.time()
                time.sleep(0.005)  # 批與批之間放開鎖一小段時間，讓排隊的客戶發問先過
        with store.lock:  # 先回後補的背景回答：平常新增時順便清 5 分鐘前的；沒有新請求時由這裡清掉一小時前的
            store.db.execute("DELETE FROM pending_replies WHERE at < ?", (time.time() - 3600,))
            store.db.commit()
            if store.path != ":memory:" and sum(counts.values()):
                store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # 日誌檔裡改之前的舊頁一起清掉
    except sqlite3.Error as e:
        err = type(e).__name__
    ms = round((time.perf_counter() - t0) * 1000)
    res = {"ok": not err, "counts": counts, "ms": ms, "at": now(), "ts": time.time(), "by": by if isinstance(by, str) else (by or {}).get("name", ""),
           "today": today or datetime.date.today().isoformat(), "error": err,
           "deid": counts["conv_content"], "deleted": sum(v for k, v in counts.items() if k != "conv_content")}
    if record:
        tot = _meta(store, "retention_total", {}) or {}
        tot = {"deid": int(tot.get("deid", 0)) + res["deid"], "deleted": int(tot.get("deleted", 0)) + res["deleted"]}
        with store.lock:
            store.db.execute("INSERT OR REPLACE INTO sysmeta(k, v) VALUES('retention_last', ?)", (json.dumps(res, ensure_ascii=False),))
            if res["ok"]:
                store.db.execute("INSERT OR REPLACE INTO sysmeta(k, v) VALUES('retention_ok', ?)", (json.dumps({"ts": res["ts"], "at": res["at"]}),))
            store.db.execute("INSERT OR REPLACE INTO sysmeta(k, v) VALUES('retention_total', ?)", (json.dumps(tot),))
            store.db.commit()
    if audit and (by != "排程" or res["deid"] or res["deleted"] or err):  # 排程跑了但沒有到期的不寫稽核（每天一筆空的只是雜訊；上次執行時間另外記）
        names = {r[0]: r[1] for r in RULES}
        detail = "、".join(f"{names[k]} {v:,} 筆" for k, v in counts.items() if v) or "沒有到期的資料"
        store.audit(by, "保存期限到期處理", "排程" if by == "排程" else "手動",
                    f"去識別化 {res['deid']:,}、刪除 {res['deleted']:,}（{detail}）；{ms:,} 毫秒" + (f"；中斷：{err}" if err else ""))
    return res


def status(store, cfg):
    p = policy(cfg)
    last = _meta(store, "retention_last") or {}
    ok = _meta(store, "retention_ok") or {}
    tot = _meta(store, "retention_total") or {}
    return {"enabled": bool(p.get("enabled")), "run_hour": p.get("run_hour", 3), "last": last, "last_ok_ts": float(ok.get("ts") or 0),
            "last_ok_at": ok.get("at", ""), "total": {"deid": int(tot.get("deid", 0)), "deleted": int(tot.get("deleted", 0))},
            "held": len(hold(cfg)), "note": p.get("note", "")}


def due_now(store, cfg, t=None):
    """排程：啟用中、已過每天的執行時間、今天還沒成功跑過。"""
    p = policy(cfg)
    if not p.get("enabled"):
        return False
    tw = lambda x: time.gmtime(x + TZ_OFFSET_S)  # 台北時間
    lt = tw(t or time.time())
    if lt.tm_hour < int(p.get("run_hour", 3)):
        return False
    ok = _meta(store, "retention_ok") or {}
    return time.strftime("%Y-%m-%d", tw(float(ok.get("ts") or 0))) != time.strftime("%Y-%m-%d", lt)


_thread = {"on": False}


def start(store, every_s=600, first_s=60):
    """背景排程：每 every_s 秒看一次要不要跑。啟動後 first_s 秒先看一次（重新部署後不用等到明天）。"""
    if _thread["on"]:
        return
    _thread["on"] = True

    def loop():
        time.sleep(first_s)
        while True:
            try:
                cfg = store.snapshot()
                if due_now(store, cfg):
                    run(store, cfg, "排程")
            except Exception:  # noqa: BLE001  排程不能因為一次錯誤就停掉
                pass
            time.sleep(every_s)
    threading.Thread(target=loop, daemon=True, name="retention").start()


# ---------------------------------------------------------------- 演練（副本）

def drill(store, cfg, today):
    """把資料庫複製到記憶體、假設今天是 today 跑一次：處理了多少、花多久、成效報告的數字前後一不一樣、到期的原文還剩幾則。
    同一時間只跑一個（每次要一份資料庫大小的記憶體）；回 None＝有人正在演練。"""
    if store.path != ":memory:":
        import os
        size = sum(os.path.getsize(f) for f in (store.path, store.path + "-wal") if os.path.isfile(f))
        if size > DRILL_MAX_MB * 1024 * 1024:
            raise ValueError(f"資料庫超過 {DRILL_MAX_MB} MB，請在測試環境演練")
    if not _drilling.acquire(blocking=False):
        return None
    try:
        cp = Store(":memory:")
        try:
            with store.lock:
                store.db.backup(cp.db, pages=0)
            cp._snap = None
            before = preview(cp, cfg, today)
            rb = _numbers(cp, cfg)
            t0 = time.perf_counter()
            res = _run(cp, cfg, "演練", today, audit=False, record=False)
            ms = round((time.perf_counter() - t0) * 1000)
            ra = _numbers(cp, cfg)
            cut = _cutoff(today, policy(cfg)["days"]["conv_content"])
            _load_hold(cp, hold(cfg))
            hs = " AND customer_id NOT IN (SELECT c FROM temp.ret_hold)" if hold(cfg) else ""
            left = cp.q(f"SELECT COUNT(*) n FROM conversations WHERE at < ? AND COALESCE(review_status,'')<>'待審' AND (text<>? OR customer_id<>''){hs}", (cut, DEID_TEXT))[0]["n"]
            traces_left = cp.q("SELECT COUNT(*) n FROM traces t JOIN conversations c ON c.id=t.conv_id WHERE c.purged=1")[0]["n"]
            links_left = cp.q("SELECT (SELECT COUNT(*) FROM consents x JOIN conversations c ON c.id=x.conv_id WHERE c.purged=1)"
                              " + (SELECT COUNT(*) FROM ab_log x JOIN conversations c ON c.id=x.conv_id WHERE c.purged=1) n")[0]["n"]
            same_keys = ("n", "answer_rate", "handoff_rate", "fcr", "p95_latency_ms", "by_skill", "by_channel")
            return {"today": today, "before": before, "counts": res["counts"], "ms": ms, "error": res["error"],
                    "report_before": rb, "report_after": ra, "left": left, "traces_left": traces_left, "links_left": links_left,
                    "same": all(rb.get(k) == ra.get(k) for k in same_keys) if res["counts"]["conv_row"] == 0 else None}
        finally:
            cp.close()
    finally:
        _drilling.release()


def _numbers(s, cfg):
    """去識別化前後要一樣的數字：直接用成效報告（fp/report.py）算——對話數、回答率、轉真人率、一次解決率、回覆時間、各情境與各通路。"""
    from . import report
    try:
        r = report.build(s, cfg)
    except sqlite3.Error:  # 少了對外 API 用量表等（單元測試的空資料庫）：補表再算
        from . import apigw
        apigw.attach(s)
        r = report.build(s, cfg)
    v = r.get("values") or {}
    avg = s.q("SELECT COALESCE(AVG(latency_ms),0) a FROM conversations")[0]["a"]
    return {"n": r.get("n", 0), "answer_rate": v.get("answer_rate"), "handoff_rate": v.get("handoff_rate"), "fcr": v.get("fcr"),
            "p95_latency_ms": v.get("p95_latency_ms"), "satisfaction": v.get("satisfaction"), "avg_ms": round(avg or 0),
            "by_skill": r.get("by_skill"), "by_channel": r.get("by_channel")}
