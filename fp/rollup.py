"""監控預先彙總（審查 V9）：總覽、即時看板、合規舉證要的數字，不再每次把整張對話表讀一遍。

做法和 Prometheus／OpenTelemetry 的計數器一樣：
- 每個數字是一個「累計計數器」（rollup 表的一列：名稱 → 數值），只增不減；
- 回覆時間用「分桶直方圖」，P95 從桶子內插（和 Prometheus histogram_quantile 同一個算法），不再排序全部對話；
- 每次有人來看時，只處理「上次之後的新對話與新事件」（水位線 @c、@e），一批最多 BATCH 則、批與批之間放開資料庫鎖，
  大量補算時客戶發問不會被卡住。

會變動的欄位（是否模擬、審核狀態）不進計數器，改用索引即時數（conv_sim、conv_review）。
一則對話「寫完」的判斷：執行軌跡已經寫入（runtime 最後才寫），或已經超過 SETTLE_S 秒（寫到一半出錯的那則不會永遠卡住水位線）。

計數器是由對話紀錄導出的，不是另一份資料：清空對話（--reset）、還原備份、改了計算方式（VERSION）時整份重算。
"""
import json
import re
import sqlite3
import threading
import time

from . import live

VERSION = 3  # 計數器的定義改了就加一（3：多 Agent 交接次數、沿用脈絡），下次讀的時候整份重算
BATCH = 5000
READ_BATCHES = 2  # 有人來看（總覽、看板輪詢、/metrics）時最多當場補幾批；更多的交給背景補，畫面先顯示「補算中」
SETTLE_S = 120
# 回覆時間的桶子上緣（毫秒）。規則模式多在 5–100 毫秒、接模型在 1–10 秒；最後一桶是「更久」
# 驗收門檻（5 秒）附近切細，P95 估得準；畫面一律標「約」
BUCKETS = (5, 10, 15, 20, 30, 40, 50, 75, 100, 150, 200, 300, 400, 500, 750, 1000, 1500, 2000, 2500, 3000, 3500, 4000, 4500, 5000,
           5250, 5500, 6000, 6500, 7000, 8000, 9000, 10000, 12500, 15000, 20000, 30000, 45000, 60000, 90000, 120000)


HANDOFF = re.compile(r'"from_id": "([A-Za-z0-9_\-]+)".*?"to_id": "([A-Za-z0-9_\-]+)"')


def _bucket(ms):
    for b in BUCKETS:
        if ms <= b:
            return str(b)
    return "inf"


def _settled_before():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - SETTLE_S))


def _add(acc, k, v=1):
    if v:
        acc[k] = acc.get(k, 0) + v


def _conv(acc, c, excluded):
    _add(acc, "c.n")
    _add(acc, "c.ok", c["ok"])
    _add(acc, "c.ho", c["handoff"])
    _add(acc, "c.tok", c["tokens"] or 0)
    _add(acc, "c.cost", c["cost"] or 0)
    _add(acc, "c.lat", c["latency_ms"] or 0)
    _add(acc, "h." + _bucket(c["latency_ms"] or 0))
    _add(acc, "c.tr", c["has_t"])
    _add(acc, "c.excl", excluded)
    skills = [s for s in (c["skills"] or "").split("、") if s]
    if not skills:
        _add(acc, "c.fb")
    for s in skills:
        _add(acc, "s.n." + s)
        _add(acc, "s.ok." + s, c["ok"])
    for a in filter(None, (c["agents"] or "").split("、")):
        _add(acc, "a." + a)
    ah = HANDOFF.search(c["ah"] or "")
    if ah:  # 多 Agent 交接（主線 8）：同一段對話換了 Agent 接手，記「從哪個交給哪個」（Agent 代號是設定裡的，數量固定）
        _add(acc, "c.ah")
        _add(acc, f"ah.{ah.group(1)}>{ah.group(2)}")
    _add(acc, "c.carry", c["carry"])
    _add(acc, "ch." + (c["channel"] or ""))
    raw = c["guards"] or "[]"
    try:
        guards = json.loads(raw)
    except ValueError:
        guards = []
    for g in guards:
        _add(acc, "g." + str(g).split(" → ")[0][:22])
    if raw != "[]":
        _add(acc, "c.guarded")
        if any(k in raw for k in live.BLOCK):
            _add(acc, "c.blocked")
    if not c["ok"]:  # 沒答的拆開看（與 live.board 原本的分類相同）
        if "回覆含禁用詞" in raw:
            kind = "badout"
        elif live.CORE_DOWN in raw:
            kind = "core"
        elif "先提醒、轉真人" in raw:
            kind = "fraud"
        elif any(k in raw for k in live.BLOCK):
            kind = "blocked"
        elif "有對不到的詞" in (c["review_reason"] or ""):
            kind = "unknown"
        else:
            kind = "nokb"
        _add(acc, "m." + kind)


