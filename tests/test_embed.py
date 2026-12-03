"""App 嵌入（主線 6）：App 後端換一次性開啟票 → WebView 開 /embed#t=票 → 嵌入頁拿票換工作階段代碼 → 對話與代辦。
重點是 IT 會問的：票只能用一次、會過期；代碼只認自己那位客戶；不吃 Cookie／X-User；別的網站不能內嵌；不輸出內部欄位。"""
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
import server  # noqa: E402
from fp import apigw, embed, identity, ratelimit  # noqa: E402
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))
import customer_token  # noqa: E402


class EmbedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = server.make_store(":memory:", reset=True)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        ratelimit.reset()
        apigw._hits.clear()

    def http(self, method, path, body=None, headers=None):
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        req = urllib.request.Request(self.base + path, method=method, data=json.dumps(body).encode() if body is not None else None, headers=h)
        try:
            with urllib.request.urlopen(req) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if "json" in r.headers.get("Content-Type", "") else raw.decode("utf-8")), r.headers
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw), e.headers
            except ValueError:
                return e.code, raw.decode("utf-8", "replace"), e.headers

    def key(self):
        return apigw.issue(self.s, self.s.snapshot(), "app_backend", "測試")  # 示範模式不發金鑰（畫面上），測試直接產生

    def ticket(self, cid="C001", key=None):
        code, r, _ = self.http("POST", "/v1/embed/sessions", {"customer_token": identity.sign(cid)}, {"Authorization": "Bearer " + (key or self.key())})
        self.assertEqual(code, 200, r)
        return r

    def start(self, ticket):
        return self.http("POST", "/embed/api/start", {"ticket": ticket})

    def chat(self, tok, text, **extra):
        return self.http("POST", "/embed/api/chat", dict({"text": text}, **extra), {"Authorization": "Bearer " + tok})

    def test_ticket_is_one_time_and_needs_key_and_customer_token(self):
        key = self.key()
        # 沒金鑰、沒客戶權杖都換不到票（App 用戶端是 identity=token）
        self.assertEqual(self.http("POST", "/v1/embed/sessions", {"customer_token": identity.sign("C001")})[0], 401)
        code, r, _ = self.http("POST", "/v1/embed/sessions", {"customer_id": "C001"}, {"Authorization": "Bearer " + key})
        self.assertEqual((code, r["error"]["code"]), (401, "customer_token_required"))
        t = self.ticket(key=key)
        self.assertTrue(t["ticket"].startswith("et_") and t["launch_path"] == "/embed#t=" + t["ticket"] and t["expires_in"] == 60)
        self.assertNotIn(t["ticket"], json.dumps(self.s.q("SELECT * FROM embed_tickets") + self.s.q("SELECT * FROM audit"), ensure_ascii=False))  # 只存雜湊
        code, s, _ = self.start(t["ticket"])
        self.assertEqual(code, 200, s)
        self.assertTrue(s["session_token"].startswith("es_"))
        self.assertEqual(s["customer"], {"title": "林先生"})  # 只給稱呼，不給客戶代號
        self.assertIn("不是真人", s["disclosure"])
        self.assertEqual(self.start(t["ticket"])[1]["error"]["code"], "ticket_invalid")  # 用過就作廢
        self.assertEqual(self.start("et_" + "x" * 32)[0], 401)
        self.assertNotIn(s["session_token"], json.dumps(self.s.q("SELECT * FROM embed_sessions"), ensure_ascii=False))
        # 過期的票
        old = self.ticket(key=key)["ticket"]
        self.s.x("UPDATE embed_tickets SET exp=? WHERE hash=?", (time.time() - 1, embed._h(old)))
        self.assertEqual(self.start(old)[1]["error"]["code"], "ticket_invalid")

    def test_session_is_bound_to_the_ticket_customer(self):
        tok = self.start(self.ticket("C001")["ticket"])[1]["session_token"]
        code, r, _ = self.chat(tok, "我有幾張卡", customer_id="C002", customer_token=identity.sign("C002"))  # 想換成別人：一律不收
        self.assertEqual(code, 200, r)
        conv = self.s.q("SELECT customer_id, channel FROM conversations WHERE id=?", (r["conversation_id"],))[0]
        self.assertEqual((conv["customer_id"], conv["channel"]), ("C001", "cust"))
        for k in ("trace", "spans", "meta", "cost", "tokens"):
            self.assertNotIn(k, r)  # 和 /v1 一樣不外流內部欄位
        # 同一個 WebView 裡接著問，接得上同一段對話
        r2 = self.chat(tok, "那年費呢")[1]
        self.assertEqual(r2["session_id"], r["session_id"])
        # 算進這個 App 用戶端的用量
        self.assertGreaterEqual(self.s.q("SELECT calls FROM api_usage WHERE client_id='app_backend'")[0]["calls"], 3)

    def test_no_cookie_or_user_header_and_expiry(self):
        # 管理畫面的身分（X-User、Cookie）不能拿來用嵌入 API
        self.assertEqual(self.http("POST", "/embed/api/chat", {"text": "嗨"}, {"X-User": "u_admin", "X-FP-Request": "1"})[0], 401)
        self.assertEqual(self.http("GET", "/embed/api/chat")[0], 405)
        tok = self.start(self.ticket()["ticket"])[1]["session_token"]
        # 閒置太久
        self.s.x("UPDATE embed_sessions SET seen=? WHERE hash=?", (time.time() - 3600, embed._h(tok)))
        self.assertEqual(self.chat(tok, "嗨")[1]["error"]["code"], "session_expired")
        # 客戶按關閉
        tok = self.start(self.ticket()["ticket"])[1]["session_token"]
        self.assertEqual(self.http("POST", "/embed/api/end", {}, {"Authorization": "Bearer " + tok})[0], 200)
        self.assertEqual(self.chat(tok, "嗨")[1]["error"]["code"], "session_ended")

    def test_start_limit_counts_only_failures(self):
        # 手機網路很多人共用同一個位址：成功開啟的不算；拿亂碼一直試才會被擋
        key = self.key()
        for _ in range(15):
            self.assertEqual(self.start(self.ticket(key=key)["ticket"])[0], 200)
        for _ in range(10):
            self.assertEqual(self.start("et_" + "z" * 32)[0], 401)
        self.assertEqual(self.start("et_" + "z" * 32)[0], 429)

    def test_embed_does_not_send_trace_header_to_phone(self):
        tok = self.start(self.ticket()["ticket"])[1]["session_token"]
        code, r, h = self.http("POST", "/embed/api/chat", {"text": "這期帳單多少"}, {"Authorization": "Bearer " + tok, "traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01"})
        self.assertEqual(code, 200, r)
        self.assertIsNone(h.get("traceparent"))

    def test_two_step_consent_through_embed(self):
        cfg = self.s.snapshot()
        self.s.put("mock_customers", "C003", dict(cfg["mock_customers"]["C003"], frozen=[]), "測試")
        self.addCleanup(lambda: self.s.put("mock_customers", "C003", dict(cfg["mock_customers"]["C003"]), "測試復原"))
        tok = self.start(self.ticket("C003")["ticket"])[1]["session_token"]
        r = self.chat(tok, "這筆不是我刷的")[1]
        act = next(i for i in r["action_items"] if i["type"] == "act")
        H = {"Authorization": "Bearer " + tok}
        base = {"action": act["id"], "conversation_ref": r["conversation_ref"]}
        self.assertEqual(self.http("POST", "/embed/api/act", dict(base, confirm=True), H)[1]["error"]["code"], "action_failed")  # 沒同意代碼不辦
        ask = self.http("POST", "/embed/api/act", base, H)[1]
        self.assertIn("暫停", ask["confirm_text"])
        code, done, _ = self.http("POST", "/embed/api/act", dict(base, confirm=True, consent_token=ask["consent_token"]), H)
        self.assertEqual((code, done.get("done")), (200, True), done)
        self.assertTrue(self.s.snapshot()["mock_customers"]["C003"].get("frozen"))
        # 別位客戶的嵌入頁拿這則對話辦不了
        other = self.start(self.ticket("C001")["ticket"])[1]["session_token"]
        self.assertEqual(self.http("POST", "/embed/api/act", base, {"Authorization": "Bearer " + other})[0], 404)

    def test_page_headers_and_admin_preview(self):
        code, html, h = self.http("GET", "/embed")
        self.assertEqual(code, 200)
        self.assertIn("/embed/embed.js", html)
        self.assertIn("frame-ancestors 'self'", h["Content-Security-Policy"])  # 只有本站能把它放進框裡（管理畫面預覽）
        self.assertEqual(h["X-Frame-Options"], "SAMEORIGIN")
        self.assertNotIn("unsafe-inline", h["Content-Security-Policy"].split("script-src", 1)[1].split(";", 1)[0])
        self.assertIn("frame-ancestors 'none'", self.http("GET", "/")[2]["Content-Security-Policy"])  # 其他頁面照舊不准內嵌
        code, js, _ = self.http("GET", "/embed/embed.js")
        self.assertEqual(code, 200)
        self.assertNotIn("localStorage.", js)  # 代碼只放記憶體
        self.assertNotIn("document.cookie", js)
        # 管理畫面預覽：只限示範客戶、對話標成模擬
        A = {"X-User": "u_pm", "X-FP-Request": "1"}
        self.assertEqual(self.http("POST", "/api/embed/demo", {"customer_id": "S0000001"}, A)[0], 400)
        r = self.http("POST", "/api/embed/demo", {"customer_id": "C002"}, A)[1]
        tok = self.start(r["launch_path"].split("t=", 1)[1])[1]["session_token"]
        cid = self.chat(tok, "這期帳單多少")[1]["conversation_id"]
        self.assertEqual(self.s.q("SELECT simulated FROM conversations WHERE id=?", (cid,))[0]["simulated"], 1)
        self.assertIn("/v1/embed/sessions", self.http("GET", "/v1/openapi.json")[1]["paths"])


    def test_rs256_customer_token_from_bank_idp(self):
        # 主線 6：行內 IdP 用私鑰簽 RS256，平台只拿公鑰（JWKS）。平台自己的示範金鑰簽的 HS256 一律不收，也不能代簽
        priv, jwks = customer_token.keygen(kid="idp-test")
        os.environ["FP_CUSTOMER_TOKEN_JWKS"] = json.dumps(jwks)
        self.addCleanup(os.environ.pop, "FP_CUSTOMER_TOKEN_JWKS", None)
        key = self.key()
        H = {"Authorization": "Bearer " + key}
        code, r, _ = self.http("POST", "/v1/embed/sessions", {"customer_token": customer_token.sign(priv, "C002")}, H)
        self.assertEqual(code, 200, r)
        self.assertEqual(self.start(r["ticket"])[1]["customer"], {"title": "陳小姐"})
        code, r, _ = self.http("POST", "/v1/chat", {"customer_token": identity.sign("C002"), "text": "這期帳單多少"}, H)
        self.assertEqual((code, r["error"]["code"]), (401, "customer_token_invalid"))
        code, r, _ = self.http("POST", "/v1/chat", {"customer_token": customer_token.sign(priv, "C002"), "text": "這期帳單多少"}, H)
        self.assertEqual(code, 200, r)
        self.assertEqual(self.http("POST", "/api/customer-token", {"customer": "C002"}, {"X-User": "u_data", "X-FP-Request": "1"})[0], 403)  # 平台不代簽
        st = self.http("GET", "/api/apiclients", headers={"X-User": "u_data"})[1]["token"]
        self.assertEqual((st["mode"], st["kids"]), ("rs256", ["idp-test"]))
        self.assertNotIn(jwks["keys"][0]["n"], json.dumps(st))  # 畫面只看得到代號，不回金鑰內容


