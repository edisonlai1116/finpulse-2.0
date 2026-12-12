"""影子試跑（ROADMAP 00-0；雷達 2026-12-12：Anthropic FDE「從想法到正式上線」第 10 步）。

新 Agent 上架前，先在真實問題上並行跑、不給客戶看，和現行回答並排比：
- Agent 狀態多一種「影子試跑」：Host 照常由已上架的 Agent 回答客戶；同一句話在背景再跑一次「假設這個 Agent 已上架」的版本，
  只寫一筆比較紀錄（shadow_runs），不寫對話紀錄、不寫入、不代辦、不推薦、不記成效（runtime.turn 帶設定副本＋log=False）。
- 只記「影子版本真的有用到影子 Agent」的那幾句（沒用到＝答案一樣，不用比）。
- 比的是同一套指標：答不答得出來、有沒有轉真人、回覆時間、用到哪個 Agent；人可以在 Agent 頁逐則評比「影子較好／差不多／現行較好」。
- 背景跑：客戶的回覆不會因為影子版本變慢（一個背景執行緒依序處理，佇列滿了就略過並計數，不會拖垮服務）。
- 只有實際流量（runtime.turn 沒有傳入設定副本、而且有記錄）才跑；評測、紅隊、學習驗證不跑。模擬來訪照跑，但標模擬（畫面標示範資料、不當成果）。

存的東西：影子版本的回覆文字（可能含客戶資料的回答）與對話編號；客戶問的原話在對話紀錄、不另存一份。
保存期限：fp/retention.py 的 shadow 規則（到期刪除），對話去識別化時一併清掉影子回覆。
"""
import copy
import json
import queue
import threading
import time

from .store import now

STATUS = "影子試跑"
MAX_QUEUE = 200  # 背景佇列上限：超過就略過（skipped 計數），不讓客戶回覆排隊
_q = queue.Queue(maxsize=MAX_QUEUE)
_worker = []
_lock = threading.Lock()
_state = {"skipped": 0, "done": 0, "errors": 0, "busy": 0}


def agents(cfg, channel=None):
    """正在影子試跑的 Agent（可指定通路）。"""
    return [a for a in (cfg.get("agents") or {}).values() if a.get("status") == STATUS and (channel is None or channel in (a.get("channels") or []))]


def shadow_cfg(cfg):
    """假設影子試跑的 Agent 都已上架的設定副本（只改 agents，其餘共用、不改原物件）。"""
    out = dict(cfg)
    out["agents"] = {k: (dict(a, status="已上架") if a.get("status") == STATUS else a) for k, a in cfg["agents"].items()}
    return out


def submit(store, job):
    """把一句話排進背景影子試跑（runtime.turn 在記錄完實際回覆之後呼叫）。佇列滿了就略過。"""
    with _lock:
        if not _worker or not _worker[0].is_alive():
            t = threading.Thread(target=_loop, name="fp-shadow", daemon=True)
            t.start()
            _worker[:] = [t]
    try:
        _q.put_nowait((store, job))
    except queue.Full:
        _state["skipped"] += 1


def _loop():
    while True:
        store, job = _q.get()
        _state["busy"] = 1
        try:
            run(store, **job)
            _state["done"] += 1
        except Exception:  # noqa: BLE001 —— 影子版本出錯不影響服務；記成「影子版本出錯」的一筆（若做得到）
            _state["errors"] += 1
        finally:
            _state["busy"] = 0
            _q.task_done()


def wait(timeout=60):
    """等背景佇列處理完（測試、示範腳本用）。"""
    end = time.time() + timeout
    while (_q.unfinished_tasks or _state["busy"]) and time.time() < end:
        time.sleep(0.05)