def _event(acc, e):
    try:
        d = json.loads(e["data"] or "{}")
    except ValueError:
        d = {}
    if not isinstance(d, dict):
        d = {}
    t = e["type"]
    if t == "reco_shown" and d.get("offer"):
        _add(acc, "e.shown." + str(d["offer"]))
    elif t == "cta_click" and d.get("offer"):
        _add(acc, "e.click." + str(d["offer"]))
    elif t == "feedback":
        _add(acc, "e.up", d.get("value") == "up")
        _add(acc, "e.down", d.get("value") == "down")
    elif t == "out_of_scope":
        _add(acc, "e.oos")


def _load(store):
    return {r["k"]: r["v"] for r in store.q("SELECT k, v FROM rollup")}


def _save(store, acc, mark, old, new):
    """加進計數器並推進水位線，同一個交易裡做完。水位線不是 old 了（另一個執行緒或另一台已經算過這一批）就整批不加——
    多台共用一個資料庫時也不會重複計算（比對後再寫，compare-and-set）。"""
    with store.lock:
        db = store.db
        if db.in_transaction:
            db.commit()
        db.execute("BEGIN IMMEDIATE")  # 先拿寫入鎖再比對：另一個程序（多台共用資料庫）不能在比對與寫入之間插進來（獨立審查）
        try:
            cur = db.execute("SELECT v FROM rollup WHERE k=?", (mark,)).fetchone()
            if int(cur["v"] if cur else 0) != old:
                db.rollback()
                return False
            for k, v in acc.items():
                db.execute("INSERT OR IGNORE INTO rollup(k, v) VALUES(?, 0)", (k,))
                db.execute("UPDATE rollup SET v = v + ? WHERE k=?", (v, k))
            db.execute("INSERT OR REPLACE INTO rollup(k, v) VALUES(?, ?)", (mark, new))
            db.commit()
            return True
        except Exception:
            db.rollback()
            raise


def invalidate(store):
    """丟掉全部計數器，下次讀的時候從頭算（清空對話、還原備份後呼叫）。"""
    store.x("DELETE FROM rollup")


_checked = {}  # id(store) -> 上次核對「計數器則數＝資料表則數」的時間
CHECK_EVERY_S = 60


def _deleted(store, marks):
    """有對話被刪掉了嗎（保存期限到期刪除、手動清理）：每分鐘最多核對一次，用索引數，不讀整張表。"""
    t = time.time()
    if t - _checked.get(id(store), 0) < CHECK_EVERY_S or not marks.get("@c"):
        return False
    _checked[id(store)] = t
    have = store.q("SELECT COUNT(*) n FROM conversations INDEXED BY conv_sim WHERE id <= ?", (int(marks["@c"]),))[0]["n"]
    # 不相等就重算：少了＝有對話被刪；多了＝還原備份補回舊對話時剛好和背景補算撞在一起（審查：原本只抓「少了」，多了會永遠少算）
    return have != marks.get("c.n", 0)


