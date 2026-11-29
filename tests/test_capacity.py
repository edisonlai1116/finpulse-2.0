"""容量評估：實測不污染營運紀錄、推算算式可重現、HTTP 壓測工具能對任一環境跑。"""
import json
import os
import subprocess
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import server  # noqa: E402
from fp import capacity  # noqa: E402


class CapacityTest(unittest.TestCase):
    def test_bench_uses_a_private_copy(self):
        s = server.make_store(":memory:", reset=True)
        r = capacity.bench(s.snapshot(), users=2, seconds=0.6)
        self.assertGreater(r["turns"], 0)
        self.assertEqual(r["errors"], 0)
        self.assertTrue(r["p50_ms"] <= r["p95_ms"] <= r["p99_ms"])
        self.assertEqual(s.q("SELECT COUNT(*) n FROM conversations")[0]["n"], 0)  # 營運紀錄沒有被寫入

    def test_estimate_math(self):
        e = capacity.estimate({"rps": 10, "p95_ms": 100}, {"mau": 1000000, "adoption": 0.1, "convs_per_user": 3, "turns_per_conv": 2, "peak_share": 0.12, "safety": 2})
        # 10 萬人 × 3 × 2 = 60 萬句／月 → 2 萬句／天 → 尖峰 20000×12%/3600 = 0.67 → ×2 = 1.33
        self.assertAlmostEqual(e["design_rps"], 1.3, places=1)
        self.assertEqual(e["procs"], 1)
        self.assertIn("模型閘道", e["note"])
        e2 = capacity.estimate({"rps": 0.5, "p95_ms": 100}, {"mau": 10000000, "adoption": 0.5})
        self.assertGreater(e2["procs"], 4)
        self.assertIn("水平擴充", e2["note"])


class CapacityApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server.make_store(":memory:", reset=True)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def call(self, method, path, body=None, user="u_data"):
        req = urllib.request.Request(self.base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json", "X-User": user, "X-FP-Request": "1"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_run_and_estimate(self):
        self.assertEqual(self.call("POST", "/api/capacity/run", {"seconds": 0.5}, user="u_pm")[0], 403)
        code, r = self.call("POST", "/api/capacity/run", {"seconds": 0.5})
        self.assertEqual((code, [x["users"] for x in r["last"]["rows"]]), (200, [1, 4, 8]))
        code, g = self.call("GET", "/api/capacity?mau=5000000")
        self.assertEqual(g["assume"]["mau"], 5000000)
        self.assertTrue(g["estimate"]["steps"][0]["how"].startswith("5,000,000"))
        self.assertTrue(len(g["state"]) >= 5)

    def test_http_loadtest_tool(self):
        out = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "loadtest.py"), self.base, "--users", "2", "--seconds", "1"],
                             capture_output=True, text=True, timeout=60)
        res = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertGreater(res["ok"], 0)
        self.assertEqual(res["errors"], 0)


if __name__ == "__main__":
    unittest.main()
