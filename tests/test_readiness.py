"""正式上線檢查（FP_ENV=prod 啟動檢查）、/healthz 與 /readyz、請求代號與存取紀錄（主線 7）。"""
import http.client
import json
import os
import subprocess
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import server  # noqa: E402
from fp import llm, readiness  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")
PROD_ENV = {"FP_ENV": "prod", "FP_AUTH": "sso", "FP_CUSTOMER_TOKEN_JWKS": '{"keys": []}', "FP_AUDIT_KEY": "k",
            "FP_LLM_ALLOW": "ai.bank.local", "FP_CORE_URL": "https://core.bank.local", "FP_CORE_TOKEN": "t",
            "FP_ACCESS_LOG": "json", "FP_CLIENT_IP_HEADER": "X-Real-IP", "OTEL_EXPORTER_OTLP_ENDPOINT": "https://otel.bank.local"}
CLEAR = ("FP_ENV", "FP_AUTH", "FP_CUSTOMER_TOKEN_JWKS", "FP_CUSTOMER_TOKEN_SECRET", "FP_AUDIT_KEY", "FP_LLM_ALLOW", "FP_CORE_URL", "FP_CORE_TOKEN", "FP_ACCESS_LOG",
         "FP_CLIENT_IP_HEADER", "FP_TRUSTED_PROXIES", "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "FP_HOSTED", "RENDER",
         "FP_BACKUP_REPO", "FP_BACKUP_TOKEN", "FP_RATE_LIMIT")


def _env(**over):
    e = {k: v for k, v in os.environ.items() if k not in CLEAR}
    e.update(over)
    return e


class ChecklistTest(unittest.TestCase):
    def setUp(self):
        self.s = server.make_store(":memory:", reset=True)
        llm.CONN = llm.Connection(env={})
        self.addCleanup(lambda: setattr(llm, "CONN", llm.Connection(env={})))

    def rep(self, env, boot=None):
        with mock.patch.dict(os.environ, env, clear=True):
            return readiness.report(self.s, self.s.snapshot(), boot or {}, env)

    def test_demo_defaults_fail_must_items(self):
        r = self.rep(_env())
        self.assertFalse(r["ok"])
        bad = {i["id"] for i in r["items"] if not i["ok"] and i["level"] == readiness.MUST}
        self.assertTrue({"auth_mode", "customer_token", "audit_key", "llm_allow", "core_http", "prod_flag"} <= bad, bad)

    def test_all_set_passes_and_no_secret_leaks(self):
        r = self.rep(_env(**PROD_ENV))
        self.assertTrue(r["ok"], [i for i in r["items"] if not i["ok"]])
        self.assertEqual(r["should_failed"], 0)
        dump = json.dumps(r, ensure_ascii=False)
        for secret in ("core.bank.local", "otel.bank.local"):
            self.assertNotIn(secret, dump)

    def test_each_must_item_actually_blocks(self):
        for k, bad in (("FP_HOSTED", "1"), ("FP_BACKUP_REPO", "o/r"), ("FP_RATE_LIMIT", "0")):
            env = _env(**PROD_ENV)
            env[k] = bad
            if k == "FP_BACKUP_REPO":
                env["FP_BACKUP_TOKEN"] = "x"
            self.assertFalse(self.rep(env)["ok"], k)
        self.assertFalse(self.rep(_env(**PROD_ENV), {"simulate": 60})["ok"])
        self.assertFalse(self.rep(_env(**PROD_ENV), {"reset": True})["ok"])
        env = _env(**PROD_ENV)
        env.pop("FP_AUDIT_KEY")
        self.assertFalse(self.rep(env)["ok"])

    def test_customer_channel_trusting_caller_id_is_blocked(self):
        cfg = self.s.snapshot()
        c = dict(cfg["api_clients"]["app_backend"], identity="trusted")
        self.s.put("api_clients", c["id"], c, "test")
        r = self.rep(_env(**PROD_ENV))
        self.assertFalse(r["ok"])
        self.assertIn("api_identity", [i["id"] for i in r["items"] if not i["ok"]])

    def test_log_path_hides_ids(self):
        self.assertEqual(server._log_path("/api/customers/C001"), "/api/customers/:id")
        self.assertEqual(server._log_path("/v1/chat/pending/3f9a2b77c1"), "/v1/chat/pending/:id")
        self.assertEqual(server._log_path("/app.js"), "/app.js")
        self.assertEqual(server._log_path("/healthz"), "/healthz")


