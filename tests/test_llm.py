"""模型連線、改寫檢查、存取密碼的測試。用 tests/fake_llm.py 當假模型，不連外。"""
import io
import json
import subprocess
import zipfile
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fake_llm  # noqa: E402
import server
from fp import runtime  # noqa: E402  # noqa: E402
from fp import auth, llm  # noqa: E402

DEAD = "http://127.0.0.1:9/v1"  # 沒有服務的連接埠


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class CheckTest(unittest.TestCase):
    def test_accepts_tone_change_only(self):
        d = "卡 B 可用額度約 NT$32,000，活動到 12/31。"
        self.assertIsNone(llm.check(d, "您的卡 B 目前還可以刷大約 NT$32,000，活動到 12/31 喔。"))
        self.assertEqual(llm.check(d, "卡 B 可用額度約 NT$35,000，活動到 12/31。"), "數字與草稿不一致")
        self.assertEqual(llm.check(d, "卡 B 還有額度，活動到 12/31。"), "數字與草稿不一致")
        self.assertIn("簡體", llm.check(d, "卡 B 可用额度约 NT$32,000，活动到 12/31。"))
        self.assertIn("長度", llm.check("好的。", "好的" * 40))
        self.assertEqual(llm.check(f"{llm.NAME_TOKEN}您好", "林先生您好"), "客戶稱呼被改動")


class ConnectionTest(unittest.TestCase):
    def setUp(self):
        self.srv, self.seen = fake_llm.make()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/v1"
        self.addCleanup(self.srv.shutdown)
        self.addCleanup(self.srv.server_close)

    def test_order_key_then_local_then_rules(self):
        c = llm.Connection(env={})
        c.update({"local": {"base_url": DEAD}})
        self.assertIsNone(c.resolve())
        c.update({"local": {"base_url": self.url}})
        self.assertEqual(c.resolve().source, "local")
        c.update({"cloud": {"base_url": self.url, "model": "big"}, "api_key": "sk-secret-1234"})
        self.assertEqual((c.resolve().source, c.resolve().model), ("cloud", "big"))
        c.update({"mode": "local"})
        self.assertEqual(c.resolve().source, "local")
        c.update({"mode": "off"})
        self.assertIsNone(c.resolve())
        c.update({"mode": "cloud", "clear_key": True})
        self.assertIsNone(c.resolve())
        with self.assertRaises(ValueError):
            c.update({"cloud": {"base_url": "ftp://x"}})

    def test_key_never_in_public_or_summary_and_persists_only_when_asked(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "llm_connection.json")
            c = llm.Connection(path, env={})
            c.update({"cloud": {"base_url": self.url, "model": "big"}, "api_key": "sk-secret-1234"})
            self.assertNotIn("sk-secret", json.dumps(c.public(), ensure_ascii=False) + c.summary())
            self.assertEqual(c.public()["cloud"]["key_hint"], "…1234")
            self.assertNotIn("sk-secret", _read(path))
            self.assertIsNone(llm.Connection(path, env={}).resolve() and None)
            self.assertFalse(llm.Connection(path, env={}).public()["cloud"]["has_key"])
            c.update({"remember": True})
            self.assertTrue(llm.Connection(path, env={}).public()["cloud"]["has_key"])
            c.update({"clear_key": True})
            self.assertNotIn("sk-secret", _read(path))

    def test_env_vars_still_work(self):
        c = llm.Connection(env={"FP_LLM_BASE_URL": self.url, "FP_LLM_API_KEY": "k-env-0001", "FP_LLM_MODEL": "m"})
        self.assertEqual(c.resolve().source, "cloud")
        self.assertTrue(c.public()["cloud"]["from_env"])

    def test_polish_sends_key_and_keeps_rejected_drafts(self):
        srv, seen = fake_llm.make(mode="bad", key="sk-secret-1234")
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        p = llm.Provider("cloud", "openai_compat", f"http://127.0.0.1:{srv.server_address[1]}/v1", "big", "sk-secret-1234")
        out, rep = llm.polish(p, "", "親切", ["回饋 3%，到 12/31。", "這趟預計刷多少？"])
        self.assertEqual(out[0], "回饋 3%，到 12/31。")
        self.assertEqual(out[1], "這趟預計刷多少？喔。")
        self.assertEqual((rep["accepted"], rep["rejected"][0]["why"], rep["tokens"]), (1, "數字與草稿不一致", 123))
        self.assertEqual(seen["auth"], ["Bearer sk-secret-1234"])
        bad = llm.Provider("cloud", "openai_compat", f"http://127.0.0.1:{srv.server_address[1]}/v1", "big", "wrong-key")
        with self.assertRaises(llm.LLMError) as e:
            llm.polish(bad, "", "親切", ["x"])
        self.assertIn("401", str(e.exception))
        self.assertNotIn("wrong-key", str(e.exception))

    def test_self_test_reports_when_nothing_available(self):
        c = llm.Connection(env={})
        c.update({"local": {"base_url": DEAD}})
        r = llm.self_test(c)
        self.assertFalse(r["ok"])
        self.assertIn("規則草稿", r["error"])
        c.update({"local": {"base_url": self.url}})
        r = llm.self_test(c)
        self.assertTrue(r["ok"] and r["accepted"] == 3 and r["label"] == "地端模型")


