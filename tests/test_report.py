"""成效報告改用 SQL 彙總（審查 V9）：和原本「整張表讀進來逐筆算」的結果逐項相同；看報告不再長時間佔住資料庫。"""
import http.client
import json
import os
import random
import threading
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fp import apigw, metrics, report, seed  # noqa: E402
from fp.report import FCR_PEER, MIN_SAMPLE, SCOPES, TARGETS, _plan_stats, targets  # noqa: E402,F401
from fp.store import Store, now  # noqa: E402,F401


# ---- 原本的寫法（逐筆讀進來算），只當對照組 ----
def reference_build(store, cfg, scope="all"):
    scope = scope if scope in SCOPES else "all"
    conv = store.q("SELECT id,session_id,at,channel,skills,ok,handoff,latency_ms,tokens,cost,guards,simulated,review_status,usage_kind FROM conversations ORDER BY id")
    sim_n = sum(c["simulated"] for c in conv)
    rows = [c for c in conv if scope == "all" or (scope == "sim") == bool(c["simulated"])]
    n, ids = len(rows), {c["id"] for c in rows}
    pct = lambda k, d=None: round(k / (n if d is None else d) * 100, 1) if (n if d is None else d) else 0
    up = down = shown = clicked = 0
    downs = set()
    plans = []
    for e in store.q("SELECT conv_id,type,data FROM events"):
        if e["conv_id"] not in ids:
            continue
        d = json.loads(e["data"] or "{}")
        if e["type"] == "feedback":
            up += d.get("value") == "up"
            down += d.get("value") == "down"
            if d.get("value") == "down":
                downs.add(e["conv_id"])
        elif e["type"] == "reco_shown":
            shown += 1
        elif e["type"] == "cta_click" and d.get("offer"):
            clicked += 1
        elif e["type"] == "planner":
            plans.append(d)
    meas = [c for c in rows if c["usage_kind"] in ("rule", "model")]  # 舊版資料庫的用量與時間是估算值（est），不算進來
    with_model = [c for c in meas if c["usage_kind"] == "model"]
    lat = sorted(c["latency_ms"] for c in with_model)  # 回覆時間的門檻是給「接上模型」訂的：只看真的呼叫模型的對話
    lat_all = sorted(c["latency_ms"] for c in meas)
    ev = store.q("SELECT passed,total,at FROM evalruns ORDER BY id DESC LIMIT 1")
    ch_names = {c["id"]: c["name"] for c in cfg["channels"].values()}
    sk_names = {s["id"]: s["name"] for s in cfg["skills"].values()}
    by_ch, by_sk, by_day = {}, {}, {}
    for c in rows:
        d = by_ch.setdefault(c["channel"], {"name": ch_names.get(c["channel"], c["channel"]), "n": 0, "ok": 0, "handoff": 0})
        d["n"] += 1
        d["ok"] += c["ok"]
        d["handoff"] += c["handoff"]
        for s in filter(None, c["skills"].split("、")):
            k = by_sk.setdefault(s, {"name": sk_names.get(s, s), "n": 0, "ok": 0})
            k["n"] += 1
            k["ok"] += c["ok"]
        by_day[c["at"][:10]] = by_day.get(c["at"][:10], 0) + 1
    cost = round(sum(c["cost"] for c in meas), 2)
    sess = {}
    for c in rows:
        sess[c["session_id"]] = sess.get(c["session_id"], True) and bool(c["ok"]) and not c["handoff"] and c["id"] not in downs
    n_sess = len(sess)
    val = {"answer_rate": pct(sum(c["ok"] for c in rows)), "handoff_rate": pct(sum(c["handoff"] for c in rows)),
           "satisfaction": pct(up, up + down) if up + down else None, "eval_pass": round(ev[0]["passed"] / ev[0]["total"] * 100, 1) if ev and ev[0]["total"] else None,
           "p95_latency_ms": lat[max(0, int(len(lat) * 0.95) - 1)] if lat else None, "review_backlog": sum(1 for c in rows if c["review_status"] == "待審"),
           "fcr": pct(sum(sess.values()), n_sess) if n_sess else None}
    tg, real_n = targets(cfg), n - sum(c["simulated"] for c in rows)
    checks = []
    for k, name, op, _, unit in TARGETS:
        v, goal = val[k], tg[k]
        if k == "p95_latency_ms" and n and not with_model:
            state, why = "未使用模型", f"期間內的對話都沒有呼叫模型（規則草稿實測 p95 {lat_all[max(0, int(len(lat_all) * 0.95) - 1)] if lat_all else 0:,} 毫秒），不能代表接上模型後的回覆時間，不判定"
        elif k == "p95_latency_ms" and with_model and len(lat) < MIN_SAMPLE:
            state, why = "樣本不足", f"只有 {len(lat)} 則對話有呼叫模型，至少 {MIN_SAMPLE} 則才判定"
        elif v is None:
            state, why = "尚無資料", {"satisfaction": "還沒有人按讚或倒讚", "eval_pass": "還沒有執行評測"}.get(k, "沒有對話")
        elif k == "fcr" and n_sess < MIN_SAMPLE:
            state, why = "樣本不足", f"只有 {n_sess} 段對話，至少 {MIN_SAMPLE} 段才判定"
        elif k not in ("eval_pass",) and n < MIN_SAMPLE:
            state, why = "樣本不足", f"只有 {n} 則對話，至少 {MIN_SAMPLE} 則才判定"
        elif k == "satisfaction" and up + down < 10:
            state, why = "樣本不足", f"只有 {up + down} 筆評價，至少 10 筆才判定"
        elif k != "eval_pass" and real_n < n:  # 含模擬流量：數字只示範「算得出來」，達到門檻也不算成果
            state, why = "僅示範", "含模擬流量，" + ("數字達到門檻也不算成果" if (v >= goal if op == ">=" else v <= goal) else "數字未達門檻") + "；改看「只看實際對話」"
        else:
            state, why = ("達標" if (v >= goal if op == ">=" else v <= goal) else "未達標"), ""
        if k == "fcr":
            why = "；".join(filter(None, [why, f"{n_sess} 段對話；{FCR_PEER['text']}（定義不同，僅供參考）"]))
        checks.append({"id": k, "name": name, "op": "不低於" if op == ">=" else "不高於", "goal": goal, "unit": unit, "value": v, "state": state, "why": why})
    api = store.q("SELECT client_id, SUM(calls) calls, SUM(errors) errors, SUM(limited) limited FROM api_usage GROUP BY client_id")
    names = {c["id"]: c["name"] for c in (cfg.get("api_clients") or {}).values()}
    return {
        "at": now(), "scope": scope, "scope_name": SCOPES[scope], "scopes": SCOPES, "n": n, "real": real_n, "simulated": n - real_n, "all_simulated": sim_n, "all": len(conv),
        "period": [rows[0]["at"][:10], rows[-1]["at"][:10]] if rows else [], "values": val, "checks": checks, "min_sample": MIN_SAMPLE,
        "caveat": ("這份報告含 " + str(n - real_n) + " 則模擬流量，數字只能說明「系統算得出這些指標」，不能當成 PoC 的成果。" if n - real_n else "") if n else "還沒有對話紀錄。",
        "feedback": {"up": up, "down": down}, "sessions": n_sess, "fcr_peer": FCR_PEER, "reco": {"shown": shown, "clicked": clicked, "ctr": pct(clicked, shown)},
        "usage": {"avg_latency_ms": round(sum(lat_all) / len(lat_all)) if lat_all else 0, "tokens": sum(c["tokens"] for c in meas), "cost": cost, "cost_per_conv": round(cost / len(meas), 3) if meas else 0,
                  "with_model": len(with_model), "estimated_old": n - len(meas),
                  "guard_hits": sum(1 for c in rows if c["guards"] not in ("", "[]")), "fallback_rate": pct(sum(1 for c in rows if not c["skills"]))},
        "by_channel": [dict(d, answer_rate=round(d["ok"] / d["n"] * 100, 1), handoff_rate=round(d["handoff"] / d["n"] * 100, 1)) for d in by_ch.values()],
        "by_skill": [dict(d, answer_rate=round(d["ok"] / d["n"] * 100, 1)) for d in sorted(by_sk.values(), key=lambda d: -d["n"])[:12]],
        "by_day": [{"day": k, "n": v} for k, v in sorted(by_day.items())][-31:],
        "api": [{"name": names.get(a["client_id"], a["client_id"]), "calls": a["calls"] or 0, "errors": a["errors"] or 0, "limited": a["limited"] or 0} for a in api],
        "planner": _plan_stats(plans, n),
        "backlog": {"kb_gaps": len(store.q("SELECT 1 FROM kb_gaps WHERE status='待處理'")), "unmatched": len(store.q("SELECT 1 FROM unmatched")),
                    "changes": len(store.q("SELECT 1 FROM changes WHERE status='待覆核'"))},
        "cost_note": "只算真的呼叫模型的用量（沒有接模型的對話是 0）；回覆時間是實測值。" + (f"另有 {n - len(meas)} 則是舊版留下的對話，當時的用量與時間是估算值，沒有算進來。" if n - len(meas) else ""),
    }


