"""容量評估：實測這台機器上 Agent 引擎每秒能處理幾則對話，再依可調整的假設推算到百萬級客戶要多少資源。

實測在一份「設定相同、資料獨立」的記憶體資料庫上跑，不會污染營運紀錄。
- 引擎實測（engine）：多個執行緒同時呼叫 Agent 引擎（聽懂 → 路由 → 工具 → 推薦 → 護欄 → 寫紀錄）。
  不含網路與模型呼叫的時間；模型延遲另以參數計入。
- HTTP 實測：用 tools/loadtest.py 對任一部署環境（含正式環境）打 /v1/chat，IT 可以自己重跑。

推算的假設（月活躍客戶、使用比例、尖峰）都是示意值，畫面上可以改，不寫死。
"""
import json
import math
import random
import threading
import time

from . import live, metrics, population, report, rollup, runtime
from .store import Store

QUESTIONS = ["這期卡費多少？", "上個月刷了多少？", "額度還剩多少？可以調高嗎？", "有沒有更適合我的卡？", "下週去東京，刷哪張卡最划算？",
             "幣倍卡機場貴賓室可以用幾次", "日本加碼要登錄嗎？", "點數可以換什麼？", "這期可以分 6 期嗎？利息多少？", "有機場接送嗎",
             "房貸利率現在多少", "這筆不是我刷的", "年費可以減免嗎？", "上個月外送花多少？"]
ASSUME = {"mau": 3000000, "adoption": 0.15, "convs_per_user": 6, "turns_per_conv": 3, "peak_share": 0.12, "safety": 2.0,
          "model_latency_s": 2.5, "model_tokens": 1200, "price_per_1k_tokens": 0.03}
ASSUME_NAMES = {"mau": "App 月活躍客戶", "adoption": "會使用 AI 助理的比例", "convs_per_user": "每人每月對話次數", "turns_per_conv": "每次對話幾句",
                "peak_share": "尖峰一小時占全日比例", "safety": "安全係數", "model_latency_s": "模型回覆秒數", "model_tokens": "每句模型用量（tokens）",
                "price_per_1k_tokens": "每千 tokens 費用（NT$）"}
LAST = {}


def _copy_store(cfg):
    s = Store(":memory:")
    s.reset({coll: list(docs.values()) for coll, docs in cfg.items()})
    return s