def refresh(store, max_batches=None):
    """把水位線之後、已經寫完的新對話與新事件加進計數器。回傳這次處理了幾則對話。"""
    marks = _load(store)
    top = store.q("SELECT COALESCE(MAX(id), 0) m FROM conversations")[0]["m"]
    if marks.get("@v") != VERSION or top < marks.get("@c", 0) or _deleted(store, marks):  # 改了計算方式、對話被清掉或刪掉：整份重算
        invalidate(store)
        marks = {}
        store.x("INSERT OR REPLACE INTO rollup(k, v) VALUES('@v', ?)", (VERSION,))
    done, batches = 0, 0
    wm = int(marks.get("@c", 0))
    while wm < top and (max_batches is None or batches < max_batches):
        rows = store.q("SELECT c.id, c.at, c.skills, c.agents, c.channel, c.ok, c.handoff, c.latency_ms, c.tokens, c.cost, c.guards, c.review_reason,"
                       " t.conv_id IS NOT NULL AS has_t, COALESCE(instr(t.spans, '\"excluded\": [{'), 0) > 0 AS excl,"
                       " CASE WHEN instr(t.spans, '\"agent_handoff\": {\"from\"') > 0 THEN substr(t.spans, instr(t.spans, '\"agent_handoff\": {\"from\"'), 1200) ELSE '' END AS ah,"
                       " COALESCE(instr(t.spans, '\"carried\": {\"'), 0) > 0 AS carry"
                       " FROM conversations c LEFT JOIN traces t ON t.conv_id = c.id WHERE c.id > ? ORDER BY c.id LIMIT ?", (wm, BATCH))
        if not rows:
            break
        acc, old, last = {}, _settled_before(), wm
        for c in rows:
            if not c["has_t"] and (c["at"] or "") > old:  # 還在寫（軌跡還沒進來）：停在這裡，下次再算
                break
            _conv(acc, c, c["excl"])
            last = c["id"]
        if last == wm:
            break
        if not _save(store, acc, "@c", wm, last):  # 別人已經算過：從最新的水位線接著算（這批也算進上限，不然輪詢會一直陪背景重做）
            wm = int(_load(store).get("@c", 0))
            batches += 1
            continue
        done += sum(1 for c in rows if c["id"] <= last)
        wm, batches = last, batches + 1
        if last != rows[-1]["id"]:
            break
    ewm = int(marks.get("@e", 0))
    while True:
        evs = store.q("SELECT id, type, data FROM events WHERE id > ? ORDER BY id LIMIT ?", (ewm, BATCH))
        if not evs:
            break
        acc = {}
        for e in evs:
            _event(acc, e)
        if not _save(store, acc, "@e", ewm, evs[-1]["id"]):
            ewm = int(_load(store).get("@e", 0))
            continue
        ewm = evs[-1]["id"]
        if len(evs) < BATCH:
            break
    return done


_bg = {}
_bg_lock = threading.Lock()


def _catch_up(store):
    """背景補算（一次一批、批與批之間放開鎖）：升級、還原備份、改了計算方式後有幾十萬則要重算時，
    不讓來看總覽的那個請求自己算完（舊做法要等好幾秒，期間輪詢一直疊上來）。同一個資料庫連線只跑一條。"""
    key = id(store)
    with _bg_lock:
        if key in _bg:
            return
        _bg[key] = True

    def run():
        locked = 0
        try:
            while True:
                try:
                    refresh(store, max_batches=1)
                    locked = 0
                except sqlite3.OperationalError as e:
                    if ("locked" not in str(e) and "busy" not in str(e)) or locked >= 40:  # 只有「別台拿著寫入鎖」才等；唯讀、磁碟錯誤不會自己好
                        raise
                    locked += 1
                    time.sleep(min(5.0, 0.25 * 2 ** min(locked, 4)))
                    continue
                if backlog(store) <= BATCH and _load(store).get("@v") == VERSION:
                    break
                time.sleep(0.05)  # 讓客戶的發問插隊
        except Exception as e:  # noqa: BLE001 —— 資料庫被關掉（例如容量實測的副本）就停；下次有人來看會再啟動
            if not getattr(store, "closed", False) and "closed" not in str(e):
                print(f"監控計數器背景補算停止：{type(e).__name__}（下次有人看總覽會再試）", flush=True)
        finally:
            with _bg_lock:
                _bg.pop(key, None)
    threading.Thread(target=run, name="rollup-catchup", daemon=True).start()


