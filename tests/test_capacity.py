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
from fp import capacity, httpbench, ratelimit  # noqa: E402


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
        os.environ["FP_RATE_LIMIT"] = "0"  # 負載程式全部用同一個身分：量伺服器本身的能力時關掉使用者層限流
        try:
            out = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "loadtest.py"), self.base, "--users", "2", "--seconds", "1"],
                                 capture_output=True, text=True, timeout=60)
        finally:
            os.environ.pop("FP_RATE_LIMIT", None)
        res = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertGreater(res["ok"], 0)
        self.assertEqual(res["errors"], 0)
        ratelimit.reset()
        out = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "loadtest.py"), self.base, "--users", "2", "--seconds", "1.5", "--customers", "S1-3"],
                             capture_output=True, text=True, timeout=60)
        self.assertIn("429", json.loads(out.stdout.strip().splitlines()[-1])["status_codes"])  # 開著限流：同一身分狂送會被擋，工具會說明原因
        self.assertIn("FP_RATE_LIMIT=0", out.stdout)

    def test_per_user_rate_limit(self):
        """審查 S2：同一身分＋來源連續狂送 /api/chat，超過桶子容量回 429＋Retry-After；其他使用者照常；容量評估看得到擋下次數。"""
        ratelimit.reset()
        burst = ratelimit.settings(server.STORE.snapshot())["chat"]["burst"]
        codes, retry = [], None
        for _ in range(burst + 5):
            req = urllib.request.Request(self.base + "/api/chat", method="POST", data=json.dumps({"customer": "C001", "text": "這期卡費多少？"}).encode(),
                                         headers={"Content-Type": "application/json", "X-User": "u_pm", "X-FP-Request": "1"})
            try:
                with urllib.request.urlopen(req) as r:
                    codes.append(r.status)
            except urllib.error.HTTPError as e:
                codes.append(e.code)
                retry = retry or e.headers.get("Retry-After")
                body = json.loads(e.read())
        self.assertEqual((codes.count(200), codes.count(429)), (burst, 5))
        self.assertTrue(int(retry) >= 1 and "秒後再試" in body["error"] and body["retry_after"] >= 1)
        self.assertEqual(self.call("POST", "/api/chat", {"customer": "C001", "text": "這期卡費多少？"}, user="u_mgr")[0], 200)  # 別人不受影響
        lim = {x["kind"]: x for x in self.call("GET", "/api/capacity")[1]["limits"]["items"]}
        self.assertEqual(lim["chat"]["limited"], 5)

    def test_bucket_refills(self):
        ratelimit.reset()
        cfg = {"settings": {"limits": {"chat": {"per_min": 60, "burst": 2}}}}
        self.assertEqual([ratelimit.check(cfg, "chat", "k", now=100)[0] for _ in range(3)], [True, True, False])
        self.assertEqual(ratelimit.check(cfg, "chat", "k", now=100), (False, 1))
        self.assertTrue(ratelimit.check(cfg, "chat", "k", now=101.1)[0])  # 每秒補一個
        self.assertTrue(ratelimit.check(cfg, "chat", "other", now=100)[0])  # 不同的人各自一個桶