def bench(cfg, users=8, seconds=6.0, seed=7):
    """引擎實測：users 個執行緒同時連續發問 seconds 秒。回傳每秒則數與延遲分布。"""
    s = _copy_store(cfg)
    demo = list(cfg.get("mock_customers", {}))
    pop = population.N if population.stats().get("ready") else 0
    for q in QUESTIONS:  # 先暖機：第一次會建知識索引等快取，不算進實測
        runtime.turn(s, demo[0], q, channel="cust", simulated=True)
    s.x("DELETE FROM conversations")
    lat, errs, lock = [], [], threading.Lock()
    stop = time.perf_counter() + seconds

    def worker(i):
        rnd = random.Random(seed + i)
        while time.perf_counter() < stop:
            cid = rnd.choice(demo) if not pop or rnd.random() < 0.5 else "S%07d" % rnd.randint(1, pop)
            t0 = time.perf_counter()
            try:
                runtime.turn(s, cid, rnd.choice(QUESTIONS), channel="cust" if rnd.random() < 0.6 else "staff", simulated=True)
                with lock:
                    lat.append(time.perf_counter() - t0)
            except Exception as e:  # 壓力下的錯誤要算進錯誤率，不能讓整個實測中斷
                with lock:
                    errs.append(str(e)[:120])

    t_start = time.perf_counter()
    ths = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(users)]
    for t in ths:
        t.start()
    for t in ths:
        t.join(seconds + 30)
    wall = time.perf_counter() - t_start
    lat.sort()
    pick = lambda q: round(lat[min(len(lat) - 1, int(len(lat) * q))] * 1000, 1) if lat else 0
    n = len(lat)
    conv = s.q("SELECT COUNT(*) n, AVG(tokens) tk FROM conversations")[0]
    res = {"mode": "engine", "users": users, "seconds": round(wall, 1), "turns": n, "errors": len(errs), "error_rate": round(len(errs) / max(1, n + len(errs)) * 100, 2),
           "rps": round(n / wall, 1) if wall else 0, "p50_ms": pick(0.5), "p95_ms": pick(0.95), "p99_ms": pick(0.99),
           "avg_tokens": round(conv["tk"] or 0), "sample_errors": errs[:3], "customers": f"示範客戶與{'模擬母體 ' + format(pop, ',') + ' 位' if pop else '（母體索引建立中，只用示範客戶）'}",
           "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    LAST["engine"] = res
    return res


def curve(cfg, levels=(1, 4, 8), seconds=4.0):
    """不同同時使用人數下的實測；取每秒則數最高的一組做推算。"""
    rows = [bench(cfg, users=u, seconds=seconds) for u in levels]
    best = max(rows, key=lambda r: r["rps"])
    LAST["curve"] = {"rows": rows, "best": best, "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    return LAST["curve"]


def grow(store, n):
    """把現有的對話（含執行軌跡、事件）整批複製，直到 n 則（複製品標成模擬）。只給實測用：監控查詢在大量對話下的速度。"""
    have = store.q("SELECT COUNT(*) c FROM conversations")[0]["c"]
    cols = "session_id,at,channel,customer_id,text,reply,agents,skills,ok,risk,handoff,latency_ms,tokens,cost,guards,review_reason,review_status,simulated,ab,usage_kind"
    while 0 < have < n:
        top = store.q("SELECT MAX(id) m FROM conversations")[0]["m"]
        lo = store.q("SELECT MIN(id) m FROM conversations")[0]["m"]
        take = min(have, n - have)
        with store.lock:
            db = store.db
            first = db.execute(f"INSERT INTO conversations({cols}) SELECT {cols.replace('simulated', '1')} FROM conversations ORDER BY id LIMIT ?", (take,)).lastrowid - take + 1
            # 編號連續時，第 k 則複製品＝原本第 k 則＋位移
            off = first - lo
            db.execute("INSERT INTO traces SELECT conv_id + ?, spans FROM traces WHERE conv_id IN (SELECT id FROM conversations WHERE id<=? ORDER BY id LIMIT ?)", (off, top, take))
            db.execute("INSERT INTO events(at,conv_id,type,data) SELECT at, conv_id + ?, type, data FROM events WHERE conv_id IN (SELECT id FROM conversations WHERE id<=? ORDER BY id LIMIT ?)",
                       (off, top, take))
            db.commit()
        have += take
    return have


def _ms(fn, k=3):
    out = []
    for _ in range(k):
        t0 = time.perf_counter()
        fn()
        out.append((time.perf_counter() - t0) * 1000)
    out.sort()
    return round(out[len(out) // 2], 1)


def monitor(cfg, n=10000, seed=7):
    """監控查詢實測（審查 V9）：在記憶體副本放大到 n 則對話，量「全部讀一遍」與「預先彙總只補新的」各花多久，
    再依「全部讀一遍與則數成正比」推算到正式規模。不寫進營運資料庫。"""
    s = _copy_store(cfg)
    demo = list(cfg.get("mock_customers", {}))
    rnd = random.Random(seed)
    for _ in range(60):
        runtime.turn(s, rnd.choice(demo), rnd.choice(QUESTIONS), channel="cust" if rnd.random() < 0.6 else "staff", simulated=True)
    total = grow(s, n)
    rollup.invalidate(s)
    full = _ms(lambda: (rollup.invalidate(s), rollup.refresh(s)), 1)  # 全部讀一遍＝舊做法每次打開總覽都要做的事
    rollup.invalidate(s)  # 升級或還原備份後第一次有人來看：只當場補兩批，其餘背景補
    first = _ms(lambda: metrics.summary(s), 1)
    t0 = time.perf_counter()
    finished = rollup.wait(s, 300)
    bg = round((time.perf_counter() - t0) * 1000 + first, 1)
    rollup.refresh(s)
    poc = (cfg.get("settings", {}).get("poc") or {}).get("targets")
    top = s.q("SELECT MAX(id) m FROM conversations")[0]["m"]
    summ = _ms(lambda: metrics.summary(s))
    poll = _ms(lambda: live.board(s, cfg, since=top, poc=poc))
    from . import apigw
    apigw.attach(s)  # 報告也列對外 API 的用量：副本要有那幾張表
    rep = _ms(lambda: report.build(s, s.snapshot()), 1)
    for _ in range(20):
        runtime.turn(s, rnd.choice(demo), rnd.choice(QUESTIONS), channel="cust", simulated=True)
    t0 = time.perf_counter()
    metrics.summary(s)
    incr = round((time.perf_counter() - t0) * 1000, 1)
    rollup.wait(s)  # 背景補算做完才關副本
    s.close()
    per_k = full / max(1, total) * 1000
    target = 1000000
    proj = per_k * target / 1000
    steps = [
        ("不預先彙總時：把全部對話讀一遍（每次打開總覽、看板每次輪詢都要做）", f"實測 {total:,} 則", f"{full:,} 毫秒"),
        ("推算到 100 萬則對話", f"{full:,} ÷ {total:,} × 1,000,000（與則數成正比）", f"約 {proj / 1000:,.1f} 秒／次，期間其他人發問要排隊"),
        ("總覽（預先彙總）", f"實測 {total:,} 則・讀計數器＋索引", f"{summ:,} 毫秒"),
        ("即時看板輪詢（沒有新對話）", "只回數字，不讀對話與軌跡", f"{poll:,} 毫秒"),
        ("新進 20 則後再看總覽", "只補算這 20 則", f"{incr:,} 毫秒"),
        ("升級或還原備份後第一次打開總覽", f"當場最多補 {rollup.READ_BATCHES * rollup.BATCH:,} 則，其餘背景一批一批補（畫面標「補算中」）", f"{first:,} 毫秒（背景{'約 ' + format(bg / 1000, ',.1f') + ' 秒補完' if finished else '超過 5 分鐘還沒補完'}；沒有其他負載時量的，補算期間發問會稍慢）"),
        ("成效報告（不是輪詢頁，打開時才算）", f"實測 {total:,} 則・SQL 彙總只讀專用索引、每段查詢之間放開資料庫鎖", f"{rep:,} 毫秒"),
    ]
    res = {"n": total, "full_ms": full, "first_ms": first, "catchup_ms": bg, "summary_ms": summ, "poll_ms": poll, "incr_ms": incr, "report_ms": rep, "proj_ms": round(proj),
           "steps": [{"what": w, "how": h, "result": r} for w, h, r in steps], "at": time.strftime("%Y-%m-%d %H:%M:%S"),
           "note": f"記憶體副本比檔案資料庫快，推算偏樂觀（IT 用下面的工具在檔案資料庫量更準）。每 {rollup.BATCH:,} 則放開一次資料庫鎖：升級或還原備份後，來看的人當場最多補兩批、其餘交給背景（同一台只跑一條；檔案資料庫 15 萬則時，補算期間發問中位數約 60 毫秒，平常約 6 毫秒）。回覆時間 P95 改用分桶直方圖（與 Prometheus 同算法）。"}
    LAST["monitor"] = res
    return res


def estimate(measured, assume=None):
    """把實測數字推算到正式規模。回傳每一步的算式，讓 IT 看得懂、可以改假設重算。"""
    a = dict(ASSUME, **{k: float(v) for k, v in (assume or {}).items() if k in ASSUME})
    users = a["mau"] * a["adoption"]
    turns_month = users * a["convs_per_user"] * a["turns_per_conv"]
    turns_day = turns_month / 30
    peak_rps = turns_day * a["peak_share"] / 3600
    design_rps = peak_rps * a["safety"]
    engine_rps = max(0.1, measured.get("rps") or 0.1)
    procs = max(1, math.ceil(design_rps / engine_rps))
    inflight = math.ceil(design_rps * (a["model_latency_s"] + (measured.get("p95_ms") or 0) / 1000))
    tokens_month = turns_month * a["model_tokens"]
    cost_month = tokens_month / 1000 * a["price_per_1k_tokens"]
    steps = [
        ("會用 AI 助理的客戶", f"{a['mau']:,.0f} × {a['adoption']:.0%}", f"{users:,.0f} 位"),
        ("每月對話句數", f"{users:,.0f} × {a['convs_per_user']:g} 次 × {a['turns_per_conv']:g} 句", f"{turns_month:,.0f} 句"),
        ("尖峰每秒句數", f"{turns_day:,.0f} 句／天 × {a['peak_share']:.0%} ÷ 3,600 秒", f"{peak_rps:,.1f} 句／秒"),
        ("設計容量（含安全係數）", f"{peak_rps:,.1f} × {a['safety']:g}", f"{design_rps:,.1f} 句／秒"),
        ("引擎需要的程序數", f"{design_rps:,.1f} ÷ 實測 {engine_rps:g} 句／秒／程序", f"{procs} 個"),
        ("同時在等模型回覆的對話", f"{design_rps:,.1f} 句／秒 × {a['model_latency_s']:g} 秒", f"約 {inflight:,} 則（模型閘道要能承受的並行數）"),
        ("每月模型用量與費用", f"{turns_month:,.0f} 句 × {a['model_tokens']:,.0f} tokens × NT${a['price_per_1k_tokens']:g}／千", f"約 {tokens_month / 1e6:,.0f} 百萬 tokens、NT${cost_month:,.0f}"),
    ]
    note = ("平台引擎本身不是瓶頸：" if procs <= 4 else "需要水平擴充：") + f"尖峰設計容量 {design_rps:,.1f} 句／秒，單一程序實測 {engine_rps:g} 句／秒。" \
        + f"真正要規劃的是模型閘道的並行數（約 {inflight:,}）與每月模型費用。"
    return {"assume": a, "names": ASSUME_NAMES, "steps": [{"what": w, "how": h, "result": r} for w, h, r in steps], "procs": procs, "design_rps": round(design_rps, 1),
            "inflight": inflight, "cost_month": round(cost_month), "note": note}


def statefulness():
    """搬到多台機器之前，哪些東西還綁在單一程序上，以及正式環境換成什麼。IT 最常問的就是這張表。"""
    return [
        {"what": "設定、對話紀錄、稽核、同意紀錄", "now": "SQLite 單檔（fp/store.py 的 Store 類別）", "prod": "PostgreSQL 等關聯式資料庫；Store 的方法即介面，換一個實作", "ready": "介面已集中"},
        {"what": "測試紀錄備份（雲端示範站）", "now": "背景執行緒定時把實際對話寫到 GitHub 私有 repo（fp/backup.py），狀態在記憶體", "prod": "不需要：資料在行內資料庫，由資料庫備份機制負責", "ready": "只給示範站"},
        {"what": "對話狀態（多輪追問）", "now": "存在資料庫的 sessions 表，不在記憶體", "prod": "同左，或 Redis；任何一台都能接下一句", "ready": "已無狀態"},
        {"what": "知識索引、健康檢查快取", "now": "各程序自己的記憶體快取，設定變了會自動重建", "prod": "同左（每台各自建，啟動時預熱）", "ready": "可水平擴充"},
        {"what": "模擬客戶母體索引", "now": "本機檔案", "prod": "換成行內客戶資料服務（唯讀 API），不放在平台", "ready": "PoC 專用"},
        {"what": "登入工作階段", "now": "資料庫，只存雜湊（帳號密碼 auth_sessions；行內單一登入 sso_sessions＋登入途中的 oidc_pending）；身分系統的設定與公鑰快取在各程序記憶體、10 分鐘重讀", "prod": "FP_AUTH=oidc：行內身分系統（AD FS／Entra／Keycloak）驗證、AD 群組決定角色，平台不存密碼；導回來由哪一台接都可以", "ready": "已無狀態"},
        {"what": "App 嵌入頁的開啟票與工作階段", "now": "資料庫（embed_tickets、embed_sessions），只存雜湊；頁面端代碼只在記憶體", "prod": "同左（任何一台都能接）；量大時可移到 Redis 並設到期", "ready": "已無狀態"},
        {"what": "使用者層限流計數", "now": "各程序自己的記憶體（fp/ratelimit.py，權杖桶）", "prod": "多台時改共用快取（Redis INCR＋EXPIRE），或交給 API 閘道；依來源 IP 的總量與連線數一律放前端閘道／WAF", "ready": "介面已集中"},
        {"what": "先回後補的背景回答", "now": "資料庫的 pending_replies 表（5 分鐘到期）；背景那一則在收到請求的那台跑", "prod": "同左（任何一台都拿得到結果）；量大時移到 Redis 並設到期", "ready": "已無狀態"},
        {"what": "行內核心系統連線（發卡、帳務、權益…）", "now": "連接器（fp/connectors.py）：模擬資料，或設 FP_CORE_URL 照介面規格走 HTTP；斷路器與呼叫統計在各程序記憶體", "prod": "同左：每台各自斷路（業界常見做法，不需共用）；統計改送監控平台；斷線演練只在示範模式", "ready": "介面已集中"},
        {"what": "監控數字（總覽、即時看板、合規舉證）", "now": "資料庫 rollup 表的累計計數器（fp/rollup.py）：只補算新的對話，比對水位線後才寫，多台共用一個資料庫也不會重複算", "prod": "同左；或另送 Prometheus／OpenTelemetry metrics 給行內監控平台", "ready": "已無狀態"},
        {"what": "個資保存期限的每日清理", "now": "每台都有排程執行緒，但用資料庫裡的鎖（sysmeta）讓同一時間只有一台在跑；每批 500 列、批與批之間放開鎖", "prod": "同左；或改由行內排程系統呼叫，資料量大時對話表依月份分區、到期整個分區卸除", "ready": "已無狀態"},
        {"what": "資料庫備份", "now": "每天線上備份到 FP_DB_BACKUP_DIR（fp/dbbackup.py），用資料庫裡的紀錄確保多台一天只備份一次；還原演練在記憶體副本做", "prod": "換成行內關聯式資料庫的連續備份與時間點還原；平台的還原演練工具照樣可以檢查匯出的備份檔", "ready": "介面已集中"},
        {"what": "斷線影響範圍、合約測試的最近結果", "now": "各程序記憶體（fp/outage.py 的 LAST、server.py 的 CORE_CHECK）；每台各一份，重啟就沒了", "prod": "同左即可（只是驗證結果，不影響服務）；要留存就下載交接包，稽核紀錄也有摘要", "ready": "可水平擴充"},
        {"what": "資安告警推送", "now": "待送清單在資料庫（alert_out），各台背景每 5 秒撿待送的、先搶單再送（多台不重複）；示範模式的模擬收件匣內容只在各台記憶體，重啟就清空（紀錄還在）", "prod": "同左；正式環境不用模擬收件匣", "ready": "可水平擴充"},
        {"what": "影子試跑（新 Agent 背景試答）", "now": "每台各自一個背景執行緒＋記憶體佇列（fp/shadow.py，上限 200 句，滿了就略過並計數）；結果寫資料庫 shadow_runs", "prod": "同左（各台處理自己收到的那幾句，結果共用資料庫）；量大時可只抽一部分問題試跑，或改送行內佇列由獨立工作機跑", "ready": "可水平擴充"},
        {"what": "模型呼叫", "now": "直接呼叫設定的端點", "prod": "經行內 AI 閘道（LiteLLM 等），由閘道做限流、計費、稽核", "ready": "已可替換"},
    ]
