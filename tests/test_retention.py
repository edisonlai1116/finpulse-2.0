"""個資保存期限（審查 V10）：到期的對話先去識別化、成效數字不變；審核中與保全名單不動；設定走高風險變更單；
演練只動副本；示範模式不能實際清除；監控、上線檢查、交接包、合規舉證都看得到。"""
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402
from fp import compliance, governance, handoff, observe, readiness, retention, runtime, seed  # noqa: E402
from fp.store import Store  # noqa: E402

OLD = "2025-01-10 09:00:00"


def _store():
    s = Store(":memory:")
    s.reset(seed.CONFIG)
    return s


def _turns(s):
    for q in ("刷哪張卡回饋最高", "東京要用哪張卡", "這期帳單多少"):
        runtime.turn(s, "C001", q, channel="cust")
    runtime.turn(s, "C002", "我的卡號是4311234567890123 被盜刷了", channel="cust")  # 高風險，進審核
    return s.q("SELECT id, review_status, customer_id FROM conversations ORDER BY id")


class RetentionTest(unittest.TestCase):
    def setUp(self):
        self.s = _store()
        self.rows = _turns(self.s)
        self.s.x("UPDATE conversations SET at=?", (OLD,))
        self.s.x("UPDATE sessions SET updated_at=?", (OLD,))
        self.cfg = self.s.snapshot()

    def test_deidentify_keeps_numbers(self):
        before = retention._numbers(self.s, self.cfg)
        pending = [r["id"] for r in self.rows if r["review_status"] == "待審"]
        self.assertTrue(pending, "測試前提：盜刷那一則要進審核")
        r = retention.run(self.s, self.cfg, "測試", today="2026-12-04")
        self.assertTrue(r["ok"])
        self.assertEqual(r["counts"]["conv_content"], len(self.rows) - len(pending))
        left = self.s.q("SELECT id, text, customer_id, reply, purged FROM conversations ORDER BY id")
        for c in left:
            if c["id"] in pending:  # 審核中的等審完再處理
                self.assertEqual(c["purged"], 0)
                self.assertNotEqual(c["customer_id"], "")
            else:
                self.assertEqual((c["text"], c["customer_id"], c["reply"], c["purged"]), (retention.DEID_TEXT, "", "[]", 1))
        self.assertEqual(self.s.q("SELECT COUNT(*) n FROM traces t JOIN conversations c ON c.id=t.conv_id WHERE c.purged=1")[0]["n"], 0)
        self.assertEqual(retention._numbers(self.s, self.cfg), before, "去識別化後則數、答得出來率、轉真人率、回覆時間都不變")
        self.assertEqual(self.s.q("SELECT COUNT(*) n FROM sessions")[0]["n"], 0)
        self.assertTrue(self.s.q("SELECT 1 FROM audit WHERE action='保存期限到期處理'"))
        st = retention.status(self.s, self.cfg)
        self.assertEqual(st["total"]["deid"], r["deid"])
        # 再跑一次不會重複處理
        r2 = retention.run(self.s, self.cfg, "測試", today="2026-12-04")
        self.assertEqual(r2["counts"]["conv_content"], 0)

    def test_not_due_untouched(self):
        r = retention.run(self.s, self.cfg, "測試", today="2025-02-01")  # 才過三週
        self.assertEqual(r["counts"]["conv_content"], 0)
        self.assertEqual(self.s.q("SELECT COUNT(*) n FROM conversations WHERE purged=1")[0]["n"], 0)

    def test_legal_hold(self):
        cfg = dict(self.cfg)
        cfg["settings"] = dict(cfg["settings"], legal_hold={"id": "legal_hold", "customers": ["C001"]})
        retention.run(self.s, cfg, "測試", today="2026-12-04")
        self.assertEqual(self.s.q("SELECT COUNT(*) n FROM conversations WHERE customer_id='C001' AND purged=0")[0]["n"], 3)
        prev = {x["key"]: x for x in retention.preview(self.s, cfg, "2026-12-04")}
        self.assertEqual(prev["conv_content"]["held"], 3)

    def test_rows_deleted_after_content(self):
        cfg = dict(self.cfg)
        days = dict(retention.DEFAULT["days"], conv_content=30, conv_row=60)
        cfg["settings"] = dict(cfg["settings"], retention=dict(retention.DEFAULT, days=days))
        retention.run(self.s, cfg, "測試", today="2025-02-20")  # 41 天：只去識別化
        self.assertEqual(self.s.q("SELECT COUNT(*) n FROM conversations")[0]["n"], len(self.rows))
        retention.run(self.s, cfg, "測試", today="2025-03-20")  # 69 天：已去識別化的整列刪掉
        self.assertEqual(self.s.q("SELECT COUNT(*) n FROM conversations")[0]["n"], 1, "只剩審核中的那一則")

    def test_drill_touches_copy_only(self):
        d = retention.drill(self.s, self.cfg, "2026-12-04")
        self.assertGreater(d["counts"]["conv_content"], 0)
        self.assertEqual(d["left"], 0)
        self.assertEqual(d["traces_left"], 0)
        self.assertTrue(d["same"])
        self.assertEqual(self.s.q("SELECT COUNT(*) n FROM conversations WHERE purged=1")[0]["n"], 0, "營運資料不動")
        self.assertFalse(self.s.q("SELECT 1 FROM sysmeta WHERE k='retention_last'"))

    def test_lock_one_runner(self):
        other = retention._lock(self.s, "另一台")
        self.assertTrue(other)
        self.assertFalse(retention._lock(self.s, "第三台"), "鎖還新：別台搶不到")
        self.assertTrue(retention.run(self.s, self.cfg, "測試", today="2026-12-04").get("busy"))
        retention._unlock(self.s, "不是我的代號")  # 不能放別人的鎖
        self.assertTrue(retention.run(self.s, self.cfg, "測試", today="2026-12-04").get("busy"))
        retention._unlock(self.s, other)
        self.assertTrue(retention.run(self.s, self.cfg, "測試", today="2026-12-04")["ok"])
        # 過期的鎖：搶的時候比對舊值，兩台同時搶只有一台成功
        self.s.x("INSERT OR REPLACE INTO sysmeta(k, v) VALUES('retention_lock', ?)", ('{"ts": 1, "id": "dead"}',))
        a, b = retention._lock(self.s, "甲"), retention._lock(self.s, "乙")
        self.assertTrue(a)
        self.assertFalse(b)

    def test_links_and_free_text_cleared(self):
        cid = self.rows[0]["id"]
        self.s.x("INSERT INTO consents(at, customer_id, action, conv_id) VALUES(?,?,?,?)", (OLD, "C001", "改電子帳單", cid))
        self.s.x("INSERT INTO events(at, conv_id, type, data) VALUES(?,?,?,?)", ("2026-11-30 10:00:00", cid, "out_of_scope", '{"q": "我想問房貸 我住在台北市信義路"}'))
        self.s.x("INSERT INTO events(at, conv_id, type, data) VALUES(?,?,?,?)", ("2026-11-30 10:00:00", cid, "feedback", '{"value": "down", "note": "你們很爛 我電話0912"}'))
        retention.run(self.s, self.cfg, "測試", today="2026-12-04")
        self.assertIsNone(self.s.q("SELECT conv_id FROM consents")[0]["conv_id"], "同意紀錄留著，但不能再對回已去識別化的對話")
        ev = {e["type"]: e["data"] for e in self.s.q("SELECT type, data FROM events WHERE conv_id=?", (cid,))}
        self.assertEqual(ev["out_of_scope"], "{}")
        self.assertEqual(ev["feedback"], '{"value": "down"}', "👍👎 還算得到，留言原文清掉")

    def test_big_hold_list_and_early_dates(self):
        cfg = dict(self.cfg)
        cfg["settings"] = dict(cfg["settings"], legal_hold={"id": "legal_hold", "customers": ["X%05d" % i for i in range(3000)] + ["C001"]})
        retention.preview(self.s, cfg)  # 超過 999 位不能出錯（舊版 SQLite 的參數上限）
        retention.run(self.s, cfg, "測試", today="2026-12-04")
        self.assertEqual(self.s.q("SELECT COUNT(*) n FROM conversations WHERE customer_id='C001' AND purged=0")[0]["n"], 3)
        self.assertEqual(retention.preview(self.s, self.cfg, "0001-01-01")[0]["due"], 0)

    def test_schedule(self):
        import calendar
        tw = lambda *x: calendar.timegm(x + (0, 0, 0)) - retention.TZ_OFFSET_S  # 台北時間（主機時區不管是什麼都一樣）
        t = tw(2026, 12, 4, 2, 0, 0)
        self.assertFalse(retention.due_now(self.s, self.cfg, t), "還沒到每天的執行時間")
        t4 = tw(2026, 12, 4, 4, 0, 0)
        self.assertTrue(retention.due_now(self.s, self.cfg, t4))
        self.s.x("INSERT OR REPLACE INTO sysmeta(k, v) VALUES('retention_ok', ?)", ('{"ts": %f}' % (t4 - 60),))
        self.assertFalse(retention.due_now(self.s, self.cfg, t4), "今天已經跑過")
        off = dict(self.cfg)
        off["settings"] = dict(off["settings"], retention=dict(retention.DEFAULT, enabled=False))
        self.assertFalse(retention.due_now(self.s, off, t4))


