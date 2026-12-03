"""先給規則回答、模型答完再補：有接模型時，畫面先拿到規則模式的答案（不寫紀錄），真正的一則在背景跑完再換上。"""
import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fake_llm  # noqa: E402
import server  # noqa: E402
from fp import llm, planner, ratelimit  # noqa: E402


class ProgressiveTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = server.make_store(":memory:", reset=True)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.old = llm.CONN
        cls.fake, _ = fake_llm.make(delay=0.6)
        llm.CONN = llm.Connection(env={})
        llm.CONN.update({"mode": "local", "local": {"base_url": f"http://127.0.0.1:{cls.fake.server_address[1]}/v1"}})
        planner.BREAKER.update(fails=0, until=0.0)

    @classmethod
    def tearDownClass(cls):
        llm.CONN = cls.old
        cls.fake.shutdown()
        cls.srv.shutdown()

    def setUp(self):
        ratelimit.reset()  # 同一個伺服器模組被前面的測試連打過：每題從頭算限流

    def call(self, method, path, body=None, user="u_pm"):
        req = urllib.request.Request(self.base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json", "X-User": user})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def wait(self, job, user="u_pm"):
        for _ in range(100):
            code, f = self.call("GET", "/api/chat/pending/" + job, user=user)
            if f.get("status") != "running":
                return code, f
            time.sleep(0.1)
        self.fail("背景回覆沒有完成")

    def n(self):
        return self.s.q("SELECT COUNT(*) n FROM conversations")[0]["n"]

    def text(self, r):
        return "".join(b["text"] for b in r["reply"]["blocks"])

    def test_rule_answer_first_then_model(self):
        n0 = self.n()
        t0 = time.time()
        code, r = self.call("POST", "/api/chat", {"customer": "C001", "text": "下週去東京，刷哪張卡最划算？額度夠嗎？", "progressive": True})
        self.assertEqual(code, 200)
        self.assertLess(time.time() - t0, 0.5)                          # 不等模型（假模型每次 0.6 秒）
        self.assertTrue(r["preview"] and r["pending"])
        self.assertIsNone(r["conv_id"])
        self.assertNotIn("喔", self.text(r))                             # 這是規則模式的答案
        self.assertEqual(r["reply"]["actions"], [])                      # 按鈕等真正那一則回來才給
        self.assertEqual(self.n(), n0)                                   # 預覽不寫紀錄
        self.assertEqual(self.call("GET", "/api/chat/pending/" + r["pending"], user="u_mgr")[0], 404)   # 別人拿不到
        code, f = self.wait(r["pending"])
        self.assertEqual((code, f["status"]), (200, "done"))
        self.assertIn("喔", self.text(f))                                # 模型潤飾過的
        self.assertTrue(f["conv_id"])
        self.assertEqual(f["session_id"], r["session_id"])
        self.assertEqual(self.n(), n0 + 1)                               # 只記一則
        self.assertEqual(self.call("GET", "/api/chat/pending/" + r["pending"])[0], 404)  # 拿過就沒了
        code, r2 = self.call("POST", "/api/chat", {"customer": "C001", "text": "大概 5 萬", "session_id": r["session_id"], "progressive": True})
        self.assertIn("還差", self.text(r2))                             # 承接上一題（對話狀態由背景那一則存好）
        self.wait(r2["pending"])

    def test_follow_up_sent_before_first_finished_still_connects(self):
        code, r = self.call("POST", "/api/chat", {"customer": "C003", "text": "下週去東京，刷哪張卡最划算？額度夠嗎？", "progressive": True})
        code, r2 = self.call("POST", "/api/chat", {"customer": "C003", "text": "大概 5 萬", "session_id": r["session_id"], "progressive": True})  # 第一題還沒存好就送第二題
        self.assertFalse(r2.get("pending"))                              # 前一題還在背景跑：不先給預覽（預覽會讀到舊狀態，獨立審查）
        self.assertIn("50,000", self.text(r2))                           # 同一段對話排隊：第二題等第一題存好狀態才答
        self.wait(r["pending"])

    def test_preview_is_kept_and_failure_still_records(self):
        code, r = self.call("POST", "/api/chat", {"customer": "C002", "text": "上個月刷了多少？", "progressive": True})
        code, f = self.wait(r["pending"])
        tr = json.loads(self.s.q("SELECT spans FROM traces WHERE conv_id=?", (f["conv_id"],))[0]["spans"])
        self.assertTrue(tr["preview"]["text"])                           # 客戶先看過的規則答案留在軌跡裡
        n0 = self.n()
        orig = server._chat_final
        calls = []

        def boom(*a, **k):
            calls.append(k.get("polish", True))
            if k.get("polish", True):
                raise RuntimeError("模型那一則出錯")
            return orig(*a, **k)
        server._chat_final = boom
        try:
            code, r = self.call("POST", "/api/chat", {"customer": "C002", "text": "這期卡費多少？", "progressive": True})
            code, f = self.wait(r["pending"])
        finally:
            server._chat_final = orig
        self.assertEqual((f["status"], f.get("fallback")), ("done", True))
        self.assertEqual(self.n(), n0 + 1)                               # 背景失敗也補記規則版：不會「看過卻沒紀錄」
        self.assertEqual(calls, [True, False])

    def test_pending_full_falls_back_to_direct_answer(self):
        old = server.PENDING_MAX
        server.PENDING_MAX = 0
        try:
            code, r = self.call("POST", "/api/chat", {"customer": "C001", "text": "這期卡費多少？", "progressive": True})
        finally:
            server.PENDING_MAX = old
        self.assertFalse(r.get("pending"))
        self.assertTrue(r["conv_id"])

    def test_high_risk_is_answered_directly(self):
        code, r = self.call("POST", "/api/chat", {"customer": "C001", "text": "我的卡被盜刷了", "progressive": True})
        self.assertEqual(code, 200)
        self.assertFalse(r.get("pending"))
        self.assertTrue(r["conv_id"])

    def test_without_flag_is_unchanged(self):
        code, r = self.call("POST", "/api/chat", {"customer": "C002", "text": "這期卡費多少？"})
        self.assertFalse(r.get("pending"))
        self.assertIn("喔", self.text(r))


if __name__ == "__main__":
    unittest.main()


class V1ProgressiveTest(unittest.TestCase):
    """主線 6：App 也能先回後補——/v1/chat 帶 progressive=true，先拿規則答案，模型答完用 poll_url 來拿。"""

    @classmethod
    def setUpClass(cls):
        from fp import apigw
        cls.s = server.make_store(":memory:", reset=True)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.old = llm.CONN
        cls.fake, _ = fake_llm.make(delay=0.6)
        llm.CONN = llm.Connection(env={})
        llm.CONN.update({"mode": "local", "local": {"base_url": f"http://127.0.0.1:{cls.fake.server_address[1]}/v1"}})
        planner.BREAKER.update(fails=0, until=0.0)
        cls.key = apigw.issue(cls.s, cls.s.snapshot(), "app_backend", "測試")

    @classmethod
    def tearDownClass(cls):
        llm.CONN = cls.old
        cls.fake.shutdown()
        cls.srv.shutdown()

    def setUp(self):
        from fp import apigw
        ratelimit.reset()
        apigw._hits.clear()

    def call(self, method, path, body=None, cid="C001"):
        from fp import identity
        h = {"Content-Type": "application/json", "Authorization": "Bearer " + self.key, "X-Customer-Token": identity.sign(cid)}
        req = urllib.request.Request(self.base + path, method=method, data=json.dumps(body).encode() if body is not None else None, headers=h)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def wait(self, url, cid="C001"):
        for _ in range(100):
            code, f = self.call("GET", url, cid=cid)
            if f.get("status") != "running":
                return code, f
            time.sleep(0.1)
        self.fail("背景回覆沒有完成")

    def test_v1_rule_answer_first_then_model(self):
        from fp import identity
        n0 = self.s.q("SELECT COUNT(*) n FROM conversations")[0]["n"]
        t0 = time.time()
        code, r = self.call("POST", "/v1/chat", {"customer_token": identity.sign("C001"), "text": "下週去東京，刷哪張卡最划算？額度夠嗎？", "progressive": True})
        self.assertEqual(code, 200, r)
        self.assertLess(time.time() - t0, 0.5)
        self.assertTrue(r["preview"])
        self.assertEqual((r["actions"], r["action_items"], r["conversation_ref"], r["generated_by"]), ([], [], "", "rules"))
        self.assertTrue(r["pending"]["poll_url"].startswith("/v1/chat/pending/"))
        self.assertNotIn("trace", r)
        self.assertEqual(self.call("GET", r["pending"]["poll_url"], cid="C002")[0], 404)  # 別的客戶拿不到
        code, f = self.wait(r["pending"]["poll_url"])
        self.assertEqual((code, f["status"], f["replaces_preview"]), (200, "done", True))
        self.assertTrue(f["conversation_ref"])
        self.assertEqual(f["session_id"], r["session_id"])
        self.assertEqual(self.s.q("SELECT COUNT(*) n FROM conversations")[0]["n"], n0 + 1)
        self.assertFalse({"trace", "spans", "meta"} & set(f))  # 內部欄位不外流
        self.assertEqual(self.call("GET", r["pending"]["poll_url"])[0], 404)  # 拿過就沒了

    def test_v1_shares_core_lookups_and_switch_off(self):
        from fp import connectors, identity
        made = []
        orig = connectors.bank

        def counting(cfg, drill=True):
            made.append(1)
            return orig(cfg, drill)
        server.connectors.bank = counting
        try:
            code, r = self.call("POST", "/v1/chat", {"customer_token": identity.sign("C003"), "text": "這期卡費多少？", "progressive": True}, cid="C003")
            self.wait(r["pending"]["poll_url"], cid="C003")
        finally:
            server.connectors.bank = orig
        self.assertEqual(len(made), 1)  # 預覽與背景那一則共用同一個連接器：行內系統只查一次
        host = dict(self.s.snapshot()["settings"]["host"], progressive=False)
        self.s.put("settings", "host", host, "測試")
        try:
            code, r = self.call("POST", "/v1/chat", {"customer_token": identity.sign("C001"), "text": "這期卡費多少？", "progressive": True})
            self.assertFalse(r.get("pending"))
            self.assertTrue(r["conversation_ref"])
        finally:
            self.s.put("settings", "host", dict(host, progressive=True), "測試")

    def test_v1_high_risk_and_no_flag_answer_directly(self):
        from fp import identity
        code, r = self.call("POST", "/v1/chat", {"customer_token": identity.sign("C002"), "text": "我的卡被盜刷了", "progressive": True}, cid="C002")
        self.assertFalse(r.get("pending"))
        self.assertTrue(r["handoff"])
        code, r = self.call("POST", "/v1/chat", {"customer_token": identity.sign("C002"), "text": "這期卡費多少？"}, cid="C002")
        self.assertFalse(r.get("pending"))
        self.assertTrue(r["conversation_ref"])


class V1ProgressiveQuotaTest(V1ProgressiveTest):
    """獨立審查：限流只算一次、輪詢不算用量、追問不讀舊狀態。"""

    def test_v1_rule_answer_first_then_model(self):
        from fp import identity
        used = lambda: self.s.q("SELECT COALESCE(SUM(calls),0) n FROM api_usage")[0]["n"]
        u0 = used()
        code, r = self.call("POST", "/v1/chat", {"customer_token": identity.sign("C001"), "text": "這期卡費多少？", "progressive": True})
        self.wait(r["pending"]["poll_url"])
        self.assertEqual(used() - u0, 1)  # 輪詢好幾次，用量只算發問那一次

    def test_v1_shares_core_lookups_and_switch_off(self):
        from fp import identity
        orig = server.ratelimit.check
        n = []

        def counting(cfg, kind, key):
            if kind == "v1_customer":
                n.append(key)
            return orig(cfg, kind, key)
        server.ratelimit.check = counting
        try:
            self.call("POST", "/v1/chat", {"customer_token": identity.sign("C002"), "text": "我的卡被盜刷了", "progressive": True}, cid="C002")
        finally:
            server.ratelimit.check = orig
        self.assertEqual(len(n), 1)  # 高風險改走一次回完整答案：每位客戶的限流只算一次

    def test_v1_high_risk_and_no_flag_answer_directly(self):
        from fp import identity
        code, r = self.call("POST", "/v1/chat", {"customer_token": identity.sign("C003"), "text": "下週去東京，刷哪張卡最划算？額度夠嗎？", "progressive": True}, cid="C003")
        code, r2 = self.call("POST", "/v1/chat", {"customer_token": identity.sign("C003"), "text": "大概 5 萬", "session_id": r["session_id"], "progressive": True}, cid="C003")
        self.assertFalse(r2.get("pending"))  # 前一題還在背景跑：不給預覽（會讀到舊狀態），直接排隊等完整答案
        self.assertIn("50,000", json.dumps(r2["messages"], ensure_ascii=False))
        self.wait(r["pending"]["poll_url"], cid="C003")


class EmbedProgressiveTest(V1ProgressiveTest):
    """App 嵌入頁也先回後補（同一套背景回答，只認這位客戶的工作階段）。"""

    def test_v1_rule_answer_first_then_model(self):
        from fp import embed, identity
        code, t = self.call("POST", "/v1/embed/sessions", {"customer_token": identity.sign("C001")})
        req = lambda path, body, tok=None: urllib.request.Request(self.base + path, method="POST", data=json.dumps(body).encode(),
                                                                  headers={"Content-Type": "application/json", **({"Authorization": "Bearer " + tok} if tok else {})})
        with urllib.request.urlopen(req("/embed/api/start", {"ticket": t["ticket"]})) as r:
            tok = json.loads(r.read())["session_token"]
        with urllib.request.urlopen(req("/embed/api/chat", {"text": "下週去東京，刷哪張卡最划算？額度夠嗎？"}, tok)) as r:
            p = json.loads(r.read())
        self.assertTrue(p["preview"] and p["pending"])
        for _ in range(100):
            with urllib.request.urlopen(req("/embed/api/pending", {"id": p["pending"]["id"]}, tok)) as r:
                f = json.loads(r.read())
            if f["status"] != "running":
                break
            time.sleep(0.1)
        self.assertEqual((f["status"], f["replaces_preview"]), ("done", True))
        self.assertTrue(f["conversation_ref"])

    def test_v1_shares_core_lookups_and_switch_off(self):
        pass

    def test_v1_high_risk_and_no_flag_answer_directly(self):
        pass
