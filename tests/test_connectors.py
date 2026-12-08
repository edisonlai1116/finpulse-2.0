"""核心系統介接（主線 6）：介面規格、合約測試、HTTP 連接器、出事時 Agent 怎麼回。

IT 會問的：照規格接好就能用嗎（合約測試對模擬資料、HTTP 版都全過）？行內系統慢了、掛了、回錯格式，
Agent 會不會把「查不到」當成 0 或「沒有」來回答？寫入重送會不會辦兩次？"""
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402
from fp import actions, connectors, contract, coremock, live, ratelimit, runtime, seed  # noqa: E402
from fp.store import Store  # noqa: E402

CIDS = ["C001", "C002", "C003", "S0000001"]


def fresh():
    s = Store(":memory:")
    s.reset(seed.CONFIG)
    return s


class SpecTest(unittest.TestCase):
    def setUp(self):
        self.s = fresh()
        self.cfg = self.s.snapshot()
        connectors.DRILL.clear()
        connectors.BREAKER.reset()

    def test_mock_passes_contract(self):
        r = contract.run(connectors.MockBank(self.cfg), CIDS, month="2026-10", since="2026-09-01", repeat=2)
        self.assertTrue(r["ok"], [x for x in r["rows"] if not x["ok"]])
        checks = {x["check"].split("：")[-1] for x in r["rows"]}
        self.assertTrue({"欄位與型別", "前後一致", "查無此客戶回 404"} <= checks, checks)

    def test_validate_catches_contract_breaks(self):
        o = connectors.OP["cards"]["returns"]
        self.assertEqual(connectors.validate(o, [{"id": "A", "limit": 1, "used": 0, "status": "正常"}]), [])
        self.assertTrue(connectors.validate(o, [{"id": "A", "limit": "1", "used": 0, "status": "正常"}]))  # 型別
        self.assertTrue(connectors.validate(o, [{"id": "A", "limit": 1, "used": 0, "status": "FROZEN"}]))  # 列舉值以外
        self.assertTrue(connectors.validate(o, [{"id": "A", "used": 0, "status": "正常"}]))  # 缺必填
        self.assertTrue(connectors.validate(connectors.OP["statement"]["returns"], {"card": "A", "amount": 1, "min": 1, "due": "12/23", "autopay": True, "ebill": False}))

    def test_openapi_lists_every_op(self):
        doc = connectors.openapi()
        for o in connectors.OPS:
            self.assertIn(o["method"].lower(), doc["paths"][o["path"]])
            if o["kind"] == "write":
                names = [p["name"] for p in doc["paths"][o["path"]]["post"]["parameters"]]
                self.assertIn("Idempotency-Key", names)
        self.assertIn("required", doc["paths"]["/customers/{cid}/cards"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["items"])


class HttpConnectorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv, cls.core, cls.base = coremock.serve(token="core-secret")

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        self.s = fresh()
        self.cfg = self.s.snapshot()
        self.core.faults = {}
        connectors.DRILL.clear()
        connectors.BREAKER.reset()

    def hb(self, **k):
        return connectors.HttpBank(self.cfg, base=self.base, token="core-secret", **k)

    def test_http_passes_contract_including_writes(self):
        r = contract.run(self.hb(), CIDS, month="2026-10", repeat=2, write_cid="C003")
        self.assertTrue(r["ok"], [x for x in r["rows"] if not x["ok"]])
        self.assertTrue(any("Idempotency-Key" in x["check"] for x in r["rows"]))

    def test_http_customer_matches_mock(self):
        for cid in CIDS:
            m, h = connectors.MockBank(self.cfg).customer(cid), self.hb().customer(cid)
            for k in ("name", "tier", "cards", "bill", "ebill", "tx", "benefits", "registered", "reward", "points"):
                self.assertEqual(m.get(k), h.get(k), (cid, k))
            # 年費減免進度：模擬權益系統依 fee_months 從交易明細算出各卡累計（by_card），接口回的要和它一樣
            self.assertEqual(connectors.MockBank(self.cfg).fee_progress(cid), h.get("fee_progress"), (cid, "fee_progress"))

    def test_needs_service_token(self):
        with self.assertRaises(connectors.Unavailable):
            connectors.HttpBank(self.cfg, base=self.base, token="wrong").cards("C001")

    def test_unknown_customer_is_not_found(self):
        with self.assertRaises(connectors.NotFound):
            self.hb().customer("C999")
        with self.assertRaises(KeyError):  # 舊程式的 except KeyError 也接得住；合約測試走 spec_read，查無此客戶一定是 404
            self.hb().spec_read("cards", "C999")

    def test_one_system_down_only_hides_its_fields(self):
        self.core.faults = {"benefits": "down"}
        c = self.hb().customer("C001")
        self.assertEqual(c["tier"], "大戶")
        self.assertTrue(c["cards"])
        with self.assertRaises(connectors.Unavailable) as e:
            c.get("benefits")
        self.assertEqual(e.exception.system, "benefits")

    def test_bad_response_and_timeout_and_breaker(self):
        self.core.faults = {"billing": "bad"}
        with self.assertRaises(connectors.Unavailable):
            self.hb().statement("C001")
        self.assertIn("不合規格", connectors.STATS.view()["statement"]["last_err"])
        self.core.faults, self.core.slow_s = {"points": "slow"}, 1.0
        with self.assertRaises(connectors.Unavailable):
            self.hb(timeout=0.2).points("C001")
        self.core.faults = {"cards": "error"}
        for _ in range(5):  # 一次呼叫（含重試）算一次失敗，連續 5 次斷路
            with self.assertRaises(connectors.Unavailable):
                self.hb().cards("C001")
        self.assertIn("cards", connectors.BREAKER.view())  # 連續失敗：暫停呼叫
        n = self.core.hits.get("cards", 0)
        with self.assertRaises(connectors.Unavailable):
            self.hb().cards("C001")
        self.assertEqual(self.core.hits.get("cards", 0), n)  # 斷路中不再打行內系統

    def test_platform_over_http_and_remote_write(self):
        os.environ["FP_CORE_URL"], os.environ["FP_CORE_TOKEN"] = self.base, "core-secret"
        try:
            r = runtime.turn(self.s, "C001", "這期卡費多少")
            self.assertIn("NT$18,450", runtime.reply_text(r))
            r = runtime.turn(self.s, "C003", "我的卡被盜刷了")
            self.assertIn("先暫停這張卡", r["reply"]["actions"])
            ask = actions.ask(self.s, self.s.snapshot(), {"id": "u_pm"}, "C003", "先暫停這張卡", "cust", r["conv_id"])
            done = actions.perform(self.s, self.s.snapshot(), {"id": "u_pm"}, "C003", "先暫停這張卡", "cust", r["conv_id"], ask["token"])
            self.assertTrue(done["changed"]["core_request_ids"])
            self.assertTrue(self.core.cfg["mock_customers"]["C003"]["frozen"])  # 狀態在行內系統，不在平台的資料庫
            self.assertFalse(self.s.snapshot()["mock_customers"]["C003"].get("frozen"))
            self.assertIn("行內系統交易序號：CORE-", self.s.q("SELECT detail FROM audit WHERE action='代客戶辦理' ORDER BY id DESC LIMIT 1")[0]["detail"])
            self.assertEqual(self.s.q("SELECT result FROM consents ORDER BY id DESC LIMIT 1")[0]["result"], "完成")
        finally:
            os.environ.pop("FP_CORE_URL", None)
            os.environ.pop("FP_CORE_TOKEN", None)
            self.core.cfg["mock_customers"]["C003"]["frozen"] = []


class ReviewFixTest(unittest.TestCase):
    """獨立審查（2026-12-03）提出的必修。"""

    @classmethod
    def setUpClass(cls):
        cls.srv, cls.core, cls.base = coremock.serve()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        self.s = fresh()
        self.core.faults = {}
        self.core.hits = {}
        connectors.DRILL.clear()
        connectors.BREAKER.reset()
        os.environ["FP_CORE_URL"] = self.base

    def tearDown(self):
        os.environ.pop("FP_CORE_URL", None)
        os.environ.pop("FP_CORE_TIMEOUT", None)
        self.core.faults, self.core.tripped = {}, False
        self.core.cfg["mock_customers"]["C003"]["frozen"] = []

    def test_greeting_only_calls_profile(self):
        runtime.turn(self.s, "C001", "你好")
        self.assertIn("profile", self.core.hits)
        self.assertFalse({"transactions", "statement", "benefits", "campaigns", "points"} & set(self.core.hits), self.core.hits)  # 用到才查

    def test_cards_404_for_known_customer_is_not_a_crash(self):
        self.core.faults = {"cards": "missing"}
        r = runtime.turn(self.s, "C001", "額度還剩多少")
        self.assertIn("查不到", runtime.reply_text(r))

    def test_restore_when_cards_down_does_not_say_report_lost(self):
        connectors.drill("cards", "down", 1)
        t = runtime.reply_text(runtime.turn(self.s, "C001", "我的卡找到了，恢復這張卡"))
        self.assertIn("查不到", t)
        self.assertNotIn("掛失", t)

    def _freeze_ask(self):
        r = runtime.turn(self.s, "C003", "我的卡被盜刷了")
        ask = actions.ask(self.s, self.s.snapshot(), {"id": "u_pm"}, "C003", "先暫停這張卡", "cust", r["conv_id"])
        return r, ask

    def test_slow_write_is_verified_not_reported_as_failed(self):
        r, ask = self._freeze_ask()
        self.core.faults, self.core.slow_s = {"cards": "slow_write"}, 1.2
        os.environ["FP_CORE_TIMEOUT"] = "0.4"
        done = actions.perform(self.s, self.s.snapshot(), {"id": "u_pm"}, "C003", "先暫停這張卡", "cust", r["conv_id"], ask["token"])
        self.assertTrue(done["done"])  # 行內其實辦好了：重查狀態後照實回「已暫停」
        self.assertEqual(self.s.q("SELECT result FROM consents ORDER BY id DESC LIMIT 1")[0]["result"], "完成")

    def test_write_unknown_result_is_recorded_as_unconfirmed(self):
        r, ask = self._freeze_ask()
        self.core.faults, self.core.tripped = {"cards": "lost"}, False  # 辦好的那一刻斷線，之後重查也查不到
        with self.assertRaises(actions.ActionError) as e:
            actions.perform(self.s, self.s.snapshot(), {"id": "u_pm"}, "C003", "先暫停這張卡", "cust", r["conv_id"], ask["token"])
        self.assertIn("還在確認", str(e.exception))
        self.assertTrue(self.s.q("SELECT result FROM consents ORDER BY id DESC LIMIT 1")[0]["result"].startswith("結果未確認"))

    def test_idempotency_key_is_unique_per_consent_and_customer(self):
        r, ask = self._freeze_ask()
        actions.perform(self.s, self.s.snapshot(), {"id": "u_pm"}, "C003", "先暫停這張卡", "cust", r["conv_id"], ask["token"])
        keys = [k for k in self.core.idem if k.startswith("fp-C003-")]
        self.assertEqual(len(keys), 1)
        self.assertGreater(len(keys[0]), 40)
        s2 = fresh()  # 換一個新資料庫（流水號從頭來）也不會撞到同一把鍵
        self.core.cfg["mock_customers"]["C003"]["frozen"] = []
        r2 = runtime.turn(s2, "C003", "我的卡被盜刷了")
        a2 = actions.ask(s2, s2.snapshot(), {"id": "u_pm"}, "C003", "先暫停這張卡", "cust", r2["conv_id"])
        actions.perform(s2, s2.snapshot(), {"id": "u_pm"}, "C003", "先暫停這張卡", "cust", r2["conv_id"], a2["token"])
        self.assertEqual(len([k for k in self.core.idem if k.startswith("fp-C003-")]), 2)
        self.assertTrue(self.core.cfg["mock_customers"]["C003"]["frozen"])

    def test_token_needs_https_and_no_redirect(self):
        with self.assertRaises(ValueError):
            connectors.HttpBank(self.s.snapshot(), base="http://core.example", token="x")
        connectors.HttpBank(self.s.snapshot(), base="https://core.example", token="x")

    def test_breaker_half_open_lets_one_probe(self):
        b = connectors._Breaker(fails=2, cool_s=0.05)
        b.fail("x")
        b.fail("x")
        self.assertTrue(b.check("x"))
        import time
        time.sleep(0.06)
        self.assertEqual(b.check("x"), 0)  # 試探的那一個
        self.assertTrue(b.check("x"))      # 其他還在等
        b.fail("x")
        self.assertTrue(b.check("x"))      # 試探失敗：再斷一輪
        time.sleep(0.06)
        self.assertEqual(b.check("x"), 0)
        b.ok("x")
        self.assertEqual(b.check("x"), 0)


class DegradeTest(unittest.TestCase):
    """行內系統查不到時：用到它的那一段照實說查不到，其他照常；不能把查不到當成 0 或「沒有」。"""

    def setUp(self):
        self.s = fresh()
        connectors.DRILL.clear()

    def tearDown(self):
        connectors.DRILL.clear()

    def test_benefits_down(self):
        connectors.drill("benefits", "down", 1)
        r = runtime.turn(self.s, "C001", "機場貴賓室還可以用幾次")
        t = runtime.reply_text(r)
        self.assertIn("查不到您的權益系統資料", t)
        self.assertNotIn("4 次", t)
        self.assertNotIn("0 次", t)
        self.assertIn("轉接客服", r["reply"]["actions"])
        self.assertFalse(r["meta"]["ok"])
        self.assertEqual(r["trace"]["core_down"][0]["name"], "權益系統")
        self.assertEqual(live.outcome(self.s.q("SELECT * FROM conversations WHERE id=?", (r["conv_id"],))[0], r["trace"]["guards"]), "系統查不到")
        r = runtime.turn(self.s, "C001", "幣倍卡年費多少")  # 不需要權益系統的問題照常
        self.assertIn("免年費", runtime.reply_text(r))
        self.assertNotIn("查不到", runtime.reply_text(r))
        self.assertTrue(r["meta"]["ok"])

    def test_fraud_when_cards_down_gives_hotline(self):
        connectors.drill("cards", "down", 1)
        r = runtime.turn(self.s, "C001", "我的卡被盜刷了")
        t = runtime.reply_text(r)
        self.assertIn("02-2528-7776", t)
        self.assertTrue(r["meta"]["handoff"])
        self.assertNotIn("先暫停這張卡", r["reply"]["actions"])

    def test_profile_down_still_answers_knowledge(self):
        connectors.drill("cif", "down", 1)
        r = runtime.turn(self.s, "C001", "幣倍卡年費多少")
        self.assertIn("免年費", runtime.reply_text(r))

    def test_profile_down_overseas_does_not_crash(self):
        """客戶主檔斷線時問「東京刷哪張」：原本在個人化步驟讀外幣帳戶時丟錯（整則 500），要改說查不到。"""
        cfg = self.s.snapshot()
        r = runtime.turn(self.s, "C001", "下週去東京刷哪張", log=False, bank=connectors.MockBank(cfg, down={"cif": "斷線"}))
        self.assertIn("查不到您的客戶主檔資料", runtime.reply_text(r))

    def test_apply_when_cards_down_gives_public_link(self):
        cfg = self.s.snapshot()
        r = runtime.turn(self.s, "C002", "我要申請幣倍卡", log=False, bank=connectors.MockBank(cfg, down={"cards": "斷線"}))
        t = runtime.reply_text(r)
        self.assertIn("dual-currency-card.html", t)  # 申辦入口是公開資訊，照給
        self.assertIn("查不到您的持卡資料", t)  # 但不說客戶有沒有這張
        self.assertNotIn("您已經持有**", t)
        self.assertNotIn("您已經持有永豐", t)
        self.assertEqual(r["trace"]["degraded"], ["發卡系統"])

    def test_reco_skips_only_rules_needing_missing_data(self):
        """帳務查不到：用到消費資料的規則跳過（寫明原因），其他規則照推；客戶主檔或發卡查不到：不推。"""
        from fp import reco
        cfg = self.s.snapshot()
        full = reco.recommend(cfg, connectors.MockBank(cfg), "C001", {}, ())
        part = reco.recommend(cfg, connectors.MockBank(cfg, down={"billing": "斷線"}), "C001", {}, ())
        self.assertTrue(part["list"], "帳務斷線時首頁仍要有推薦")
        self.assertIn("billing", part["down"])
        self.assertTrue(any("帳務系統資料查不到" in e["reason"] for e in part["excluded"]))
        self.assertNotEqual(full["list"][0]["offer_id"], part["list"][0]["offer_id"])  # 原本第一名要用消費資料，被跳過
        for sid in ("cif", "cards"):
            with self.assertRaises(connectors.Unavailable):
                reco.recommend(cfg, connectors.MockBank(cfg, down={sid: "斷線"}), "C001", {}, ())
        h = runtime.home(self.s, "C001")
        self.assertNotIn("partial", h)

    def test_fraud_when_billing_down_still_offers_freeze(self):
        """帳務斷線（查不到最近一筆交易）：發卡系統還在，盜刷照樣先給暫停按鈕（持多張就暫停全部），不說「沒辦法暫停」。"""
        cfg = self.s.snapshot()
        r = runtime.turn(self.s, "C001", "這筆不是我刷的", log=False, bank=connectors.MockBank(cfg, down={"billing": "斷線"}))
        t = runtime.reply_text(r)
        self.assertNotIn("沒辦法在這裡幫您暫停", t)
        self.assertIn("查不到您的交易明細", t)
        self.assertTrue(any("暫停" in a for a in r["reply"]["actions"]), r["reply"]["actions"])
        self.assertTrue(r["meta"]["handoff"])

    def test_apply_when_activity_down_not_refused(self):
        """活動登錄斷線不影響「要辦卡」：被跳過的是活動類規則，不是推卡的規則，不能整段說查不到。"""
        cfg = self.s.snapshot()
        r = runtime.turn(self.s, "C001", "我要辦卡", log=False, bank=connectors.MockBank(cfg, down={"campaigns": "斷線"}))
        self.assertNotIn("查不到您的活動登錄資料", runtime.reply_text(r))

    def test_reco_skill_does_not_claim_needs_met_on_partial_data(self):
        """推薦辦卡：規則因為查不到資料被跳過、又沒有其他推薦時，不能說「持有的卡已經符合需求」。"""
        cfg = self.s.snapshot()
        r = runtime.turn(self.s, "C003", "推薦我一張卡", log=False, bank=connectors.MockBank(cfg, down={"billing": "斷線"}))
        t = runtime.reply_text(r)
        self.assertNotIn("已經符合主要需求", t)

    def test_outage_map_no_errors(self):
        """斷線影響範圍：每個系統單獨斷線 × 每一題，沒有一格是「出錯」；不受全站演練影響、也不改全站演練。"""
        from fp import outage
        connectors.drill("benefits", "down", 1)
        connectors.STATS.reset()
        im = outage.run(self.s)
        self.assertEqual(connectors.STATS.view(), {})  # 不算進這台伺服器的實測數字
        self.assertEqual(im["errors"], 0, [(r["topic"], c, x["text"]) for r in im["rows"] for c, x in r["cells"].items() if x["kind"] == "error"])
        self.assertEqual(list(connectors.drills()), ["benefits"])
        rows = {r["topic"]: r["cells"] for r in im["rows"]}
        self.assertEqual({k: v["kind"] for k, v in rows["出國刷哪張"].items()}["none"], "ok")
        self.assertEqual(rows["出國刷哪張"]["cif"]["kind"], "down")
        self.assertEqual(rows["貴賓室次數"]["none"]["kind"], "ok")  # 「全部正常」欄不受全站演練（權益系統斷線）影響
        self.assertEqual(rows["貴賓室次數"]["benefits"]["kind"], "down")
        self.assertEqual(rows["年費（公開資訊）"]["benefits"]["kind"], "ok")
        self.assertEqual(rows["申辦入口"]["cards"]["kind"], "partial")
        self.assertIn(rows["App 首頁推薦"]["billing"]["kind"], ("ok", "partial"))
        self.assertEqual(rows["App 首頁推薦"]["cards"]["kind"], "down")
        self.assertIn("02-2528-7776", rows["盜刷（急事）"]["cards"]["text"] + rows["卡片遺失（急事）"]["cards"]["text"])
        self.assertEqual(rows["回饋規則（公開資訊）"]["campaigns"]["kind"], "mixed")  # 個人累積查不到、公開規則照講：不能整格算查不到
        self.assertEqual(rows["出國刷哪張"]["billing"]["kind"], "partial")  # 帳務查不到：照樣比回饋，等級加碼的任務狀態照實說查不到（ROADMAP 00-0）
        self.assertEqual(rows["出國刷哪張"]["campaigns"]["kind"], "partial")  # 活動登錄查不到：照樣比回饋，活動任務狀態照實說查不到
        for s_ in im["summary"]:
            self.assertGreater(s_["still"], 0, s_["name"])
        self.assertFalse(outage.last(self.s)["stale"])
        self.assertEqual(self.s.q("SELECT COUNT(*) n FROM conversations")[0]["n"], 0)  # 不寫對話紀錄

    def test_drill_does_not_touch_background_banks(self):
        connectors.drill("cards", "down", 1)
        self.assertTrue(connectors.MockBank(self.s.snapshot()).cards("C001"))  # 背景計算（母體索引、擂台）不受演練影響
        with self.assertRaises(connectors.Unavailable):
            connectors.bank(self.s.snapshot()).cards("C001")
        connectors.drill("cards", "")
        self.assertEqual(connectors.drills(), {})


class ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = server.make_store(":memory:", reset=True)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        connectors.DRILL.clear()

    def setUp(self):
        ratelimit.reset()

    def http(self, method, path, body=None, user="u_data"):
        h = {"Content-Type": "application/json", "X-User": user, "X-FP-Request": "1"}
        req = urllib.request.Request(self.base + path, method=method, data=json.dumps(body).encode() if body is not None else None, headers=h)
        try:
            with urllib.request.urlopen(req) as r:
                raw = r.read()
                return r.status, json.loads(raw) if "json" in r.headers.get("Content-Type", "") else raw
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_connectors_page_check_and_download(self):
        code, d = self.http("GET", "/api/connectors")
        self.assertEqual(code, 200)
        self.assertEqual(d["status"]["mode"], "mock")
        self.assertEqual(len(d["systems"]), len(connectors.SYSTEMS))
        code, d = self.http("POST", "/api/connectors/check", {})
        self.assertEqual(code, 200, d)
        self.assertTrue(d["last"]["ok"], [x for x in d["last"]["rows"] if not x["ok"]])
        self.assertEqual(self.http("POST", "/api/connectors/check", {}, user="u_pm")[0], 403)
        code, raw = self.http("GET", "/api/connectors/openapi.json")
        self.assertEqual(code, 200)
        self.assertIn("/customers/{cid}/cards", (raw if isinstance(raw, dict) else json.loads(raw))["paths"])

    def test_impact_api(self):
        code, d = self.http("POST", "/api/connectors/impact", {})
        self.assertEqual(code, 200, d)
        self.assertEqual(d["impact"]["errors"], 0)
        self.assertEqual(self.http("GET", "/api/connectors")[1]["impact"]["cells"], d["impact"]["cells"])
        self.assertEqual(self.http("POST", "/api/connectors/impact", {}, user="u_pm")[0], 403)
        self.assertTrue(self.s.q("SELECT 1 FROM audit WHERE action='斷線影響範圍演練'"))

    def test_drill_and_chat(self):
        code, d = self.http("POST", "/api/connectors/drill", {"system": "benefits", "mode": "down", "minutes": 1})
        self.assertEqual(code, 200, d)
        self.assertIn("benefits", d["drills"])
        code, r = self.http("POST", "/api/chat", {"customer": "C001", "text": "機場貴賓室還可以用幾次", "channel": "cust"})
        self.assertEqual(code, 200, r)
        self.assertIn("查不到您的權益系統資料", json.dumps(r["reply"], ensure_ascii=False))
        code, c = self.http("GET", "/api/customer/C001")  # 管理畫面的客戶 360 不受演練影響
        self.assertEqual(code, 200)
        self.assertEqual(self.http("POST", "/api/connectors/drill", {"system": "nope", "mode": "down"})[0], 400)
        self.assertEqual(self.http("POST", "/api/connectors/drill", {"system": "cards", "mode": "down"}, user="u_pm")[0], 403)  # 業務不能開
        self.assertEqual(self.http("POST", "/api/connectors/drill", {"system": "cards", "mode": "down", "minutes": "abc"})[0], 400)
        self.assertEqual(self.http("POST", "/api/connectors/drill", {"system": "*", "mode": ""}, user="u_pm")[0], 200)  # 全部結束：誰都可以
        self.http("POST", "/api/connectors/drill", {"system": "benefits", "mode": ""})
        self.assertEqual(connectors.drills(), {})


if __name__ == "__main__":
    unittest.main()