class HttpHardeningTest(unittest.TestCase):
    """審查 R7：負數或不是數字的內容長度、太大、巢狀太深、送一半就停、連線太多，都要快速拒絕而且服務不中斷。"""
    @classmethod
    def setUpClass(cls):
        server.make_store(":memory:", reset=True)
        cls.old_timeout, server.Handler.timeout = server.Handler.timeout, 1
        cls.old_max, server.Server.max_conn = server.Server.max_conn, 8
        cls.old_deadline, server.Handler.deadline = server.Handler.deadline, 2
        cls.srv = server.Server(("127.0.0.1", 0), server.Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        server.Handler.timeout, server.Server.max_conn, server.Handler.deadline = cls.old_timeout, cls.old_max, cls.old_deadline

    def raw(self, length, body=b"", wait=5):
        return httpbench._raw(self.port, httpbench._post_head(self.port, length), body, wait=wait)

    def test_bad_lengths_and_bodies(self):
        self.assertEqual(self.raw(b"-1")[0], 400)
        self.assertEqual(self.raw(b"abc")[0], 400)
        self.assertEqual(self.raw(b"999999999999")[0], 413)
        deep = b"[" * 20000 + b"]" * 20000
        self.assertEqual(self.raw(str(len(deep)).encode(), deep)[0], 400)
        self.assertEqual(self.raw(b"7", b"[1,2,3]")[0], 400)  # 陣列不是物件
        self.assertEqual(httpbench._normal(self.port), 200)
        self.assertTrue(server.json_depth_ok(b'{"a":"[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[["}'))  # 字串裡的括號不算

    def test_smuggling_shapes_are_rejected(self):
        head = httpbench._post_head(self.port, b"2", b"Transfer-Encoding: chunked\r\n")
        self.assertEqual(httpbench._raw(self.port, head, b"{}")[0], 400)
        head = httpbench._post_head(self.port, b"2", b"Content-Length: 2\r\n")
        self.assertEqual(httpbench._raw(self.port, head, b"{}")[0], 400)
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/chat", data=json.dumps({"customer": "C001", "text": 123}).encode(),
                                     headers={"X-User": "u_data", "Content-Type": "application/json"}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req)
        self.assertEqual(cm.exception.code, 400)

    def test_header_drip_is_cut_by_total_deadline(self):
        import socket
        import time
        sk = socket.create_connection(("127.0.0.1", self.port), timeout=8)
        sk.sendall(b"GET /api/boot HTTP/1.1\r\n")
        t0, closed = time.perf_counter(), False
        for k in range(8):
            time.sleep(0.6)  # 每次都在逐次讀取的逾時（1 秒）之內送一行
            try:
                sk.sendall(b"X-Slow: 1\r\n")
            except OSError:
                closed = True
                break
        else:
            sk.settimeout(3)
            closed = sk.recv(16) == b""
        sk.close()
        self.assertTrue(closed)
        self.assertLess(time.perf_counter() - t0, 5)

    def test_slow_body_is_cut_and_others_still_served(self):
        holder = {}
        th = threading.Thread(target=lambda: holder.update(r=self.raw(b"1000", b"{}", wait=6)))
        th.start()
        self.assertEqual(httpbench._normal(self.port), 200)
        th.join(8)
        code, sec, closed = holder["r"]
        self.assertTrue(closed)
        self.assertLess(sec, 3)

    def test_connection_cap_returns_503_then_recovers(self):
        import socket
        import time
        socks = [socket.create_connection(("127.0.0.1", self.port), timeout=3) for _ in range(12)]
        time.sleep(0.3)
        busy = 0
        for s in socks:
            s.setblocking(False)
            try:
                busy += s.recv(64).startswith(b"HTTP/1.1 503")
            except (BlockingIOError, OSError):
                pass
        self.assertGreaterEqual(busy, 3)
        time.sleep(1.5)
        for s in socks:
            s.close()
        time.sleep(0.3)
        self.assertEqual(httpbench._normal(self.port), 200)

    def test_bad_parameter_is_400_without_exception_class(self):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/capacity?mau=abc", headers={"X-User": "u_data"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req)
        self.assertEqual(cm.exception.code, 400)
        self.assertNotIn("Error", json.loads(cm.exception.read())["error"])


class HttpBenchTest(unittest.TestCase):
    def test_subprocess_bench(self):
        r = httpbench.run(levels=(5,), seconds=1.0, max_conn=64, force=True)
        self.assertEqual(r["rows"][0]["errors"], 0)
        self.assertGreater(r["rows"][0]["ok"], 0)
        bad = [c["what"] + "：" + c["got"] for c in r["checks"] if not c["ok"]]
        self.assertEqual(bad, [])
        self.assertTrue(r["alive"])


if __name__ == "__main__":
    unittest.main()