if __name__ == "__main__":
    unittest.main()


class FeatureCodeTest(unittest.TestCase):
    """App 按鈕的穩定代號（獨立審查：open_feature 原本只送中文按鈕字）。"""

    def test_every_button_has_a_stable_code(self):
        from fp import seed
        from fp.store import Store
        s = Store(":memory:")
        s.reset(seed.CONFIG)
        cfg = s.snapshot()
        cat = apigw.feature_catalog(cfg)
        missing = [c["label"] for c in cat if not c["code"]]
        self.assertEqual(missing, [], "這些按鈕沒有代號，App 對不上：在 settings/actions.links 或 apigw.LINK_CODES 補")
        for c in cat:
            self.assertRegex(c["code"], r"^[a-z_]+\.[a-z_]+$")
        by = {c["label"]: c for c in cat}
        self.assertEqual((by["申辦幣倍卡"]["code"], by["申辦幣倍卡"]["params"]), ("card.apply", {"product": "B"}))
        self.assertEqual(by["先暫停全部卡片"]["params"], {"scope": "all"})
        items = apigw.action_items(["前往掛失", "先暫停這張卡", "轉接專員"], cfg["settings"]["actions"]["items"], cfg["settings"]["actions"], cfg)
        self.assertEqual([i["code"] for i in items], ["card.lost", "card.freeze", "handoff.agent"])
        self.assertEqual(items[0]["target"], "card.lost")  # 舊欄位照舊（只加不改）
        doc = apigw.openapi("x", ["cust"], cfg)
        self.assertEqual(len(doc["x-feature-codes"]), len(cat))
        self.assertIn("open_feature", doc["components"]["schemas"]["EmbedMessage"]["properties"]["type"]["enum"])
