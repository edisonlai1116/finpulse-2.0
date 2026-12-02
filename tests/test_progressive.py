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
from fp import llm, planner  # noqa: E402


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
