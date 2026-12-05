"""交叉銷售成效閉環：推薦被看到 → 點擊 → 申辦／登錄，依規則、客群、標籤拆開看（ROADMAP 00-0）。"""
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

os.environ.setdefault("FP_POP_N", "30000")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402
from fp import funnel, population, runtime  # noqa: E402


def rows(s, **kw):
    where = " AND ".join(f"{k}=?" for k in kw) or "1=1"
    return s.q(f"SELECT * FROM reco_funnel WHERE {where} ORDER BY id", tuple(kw.values()))


class FunnelTest(unittest.TestCase):
    def setUp(self):
        self.s = server.make_store(":memory:", reset=True)
        self.cfg = self.s.snapshot()

    def test_chat_reco_is_recorded_with_rule_segment_and_tags(self):
        res = runtime.turn(self.s, "C002", "這個月回饋多少？")
        pro = res["reply"]["proactive"]
        self.assertTrue(pro)
        self.assertEqual(pro["goal"], funnel.goal(self.cfg["offers"][pro["offer_id"]]))
        r = rows(self.s, stage="shown")
        self.assertEqual(len(r), 1)
        self.assertEqual((r[0]["customer_id"], r[0]["offer"], r[0]["rule"], r[0]["via"], r[0]["conv_id"]), ("C002", pro["offer_id"], pro["rule_id"], "chat", res["conv_id"]))
        self.assertTrue(r[0]["seg"])
        self.assertTrue(r[0]["tags"].startswith("、"))  # 行為標籤存成「、旅遊族、」：依標籤查不會把「大戶」對到「大戶Plus」
        runtime.turn(self.s, "C002", "這個月回饋多少？")  # 同一天、同一則、同一條規則：不重複記
        self.assertEqual(len(rows(self.s, stage="shown")), 1)

    def test_click_and_conversion_are_attributed_to_the_rule_that_showed_it(self):
        funnel.shown(self.s, "C002", "O4", "R4", "小資客群", "親切", "home", personas=["網購族"])
        c = funnel.click(self.s, self.cfg, "C002", "O4", "home")
        self.assertEqual(c["rule"], "R4")
        clk = rows(self.s, stage="click")[0]
        self.assertEqual((clk["seg"], clk["tone"], clk["tags"]), ("小資客群", "親切", "、網購族、"))
        v = funnel.convert(self.s, self.cfg, "C002", "O4")
        self.assertEqual((v["counted"], v["rule"], v["goal"], v["attributed"]), (True, "網購族推 DAWAY 卡", "申辦", True))
        again = funnel.convert(self.s, self.cfg, "C002", "O4")  # 歸因期內同一位客戶同一則只算一次
        self.assertFalse(again["counted"])
        other = funnel.convert(self.s, self.cfg, "C003", "O2")  # 沒點推薦就辦：算其他管道，不算任何規則
        self.assertEqual((other["counted"], other["attributed"]), (True, False))
        b = funnel.board(self.s, self.s.snapshot())
        self.assertEqual((b["total"]["shown"], b["total"]["click"], b["total"]["convert"]), (1, 1, 1))  # 沒點推薦的那一件不算進「點了之後完成」
        self.assertEqual({g["goal"]: (g["reco"], g["other"]) for g in b["goals"]}["申辦"], (1, 1))
        r4 = next(r for r in b["rules"] if r["id"] == "R4")
        self.assertEqual((r4["shown"], r4["click"], r4["convert"], r4["rate"], r4["enough"], r4["cvr_enough"]), (1, 1, 1, 100.0, False, False))  # 一人看到就 100%：一定標樣本不足
        self.assertEqual(b["insights"], [])  # 樣本不夠，不下結論

    def test_click_without_shown_is_not_credited_to_any_rule(self):
        funnel.click(self.s, self.cfg, "C001", "O2", "home")
        self.assertEqual(rows(self.s, stage="click")[0]["rule"], "")
        self.assertEqual(funnel.board(self.s, self.cfg)["unattributed_click"], 1)

    def test_simulation_flag_follows_the_first_step(self):
        funnel.shown(self.s, "C001", "O1", "R1", "小資客群", "簡潔", "home", simulated=True)
        funnel.click(self.s, self.cfg, "C001", "O1", "home", simulated=False)
        funnel.convert(self.s, self.cfg, "C001", "O1", simulated=False)
        self.assertEqual({r["simulated"] for r in rows(self.s)}, {1})  # 從模擬（或後台預覽）開始的，後面也是模擬
        self.assertEqual(funnel.board(self.s, self.cfg)["simulated"], 1)

    def test_insights_find_best_rule_cold_segment_and_leak(self):
        db = self.s.db
        add = lambda n0, n, rule, offer, seg, tags, stage: db.executemany(  # noqa: E731
            "INSERT INTO reco_funnel(at,customer_id,offer,rule,seg,tags,tone,arm,stage,via,conv_id,simulated) VALUES(datetime('now','localtime'),?,?,?,?,?,'簡潔','',?,'home',NULL,0)",
            [(f"X{rule}{i}", offer, rule, seg, tags, stage) for i in range(n0, n0 + n)])
        # R4：小資 60 人看、18 人點、9 人辦；網購族標籤的 40 人裡只有 1 人點（沒反應）
        add(0, 60, "R4", "O4", "小資客群", "", "shown")
        add(60, 40, "R4", "O4", "小資客群", "、網購族、", "shown")
        add(0, 18, "R4", "O4", "小資客群", "", "click")
        add(60, 1, "R4", "O4", "小資客群", "、網購族、", "click")
        add(0, 9, "R4", "O4", "小資客群", "", "convert")
        # R5：點擊率高，但點了幾乎沒人辦（點了沒辦）
        add(0, 50, "R5", "O5", "理財客群", "", "shown")
        add(0, 20, "R5", "O5", "理財客群", "", "click")
        add(0, 1, "R5", "O5", "理財客群", "", "convert")
        db.commit()
        b = funnel.board(self.s, self.cfg)
        kinds = {(i["kind"], i["rule_id"], i["seg"]) for i in b["insights"]}
        self.assertIn(("best", "R4", ""), kinds)
        self.assertIn(("cold", "R4", "網購族"), kinds)
        self.assertIn(("leak", "R5", ""), kinds)
        cold = next(i for i in b["insights"] if i["kind"] == "cold")
        self.assertIn("網購族", cold["text"])
        self.assertEqual(cold["offer_id"], "O4")  # 按「試新文案」開的是這則推薦的分批上線
        r4 = next(r for r in b["rules"] if r["id"] == "R4")
        self.assertEqual((r4["shown"], r4["click"], r4["convert"]), (100, 19, 9))
        self.assertIn("網購族", [x["seg"] for x in r4["segs"] if x["kind"] == "標籤"])
        self.assertFalse(any(x["seg"] == "網購" for x in b["segments"]))

    def test_simulate_produces_marked_data_with_some_cold_cells(self):
        out = funnel.simulate(self.s, self.cfg, n=600, budget_s=20)
        self.assertGreater(out["visitors"], 100)
        self.assertEqual(rows(self.s, simulated=0), [])
        b = funnel.board(self.s, self.cfg)
        self.assertEqual(b["simulated"], b["total"]["shown"])

    def test_rollout_compares_completions_by_arm(self):
        from fp import governance, rollout
        pm, mgr = governance.user_of(self.s, "u_pm"), governance.user_of(self.s, "u_mgr")
        body = {"name": "分期新文案", "coll": "offers", "target": "O6", "patch": {"copy": {"簡潔": "本期帳單 {bill}，可以先試算分期每期金額（年化費率依公告，需經審核）。"}}, "percent": 50, "status": "灰度中"}
        governance.decide(self.s, mgr, governance.submit(self.s, pm, "rollouts", "G1", body)["id"], True)
        cfg = self.s.snapshot()
        out = rollout.simulate(self.s, cfg, cfg["rollouts"]["G1"], n=400, click_rate=0.3, max_chats=0, chat_rate=0)
        st = rollout.stats(self.s, self.s.snapshot(), self.s.snapshot()["rollouts"]["G1"])
        done = sum(a["done"] for a in st["arms"])
        self.assertGreater(done, 0)
        self.assertEqual(done, len(rows(self.s, stage="convert")))
        self.assertEqual(len(rows(self.s, stage="shown")), out["visitors"])  # 成效漏斗也看得到這批（標模擬、記規則）
        self.assertTrue(all(r["rule"] and r["simulated"] for r in rows(self.s)))

    def test_retention_and_handoff_know_the_table(self):
        from fp import backup, handoff, retention
        self.assertIn("reco_funnel", handoff.TABLES)
        self.assertIn("reco_funnel", [r[3] for r in retention.RULES])
        self.assertIn("reco_funnel", retention.HOLD_CUSTOMER_TABLES)
        self.assertIn(("reco_funnel", "simulated=0"), backup.TABLES)


class FunnelApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = server.make_store(":memory:", reset=True)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def call(self, method, path, body=None, user="u_pm", headers=None):
        h = {"Content-Type": "application/json", "X-User": user, "X-FP-Request": "1"}
        h.update(headers or {})
        req = urllib.request.Request(self.base + path, method=method, data=json.dumps(body).encode() if body is not None else None, headers=h)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_front_home_click_and_convert_close_the_loop(self):
        server.STORE.x("DELETE FROM reco_funnel")
        code, h = self.call("GET", "/api/home?customer=C002&channel=cust", user="u_test")  # 試用同仁在客戶 App 看到首頁推薦
        self.assertEqual(code, 200)
        top = h["top"]
        self.assertIn("goal", top)
        self.call("POST", "/api/events", {"conv_id": None, "type": "cta_click", "data": {"cta": top["cta"], "offer": top["offer"], "customer": "C002"}}, user="u_test")
        code, r = self.call("POST", "/api/funnel/convert", {"customer": "C002", "offer": top["offer"]}, user="u_test")
        self.assertEqual((code, r["counted"], r["attributed"], r["simulated"]), (200, True, True, False))
        self.assertEqual(self.call("POST", "/api/funnel/convert", {"customer": population.cid_of(5), "offer": top["offer"]}, user="u_test")[0], 403)  # 試用同仁只能用示範客戶
        self.assertEqual(self.call("GET", "/api/funnel", user="u_test")[0], 403)  # 後台頁面試用同仁看不到
        code, b = self.call("GET", "/api/funnel")
        self.assertEqual((code, b["total"]["shown"], b["total"]["click"], b["total"]["convert"], b["simulated"]), (200, 1, 1, 1, 0))
        self.call("GET", "/api/home?customer=C003&channel=cust")  # 後台同仁預覽首頁：記成模擬
        self.assertEqual(server.STORE.q("SELECT simulated FROM reco_funnel WHERE customer_id='C003'")[0]["simulated"], 1)

    def test_simulate_is_demo_only_route(self):
        code, r = self.call("POST", "/api/funnel/simulate", {"n": 120})
        self.assertEqual(code, 200)
        self.assertGreater(r["visitors"], 0)

    def test_v1_conversion_event(self):
        from fp import apigw, identity
        key = apigw.issue(server.STORE, server.STORE.snapshot(), "app_backend", "測試")
        cid = next(population.cid_of(n) for n in range(1, 4000) if (runtime.home(server.STORE, population.cid_of(n))["top"] or {}).get("offer_id"))
        oid = runtime.home(server.STORE, cid)["top"]["offer_id"]
        tok = identity.sign(cid)
        hdr = {"Authorization": "Bearer " + key}
        v1 = lambda body: self.call("POST", "/v1/events", dict(body, customer_token=tok, offer_id=oid), headers=hdr)  # noqa: E731
        self.assertEqual(v1({"type": "impression"})[0], 200)
        self.assertEqual(v1({"type": "click"})[0], 200)
        code, r = v1({"type": "conversion"})
        self.assertEqual((code, r), (200, {"ok": True, "recorded": 1}))
        self.assertEqual(v1({"type": "conversion"})[1]["recorded"], 0)  # 歸因期內重複回報只算一次
        conv = server.STORE.q("SELECT rule, via FROM reco_funnel WHERE customer_id=? AND stage='convert'", (cid,))[0]
        self.assertEqual((bool(conv["rule"]), conv["via"]), (True, "app"))
        spec = self.call("GET", "/v1/openapi.json", headers=hdr)[1]
        self.assertIn("conversion", json.dumps(spec["paths"]["/v1/events"], ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
