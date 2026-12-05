"""資安告警直接推送（fp/secalert.py）：待送清單、Webhook 送出與重試、內容不含個資、同一客戶多次作廢告警、測試按鈕權限。"""
import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("FP_POP_N", "30000")
import server  # noqa: E402
from fp import accounts, observe, ratelimit, secalert, stepup  # noqa: E402
from fp.store import Store  # noqa: E402
from fp import seed  # noqa: E402

GOT = []


class Sink(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        GOT.append({"body": json.loads(self.rfile.read(n)), "auth": self.headers.get("Authorization"), "key": self.headers.get("Idempotency-Key")})
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


ENV_KEYS = ("FP_ALERT_WEBHOOK", "FP_ALERT_WEBHOOK_TOKEN", "FP_ALERT_SMTP", "FP_ALERT_MAIL_TO")


class SecAlertTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sink = ThreadingHTTPServer(("127.0.0.1", 0), Sink)
        threading.Thread(target=cls.sink.serve_forever, daemon=True).start()
        cls.hook = f"http://127.0.0.1:{cls.sink.server_address[1]}/hook"

    @classmethod
    def tearDownClass(cls):
        cls.sink.shutdown()

    def setUp(self):
        self.env = {k: os.environ.pop(k, None) for k in ENV_KEYS}
        self.s = server.make_store(":memory:", reset=True)
        GOT.clear()
        secalert.INBOX.clear()

    def tearDown(self):
        for k, v in self.env.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v

    def rows(self):
        return [dict(r) for r in self.s.q("SELECT * FROM alert_out ORDER BY id")]

    def test_demo_without_channel_goes_to_mock_inbox(self):
        aid = secalert.raise_alert(self.s, {"name": "王小明", "role_name": "業務 PM"}, "短時間查看多位客戶", "C001、C002", "細節",
                                   summary="有一位業務 PM 在 10 分鐘內查看超過 20 位客戶")
        a = self.s.q("SELECT * FROM audit WHERE id=?", (aid,))[0]
        self.assertEqual(a["action"], "告警：短時間查看多位客戶")
        r = self.rows()
        self.assertEqual([x["status"] for x in r], [secalert.MOCK])
        self.assertEqual(secalert.INBOX[0]["audit_seq"], aid)
        self.assertEqual(secalert.send_due(self.s), (0, 0))  # 模擬收件匣不送出去

    def test_webhook_delivery_without_pii(self):
        accounts.set_mode(self.s, "accounts")  # 示範模式一律只進模擬收件匣
        os.environ["FP_ALERT_WEBHOOK"] = self.hook
        os.environ["FP_ALERT_WEBHOOK_TOKEN"] = "tok-123"
        aid = secalert.raise_alert(self.s, {"name": "王小明", "role_name": "業務 PM"}, "短時間查看多位客戶", "C001、C002", "客戶 C001 王先生",
                                   summary="有一位業務 PM 在 10 分鐘內查看超過 20 位客戶")
        self.assertEqual(secalert.send_due(self.s), (1, 0))
        self.assertEqual(len(GOT), 1)
        b = GOT[0]["body"]
        self.assertEqual(b["audit_seq"], aid)
        self.assertIn("稽核序號", b["text"])
        self.assertEqual(GOT[0]["auth"], "Bearer tok-123")
        self.assertEqual(GOT[0]["key"], f"finpulse-alert-{aid}")
        raw = json.dumps(b, ensure_ascii=False)
        for pii in ("C001", "王小明", "王先生"):  # 客戶代號、員工姓名、客戶稱呼都不送出去
            self.assertNotIn(pii, raw)
        self.assertEqual(self.rows()[0]["status"], secalert.SENT)
        self.assertEqual(secalert.send_due(self.s), (0, 0))  # 已送的不會再送

    def test_retry_then_give_up_and_metrics_alert(self):
        accounts.set_mode(self.s, "accounts")  # 示範模式一律只進模擬收件匣
        os.environ["FP_ALERT_WEBHOOK"] = "http://127.0.0.1:9/nowhere"  # 連不上
        secalert.raise_alert(self.s, "system", "稽核紀錄驗證失敗", "第 3 筆", "x", summary="稽核紀錄第 3 筆驗證失敗")
        t = time.time()
        for i in range(secalert.MAX_TRIES):
            ok, bad = secalert.send_due(self.s, now=t + 10000 * (i + 1))
            self.assertEqual((ok, bad), (0, 1))
        r = self.rows()[0]
        self.assertEqual(r["status"], secalert.GAVE_UP)
        self.assertEqual(r["tries"], secalert.MAX_TRIES)
        self.assertEqual(r["last_error"], "連不上或逾時")
        m = secalert.metrics(self.s)
        self.assertEqual(m["failed"], 1)
        v = observe.view(self.s, self.s.snapshot())
        self.assertTrue(next(a for a in v["alerts"] if a["name"] == "FinPulseAlertPushFailed")["firing"])
        self.assertIn("finpulse_security_alert_push_failed_total 1", observe.render(self.s))

    def test_https_only(self):
        accounts.set_mode(self.s, "accounts")  # 示範模式一律只進模擬收件匣
        os.environ["FP_ALERT_WEBHOOK"] = "http://soc.example.com/hook"
        self.assertIn("不是 https", secalert.channels()[0][1])
        secalert.raise_alert(self.s, "system", "x", summary="x")
        self.assertEqual(secalert.send_due(self.s), (0, 1))

    def test_demo_mode_never_uses_real_channel(self):
        os.environ["FP_ALERT_WEBHOOK"] = self.hook
        secalert.raise_alert(self.s, "system", "x", summary="x")
        self.assertEqual([r["status"] for r in self.rows()], [secalert.MOCK])
        secalert.send_due(self.s)
        self.assertEqual(GOT, [])

    def test_flood_is_merged(self):
        """同一種告警同一個人 10 分鐘只推一則、全平台每小時有上限；其餘照寫稽核、推送標已合併，下一則附合併數。"""
        accounts.set_mode(self.s, "accounts")
        os.environ["FP_ALERT_WEBHOOK"] = self.hook
        u = {"id": "u_pm", "name": "陳專員", "role_name": "業務 PM"}
        for i in range(20):
            secalert.raise_alert(self.s, u, "一次列出大量對話紀錄", f"{500 + i} 則", summary="有一位業務 PM 一次列出大量對話")
        secalert.send_due(self.s)
        self.assertEqual(len(GOT), 1)
        self.assertEqual(self.s.q("SELECT COUNT(*) n FROM audit WHERE action='告警：一次列出大量對話紀錄'")[0]["n"], 20)  # 稽核每一筆都在
        self.assertEqual(self.s.q("SELECT COUNT(*) n FROM alert_out WHERE status=?", (secalert.MERGED,))[0]["n"], 19)
        for i in range(secalert.PER_HOUR + 5):  # 很多不同的人：每小時上限
            secalert.raise_alert(self.s, {"id": f"u{i}"}, "短時間查看多位客戶", summary="x")
        while secalert.send_due(self.s) != (0, 0):  # 一輪最多 20 筆
            pass
        self.assertEqual(len(GOT), secalert.PER_HOUR)
        old = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 7200))
        with self.s.lock:
            self.s.db.execute("UPDATE alert_out SET at=? WHERE status!=?", (old, secalert.MERGED))  # 一小時前的推送：上限重新算
            self.s.db.commit()
        secalert.raise_alert(self.s, {"id": "u_x"}, "短時間查看多位客戶", summary="又一則")
        secalert.send_due(self.s)
        self.assertIn("另有", GOT[-1]["body"]["text"])

    def test_test_send_only_sends_itself(self):
        accounts.set_mode(self.s, "accounts")
        os.environ["FP_ALERT_WEBHOOK"] = "http://127.0.0.1:9/nowhere"
        secalert.raise_alert(self.s, "system", "積壓中的告警", summary="x")
        os.environ["FP_ALERT_WEBHOOK"] = self.hook
        aid = secalert.raise_alert(self.s, {"id": "u_admin"}, "推送測試", test=True, summary="測試")
        self.assertEqual(secalert.send_due(self.s, audit_id=aid), (1, 0))
        self.assertEqual([g["body"]["audit_seq"] for g in GOT], [aid])

    def test_failures_spread_over_consents_alert(self):
        u = {"name": "客戶"}
        for i in range(stepup.FAIL_ALERT_AT - 1):
            self.s.audit(u, stepup.FAIL_ACTION, "C001：unfreeze_card", "x")
            self.assertFalse(stepup.fail_alert(self.s, u, "C001"))
        self.s.audit(u, stepup.FAIL_ACTION, "C001：unfreeze_card", "x")
        self.assertTrue(stepup.fail_alert(self.s, u, "C001"))
        self.assertFalse(stepup.fail_alert(self.s, u, "C001"))

    def test_copy_store_does_not_push(self):
        other = Store(":memory:")
        other.reset(seed.CONFIG)
        secalert.attach  # noqa: B018 —— 副本不 attach 給推送
        with other.lock:
            other.db.executescript(secalert.DDL)
        os.environ["FP_ALERT_WEBHOOK"] = self.hook
        secalert.raise_alert(other, "system", "演練中的告警", summary="x")
        self.assertEqual(other.q("SELECT COUNT(*) n FROM alert_out")[0]["n"], 0)
        self.assertTrue(other.q("SELECT 1 FROM audit WHERE action='告警：演練中的告警'"))

    def test_consent_void_alert_once_per_customer_per_day(self):
        u = {"name": "客戶", "role_name": "客戶"}
        self.s.audit(u, stepup.VOID_ACTION, "C001：freeze_card", "x")
        self.assertFalse(stepup.void_alert(self.s, u, "C001"))  # 一次：可能是手滑
        self.s.audit(u, stepup.VOID_ACTION, "C001：unfreeze_card", "x")
        self.assertTrue(stepup.void_alert(self.s, u, "C001"))
        self.s.audit(u, stepup.VOID_ACTION, "C001：unfreeze_card", "x")
        self.assertFalse(stepup.void_alert(self.s, u, "C001"))  # 24 小時內同一位客戶只發一次
        self.s.audit(u, stepup.VOID_ACTION, "C0011：freeze_card", "x")
        self.assertFalse(stepup.void_alert(self.s, u, "C0011"))  # 別的客戶分開算（代號前綴相同也不混）
        a = self.s.q("SELECT * FROM audit WHERE action=?", ("告警：" + stepup.VOID_ALERT,))
        self.assertEqual(len(a), 1)
        self.assertEqual(a[0]["target"], "C001")
        self.assertNotIn("C001", secalert.INBOX[0]["text"])


class SecAlertApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = server.make_store(":memory:", reset=True)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def http(self, method, path, body=None, user="u_admin"):
        ratelimit.reset()
        h = {"Content-Type": "application/json", "X-User": user, "X-FP-Request": "1"}
        req = urllib.request.Request(self.base + path, method=method, data=json.dumps(body).encode() if body is not None else None, headers=h)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_test_button(self):
        sec0 = observe._now(self.s, True)["sec"]
        code, d = self.http("POST", "/api/secalert/test", {})
        self.assertEqual(code, 200, d)
        self.assertEqual(d["push"]["recent"][0]["status"], secalert.MOCK)
        self.assertEqual(self.http("POST", "/api/secalert/test", {})[0], 429)  # 10 秒內一則
        self.assertEqual(self.http("POST", "/api/secalert/test", {}, user="u_pm")[0], 403)
        self.assertEqual(observe._now(self.s, True)["sec"], sec0)  # 測試告警不算進資安告警次數
        self.assertTrue(self.s.q("SELECT 1 FROM audit WHERE action LIKE '資安告警推送測試：%'"))
        code, a = self.http("GET", "/api/arch", user="u_risk")
        self.assertEqual(code, 200)
        self.assertTrue(a["observe"]["push"])
        self.assertIsNone(self.http("GET", "/api/arch", user="u_pm")[1]["observe"]["push"])  # 送出紀錄只給資安相關角色


if __name__ == "__main__":
    unittest.main()