class PolicyTest(unittest.TestCase):
    def test_check(self):
        ok = dict(retention.DEFAULT)
        self.assertEqual(retention.check(ok), "")
        for bad in ({"conv_content": 3}, {"conv_content": 400, "conv_row": 300}, {"consents": 30}, {"sessions": True}, {"nope": 3}):
            self.assertTrue(retention.check(dict(ok, days=dict(ok["days"], **bad))), bad)
        self.assertEqual(retention.check(dict(ok, days=dict(ok["days"], conv_row=0))), "", "0＝不刪整列")
        self.assertTrue(retention.check(dict(ok, run_hour=24)))
        self.assertTrue(retention.check_hold({"customers": ["C001; DROP"]}))
        self.assertEqual(retention.check_hold({"customers": ["C001", "S0000123"]}), "")

    def test_high_risk_and_local(self):
        s = _store()
        cfg = s.snapshot()
        body = dict(cfg["settings"]["retention"], days=dict(cfg["settings"]["retention"]["days"], conv_content=90))
        self.assertEqual(governance.risk_of(cfg, "settings", cfg["settings"]["retention"], body), "高")
        self.assertEqual(governance.risk_of(cfg, "settings", cfg["settings"]["legal_hold"], cfg["settings"]["legal_hold"]), "高")
        with self.assertRaises(governance.Invalid):
            governance.validate(cfg, "settings", dict(body, days=dict(body["days"], conv_content=1)))
        from fp import migrate
        self.assertIn("legal_hold", migrate.LOCAL_SETTINGS, "保全名單是各環境自己的，不跟著搬")
        self.assertIn("admin", governance.editors_of(cfg["policies"]["settings"], "settings", "retention"))