def backlog(store):
    """水位線之後還有幾則還沒進計數器（主鍵範圍數，很快）。最後幾則可能只是還在寫，不算落後。"""
    wm = int(_load(store).get("@c", 0))
    return store.q("SELECT COUNT(*) n FROM conversations WHERE id > ?", (wm,))[0]["n"]


def busy(store):
    return id(store) in _bg


def wait(store, timeout=120):
    """等背景補算做完（容量實測、單元測試用）。回傳是否做完（逾時回 False）。"""
    t = time.time() + timeout
    while busy(store) and time.time() < t:
        time.sleep(0.05)
    return not busy(store)


def warm(store):
    """伺服器啟動時呼叫：落後很多就先在背景補，第一位來看總覽的人不用等。"""
    try:
        if backlog(store) > BATCH or _load(store).get("@v") != VERSION:  # 改了計算方式（VERSION）時水位線還在，也要整份重算
            _catch_up(store)
    except sqlite3.OperationalError:
        pass


def read(store):
    """先補算新的（最多 READ_BATCHES 批），再回傳全部計數器（dict）。落後太多時其餘交給背景補，
    回傳的 catching_up 告訴畫面「補算中」（數字會再增加）。另外即時數：模擬幾則、待審幾則（會變動，用索引數）。"""
    try:
        if not busy(store):  # 背景正在補：直接回目前的數字（不陪背景重做，審查實測會把客戶發問拖慢到 1 秒）
            refresh(store, max_batches=READ_BATCHES)
    except sqlite3.OperationalError:  # 另一台正拿著寫入鎖（多台共用資料庫）：這次先回目前的數字，下次再補
        pass
    r = _load(store)
    left = store.q("SELECT COUNT(*) n FROM conversations WHERE id > ?", (int(r.get("@c", 0)),))[0]["n"]
    if left > BATCH:
        _catch_up(store)
        r["catching_up"] = {"left": left, "done": get(r, "c.n")}
    r["sim"] = store.q("SELECT COUNT(*) n FROM conversations WHERE simulated=1")[0]["n"]
    r["pending_reviews"] = store.q("SELECT COUNT(*) n FROM conversations WHERE review_status='待審'")[0]["n"]
    r["reviews_done"] = store.q("SELECT COUNT(*) n FROM conversations WHERE review_status NOT IN ('', '待審')")[0]["n"]
    r["top"] = store.q("SELECT COALESCE(MAX(id), 0) m FROM conversations")[0]["m"]
    return r


def get(r, k):
    v = r.get(k, 0)
    return int(v) if float(v).is_integer() else v


def prefixed(r, pre):
    return {k[len(pre):]: get(r, k) for k in r if k.startswith(pre)}


def histogram(r):
    """[(上緣毫秒或 None 表示更久, 這一桶幾則)]，依桶子順序。"""
    return [(b, get(r, "h." + str(b))) for b in BUCKETS] + [(None, get(r, "h.inf"))]


def quantile(r, q):
    """從分桶直方圖內插出百分位數（毫秒）。和 Prometheus histogram_quantile 同算法：在落點那一桶裡線性內插。"""
    hist = histogram(r)
    n = sum(c for _, c in hist)
    if not n:
        return 0
    rank, seen, lo = q * n, 0, 0
    for up, c in hist:
        if c and seen + c >= rank:
            if up is None:  # 落在「更久」那一桶：回最後一個有上緣的桶子（保守地說「超過」）
                return BUCKETS[-1]
            return round(lo + (up - lo) * (rank - seen) / c)
        seen += c
        lo = up if up is not None else lo
    return BUCKETS[-1]