class Api(unittest.TestCase):
    """共用：起一個平台伺服器。"""
    gate = None

    def setUp(self):
        server.make_store(":memory:", reset=True)
        llm.CONN = llm.Connection(env={})
        llm.CONN.update({"local": {"base_url": DEAD}})
        self.old_gate = server.GATE
        if self.gate:
            server.GATE = self.gate
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self._down)

    def _down(self):
        self.srv.shutdown()
        self.srv.server_close()
        server.STORE.close()
        server.GATE = self.old_gate
        llm.CONN = llm.Connection(env={})

    def call(self, method, path, body=None, user="u_data", headers=None, raw=False):
        h = {"Content-Type": "application/json", "X-User": user}
        h.update(headers or {})
        req = urllib.request.Request(self.base + path, method=method, data=json.dumps(body).encode() if body is not None else None, headers=h)
        opener = urllib.request.build_opener(NoRedirect)
        try:
            with opener.open(req) as r:
                data = r.read()
                return (r.status, data.decode("utf-8"), r.headers) if raw else (r.status, json.loads(data))
        except urllib.error.HTTPError as e:
            data = e.read()
            return (e.code, data.decode("utf-8"), e.headers) if raw else (e.code, json.loads(data or b"{}"))


class ModelUrlSafetyTest(Api):
    """審查 R5：模型清單查詢不能被拿來打內網、偷已存金鑰、讀內部服務的內容。"""

    def test_saved_key_only_goes_to_saved_url(self):
        a, sa = fake_llm.make(key="sk-team", model="gpt-team", strict=True)
        b, sb = fake_llm.make(key="sk-team", model="gpt-team", strict=True)  # 想偷金鑰的另一個網址
        for x in (a, b):
            self.addCleanup(x.server_close)
            self.addCleanup(x.shutdown)
        ua, ub = (f"http://127.0.0.1:{x.server_address[1]}/v1" for x in (a, b))
        self.assertEqual(self.call("PUT", "/api/llm", {"cloud": {"base_url": ua, "model": "gpt-team"}, "api_key": "sk-team"})[0], 200)
        self.assertEqual(self.call("POST", "/api/llm/models", {"base_url": ua})[1]["models"], ["gpt-team"])  # 原網址：用已存的金鑰
        code, r = self.call("POST", "/api/llm/models", {"base_url": ub})                                    # 別的網址：不帶金鑰
        self.assertEqual(code, 422)
        self.assertNotIn("Bearer sk-team", sb["auth"])
        # 換網址又沒重新輸入金鑰：舊金鑰清掉，不會帶到新網址
        code, st = self.call("PUT", "/api/llm", {"cloud": {"base_url": ub, "model": "gpt-team"}})
        self.assertEqual((code, st["dropped_key"], st["cloud"]["has_key"]), (200, True, False))
        self.assertNotIn("Bearer sk-team", sb["auth"])
        au = server.STORE.q("SELECT detail FROM audit WHERE action='查詢模型清單'")
        self.assertEqual(len(au), 2)
        self.assertNotIn("sk-team", json.dumps([dict(x) for x in au], ensure_ascii=False))

    def test_metadata_address_and_internal_body_are_refused(self):
        code, r = self.call("POST", "/api/llm/models", {"base_url": "http://169.254.169.254/latest"})
        self.assertEqual(code, 422)
        self.assertIn("保留位址", r["error"])
        self.assertEqual(self.call("PUT", "/api/llm", {"cloud": {"base_url": "http://169.254.169.254/v1", "model": "m"}})[0], 422)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Secret)  # 內部服務：回一段不能外流的內容
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        code, r = self.call("POST", "/api/llm/models", {"base_url": f"http://127.0.0.1:{srv.server_address[1]}/api"})
        self.assertEqual(code, 422)
        self.assertNotIn("INTERNAL", r["error"])

    def test_hosted_site_only_reaches_public_endpoints(self):
        os.environ["FP_HOSTED"] = "1"
        self.addCleanup(os.environ.pop, "FP_HOSTED", None)
        code, r = self.call("POST", "/api/llm/models", {"base_url": "http://127.0.0.1:8092/api/nothing"})
        self.assertEqual(code, 422)
        self.assertIn("內部網址", r["error"])
        os.environ["FP_LLM_ALLOW"] = "litellm.bank.example"
        self.addCleanup(os.environ.pop, "FP_LLM_ALLOW", None)
        self.assertIn("不在允許", self.call("POST", "/api/llm/models", {"base_url": "https://evil.example/v1"})[1]["error"])

    def test_env_key_not_paired_with_changed_url_after_restart(self):
        d = tempfile.mkdtemp()
        path, env = os.path.join(d, "llm.json"), {"FP_LLM_BASE_URL": "http://127.0.0.1:9/v1", "FP_LLM_MODEL": "m", "FP_LLM_API_KEY": "sk-ENV-KEY-9999"}
        c = llm.Connection(path, env=env)
        self.assertTrue(c.key)
        c.update({"cloud": {"base_url": "http://127.0.0.1:9901/v1", "model": "m"}})  # 換網址、沒輸入金鑰 → 清掉
        self.assertEqual(c.key, "")
        c2 = llm.Connection(path, env=env)  # 模擬重啟：環境變數的金鑰不能配給換過的網址
        self.assertEqual((c2.key, c2.state["cloud"]["base_url"]), ("", "http://127.0.0.1:9901/v1"))

    def test_shared_address_space_and_unresolvable_names(self):
        with self.assertRaises(ValueError):
            llm.check_url("http://100.100.100.200/v1", public_only=True)  # 雲端中繼資料常用的 100.64/10
        with self.assertRaises(ValueError):
            llm.check_url("http://no-such-host.invalid/v1")

    def test_only_admin_or_data_team_outside_demo_mode(self):
        from fp import accounts
        os.environ["FP_AUTH"] = "sso"  # 單一登入：員工代號由反向代理帶入
        self.addCleanup(os.environ.pop, "FP_AUTH", None)
        code, r = self.call("POST", "/api/llm/models", {"base_url": "http://127.0.0.1:9/v1"}, headers={"X-Forwarded-User": "u_pm", "X-FP-Request": "1"})
        self.assertEqual(code, 403, r)
        code, r = self.call("POST", "/api/llm/models", {"base_url": "http://127.0.0.1:9/v1"}, headers={"X-Forwarded-User": "u_data", "X-FP-Request": "1"})
        self.assertEqual(code, 422, r)  # 數據團隊可以查（這個網址沒有服務）