def run(store, cid, text, channel, session, conv_id, simulated, live):
    """跑一次影子版本並記錄。live：實際回覆的摘要（agents、skills、ok、handoff、ms、text）。回傳記錄的那一列（沒用到影子 Agent 就回 None）。"""
    from . import runtime
    cfg = store.snapshot()
    sh = agents(cfg, channel)
    if not sh:
        return None
    names = {a["name"]: a["id"] for a in sh}
    scfg = shadow_cfg(cfg)
    if not likely(scfg, text, channel, session, {a["id"] for a in sh}):
        return None  # 先用路由判斷影子 Agent 會不會接手：不會就不跑（不多查一次行內系統）
    t0 = time.perf_counter()
    try:
        res = runtime.turn(store, cid, text, channel=channel, cfg=scfg, log=False, session=copy.deepcopy(session or {}),
                           review=False, typed_consent=False, simulated=simulated)
    except Exception:  # noqa: BLE001 —— 影子版本跑到一半出錯：記一筆（這正是上架前要抓到的）
        res = None
    ms = round((time.perf_counter() - t0) * 1000)
    if res is None:
        used = [a["id"] for a in sh]
        meta, reply = {"agents": [], "skills": [], "ok": False, "handoff": False}, "（影子版本出錯，沒有產生回答）"
    else:
        meta = res["meta"]
        used = [names[n] for n in meta.get("agents") or [] if n in names]
        if not used:
            return None  # 影子 Agent 沒有接手這一句：答案和現行一樣，不用比
        reply = runtime.reply_text(res)
    row = (now(), conv_id, used[0], channel, int(bool(simulated)), "、".join(live.get("agents") or []), "、".join(live.get("skills") or []),
           int(bool(live.get("ok")) and not live.get("handoff")), int(bool(live.get("handoff"))), int(live.get("ms") or 0),
           "、".join(meta.get("agents") or []), "、".join(meta.get("skills") or []), int(bool(meta.get("ok")) and not meta.get("handoff")),
           int(bool(meta.get("handoff"))), ms, reply[:2000], int(res is None))
    store.x("INSERT INTO shadow_runs(at,conv_id,agent,channel,simulated,live_agents,live_skills,live_ok,live_handoff,live_ms,"
            "sh_agents,sh_skills,sh_ok,sh_handoff,sh_ms,sh_reply,error) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
    return row


def likely(scfg, text, channel, session, ids):
    """只做語意理解與路由（不查客戶資料）：影子 Agent 會不會接手這一句。追問沿用上一句意圖（「那歐元呢」接著問匯率）也算進來。
    判斷不了（出錯）就當會，交給完整試跑決定。"""
    from . import runtime, semantic
    try:
        U = semantic.understand(scfg, text)
        for i in (session or {}).get("last_intent") or []:
            if i not in U["ids"]:
                U["ids"].append(i)
                U["kinds"].append("意圖")
        sk = (session or {}).get("last_skill")
        if sk and any(a.get("id") in ids and sk in (a.get("skills") or []) for a in scfg["agents"].values()):
            return True  # 上一句就是影子 Agent 的情境：短追問可能接著它
        plan = runtime.route(scfg, U, channel, copy.deepcopy(session or {}), text)
        return any(a.get("id") in ids for a, _s in plan["plan"])
    except Exception:  # noqa: BLE001
        return True


VERDICTS = {"better": "影子較好", "same": "差不多", "worse": "現行較好"}


def summary(store, agent_id, limit=20):
    """一個 Agent 的影子試跑結果：會接手幾句、兩邊答得出來率、轉真人、回覆時間、人工評比，和最近幾則並排（含客戶原話，呼叫端要留查看紀錄）。"""
    rows = store.q("SELECT COUNT(*) n, SUM(simulated) sim, SUM(live_ok) lok, SUM(sh_ok) sok, SUM(live_handoff) lho, SUM(sh_handoff) sho, "
                   "AVG(live_ms) lms, AVG(sh_ms) sms, SUM(error) err, MIN(at) first, MAX(at) last FROM shadow_runs WHERE agent=?", (agent_id,))[0]
    n = rows["n"] or 0
    pct = lambda v: round((v or 0) / n * 100) if n else None  # noqa: E731
    changed = store.q("SELECT COUNT(*) n FROM shadow_runs WHERE agent=? AND live_skills<>sh_skills", (agent_id,))[0]["n"]
    sk = store.snapshot().get("skills", {})
    nm = lambda ids: "、".join((sk.get(i) or {}).get("name", i) for i in (ids or "").split("、") if i)  # noqa: E731
    pairs = [{"live": nm(r["live_skills"]), "shadow": nm(r["sh_skills"]), "n": r["c"]} for r in store.q(
        "SELECT live_skills, sh_skills, COUNT(*) c FROM shadow_runs WHERE agent=? AND live_skills<>sh_skills GROUP BY live_skills, sh_skills ORDER BY c DESC LIMIT 3", (agent_id,))]
    ver = {r["verdict"]: r["c"] for r in store.q("SELECT verdict, COUNT(*) c FROM shadow_runs WHERE agent=? AND verdict<>'' GROUP BY verdict", (agent_id,))}
    recent = store.q("SELECT s.id, s.at, s.simulated, s.live_agents, s.live_ok, s.live_handoff, s.live_ms, s.sh_agents, s.sh_ok, s.sh_handoff, s.sh_ms, s.sh_reply, s.error, s.verdict, s.verdict_by, s.live_skills, s.sh_skills, "
                     "c.text AS q, c.reply AS live_reply, c.purged FROM shadow_runs s LEFT JOIN conversations c ON c.id=s.conv_id WHERE s.agent=? ORDER BY s.id DESC LIMIT ?",
                     (agent_id, int(limit)))
    from . import runtime
    for r in recent:
        try:
            r["live_text"] = runtime.reply_text({"reply": json.loads(r.pop("live_reply") or "[]")})
        except (ValueError, TypeError, KeyError):
            r["live_text"] = ""
        if r.pop("purged", 0):
            r["q"], r["live_text"] = "（已逾保存期限，內容已清除）", ""
    return {"n": n, "sim": rows["sim"] or 0, "live_ok": pct(rows["lok"]), "sh_ok": pct(rows["sok"]), "live_handoff": pct(rows["lho"]), "sh_handoff": pct(rows["sho"]),
            "live_ms": round(rows["lms"] or 0), "sh_ms": round(rows["sms"] or 0), "errors": rows["err"] or 0, "first": rows["first"], "last": rows["last"],
            "changed": changed, "pairs": pairs,
            "verdicts": {k: ver.get(k, 0) for k in VERDICTS}, "judged": sum(ver.get(k, 0) for k in VERDICTS), "recent": recent,
            "skipped": _state["skipped"], "min_n": MIN_N, "enough": n - (rows["sim"] or 0) >= MIN_N}


MIN_N = 30  # 實際問題至少幾句才算「樣本夠」：不到就照標「樣本不足」，不能當上架的證據


def verdict(store, run_id, v, who):
    if v not in VERDICTS and v != "":
        raise ValueError("評比只能是 影子較好／差不多／現行較好")
    if not store.q("SELECT 1 FROM shadow_runs WHERE id=?", (int(run_id),)):
        raise KeyError(run_id)
    store.x("UPDATE shadow_runs SET verdict=?, verdict_by=? WHERE id=?", (v, who, int(run_id)))


def status():
    return dict(_state, queued=_q.qsize())