def _norm(d):
    d = json.loads(json.dumps(d, ensure_ascii=False))
    d.pop("at", None)
    d.pop("biz", None)  # 業務成效由推薦成效紀錄算（BizTest 另外測）
    d["caveat"] = d["caveat"].replace("業務成效含模擬客戶（推薦成效或主動提醒的模擬流量），只示範算得出來。", "")
    d["by_skill"] = sorted(d["by_skill"], key=lambda x: (x["name"], x["n"]))
    d["by_channel"] = sorted(d["by_channel"], key=lambda x: x["name"])
    return d


class ReportSqlTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.s.reset(seed.CONFIG)
        apigw.attach(self.s)
        self.addCleanup(self.s.close)

    def _mix(self):
        metrics.simulate(self.s, 120, spread_hours=48)
        rnd = random.Random(3)
        convs = [r["id"] for r in self.s.q("SELECT id FROM conversations")]
        for cid in rnd.sample(convs, 40):  # 一部分改成實際對話、接了模型、轉真人、按讚倒讚、點推薦、模型規劃
            self.s.x("UPDATE conversations SET simulated=0, usage_kind=?, latency_ms=?, handoff=? WHERE id=?",
                     (rnd.choice(["rule", "model", "est"]), rnd.randint(200, 9000), rnd.random() < 0.2, cid))
            for _ in range(rnd.randint(0, 2)):
                typ = rnd.choice(["feedback", "cta_click", "planner", "reco_shown"])
                data = {"feedback": {"value": rnd.choice(["up", "down"])}, "cta_click": {"offer": "O1"} if rnd.random() < 0.7 else {},
                        "planner": {"used": rnd.random() < 0.5, "ms": rnd.randint(100, 4000), "tokens": 300, "why": "回答檢查沒過（數字）"}, "reco_shown": {}}[typ]
                self.s.x("INSERT INTO events(at,conv_id,type,data) VALUES(?,?,?,?)", (now(), cid, typ, json.dumps(data, ensure_ascii=False)))
        self.s.x("INSERT INTO events(at,conv_id,type,data) VALUES(?,?,?,?)", (now(), None, "feedback", json.dumps({"value": "down"})))

    def test_same_as_reading_every_row(self):
        self._mix()
        cfg = self.s.snapshot()
        for scope in ("all", "real", "sim", "bogus"):
            self.assertEqual(_norm(report.build(self.s, cfg, scope)), _norm(reference_build(self.s, cfg, scope)), scope)

    def test_empty(self):
        cfg = self.s.snapshot()
        for scope in ("all", "real"):
            self.assertEqual(_norm(report.build(self.s, cfg, scope)), _norm(reference_build(self.s, cfg, scope)))

    def test_faster_on_many_rows(self):
        metrics.simulate(self.s, 60)
        with self.s.lock:  # 放大到 3 萬則（複製現有對話），比較兩種寫法
            for _ in range(9):
                self.s.db.execute("INSERT INTO conversations(session_id,at,channel,customer_id,text,reply,agents,skills,ok,risk,handoff,latency_ms,tokens,cost,guards,review_status,simulated,usage_kind) "
                                  "SELECT session_id,at,channel,customer_id,text,reply,agents,skills,ok,risk,handoff,latency_ms,tokens,cost,guards,review_status,simulated,usage_kind FROM conversations")
            self.s.db.commit()
        cfg = self.s.snapshot()
        t0 = time.perf_counter()
        old = reference_build(self.s, cfg)
        t1 = time.perf_counter()
        new = report.build(self.s, cfg)
        t2 = time.perf_counter()
        self.assertEqual(_norm(new), _norm(old))
        self.assertLess(t2 - t1, t1 - t0)


