"""監控查詢在大量對話下的實測（審查 V9）。

做法：用一份獨立的資料庫檔，先跑幾十則真的對話，再把對話、執行軌跡、事件整批複製到指定則數；
然後量：
  1. 總覽指標（/api/metrics 用的 metrics.summary）、即時看板（/api/live 用的 live.board）、成效報告（/api/report 用的 report.build）各花多久；
  2. 有人一直開著看板（每秒輪詢）時、有人反覆開成效報告時，客戶發問的回覆時間被拖慢多少。

  python tools/monitor_bench.py                 # 預設 20 萬則，資料庫放暫存資料夾，跑完刪掉
  python tools/monitor_bench.py --n 300000 --db /tmp/big.db --keep

只用模擬資料；不連任何行內系統。數字會因機器不同而不同，請在部署環境自己重跑。
"""
import argparse
import os
import statistics
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("FP_POP_N", "30000")


def timeit(fn, k=3):
    out = []
    for _ in range(k):
        t0 = time.perf_counter()
        fn()
        out.append((time.perf_counter() - t0) * 1000)
    return round(statistics.median(out), 1)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--n", type=int, default=200000, help="放大到幾則對話")
    ap.add_argument("--db", default="", help="資料庫檔（預設暫存資料夾）")
    ap.add_argument("--keep", action="store_true", help="跑完不刪資料庫檔")
    a = ap.parse_args()
    import server
    from fp import capacity, live, metrics, report, rollup, runtime
    path = a.db or os.path.join(tempfile.mkdtemp(prefix="fp_bench_"), "big.db")
    fresh = not os.path.exists(path)
    store = server.make_store(path, reset=fresh)
    if fresh:
        metrics.simulate(store, n=80, spread_hours=48)
    t0 = time.perf_counter()
    total = capacity.grow(store, a.n)
    size = os.path.getsize(path) / 1e6
    print(f"資料：{total:,} 則對話，資料庫 {size:,.0f} MB（放大花 {time.perf_counter() - t0:.1f} 秒）")
    cfg = store.snapshot()
    poc = (cfg.get("settings", {}).get("poc") or {}).get("targets")
    rollup.invalidate(store)  # 從頭補算一次（升級到這版後第一次、或還原備份後才會發生）
    ms_first = timeit(lambda: rollup.refresh(store), 1)
    ms_sum = timeit(lambda: metrics.summary(store))
    ms_live = timeit(lambda: live.board(store, cfg, poc=poc))
    top = store.q("SELECT MAX(id) m FROM conversations")[0]["m"]
    ms_poll = timeit(lambda: live.board(store, cfg, since=top, poc=poc))
    print(f"監控計數器從頭補算一次：{ms_first:,} 毫秒（每 {rollup.BATCH:,} 則放開一次資料庫鎖）")
    print(f"總覽指標：{ms_sum:,} 毫秒；即時看板：整頁 {ms_live:,} 毫秒、沒有新對話的輪詢 {ms_poll:,} 毫秒")
    ms_rep = timeit(lambda: report.build(store, cfg))
    ms_rep_real = timeit(lambda: report.build(store, cfg, "real"))
    print(f"成效報告：全部對話 {ms_rep:,} 毫秒、只看實際對話 {ms_rep_real:,} 毫秒（SQL 彙總，不把整張表讀進來）")

    qs = ["這期卡費多少？", "下週去東京，刷哪張卡最划算？", "額度還剩多少？", "點數可以換什麼？"]

    def chat_latency(k=12):
        lat = []
        for i in range(k):
            t0 = time.perf_counter()
            runtime.turn(store, "C001", qs[i % len(qs)], channel="cust", simulated=True)
            lat.append((time.perf_counter() - t0) * 1000)
        lat.sort()
        return round(statistics.median(lat), 1), round(lat[-1], 1)

    quiet = chat_latency()
    stop = threading.Event()

    def poller():  # 兩個人開著看板與總覽，每秒各來問一次
        while not stop.is_set():
            live.board(store, cfg, since=store.q("SELECT MAX(id) m FROM conversations")[0]["m"], poc=poc)
            metrics.summary(store)
            stop.wait(1.0)

    th = threading.Thread(target=poller, daemon=True)
    th.start()
    time.sleep(0.2)
    busy = chat_latency()
    stop.set()
    th.join(30)
    print(f"客戶發問回覆時間：沒人看監控 中位數 {quiet[0]} 毫秒（最慢 {quiet[1]}）；監控每秒輪詢時 中位數 {busy[0]} 毫秒（最慢 {busy[1]}）")
    stop = threading.Event()

    def reporter():  # 一個人反覆打開成效報告（全部對話）
        while not stop.is_set():
            report.build(store, cfg)
            stop.wait(0.5)

    th = threading.Thread(target=reporter, daemon=True)
    th.start()
    time.sleep(0.2)
    rep_busy = chat_latency()
    stop.set()
    th.join(60)
    print(f"有人反覆開成效報告時，客戶發問 中位數 {rep_busy[0]} 毫秒（最慢 {rep_busy[1]}）")
    store.close()
    if not a.keep and not a.db:
        for suf in ("", "-wal", "-shm"):
            try:
                os.remove(path + suf)
            except OSError:
                pass


if __name__ == "__main__":
    main()
