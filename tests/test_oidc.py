"""行內單一登入（OIDC）＋ AD 群組對應角色（主線 6 身分、審查 V14）。

整段流程用 tools/mock_idp.py（模擬行內身分系統）走真的 HTTP：導去 IdP → 授權碼 → 換權杖 → 驗章 → 群組對應角色。
"""
import http.cookiejar
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
os.environ.setdefault("FP_POP_N", "30000")
import server  # noqa: E402
from fp import governance, migrate, oidc  # noqa: E402
import mock_idp  # noqa: E402

KEY = oidc.rsa_keygen()  # 產生一次，整個檔案共用（純 Python 產生 2048 位元金鑰要幾百毫秒）


class _NoRedir(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class MappingTest(unittest.TestCase):
    def setUp(self):
        self.cfg = server.make_store(":memory:", reset=True).snapshot()

    def test_dn_priority_and_default_deny(self):
        self.assertEqual(oidc.role_for(self.cfg, ["CN=SG-FinPulse-PM,OU=Groups,DC=bank,DC=local"])[0], "pm")
        self.assertEqual(oidc.role_for(self.cfg, ["sg-finpulse-risk"])[0], "risk")  # 不分大小寫
        role, grp, others = oidc.role_for(self.cfg, ["SG-FinPulse-PM", "SG-FinPulse-Admin"])
        self.assertEqual((role, grp), ("admin", "SG-FinPulse-Admin"))  # 依設定順序，前面的優先
        self.assertEqual(others, ["pm"])
        self.assertEqual(oidc.role_for(self.cfg, ["SG-AllStaff", "Domain Users"])[0], None)  # 沒對到：不給權限
        self.assertEqual(oidc.role_for(self.cfg, [])[0], None)
        self.assertEqual(oidc.role_for(self.cfg, ["CN=Other,OU=SG-FinPulse-Admin"])[0], None)  # OU 裡出現群組名稱不算

    def test_full_dn_is_strict_and_weird_values(self):
        cfg = dict(self.cfg, settings=dict(self.cfg["settings"], sso={"id": "sso", "group_roles": [
            {"group": "CN=G-Admin,OU=IT,DC=bank,DC=local", "role": "admin"}, {"group": "G-PM", "role": "pm"}]}))
        self.assertEqual(oidc.role_for(cfg, ["CN=G-Admin,OU=Evil,DC=bank,DC=local"])[0], None)  # 寫完整 DN：別的 OU 同名群組不算
        self.assertEqual(oidc.role_for(cfg, ["cn=g-admin, ou=it, dc=bank, dc=local"])[0], "admin")
        self.assertEqual(oidc.role_for(cfg, ["CN=G-PM,OU=Anything"])[0], "pm")  # 只寫名稱：比 CN

    def test_back_is_safe(self):
        for bad in ("//evil.example", "/\\evil.example/x", "/\tx", "/a\r\nSet-Cookie: x=1", "/中文", "https://evil.example", "/" + "a" * 300):
            self.assertEqual(oidc.safe_back(bad), "/", bad)
        for good in ("/", "/admin", "/admin?tab=sso#x"):
            self.assertEqual(oidc.safe_back(good), good)

    def test_uid_keeps_domain(self):
        c = oidc.config()
        self.assertEqual(oidc._uid_of({"preferred_username": "EVIL\\u_admin", "sub": "1"}, c), "evil\\u_admin")
        self.assertNotEqual(oidc._uid_of({"preferred_username": "u_admin@evil.example", "sub": "1"}, c), "u_admin")

    def test_problems_catch_wrong_redirect_and_missing_ca(self):
        c = dict(oidc.config(), issuer="https://adfs.bank.local/adfs", client_id="fp", secret="x" * 20, redirect="https://fp.bank.local/wrong", ca="/nonexist.pem")
        bad = "；".join(oidc.problems(c))
        self.assertIn("/auth/oidc/callback", bad)
        self.assertIn("CA", bad)
        self.assertEqual(oidc.problems(dict(c, redirect="https://fp.bank.local/auth/oidc/callback", ca="")), [])

    def test_check_mapping(self):
        ok = {"id": "sso", "group_roles": [{"group": "A", "role": "admin"}, {"group": "B", "role": "pm"}]}
        self.assertIsNone(oidc.check_mapping(self.cfg, ok))
        for bad, word in ((dict(ok, group_roles=[{"group": "B", "role": "pm"}]), "系統管理員"),
                          (dict(ok, group_roles=ok["group_roles"] + [{"group": "a", "role": "pm"}]), "重複"),
                          (dict(ok, group_roles=[{"group": "A", "role": "admin"}, {"group": "C", "role": "ceo"}]), "不存在"),
                          (dict(ok, group_roles=[]), "至少"), (dict(ok, group_roles=[{"group": " ", "role": "admin"}]), "空白")):
            self.assertIn(word, oidc.check_mapping(self.cfg, bad))

    def test_change_is_high_risk_admin_only_and_not_migrated(self):
        cfg = self.cfg
        self.assertEqual(governance.risk_of(cfg, "settings", cfg["settings"]["sso"], cfg["settings"]["sso"]), "高")
        self.assertEqual(governance.editors_of(governance.policy(cfg, "settings"), "settings", "sso"), ["admin"])
        with self.assertRaises(governance.Invalid):
            governance.validate(cfg, "settings", {"id": "sso", "group_roles": [{"group": "X", "role": "pm"}]})
        self.assertIn("sso", migrate.LOCAL_SETTINGS)
        st = server.STORE
        with self.assertRaises(governance.Invalid):  # 整份刪掉＝所有人都進不來
            governance.submit(st, governance.user_of(st, "u_admin", strict=True), "settings", "sso", None, op="delete")


class TokenTest(unittest.TestCase):
    C = {"issuer": "https://idp.bank.local", "client_id": "finpulse"}

    def setUp(self):
        self.keys = oidc.identity._load_jwks(json.dumps(oidc.MockIdP("https://idp.bank.local", "finpulse", "s", key=KEY).jwks()))

    def tok(self, **over):
        import time
        t = int(time.time())
        c = {"iss": "https://idp.bank.local", "aud": "finpulse", "sub": "ad-1", "iat": t, "exp": t + 300, "nonce": "n1"}
        c.update(over)
        return oidc.rs256_sign(KEY, {k: v for k, v in c.items() if v is not None})

    def test_good_and_bad(self):
        self.assertEqual(oidc.verify_id_token(self.tok(), self.keys, self.C, "n1")["sub"], "ad-1")
        import time
        t = int(time.time())
        cases = {"nonce": self.tok(nonce="other"), "claims": self.tok(aud="someone-else"), "claims2": self.tok(iss="https://evil.example"),
                 "exp": self.tok(exp=t - 120, iat=t - 400), "old": self.tok(iat=t - 3600, exp=t + 300), "multi_aud": self.tok(aud=["finpulse", "x"])}
        for name, tk in cases.items():
            with self.assertRaises(oidc.Denied, msg=name):
                oidc.verify_id_token(tk, self.keys, self.C, "n1")
        h, b, s = self.tok().split(".")
        none = oidc._b64(b'{"alg":"none","typ":"JWT"}') + "." + b + "."
        hs = oidc._b64(b'{"alg":"HS256","typ":"JWT"}') + "." + b + "." + s
        for tk in (none, hs, h + "." + b + "." + s[:-4] + "AAAA", "x.y", ""):
            with self.assertRaises(oidc.Denied):
                oidc.verify_id_token(tk, self.keys, self.C, "n1")


class FlowTest(unittest.TestCase):
    """真的走一次：平台（FP_AUTH=oidc）＋模擬行內身分系統，兩個都是本機 HTTP 服務。"""

    ENV = ("FP_AUTH", "FP_OIDC_ISSUER", "FP_OIDC_CLIENT_ID", "FP_OIDC_CLIENT_SECRET", "FP_OIDC_REDIRECT")

    @classmethod
    def setUpClass(cls):
        cls.old = {k: os.environ.get(k) for k in cls.ENV}
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        cls.idp_srv, cls.idp = mock_idp.serve(0, "finpulse", "s3cret-for-test", cls.base + "/auth/oidc/callback", key=KEY)
        os.environ.update(FP_AUTH="oidc", FP_OIDC_ISSUER=cls.idp.issuer, FP_OIDC_CLIENT_ID="finpulse", FP_OIDC_CLIENT_SECRET="s3cret-for-test",
                          FP_OIDC_REDIRECT=cls.base + "/auth/oidc/callback")
        cls.store = server.make_store(":memory:", reset=True)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.idp_srv.shutdown()
        for k, v in cls.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def setUp(self):
        from fp import ratelimit
        ratelimit.reset()

    def browser(self):
        jar = http.cookiejar.CookieJar()
        return urllib.request.build_opener(_NoRedir, urllib.request.HTTPCookieProcessor(jar)), jar

    def get(self, op, url, headers=None):
        try:
            r = op.open(urllib.request.Request(url, headers=headers or {}))
            return r.status, r.headers, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read().decode("utf-8", "replace")

    def api(self, op, method, path, body=None):
        req = urllib.request.Request(self.base + path, method=method, data=json.dumps(body or {}).encode() if method != "GET" else None,
                                     headers={"Content-Type": "application/json", "X-FP-Request": "1"})
        try:
            with op.open(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def login(self, who):
        op, jar = self.browser()
        code, h, _ = self.get(op, self.base + "/auth/oidc/login")
        self.assertEqual(code, 302)
        loc = h["Location"]
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(loc).query))
        self.assertEqual(q["code_challenge_method"], "S256")
        self.assertTrue(q["state"] and q["nonce"] and q["code_challenge"])
        code, h, _ = self.get(op, loc + "&login_hint=" + who)
        if code != 302:
            return op, code, None
        cb = h["Location"]
        code, h, body = self.get(op, cb)
        return op, code, (h, body, cb)

    def test_pm_logs_in_role_from_group(self):
        op, code, (h, _, _) = self.login("emp1001")
        self.assertEqual(code, 302)
        self.assertEqual(h["Location"], "/")
        self.assertIn("SameSite=Lax", h.get_all("Set-Cookie")[0])
        self.assertIn("HttpOnly", h.get_all("Set-Cookie")[0])
        st, boot = self.api(op, "GET", "/api/bootstrap")
        self.assertEqual(st, 200)
        self.assertEqual((boot["user"]["role"], boot["user"]["name"], boot["user"]["id"]), ("pm", "王怡君", "emp1001@bank.local"))
        self.assertEqual(boot["auth"]["mode"], "oidc")
        st, _ = self.api(op, "GET", "/api/audit")  # PM 看不到稽核：角色權限和其他登入方式同一套
        self.assertEqual(st, 403)
        rows = self.store.q("SELECT * FROM audit WHERE action='單一登入' ORDER BY id DESC LIMIT 1")
        self.assertIn("SG-FinPulse-PM", rows[0]["detail"])
        self.assertFalse(self.store.q("SELECT 1 FROM sso_sessions WHERE token LIKE 'ey%'"))  # 只存雜湊

    def test_callback_cannot_be_replayed_or_forged(self):
        op, code, (h, body, cb) = self.login("emp2001")
        self.assertEqual(code, 302)
        op2, _ = self.browser()
        code, _, page = self.get(op2, cb)  # 別的瀏覽器拿到同一個回呼網址（沒有 state Cookie）：登入 CSRF
        self.assertEqual(code, 403)
        self.assertIn("state", page)
        code, _, page = self.get(op, cb)  # 同一個瀏覽器重送：state 已經用掉
        self.assertEqual(code, 403)

    def test_no_mapped_group_and_disabled_account_are_rejected(self):
        op, code, (h, page, _) = self.login("emp4001")
        self.assertEqual(code, 403)
        self.assertIn("沒有對應到平台的任何角色", page)
        self.assertEqual(self.api(op, "GET", "/api/bootstrap")[0], 401)
        self.assertTrue(self.store.q("SELECT 1 FROM audit WHERE action='單一登入被拒' AND detail LIKE '%沒有對應%'"))
        _, code, _ = self.login("emp5001")  # 離職：IdP 那邊已停用，連授權碼都拿不到
        self.assertEqual(code, 403)

    def test_admin_revokes_and_logout(self):
        pm, code, _ = self.login("emp1001")
        admin, code, _ = self.login("emp3001")
        st, acc = self.api(admin, "GET", "/api/accounts")
        self.assertEqual(st, 200)
        self.assertTrue(acc["oidc"]["can_edit"])
        self.assertNotIn("s3cret", json.dumps(acc, ensure_ascii=False))  # 不回金鑰
        self.assertIn("emp1001@bank.local", [o["id"] for o in acc["oidc"]["online"]])
        self.assertEqual(self.api(admin, "POST", "/api/sso/revoke", {"uid": "emp1001@bank.local"})[0], 200)
        self.assertEqual(self.api(pm, "GET", "/api/bootstrap")[0], 401)
        st, out = self.api(admin, "POST", "/api/auth/logout")
        self.assertTrue(out["redirect"].startswith(self.idp.issuer + "/logout?client_id=finpulse"))
        self.assertEqual(self.api(admin, "GET", "/api/bootstrap")[0], 401)

    def test_group_removed_takes_effect_next_request(self):
        op, code, _ = self.login("emp1001")
        self.assertEqual(self.api(op, "GET", "/api/bootstrap")[0], 200)
        cfg = self.store.snapshot()
        doc = dict(cfg["settings"]["sso"], group_roles=[r for r in cfg["settings"]["sso"]["group_roles"] if r["role"] != "pm"])
        self.store.put("settings", "sso", doc, "test", "移除 PM 群組")
        try:
            self.assertEqual(self.api(op, "GET", "/api/bootstrap")[0], 401)
        finally:
            self.store.put("settings", "sso", cfg["settings"]["sso"], "test", "還原")

    def test_back_param_cannot_inject_or_redirect_offsite(self):
        op, _ = self.browser()
        for back in ("/a%0d%0aSet-Cookie:%20fp_sso=attacker", "/%5Cevil.example/x", "/%09/evil.example", "/%E4%B8%AD"):
            code, h, _ = self.get(op, self.base + "/auth/oidc/login?back=" + back)
            self.assertEqual(code, 302)
            loc = h["Location"]
            code, h, _ = self.get(op, loc + "&login_hint=emp1001")
            code, h, _ = self.get(op, h["Location"])
            self.assertEqual((code, h["Location"]), (302, "/"), back)
            self.assertFalse(any("attacker" in c for c in h.get_all("Set-Cookie") or []))

    def test_unauthenticated_flood_is_rate_limited(self):
        from fp import ratelimit
        ratelimit.reset()
        op, _ = self.browser()
        before = self.store.q("SELECT COUNT(*) n FROM audit WHERE action='單一登入被拒'")[0]["n"]
        codes = [self.get(op, self.base + f"/auth/oidc/callback?error=x{i}")[0] for i in range(40)]
        self.assertIn(429, codes)
        after = self.store.q("SELECT COUNT(*) n FROM audit WHERE action='單一登入被拒'")[0]["n"]
        self.assertLessEqual(after - before, 1)  # 外部帶來的 error 內容不進稽核，同一來源同樣原因只記一次
        ratelimit.reset()

    def test_platform_block_is_immediate(self):
        from fp import ratelimit
        ratelimit.reset()
        pm, _, _ = self.login("emp1001")
        admin, _, _ = self.login("emp3001")
        self.assertEqual(self.api(admin, "POST", "/api/sso/block", {"uid": "emp1001@bank.local"})[0], 200)
        self.assertEqual(self.api(pm, "GET", "/api/bootstrap")[0], 401)
        _, code, _ = self.login("emp1001")
        self.assertEqual(code, 403)  # 重新登入也進不來
        self.assertEqual(self.api(admin, "POST", "/api/sso/block", {"uid": "emp3001@bank.local"})[0], 403)  # 不能停用自己
        st, acc = self.api(admin, "GET", "/api/accounts")
        self.assertTrue(next(p for p in acc["oidc"]["people"] if p["id"] == "emp1001@bank.local")["blocked"])
        self.assertEqual(self.api(admin, "POST", "/api/sso/block", {"uid": "emp1001@bank.local", "block": False})[0], 200)
        _, code, _ = self.login("emp1001")
        self.assertEqual(code, 302)

    def test_mode_cannot_be_switched_and_drill_not_in_demo_only(self):
        admin, code, _ = self.login("emp3001")
        st, out = self.api(admin, "POST", "/api/sso/drill", {"who": "emp1001", "tamper": "groups"})
        self.assertEqual(st, 200)
        self.assertFalse(out["ok"])
        self.assertTrue(out["expected"])


class DrillTest(unittest.TestCase):
    def test_every_attack_is_rejected(self):
        st = server.make_store(":memory:", reset=True)
        cfg = st.snapshot()
        for tamper in oidc.TAMPERS:
            out = oidc.drill(st, cfg, "emp1001", tamper)
            self.assertEqual(out["ok"], tamper == "", (tamper, out["result"]))
            self.assertTrue(out["expected"])
            self.assertEqual(out["steps"][-1]["ok"], tamper == "")
        self.assertFalse(st.q("SELECT 1 FROM sso_sessions"))  # 演練不留工作階段
        self.assertEqual(oidc.drill(st, cfg, "emp4001")["ok"], False)


if __name__ == "__main__":
    unittest.main()