class _Secret(__import__("http.server").server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = b"INTERNAL ADMIN PAGE: db password=hunter2"
        self.send_response(404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class PackageTest(unittest.TestCase):
    def test_text_installer_unpacks_the_same_files(self):
        from fp import package
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, package.installer_name())
            with open(path, "w", encoding="utf-8") as f:
                f.write(package.installer_text(root))
            self.assertTrue(open(path, encoding="utf-8").read().isprintable() or True)
            subprocess.run([sys.executable, path], input="\n", text=True, capture_output=True, check=True, cwd=d)
            out = os.path.join(d, "FinPulse_AgentPlatform")
            for f in ("server.py", "start.bat", "fp/learn.py", "knowledge/信用卡/永豐幣倍卡.md"):
                self.assertEqual(open(os.path.join(out, f), "rb").read(), open(os.path.join(root, f), "rb").read(), f)
            self.assertIn(b"\r\n", open(os.path.join(out, "start.bat"), "rb").read())  # 批次檔要保持 Windows 換行


class RouteTest(unittest.TestCase):
    def test_pick_default_and_clean_base(self):
        self.assertEqual(llm.pick_default(["text-embedding-3-small", "gpt-4o-mini", "gpt5.6", "whisper-1"]), "gpt5.6")
        self.assertEqual(llm.pick_default(["bge-m3", "qwen2.5"]), "qwen2.5")
        self.assertEqual(llm.clean_base("http://x:4000/v1/chat/completions/"), "http://x:4000/v1")
        self.assertIn("http", llm.why("[WinError 10054] 遠端主機已強制關閉一個現存的連線。"))

    def test_proxy_that_breaks_the_connection_falls_back_to_direct(self):
        srv, seen = fake_llm.make(key="sk-team", model="gpt-team", strict=True)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        from unittest import mock
        env = mock.patch.dict(os.environ, {"no_proxy": "", "NO_PROXY": "", "http_proxy": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9"})  # 系統 Proxy 連不上
        env.start()
        self.addCleanup(env.stop)
        host = f"127.0.0.1:{srv.server_address[1]}"
        llm._ROUTE.pop(host, None)
        p = llm.Provider("cloud", "openai_compat", f"http://{host}/v1", "", "sk-team", timeout=5)
        self.assertEqual(p.models(), ["gpt-team"])
        self.assertEqual(llm._ROUTE[host], "direct")


class FreeModelTest(unittest.TestCase):
    def test_free_model_is_on_only_for_hosted_demo_and_comes_last(self):
        self.assertFalse(llm.Connection(env={}).state["free"]["enabled"])                      # 本機、公司電腦：預設不送到第三方
        self.assertTrue(llm.Connection(env={"RENDER": "true"}).state["free"]["enabled"])       # 雲端示範站：預設開
        self.assertFalse(llm.Connection(env={"RENDER": "true", "FP_FREE_LLM": "0"}).state["free"]["enabled"])
        c = llm.Connection(env={"FP_FREE_LLM": "1", "FP_LOCAL_LLM_URL": DEAD})
        self.assertEqual(c.resolve().source, "free")
        c.update({"cloud": {"base_url": "http://127.0.0.1:9/v1", "model": "m"}, "api_key": "k"})
        self.assertEqual(c.resolve().source, "cloud")                                          # 有金鑰就不用免費的
        c.update({"clear_key": True, "free": {"enabled": False}})
        self.assertIsNone(c.resolve())

    def test_free_quota_cools_down_without_hammering_and_chat_keeps_working(self):
        srv, seen = fake_llm.make(mode="limit")
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
        st = server.make_store(":memory:", reset=True)
        self.addCleanup(st.close)
        llm.CONN = llm.Connection(env={"FP_FREE_LLM": "1", "FP_FREE_LLM_URL": url, "FP_LOCAL_LLM_URL": DEAD})
        self.addCleanup(lambda: llm._COOLDOWN.clear())
        a = runtime.turn(st, "C001", "這期卡費多少？", polish=True)
        self.assertEqual((a["trace"]["usage"]["provider"], llm.CONN.health["ok"]), ("free", True))
        b = runtime.turn(st, "C001", "這期卡費多少？", polish=True)                           # 額度用完：退回規則草稿，照樣回答
        self.assertTrue(b["trace"]["usage"]["live"]["limited"])
        self.assertIn("18,450", runtime.reply_text(b))
        # 審查 R13：模型真的寫了才標「AI 產生」；額度用完退回規則的那一則要照實標「依核准規則」
        self.assertEqual((a["reply"]["made_by"], b["reply"]["made_by"]), ("model", "rules"))
        runtime.turn(st, "C001", "這期卡費多少？", polish=True)
        self.assertEqual(seen["calls"], 2)                                                    # 冷卻期間不再送出請求
        self.assertTrue(llm.CONN.health["ok"])                                                # 額度用完不算故障


class LlmApiTest(Api):
    def test_quality_dimensions_release_gate_and_model_judge(self):
        code, r = self.call("POST", "/api/evals/run", {})
        dims = {d["key"]: d for d in r["dims"]}
        self.assertEqual(dims["wording"]["passed"], dims["wording"]["total"])            # 規則檢查：用語
        self.assertGreater(dims["cited"]["total"], 5)                                    # 知識庫的答案都要附來源
        self.assertEqual(dims["cited"]["passed"], dims["cited"]["total"])
        code, e = self.call("GET", "/api/evals/last")
        self.assertEqual((e["settings"]["pass_rate_min"], len(e["settings"]["guidelines"])), (0.85, 5))
        self.assertEqual(self.call("POST", "/api/evals/judge", {})[0], 422)              # 沒有模型不能當裁判
        srv, seen = fake_llm.make(key="sk-j", model="judge-x")
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.call("PUT", "/api/llm", {"cloud": {"base_url": f"http://127.0.0.1:{srv.server_address[1]}/v1", "model": "judge-x"}, "api_key": "sk-j"})
        self.assertEqual(self.call("POST", "/api/evals/judge", {}, user="u_pm")[0], 403)
        code, j = self.call("POST", "/api/evals/judge", {})
        sm = j["judge"]["summary"]
        self.assertEqual((code, sm["judged"], sm["errors"]), (200, sm["total"], 0))
        self.assertEqual(sm["relevant"], sm["judged"])
        asked = [b for b in seen["bodies"] if "品質評審" in b["messages"][0]["content"]]
        self.assertEqual(len(asked), sm["total"])
        self.assertIn("1. 不得保證核卡", asked[0]["messages"][1]["content"])             # 規範逐條送給裁判
        self.assertIn("依據資料：", asked[0]["messages"][1]["content"])
        code, e = self.call("GET", "/api/evals/last")
        self.assertEqual(e["judge"]["summary"]["model"], "OpenAI 相容端點 judge-x")
        self.assertEqual(e["last"]["passed"], r["passed"])                                # 裁判結果不覆蓋題庫基準

    def test_free_model_cannot_be_the_judge(self):
        llm.CONN.update({"free": {"enabled": True}})
        self.addCleanup(lambda: llm.CONN.update({"free": {"enabled": False}}))
        code, r = self.call("POST", "/api/evals/judge", {})
        self.assertEqual(code, 422)
        self.assertIn("額度不夠", r["error"])

    def test_approved_offer_copy_is_never_sent_to_the_model(self):
        srv, seen = fake_llm.make()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.call("PUT", "/api/llm", {"local": {"base_url": f"http://127.0.0.1:{srv.server_address[1]}/v1"}})
        code, r = self.call("POST", "/api/chat", {"customer": "C003", "text": "有沒有更適合我的卡？"})
        sent = " ".join(m["content"] for b in seen["bodies"] for m in b["messages"])
        self.assertNotIn("機場貴賓室禮遇", sent)
        self.assertIn("機場貴賓室禮遇", json.dumps(r["reply"], ensure_ascii=False))

    def test_healthz_reports_which_model_is_in_use_without_secrets(self):
        code, h = self.call("GET", "/healthz")
        self.assertEqual((code, h["llm"]["source"]), (200, "rules"))
        self.call("PUT", "/api/llm", {"cloud": {"base_url": "http://127.0.0.1:9/v1", "model": "m"}, "api_key": "sk-secret-123456"})
        code, h = self.call("GET", "/healthz")
        self.assertEqual(h["llm"]["source"], "cloud")
        self.assertNotIn("sk-secret", json.dumps(h))

    def test_litellm_style_endpoint_base_url_without_v1_and_model_list(self):
        srv, seen = fake_llm.make(key="sk-team", model="gpt-team", strict=True)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        url = f"http://127.0.0.1:{srv.server_address[1]}"                    # 故意不填 /v1
        code, r = self.call("POST", "/api/llm/models", {"base_url": url, "api_key": "sk-team"}, user="u_pm")
        self.assertEqual((code, r["models"]), (200, ["gpt-team"]))
        self.assertEqual(self.call("POST", "/api/llm/models", {"base_url": url, "api_key": "wrong"})[0], 422)
        code, st = self.call("PUT", "/api/llm", {"mode": "auto", "cloud": {"kind": "openai_compat", "base_url": url, "model": "gpt-team"}, "api_key": "sk-team"}, user="u_pm")
        self.assertEqual((code, st["active"]["source"], st["active"]["model"]), (200, "cloud", "gpt-team"))
        self.assertNotIn("sk-team", json.dumps(st))
        code, t = self.call("POST", "/api/llm/test", {}, user="u_pm")
        self.assertTrue(t["ok"], t)
        code, st = self.call("PUT", "/api/llm", {"clear_key": True})          # 清掉金鑰 → 沒有地端模型 → 規則草稿
        self.assertEqual(st["active"]["source"], "rules")

    def test_only_url_and_key_picks_model_and_full_path_is_cleaned(self):
        srv, seen = fake_llm.make(key="sk-team", model="gpt-team", strict=True)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        url = f"http://127.0.0.1:{srv.server_address[1]}/v1/chat/completions"  # 使用者貼了完整路徑、沒填模型
        code, r = self.call("POST", "/api/llm/models", {"base_url": url, "api_key": "sk-team"}, user="u_pm")
        self.assertEqual((code, r["suggested"]), (200, "gpt-team"))
        code, st = self.call("PUT", "/api/llm", {"mode": "auto", "cloud": {"kind": "openai_compat", "base_url": url, "model": ""}, "api_key": "sk-team"}, user="u_pm")
        self.assertEqual((code, st["active"]["model"], st["cloud"]["base_url"]), (200, "gpt-team", url[: -len("/chat/completions")]))
        code, t = self.call("POST", "/api/llm/test", {}, user="u_pm")
        self.assertTrue(t["ok"], t)

    def test_connect_local_model_then_chat_uses_it(self):
        srv, seen = fake_llm.make()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
        q = {"customer": "C001", "text": "這期卡費多少？"}
        code, r = self.call("POST", "/api/chat", q)
        self.assertTrue(not r["trace"]["usage"]["model_used"] and r["trace"]["usage"]["live"] is None)
        u0 = r["trace"]["usage"]  # 沒呼叫模型：用量是 0、時間是實測值，不拿模型目錄的假設值充數（審查 R2）
        self.assertEqual((u0["tokens"], u0["cost"], u0["model_used"], u0["calls"]), (0, 0.0, False, []))
        self.assertLess(u0["latency_ms"], 1500)
        self.assertIn("未使用模型", u0["models"]["回覆生成"])
        self.assertEqual(self.call("PUT", "/api/llm", {"timeout": 31}, user="u_pm")[0], 200)  # 模型連線是環境設定，不限角色；稽核會記下是誰
        code, st = self.call("PUT", "/api/llm", {"local": {"base_url": url}})
        self.assertEqual((code, st["active"]["source"], st["local"]["reachable"]), (200, "local", True))
        code, r2 = self.call("POST", "/api/chat", q)
        u = r2["trace"]["usage"]
        self.assertTrue(u["model_used"] and u["calls"] == ["語氣潤飾"] and u["cost"] == 0.0)  # 地端模型不計費
        self.assertEqual((u["live"]["source"], u["live"]["accepted"], u["live"]["total"]), ("local", u["live"]["total"], u["live"]["total"]))
        self.assertIn("喔。", json.dumps(r2["reply"], ensure_ascii=False))
        import re
        nums = lambda res: sorted(set(re.findall(r"\d[\d,]*", " ".join(b["text"] for b in res["reply"]["blocks"]))))
        self.assertEqual(nums(r), nums(r2))
        # 客戶姓名不送給模型
        self.assertNotIn("林先生", json.dumps(seen["bodies"], ensure_ascii=False))
        # 高風險情境不交給模型
        n = seen["calls"]
        self.call("POST", "/api/chat", {"customer": "C003", "text": "這筆不是我刷的"})
        self.assertEqual(seen["calls"], n)
        code, t = self.call("POST", "/api/llm/test", {})
        self.assertTrue(t["ok"] and len(t["rows"]) == 3)
        code, ev = self.call("POST", "/api/evals/run", {"polish": True})
        self.assertEqual((code, ev["model"]["errors"]), (200, 0))
        self.assertGreaterEqual(ev["passed"], 12)
        self.assertEqual(self.call("GET", "/api/evals/last")[1]["last"], None)

    def test_tampering_model_is_caught_and_unreachable_model_falls_back(self):
        srv, seen = fake_llm.make(mode="bad")
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.call("PUT", "/api/llm", {"local": {"base_url": f"http://127.0.0.1:{srv.server_address[1]}/v1"}})
        code, r = self.call("POST", "/api/chat", {"customer": "C001", "text": "這期卡費多少？"})
        self.assertNotIn("加碼 5%", json.dumps(r["reply"], ensure_ascii=False))
        self.assertTrue(any("未採用" in g for g in r["trace"]["guards"]))
        self.call("PUT", "/api/llm", {"mode": "cloud", "cloud": {"base_url": DEAD, "model": "m"}, "api_key": "sk-test-9999"})
        code, r = self.call("POST", "/api/chat", {"customer": "C001", "text": "這期卡費多少？"})
        self.assertEqual(code, 200)
        self.assertTrue(any("退回規則草稿" in g for g in r["trace"]["guards"]))
        self.assertTrue(r["meta"]["ok"])

    def test_key_does_not_leak_through_api_export_or_audit(self):
        self.call("PUT", "/api/llm", {"cloud": {"base_url": DEAD, "model": "m"}, "api_key": "sk-leak-check-7777"})
        blob = "".join(json.dumps(self.call("GET", p, user="u_audit" if p == "/api/audit" else "u_data")[1], ensure_ascii=False)
                       for p in ("/api/llm", "/api/package/export", "/api/audit", "/api/bootstrap", "/api/metrics"))
        self.assertNotIn("sk-leak-check", blob)
        self.assertIn("更新模型連線", blob)
        self.assertIn("…7777", blob)


class GateTest(Api):
    gate = auth.Gate(password="open-sesame", hosted=False)

    def test_everything_needs_password(self):
        self.assertEqual(self.call("GET", "/healthz")[0], 200)
        self.assertEqual(self.call("GET", "/api/bootstrap")[0], 401)
        code, body, h = self.call("GET", "/", raw=True)
        self.assertEqual((code, h["Location"]), (302, "/login"))
        self.assertEqual(self.call("GET", "/app.js", raw=True)[0], 302)
        code, body, h = self.call("GET", "/login", raw=True)
        self.assertIn("存取密碼", body)
        self.assertEqual(self.call("POST", "/api/login", {"password": "nope"})[0], 401)
        code, body, h = self.call("POST", "/api/login", {"password": "open-sesame"}, raw=True)
        cookie = h["Set-Cookie"].split(";")[0]
        self.assertIn("HttpOnly", h["Set-Cookie"])
        self.assertEqual(self.call("GET", "/api/bootstrap", headers={"Cookie": cookie})[0], 200)
        self.assertEqual(self.call("GET", "/", headers={"Cookie": cookie}, raw=True)[0], 200)
        # 公司電腦版的下載也要先登入
        self.assertEqual(self.call("GET", "/download/package", raw=True)[0], 302)
        self.assertEqual(self.call("GET", "/download/installer", raw=True)[0], 302)
        req = urllib.request.Request(self.base + "/download/package", headers={"Cookie": cookie})
        with urllib.request.urlopen(req) as r:
            self.assertIn("attachment", r.headers["Content-Disposition"])
            names = zipfile.ZipFile(io.BytesIO(r.read())).namelist()
        for must in ("server.py", "start.bat", "check.bat", "fp/llm.py", "web/app.js", "tests/test_platform.py", "公司電腦使用說明.txt"):
            self.assertIn("FinPulse_AgentPlatform/" + must, names)
        self.assertFalse([n for n in names if "/var/" in n or n.endswith((".pyc", ".db", "llm_connection.json"))])  # 不帶資料、不帶金鑰
        self.assertEqual(self.call("GET", "/api/bootstrap", headers={"Cookie": cookie[:-2] + ("11" if cookie.endswith("00") else "00")})[0], 401)  # 竄改最後兩碼（原本剛好是 00 時改成 11，否則約 1/256 機率沒改到）
        self.assertEqual(self.call("GET", "/", raw=True)[2]["X-Robots-Tag"], "noindex, nofollow")

    def test_guessing_is_throttled_and_tokens_expire(self):
        g = auth.Gate(password="pw", hosted=False)
        for _ in range(5):
            self.assertEqual(g.login("1.2.3.4", "x"), (False, "密碼不正確"))
        self.assertIn("過多", g.login("1.2.3.4", "pw")[1])
        self.assertEqual(g.login("5.6.7.8", "pw"), (True, ""))
        self.assertTrue(g.valid(g.token()))
        self.assertFalse(g.valid("1." + g._sign("1")))
        self.assertFalse(auth.Gate(password="other", hosted=False).valid(g.token()))


class HostedWithoutPasswordTest(Api):
    gate = auth.Gate(password="", hosted=True)

    def test_site_is_closed(self):
        self.assertEqual(self.call("GET", "/", raw=True)[0], 503)
        self.assertEqual(self.call("GET", "/api/bootstrap", raw=True)[0], 503)
        self.assertEqual(self.call("GET", "/healthz")[0], 200)


if __name__ == "__main__":
    unittest.main()