class EverywhereTest(unittest.TestCase):
    def test_visible(self):
        s = _store()
        cfg = s.snapshot()
        self.assertIn("FinPulseRetentionStale", [a["name"] for a in observe.alerts(cfg)])
        self.assertIn("finpulse_retention_last_success_seconds", observe.render(s))
        self.assertIn("retention", [i["id"] for i in readiness.checks(s, cfg, {}, env={})])
        self.assertIn("保存期限", compliance._retention(s, cfg))
        md = handoff._data(s, cfg)
        self.assertIn("個資保存期限", md)
        self.assertIn("去識別化", md)


class RouteTest(unittest.TestCase):
    def setUp(self):
        server.make_store(":memory:", reset=True)
        self.addCleanup(server.STORE.close)

    def req(self, role, mode="demo", body=None, query=None):
        u = next(x for x in server.STORE.snapshot()["users"].values() if x["role"] == role)
        user = governance.user_of(server.STORE, u["id"])
        return types.SimpleNamespace(user=user, auth_mode=mode, body=body or {}, query=query or {}, headers={}, client_ip="127.0.0.1")

    def test_demo_cannot_purge_or_edit(self):
        with self.assertRaises(governance.Forbidden):
            server.retention_run(self.req("admin", body={"confirm": "清除到期資料"}))
        with self.assertRaises(governance.Forbidden):
            server._account_coll(self.req("data"), "settings", "retention")
        from fp import migrate
        import json
        pkg = json.loads(json.dumps(migrate.export(server.STORE.snapshot(), "t", "u_data")))
        for d in pkg["collections"]["settings"]:
            if d["id"] == "retention":
                d["days"] = dict(d["days"], conv_content=7)
        pkg["sha256"] = migrate._digest(pkg["collections"])
        with self.assertRaises(governance.Forbidden):  # 不能用設定包繞過
            server.package_submit(self.req("data", body={"package": pkg}))
        with self.assertRaises(server.Http):
            server.retention_get(self.req("pm", query={"today": "0001-01-01"}))

    def test_roles(self):
        with self.assertRaises(governance.Forbidden):
            server.retention_run(self.req("pm", mode="accounts", body={"confirm": "清除到期資料"}))
        with self.assertRaises(server.Http):
            server.retention_run(self.req("admin", mode="accounts", body={}))
        r = server.retention_run(self.req("admin", mode="accounts", body={"confirm": "清除到期資料"}))
        self.assertTrue(r["ok"])
        with self.assertRaises(governance.Forbidden):
            server.retention_drill(self.req("pm"))
        d = server.retention_drill(self.req("data", body={"today": "2030-01-01"}))
        self.assertIn("counts", d)
        self.assertTrue(server.STORE.q("SELECT 1 FROM audit WHERE action='保存期限演練（副本）'"))
        with self.assertRaises(server.Http):
            server.retention_drill(self.req("data", body={"today": "2030-02-31"}))
        g = server.retention_get(self.req("pm"))
        self.assertFalse(g["can_drill"])
        self.assertEqual(len(g["rules"]), len(retention.RULES))


if __name__ == "__main__":
    unittest.main()