class EndpointTest(unittest.TestCase):
    def setUp(self):
        server.make_store(":memory:", reset=True)
        llm.CONN = llm.Connection(env={})
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self._down)

    def _down(self):
        self.srv.shutdown()
        self.srv.server_close()
        server.STORE.close()
        server.DRAIN["on"] = False

    def req(self, method, path, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request(method, path, headers=headers or {})
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, dict(r.getheaders()), body

    def test_healthz_and_readyz(self):
        st, h, b = self.req("GET", "/readyz")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(b)["checks"]["database"], "ok")
        self.assertTrue(h.get("X-Request-Id"))
        st, h, b = self.req("HEAD", "/healthz")
        self.assertEqual((st, b), (200, b""))
        server.DRAIN["on"] = True  # 關機中：就緒檢查回 503，存活照樣 200
        self.assertEqual(self.req("GET", "/readyz")[0], 503)
        self.assertEqual(self.req("GET", "/healthz")[0], 200)

    def test_healthz_hides_version_in_prod(self):
        self.assertIn("version", json.loads(self.req("GET", "/healthz")[2]))
        with mock.patch.dict(os.environ, {"FP_ENV": "prod"}):
            b = json.loads(self.req("GET", "/healthz")[2])
        self.assertEqual(b, {"ok": True, "status": "alive"})

    def test_request_id_reused_or_generated(self):
        _, h, _ = self.req("GET", "/healthz", {"X-Request-Id": "gw-20261203-abcdef"})
        self.assertEqual(h["X-Request-Id"], "gw-20261203-abcdef")
        _, h, _ = self.req("GET", "/healthz", {"X-Request-Id": "<script>"})
        self.assertRegex(h["X-Request-Id"], r"^[0-9a-f]{16}$")

    def test_unsupported_method_has_security_headers_and_no_python_version(self):
        st, h, b = self.req("PATCH", "/")
        self.assertEqual(st, 501)
        self.assertIn("Content-Security-Policy", h)
        self.assertNotIn("Python", h.get("Server", ""))
        self.assertIn("error", json.loads(b))
        self.assertEqual(self.req("HEAD", "/api/arch")[0], 405)

    def test_arch_shows_checklist(self):
        st, _, b = self.req("GET", "/api/arch", {"X-User": "u_data"})
        rd = json.loads(b)["readiness"]
        self.assertEqual(st, 200)
        self.assertGreaterEqual(rd["must_total"], 10)


class StartupGateTest(unittest.TestCase):
    """FP_ENV=prod：必要項目沒過就不啟動；正式環境不准 --reset；--check-prod 只檢查。"""

    def run_srv(self, args, **env):
        return subprocess.run([sys.executable, "server.py", "--db", ":memory:", "--port", "0"] + args, cwd=ROOT, env=_env(FP_POP_N="2000", FP_AUTOLEARN="0", **env),
                              capture_output=True, text=True, timeout=60)

    def test_prod_refuses_to_start_when_must_fails(self):
        r = self.run_srv([], FP_ENV="prod")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("不啟動", r.stdout)

    def test_prod_refuses_reset(self):
        r = self.run_srv(["--reset"], **PROD_ENV)
        self.assertEqual(r.returncode, 2)
        self.assertIn("--reset", r.stdout)

    def test_check_prod_exit_code(self):
        self.assertEqual(self.run_srv(["--check-prod"]).returncode, 1)
        r = self.run_srv(["--check-prod"], **PROD_ENV)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("必要 ", r.stdout)


if __name__ == "__main__":
    unittest.main()
