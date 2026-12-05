"""交易驗證（step-up）：恢復卡片這類會打開風險的代辦，同意之後還要在 App 驗一次「這一筆」（動態連結）。"""
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
os.environ.setdefault("FP_POP_N", "30000")
import server  # noqa: E402
from fp import apigw, governance, identity, ratelimit, stepup  # noqa: E402
import customer_token  # noqa: E402


def tok(cid, txn, amr=("hwk", "fpt"), jti="j1", iat=None, sub=None, typ="fp-stepup+jwt"):
    import time
    t = int(iat if iat is not None else time.time())
    import base64
    import hashlib
    import hmac
    b = lambda d: base64.urlsafe_b64encode(json.dumps(d, separators=(",", ":")).encode()).rstrip(b"=").decode()
    h, body = b({"alg": "HS256", "typ": typ}), b({"sub": sub or cid, "aud": "finpulse", "iat": t, "exp": t + 120, "txn": txn, "amr": list(amr), "jti": jti})
    sig = base64.urlsafe_b64encode(hmac.new(identity._secret(), f"{h}.{body}".encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
    return f"{h}.{body}.{sig}"


class UnitTest(unittest.TestCase):
    def setUp(self):
        self.s = server.make_store(":memory:", reset=True)

    def test_digest_binds_every_field(self):
        d = stepup.digest("C003", "恢復這張卡", "要幫您恢復…", "h1")
        for other in (stepup.digest("C001", "恢復這張卡", "要幫您恢復…", "h1"), stepup.digest("C003", "恢復全部卡片", "要幫您恢復…", "h1"),
                      stepup.digest("C003", "恢復這張卡", "要幫您恢復…！", "h1"), stepup.digest("C003", "恢復這張卡", "要幫您恢復…", "h2")):
            self.assertNotEqual(d, other)

    def test_verify(self):
        d = stepup.digest("C003", "a", "b", "c")
        self.assertEqual(stepup.verify(self.s, tok("C003", d), "C003", d, "device"), ["hwk", "fpt"])
        cases = {"insufficient_user_authentication": [None, tok("C003", d, amr=("otp",), jti="j2")],
                 "step_up_invalid": [tok("C003", d), tok("C003", "other", jti="j3"), tok("C003", d, sub="C001", jti="j4"), "x.y.z", tok("C003", d, jti="")]}
        for code, toks in cases.items():
            for t in toks:
                with self.assertRaises(stepup.StepUpError) as e:
                    stepup.verify(self.s, t, "C003", d, "device")
                self.assertEqual(e.exception.code, code, t)
        self.assertEqual(stepup.verify(self.s, tok("C003", d, amr=("otp",), jti="j5"), "C003", d, "otp"), ["otp"])  # 動態密碼等級：otp 可以
        for bad_amr, j in ((("hwk",), "k1"), (("fpt",), "k2"), (("hwk", "pin"), "k3")):  # 只有裝置金鑰、只有指紋、裝置金鑰＋PIN：都不是「裝置綁定＋生物辨識」
            with self.assertRaises(stepup.StepUpError) as e:
                stepup.verify(self.s, tok("C003", d, amr=bad_amr, jti=j), "C003", d, "device")
            self.assertEqual(e.exception.code, "insufficient_user_authentication", bad_amr)
        with self.assertRaises(stepup.StepUpError):  # 標頭型別不對（例如拿客戶身分權杖的格式）
            stepup.verify(self.s, tok("C003", d, jti="k4", typ="JWT"), "C003", d, "device")
        with self.assertRaises(stepup.StepUpError) as e:  # txn 是中文也不能 500
            stepup.verify(self.s, tok("C003", "中文", jti="k5"), "C003", d, "device")
        self.assertEqual(e.exception.code, "step_up_invalid")
        with self.assertRaises(identity.TokenError):  # 交易驗證不能當客戶身分權杖
            identity.verify(stepup.demo_sign("C002", d))

    def test_weakening_is_high_risk_and_values_checked(self):
        cfg = self.s.snapshot()
        before = cfg["settings"]["actions"]
        after = json.loads(json.dumps(before))
        after["items"]["恢復這張卡"].pop("verify")
        self.assertEqual(governance.risk_of(cfg, "settings", before, after), "高")
        for f in (lambda a: a["items"]["恢復這張卡"].update(verify_channels=["staff"]), lambda a: a["items"]["先暫停這張卡"].update(tool="unfreeze_card"),
                  lambda a: a["items"].update({"另一個恢復": {"tool": "unfreeze_card", "confirm": "x", "done": "y"}})):
            x = json.loads(json.dumps(before))
            f(x)
            self.assertEqual(governance.risk_of(cfg, "settings", before, x), "高")  # 換通路、換工具、新增沒寫 verify 的恢復動作，都算降低
        after["items"]["恢復這張卡"]["verify"] = "face"
        with self.assertRaises(governance.Invalid):
            governance.validate(cfg, "settings", after)


class V1Test(unittest.TestCase):
    """App 接 /v1/act：verification 欄位、沒帶或不對的 step_up_token 回 401（RFC 9470 名稱）、正確的才辦；RS256 時平台不能代簽。"""

    @classmethod
    def setUpClass(cls):
        cls.s = server.make_store(":memory:", reset=True)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def call(self, method, path, body=None, key=None, user="u_admin"):
        h = {"Content-Type": "application/json", "X-User": user}
        if key:
            h["Authorization"] = "Bearer " + key
        req = urllib.request.Request(self.base + path, method=method, data=json.dumps(body).encode() if body is not None else None, headers=h)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_restore_needs_step_up_bound_to_this_one(self):
        ratelimit.reset()
        apigw._hits.clear()
        key = apigw.issue_ex(self.s, self.s.snapshot(), "app_backend", "測試")[0]
        cfg = self.s.snapshot()
        self.s.put("mock_customers", "C003", dict(cfg["mock_customers"]["C003"], frozen=["A"]), "測試")
        T = identity.sign
        code, r = self.call("POST", "/v1/chat", {"customer_token": T("C003"), "text": "卡片找到了，恢復這張卡"}, key=key)
        act = next(i for i in r["action_items"] if i["type"] == "act")
        base = {"customer_token": T("C003"), "conversation_ref": r["conversation_ref"], "action": act["id"]}
        code, ask = self.call("POST", "/v1/act", base, key=key)
        self.assertEqual(code, 200, ask)
        v = ask["verification"]
        self.assertEqual((v["required"], v["level"]), (True, "device"))
        go = dict(base, confirm=True, consent_token=ask["consent_token"])
        code, e = self.call("POST", "/v1/act", go, key=key)
        self.assertEqual((code, e["error"]["code"]), (401, "insufficient_user_authentication"))
        other = stepup.digest("C003", act["id"], "別的確認文字", "x")
        code, e = self.call("POST", "/v1/act", dict(go, step_up_token=tok("C003", other, jti="o1")), key=key)
        self.assertEqual((code, e["error"]["code"]), (401, "step_up_invalid"))  # 驗的是別筆：不辦
        code, e = self.call("POST", "/v1/act", dict(go, step_up_token=tok("C003", v["txn_digest"], amr=("pwd",), jti="o2")), key=key)
        self.assertEqual(e["error"]["code"], "insufficient_user_authentication")  # 只有密碼不夠
        self.assertEqual(self.s.snapshot()["mock_customers"]["C003"]["frozen"], ["A"])
        code, d = self.call("POST", "/v1/act", dict(go, step_up_token=tok("C003", v["txn_digest"], jti="o3")), key=key)  # 同意代碼沒有因為驗證失敗作廢
        self.assertEqual((code, d.get("done")), (200, True), d)
        self.assertEqual(self.s.snapshot()["mock_customers"]["C003"]["frozen"], [])
        row = self.s.q("SELECT verified FROM consents ORDER BY id DESC LIMIT 1")[0]
        self.assertIn("裝置綁定", row["verified"])
        self.assertTrue(self.s.q("SELECT 1 FROM audit WHERE action='交易驗證失敗'"))
        spec = self.call("GET", "/v1/openapi.json")[1]
        self.assertIn("step_up_token", spec["components"]["schemas"]["ActRequest"]["properties"])
        self.assertIn("verification", spec["components"]["schemas"]["ActResponse"]["properties"])

    def test_target_cards_are_bound_and_demo_sign_only_own_pending(self):
        from fp import actions
        cfg = self.s.snapshot()
        c1 = cfg["mock_customers"]["C001"]
        held = [k["id"] for k in c1["cards"]]
        self.assertGreater(len(held), 1)
        self.s.put("mock_customers", "C001", dict(c1, frozen=[held[0]]), "測試")
        cid = self.s.x("INSERT INTO conversations(at, customer_id, channel, reply) VALUES(datetime('now','localtime'), 'C001', 'cust', ?)",
                       (json.dumps({"actions": ["恢復全部卡片"], "action_card": "*"}, ensure_ascii=False),))
        u = {"id": "u_test", "name": "測試"}
        ask = actions.ask(self.s, self.s.snapshot(), u, "C001", "恢復全部卡片", conv_id=cid)
        self.assertIsNone(actions.demo_txn(self.s, {"id": "someone_else"}, "C001", ask["verification"]["txn_digest"]))  # 別人發起的不代簽
        self.assertIsNone(actions.demo_txn(self.s, u, "C001", "x" * 43))  # 任意內容不代簽
        self.assertTrue(actions.demo_txn(self.s, u, "C001", ask["verification"]["txn_digest"]))
        su = stepup.demo_sign("C001", ask["verification"]["txn_digest"])
        cur = self.s.snapshot()["mock_customers"]["C001"]
        self.s.put("mock_customers", "C001", dict(cur, frozen=held), "另一個通路把另一張也暫停了")
        with self.assertRaises(actions.ActionError) as e:  # 確認時看到的是一張，現在變兩張：不辦，請重新確認
            actions.perform(self.s, self.s.snapshot(), u, "C001", "恢復全部卡片", conv_id=cid, token=ask["token"], step_up=su)
        self.assertIn("重新確認", str(e.exception))
        self.assertEqual(sorted(self.s.snapshot()["mock_customers"]["C001"]["frozen"]), sorted(held))

    def test_freeze_needs_no_step_up_and_platform_cannot_sign_when_configured(self):
        cfg = self.s.snapshot()
        ask = server.actions.ask
        self.assertFalse(server.actions.level(cfg, "先暫停這張卡", "cust"))  # 止血不多擋一道
        self.assertEqual(server.actions.level(cfg, "恢復這張卡", "staff"), "")  # 行員通路依作業程序核對身分
        priv, jwks = customer_token.keygen(kid="k1")
        os.environ["FP_CUSTOMER_TOKEN_JWKS"] = json.dumps(jwks)
        try:
            self.assertFalse(stepup.can_demo_sign())
            self.assertEqual(self.call("POST", "/api/act/stepup-demo", {"customer": "C003", "txn_digest": "x"})[0], 404)
        finally:
            os.environ.pop("FP_CUSTOMER_TOKEN_JWKS", None)
            identity._JW.update(src=None, at=0.0, keys={}, error="", tried=0.0)
        self.assertTrue(ask)

    def test_attack_drill_and_brute_force_voids_consent(self):
        """攻擊演練：正常的辦得了、10 種攻擊全擋；演練不改營運資料；連錯 3 次就作廢同意；只給 IT／風控／數據，正式環境不開。"""
        before = json.dumps(self.s.snapshot()["mock_customers"], sort_keys=True, ensure_ascii=False)
        code, d = self.call("POST", "/api/stepup/drill", {}, user="u_risk")
        self.assertEqual(code, 200, d)
        self.assertTrue(d["all_ok"], d["cases"])
        self.assertEqual(d["blocked"], d["attacks"])
        self.assertGreaterEqual(d["attacks"], 10)
        self.assertEqual(json.dumps(self.s.snapshot()["mock_customers"], sort_keys=True, ensure_ascii=False), before)  # 營運資料不動
        self.assertGreaterEqual(d["attacks"], 15)
        brute = next(c for c in d["cases"] if c["code"] == "brute")
        self.assertIn("作廢", brute["why"])
        self.assertEqual(self.call("POST", "/api/stepup/drill", {}, user="u_risk")[0], 429)  # 每人 5 秒一次
        self.assertEqual(self.call("POST", "/api/stepup/drill", {}, user="u_pm")[0], 403)
        self.assertEqual(self.call("POST", "/api/stepup/drill", {}, user="u_audit")[0], 403)
        self.assertTrue(self.s.q("SELECT 1 FROM audit WHERE action='交易驗證攻擊演練'"))
        os.environ["FP_ENV"] = "prod"
        try:
            self.assertEqual(self.call("POST", "/api/stepup/drill", {}, user="u_risk")[0], 400)
        finally:
            os.environ.pop("FP_ENV", None)

    def test_consent_voided_after_three_bad_step_ups_but_not_for_resends(self):
        from fp import actions
        cfg = self.s.snapshot()
        c1 = cfg["mock_customers"]["C003"]
        card = c1["cards"][0]["id"]
        self.s.put("mock_customers", "C003", dict(c1, frozen=[card]), "測試")
        cv = self.s.x("INSERT INTO conversations(at, customer_id, channel, reply) VALUES(datetime('now','localtime'), 'C003', 'cust', ?)",
                      (json.dumps({"actions": ["恢復這張卡"], "action_card": card}, ensure_ascii=False),))
        u = {"id": "u_test2", "name": "測試"}
        ask = actions.ask(self.s, self.s.snapshot(), u, "C003", "恢復這張卡", conv_id=cv)
        txn = ask["verification"]["txn_digest"]
        good = stepup.demo_sign("C003", txn)
        go = lambda su: actions._authorize(self.s, self.s.snapshot(), u, "C003", "恢復這張卡", "cust", cv, ask["token"], su)
        go(good)
        for _ in range(5):  # 原封不動重送（已用過）不算「有人在試」，不會作廢
            with self.assertRaises(actions.StepUpNeeded) as e:
                go(good)
            self.assertFalse(e.exception.void)
        for i in range(stepup.MAX_FAILS):  # 不是本人：累計 3 次就作廢
            with self.assertRaises(actions.StepUpNeeded) as e:
                go(stepup.demo_sign("C001", txn))
            self.assertEqual(e.exception.void, i == stepup.MAX_FAILS - 1)
        with self.assertRaises(actions.ActionError) as e:  # 作廢之後拿對的也辦不了
            go(stepup.demo_sign("C003", txn))
        self.assertNotIsInstance(e.exception, actions.StepUpNeeded)
        self.assertTrue(self.s.q("SELECT 1 FROM audit WHERE action='交易驗證連續失敗，同意作廢'"))
        self.assertIn("consent_void", json.dumps(server.apigw.openapi("x", ["cust"], cfg), ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