def prometheus(r, version="", channels=None, agents=None):
    """Prometheus 文字格式（也可被 OpenTelemetry Collector 的 prometheus receiver 讀）。只有數字，不含客戶內容。"""
    out = []

    def metric(name, kind, help_, rows):
        out.append(f"# HELP {name} {help_}")
        out.append(f"# TYPE {name} {kind}")
        for labels, v in rows:
            lab = ",".join(f'{k}="{_esc(v2)}"' for k, v2 in labels.items())
            out.append(f"{name}{{{lab}}} {v}" if lab else f"{name} {v}")

    metric("finpulse_conversations_total", "counter", "Conversation turns handled", [({}, get(r, "c.n"))])
    metric("finpulse_conversations_answered_total", "counter", "Turns answered (not fallback)", [({}, get(r, "c.ok"))])
    metric("finpulse_conversations_handoff_total", "counter", "Turns handed off to a human agent", [({}, get(r, "c.ho"))])
    metric("finpulse_conversations_guarded_total", "counter", "Turns where a guardrail fired", [({}, get(r, "c.guarded"))])
    metric("finpulse_conversations_blocked_total", "counter", "Turns blocked by guardrails", [({}, get(r, "c.blocked"))])
    metric("finpulse_conversations_unanswered_total", "counter", "Unanswered turns by reason",
           [({"reason": k}, v) for k, v in sorted(prefixed(r, "m.").items())])
    by_ch = {}
    for k, v in prefixed(r, "ch.").items():  # 標籤只用設定裡有的通路代號，其他一律 other（數量固定、不會把任意文字送出去）
        key = k if channels is None or k in channels else "other"
        by_ch[key] = by_ch.get(key, 0) + v
    metric("finpulse_conversations_by_channel_total", "counter", "Turns by channel", [({"channel": k}, v) for k, v in sorted(by_ch.items())])
    metric("finpulse_skill_turns_total", "counter", "Turns per skill", [({"skill": k}, v) for k, v in sorted(prefixed(r, "s.n.").items())])
    ahs = {}
    for k, v in prefixed(r, "ah.").items():  # 標籤只用設定裡有的 Agent 代號，其他一律 other
        a, _, b = k.partition(">")
        key = (a if agents is None or a in agents else "other", b if agents is None or b in agents else "other")
        ahs[key] = ahs.get(key, 0) + v
    metric("finpulse_agent_handoffs_total", "counter", "Turns where another agent took over the conversation (multi-agent handoff)",
           [({"from_agent": a, "to_agent": b}, v) for (a, b), v in sorted(ahs.items())] or [({}, 0)])
    metric("finpulse_context_carried_total", "counter", "Turns that reused context the customer gave earlier in the same conversation", [({}, get(r, "c.carry"))])
    metric("finpulse_gen_ai_tokens_total", "counter", "Model tokens used (0 in rule mode)", [({}, get(r, "c.tok"))])
    metric("finpulse_conversations_simulated", "gauge", "Turns marked as simulated/demo traffic", [({}, r.get("sim", 0))])
    metric("finpulse_reviews_pending", "gauge", "Replies waiting for human review", [({}, r.get("pending_reviews", 0))])
    metric("finpulse_feedback_total", "counter", "Customer thumbs up/down", [({"value": "up"}, get(r, "e.up")), ({"value": "down"}, get(r, "e.down"))])
    # 直方圖：Prometheus 的桶子是「累計」的（le＝小於等於），秒為單位
    name = "finpulse_reply_duration_seconds"
    out.append(f"# HELP {name} Reply latency measured by the platform")
    out.append(f"# TYPE {name} histogram")
    cum = 0
    for up, c in histogram(r):
        cum += c
        le = "+Inf" if up is None else _sec(up)
        out.append(f'{name}_bucket{{le="{le}"}} {cum}')
    out.append(f"{name}_sum {round(get(r, 'c.lat') / 1000, 3)}")
    out.append(f"{name}_count {cum}")
    if version:
        metric("finpulse_build_info", "gauge", "Build information", [({"version": version}, 1)])
    return "\n".join(out) + "\n"


def _sec(ms):
    s = ms / 1000
    return str(int(s)) if s.is_integer() else ("%g" % s)


def _esc(v):
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')
