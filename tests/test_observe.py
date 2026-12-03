"""接行內監控（審查 V12）：/metrics 沒設金鑰就不開、要帶 Bearer 金鑰、只有數字；告警規則門檻跟著設定；上線檢查與交接包都有。"""
import http.client
import io
import json
import os
import sys
import threading
import unittest
import zipfile
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402
from fp import llm, observe, readiness, runtime  # noqa: E402

TOKEN = "metrics-token-for-tests-0123456789"


class MetricsEndpointTest(unittest.TestCase):
    def setUp(self):
        server.make_store(":memory:", reset=True)
        llm.CONN = llm.Connection(env={})
        observe.reset()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self._down)
        self.old = os.environ.pop("FP_METRICS_TOKEN", None)

    def _down(self):
        self.srv.shutdown()
        self.srv.server_close()
        server.STORE.close()
        if self.old is None:
            os.environ.pop("FP_METRICS_TOKEN", None)
        else:
            os.environ["FP_METRICS_TOKEN"] = self.old

    def req(self, method, path, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request(method, path, headers=headers or {})
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, dict(r.getheaders()), body

    def test_closed_without_token(self):
        self.assertEqual(self.req("GET", "/metrics")[0], 404)
        os.environ["FP_METRICS_TOKEN"] = "short-token"  # 少於 24 字當作沒設
        self.assertEqual(self.req("GET", "/metrics", {"Authorization": "Bearer short-token"})[0], 404)
        self.assertEqual(self.req("GET", "/metrics", {"Authorization": "Bearer x"})[0], 404)

    def test_needs_bearer_and_only_numbers(self):
        os.environ["FP_METRICS_TOKEN"] = TOKEN
        runtime.turn(server.STORE, "C001", "我的卡號是 4311-2222-3333-4444 這期卡費多少 獨特字串甲乙丙", channel="cust")
        runtime.turn(server.STORE, "C002", "這筆不是我刷的", channel="cust")
        self.req("GET", "/api/nothing-here")  # 一個 4xx
        st, h, _ = self.req("GET", "/metrics")
        self.assertEqual(st, 401)
        self.assertIn("Bearer", h.get("WWW-Authenticate", ""))
        self.assertEqual(self.req("GET", "/metrics", {"Authorization": "Bearer " + TOKEN[:-1]})[0], 401)
        self.assertEqual(self.req("GET", "/metrics", {"X-User": "u_admin"})[0], 401)  # 登入身分不算，只認監控金鑰
        st, h, b = self.req("GET", "/metrics", {"Authorization": "Bearer " + TOKEN})
        self.assertEqual(st, 200)
        self.assertTrue(h["Content-Type"].startswith("text/plain; version=0.0.4"))
        t = b.decode("utf-8")
        self.assertIn("finpulse_conversations_total 2", t)
        self.assertIn("finpulse_conversations_handoff_total 1", t)
        self.assertIn('finpulse_reply_duration_seconds_bucket{le="+Inf"} 2', t)
        self.assertIn("finpulse_ready 1", t)
        self.assertRegex(t, r'finpulse_http_requests_total\{api="api",code="4xx"\} [1-9]')
        for leak in ("獨特字串", "4311", "C001", "C002", "u_admin", TOKEN):
            self.assertNotIn(leak, t)
        for line in t.splitlines():  # 每一行是註解或「名稱{標籤} 數字」
            if line and not line.startswith("#"):
                float(line.rsplit(" ", 1)[1])

    def test_unknown_channel_rejected(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", "/api/chat", body=json.dumps({"customer": "C001", "text": "這期卡費多少", "channel": "C001 王小明 0912"}),
                  headers={"X-User": "u_admin", "Content-Type": "application/json", "Origin": "http://127.0.0.1:%d" % self.port})
        r = c.getresponse()
        r.read()
        c.close()
        self.assertEqual(r.status, 400)
        self.assertFalse(server.STORE.q("SELECT 1 FROM conversations WHERE channel LIKE 'C001%'"))

    def test_arch_view_lists_alerts(self):
        a = json.loads(self.req("GET", "/api/arch", {"X-User": "u_admin"})[2])
        ob = a["observe"]
        self.assertFalse(ob["configured"])
        names = {x["name"] for x in ob["alerts"]}
        self.assertTrue({"FinPulseNotReady", "FinPulseHigh5xx", "FinPulseCoreSystemDown", "FinPulseSlowReplies", "FinPulseAnswerRateLow"} <= names)
        self.assertTrue(all(x["firing"] in (True, False, None) for x in ob["alerts"]))
        self.assertTrue({"FinPulseDown"} <= names)
        quiet = {x["name"]: x["firing"] for x in ob["alerts"]}  # 幾乎沒有流量：比例類告警不響
        self.assertFalse(quiet["FinPulseAnswerRateLow"])
        self.assertFalse(quiet["FinPulseHandoffHigh"])


    def test_handoff_has_rules_and_scrape(self):
        st, _, raw = self.req("GET", "/api/handoff", {"X-User": "u_data"})
        self.assertEqual(st, 200)
        z = zipfile.ZipFile(io.BytesIO(raw))
        names = z.namelist()
        self.assertIn("FinPulseCoreSystemDown", z.read(next(n for n in names if n.endswith("prometheus-alerts.yml"))).decode("utf-8"))
        self.assertTrue(any(n.endswith("prometheus-scrape.yml") for n in names))
        k8s = z.read(next(n for n in names if n.endswith("k8s.yaml"))).decode("utf-8")
        self.assertNotIn("readyz|metrics)", k8s)  # 認證代理不放行 /metrics（只在叢集內直接抓 8080）
        self.assertIn("FP_METRICS_TOKEN", k8s)


class RulesTest(unittest.TestCase):
    def setUp(self):
        self.s = server.make_store(":memory:", reset=True)
        self.cfg = self.s.snapshot()

    def test_thresholds_follow_settings(self):
        y = observe.rules_yaml(self.cfg, "1.0")
        self.assertIn("< 0.8", y)  # 答得出來率門檻 80%
        self.assertIn("> 5", y)  # P95 5 秒
        cfg = json.loads(json.dumps(self.cfg))
        cfg["settings"]["poc"]["targets"]["answer_rate"] = 70
        self.assertIn("< 0.7", observe.rules_yaml(cfg))
        self.assertEqual(y.count("- alert:"), len(observe.alerts(self.cfg)))
        self.assertTrue(all(a["expr"] and a["what"] and a["severity"] in ("critical", "warning", "info") for a in observe.alerts(self.cfg)))

    def test_readiness_item(self):
        item = lambda env: next(i for i in readiness.checks(self.s, self.cfg, env=env) if i["id"] == "metrics")  # noqa: E731
        self.assertFalse(item({})["ok"])
        self.assertFalse(item({"FP_METRICS_TOKEN": "short"})["ok"])
        self.assertFalse(item({"FP_METRICS_TOKEN": "<請填入>" + "x" * 30})["ok"])
        self.assertTrue(item({"FP_METRICS_TOKEN": TOKEN})["ok"])
        self.assertEqual(item({})["level"], readiness.SHOULD)


if __name__ == "__main__":
    unittest.main()