class BizTest(unittest.TestCase):
    """成效報告的業務成效：推薦帶來的完成、轉換率、主動提醒點開與提醒帶來的完成、AI 代辦完成；樣本不足、含模擬照標。"""
    def setUp(self):
        self.s = Store(":memory:")
        self.s.reset(seed.CONFIG)
        self.addCleanup(self.s.close)

    def add(self, stage, cid, offer="O1", rule="R1", sim=0, at=None):
        self.s.x("INSERT INTO reco_funnel(at,customer_id,offer,rule,seg,tags,tone,arm,stage,via,conv_id,simulated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                 (at or now(), cid, offer, rule, "", "", "", "", stage, "home", None, sim))

    def test_counts_and_states(self):
        cfg = self.s.snapshot()
        b = report.biz(self.s, cfg)
        self.assertEqual([c["state"] for c in b["checks"]], ["尚無資料"] * 3)
        for i in range(40):  # 40 人看到、10 人點、4 人完成任務；另有 1 人沒點推薦自己去辦（其他管道）
            cid = f"S{i:07d}"
            self.add("shown", cid)
            if i < 10:
                self.add("click", cid)
            if i < 4:
                self.add("convert", cid)
        self.add("convert", "S0000099", rule="")
        b = report.biz(self.s, cfg, "real")
        self.assertEqual(b["funnel"], {"shown": 40, "click": 10, "done": 4})
        chk = {c["id"]: c for c in b["checks"]}
        self.assertEqual((chk["reco_done"]["value"], chk["reco_done"]["state"]), (4, "未達標"))  # 門檻 30 人
        self.assertEqual((chk["reco_rate"]["value"], chk["reco_rate"]["state"]), (10.0, "達標"))  # 門檻 1%
        self.assertEqual(b["goals"], [{"goal": "完成任務", "reco": 4, "other": 1}])  # O1 的推薦目標是完成活動任務
        self.add("shown", "S0000200", sim=1)  # 混進模擬：只能「僅示範」
        self.assertEqual({c["id"]: c["state"] for c in report.biz(self.s, cfg, "all")["checks"]}["reco_rate"], "僅示範")
        self.assertEqual(report.biz(self.s, cfg, "real")["funnel"]["shown"], 40)

    def test_nudge_done_and_actions(self):
        cfg = self.s.snapshot()
        for i in range(3):  # 3 則「活動快結束」提醒送出、2 則點開，其中 1 位點開後完成登錄（O1）
            self.s.x("INSERT INTO nudges_sent(at,customer_id,rule_id,event,status,reason,text,ask,cta,opened_at,simulated) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                     (now(), f"C00{i}", "N6", "{}", "已點開" if i < 2 else "已送出", "", "", "", "", now() if i < 2 else None, 0))
        self.add("convert", "C000")
        self.add("convert", "C002")  # 沒點開提醒的不算提醒帶來的
        self.s.x("INSERT INTO consents(at,customer_id,action,tool,shown,channel,conv_id,by,result,asked_at,ask_id,verified) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                 (now(), "C001", "幫我改成電子帳單", "set_ebill", "", "cust", None, "", "完成", now(), 1, ""))
        self.s.x("INSERT INTO consents(at,customer_id,action,tool,shown,channel,conv_id,by,result,asked_at,ask_id,verified) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                 (now(), "C001", "不要再提醒這類事", "mute_nudges", "", "cust", None, "", "完成", now(), 2, ""))
        b = report.biz(self.s, cfg)
        self.assertEqual(b["nudge"], {"sent": 3, "opened": 2, "done": 1})
        self.assertEqual(b["actions"], [{"name": "幫我改成電子帳單", "n": 1}])  # 客戶設定偏好不算業務成果
        self.assertEqual({c["id"]: c["state"] for c in b["checks"]}["nudge_open"], "樣本不足")
        self.assertIsNone(report.check_targets({"targets": {k: d for k, _, _, d, _ in TARGETS}}))  # 舊設定沒有業務門檻：沿用預設
        self.assertIsNotNone(report.check_targets({"targets": dict({k: d for k, _, _, d, _ in TARGETS}, reco_rate=-1)}))


class RealCsvTest(unittest.TestCase):
    def test_export_reads_in_pages(self):
        import server
        from http.server import ThreadingHTTPServer
        st = server.make_store(":memory:", reset=True)
        metrics.simulate(st, 5)
        with st.lock:
            for _ in range(9):  # 5 × 2^9 = 2,560 則，超過一頁（2,000）
                st.db.execute("INSERT INTO conversations(session_id,at,channel,customer_id,text,reply,agents,skills,ok,risk,handoff,latency_ms,tokens,cost,guards,review_status,simulated,usage_kind) "
                              "SELECT session_id,at,channel,customer_id,text,reply,agents,skills,ok,risk,handoff,latency_ms,tokens,cost,guards,review_status,0,usage_kind FROM conversations")
            st.db.execute("UPDATE conversations SET simulated=1 WHERE id=1")
            st.db.commit()
        real = st.q("SELECT COUNT(*) n FROM conversations WHERE simulated=0")[0]["n"]
        srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=20)
            c.request("GET", "/api/conversations/real.csv", headers={"X-User": "u_pm"})
            r = c.getresponse()
            body = r.read().decode("utf-8-sig")
        finally:
            srv.shutdown()
            srv.server_close()
            st.close()
        self.assertEqual(r.status, 200)
        import csv
        import io
        rows = list(csv.reader(io.StringIO(body)))
        self.assertEqual(len(rows) - 1, real)
        self.assertGreater(real, 2000)
        ids = [int(x[0]) for x in rows[1:]]
        self.assertEqual(ids, sorted(set(ids)))
        self.assertNotIn(1, ids)


if __name__ == "__main__":
    unittest.main()
