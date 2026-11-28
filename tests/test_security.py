"""帳號登入、密碼政策、工作階段、稽核雜湊鏈。"""
import http.cookiejar
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402
from fp import accounts, governance, seed  # noqa: E402
from fp.store import Store  # noqa: E402

accounts.ITER = 1200  # 測試用：正式值是 600,000 次
GOOD = "Tulip-River-2026!"


class AccountsTest(unittest.TestCase):
    def setUp(self):
        self.s = server.make_store(":memory:", reset=True)
        self.cfg = self.s.snapshot()
        accounts._ip_fails.clear()

    def test_password_policy(self):
        for bad, why in (("Short1!", "至少"), ("alllowercaseletters", "至少 3 種"), ("u_pm-Abcdefg-123", "帳號或姓名"), ("x" * 200, "太長")):
            with self.assertRaises(accounts.Denied) as e:
                accounts.set_password(self.s, self.cfg, "u_pm", bad)
            self.assertIn(why, str(e.exception))
        accounts.set_password(self.s, self.cfg, "u_pm", GOOD)
        row = self.s.q("SELECT * FROM credentials WHERE user_id='u_pm'")[0]
        self.assertNotIn(GOOD, json.dumps(row, ensure_ascii=False))  # 資料庫裡沒有明碼
        self.assertEqual((len(row["hash"]), len(row["salt"])), (64, 32))

    def test_recent_passwords_cannot_be_reused(self):
        accounts.set_password(self.s, self.cfg, "u_pm", GOOD)
        accounts.set_password(self.s, self.cfg, "u_pm", "Second-Password-77")
        with self.assertRaises(accounts.Denied) as e:
            accounts.set_password(self.s, self.cfg, "u_pm", GOOD)
        self.assertIn("最近", str(e.exception))
        with self.assertRaises(accounts.Denied):
            accounts.change_password(self.s, self.cfg, "u_pm", "wrong", "Third-Password-88")
        accounts.change_password(self.s, self.cfg, "u_pm", "Second-Password-77", "Third-Password-88")

    def test_login_lockout_and_same_message_for_unknown_account(self):
        accounts.set_password(self.s, self.cfg, "u_pm", GOOD)
        msgs = set()
        for uid in ("u_pm", "nobody"):
            with self.assertRaises(accounts.Denied) as e:
                accounts.login(self.s, self.cfg, uid, "bad", "1.1.1.1")
            msgs.add(str(e.exception))
        self.assertEqual(len(msgs), 1)  # 不透露帳號存不存在
        for _ in range(4):
            with self.assertRaises(accounts.Denied):
                accounts.login(self.s, self.cfg, "u_pm", "bad", "1.1.1.1")
        with self.assertRaises(accounts.Denied):  # 鎖定後連正確密碼也進不來
            accounts.login(self.s, self.cfg, "u_pm", GOOD, "1.1.1.1")
        st = next(a for a in accounts.status(self.s, self.cfg) if a["id"] == "u_pm")
        self.assertEqual(st["locked_minutes"], 15)
        self.assertTrue(self.s.q("SELECT 1 FROM audit WHERE action='帳號鎖定'"))
        accounts.unlock(self.s, "u_pm")
        token, uid = accounts.login(self.s, self.cfg, "u_pm", GOOD, "1.1.1.1")
        self.assertEqual(uid, "u_pm")
        self.assertFalse(self.s.q("SELECT 1 FROM auth_sessions WHERE token=?", (token,)))  # 只存代碼的雜湊

    def test_session_idle_timeout_and_revoke(self):
        accounts.set_password(self.s, self.cfg, "u_pm", GOOD)
        token, _ = accounts.login(self.s, self.cfg, "u_pm", GOOD)
        self.assertEqual(accounts.session(self.s, self.cfg, token)["uid"], "u_pm")
        self.s.x("UPDATE auth_sessions SET seen = seen - 16*60")
        self.assertIsNone(accounts.session(self.s, self.cfg, token))  # 閒置超過 15 分鐘
        token, _ = accounts.login(self.s, self.cfg, "u_pm", GOOD)
        self.s.x("UPDATE auth_sessions SET created = created - 9*3600")
        self.assertIsNone(accounts.session(self.s, self.cfg, token))  # 單次登入最長 8 小時
        token, _ = accounts.login(self.s, self.cfg, "u_pm", GOOD)
        accounts.revoke(self.s, "u_pm")
        self.assertIsNone(accounts.session(self.s, self.cfg, token))
        self.assertIsNone(accounts.session(self.s, self.cfg, "garbage"))

    def test_temp_password_must_be_changed_and_old_password_expires(self):
        pw = accounts.issue_temp(self.s, self.cfg, "u_mgr")
        token, _ = accounts.login(self.s, self.cfg, "u_mgr", pw)
        self.assertTrue(accounts.session(self.s, self.cfg, token)["must_change"])
        accounts.change_password(self.s, self.cfg, "u_mgr", pw, GOOD)
        self.assertFalse(accounts.session(self.s, self.cfg, token)["must_change"])
        self.s.x("UPDATE credentials SET changed_at = changed_at - 91*86400 WHERE user_id='u_mgr'")
        s = accounts.session(self.s, self.cfg, token)
        self.assertTrue(s["must_change"] and s["expired"])  # 超過 90 天要換

    def test_sso_header_only_from_trusted_proxy(self):
        h = {"X-Forwarded-User": "BANK\\u_risk"}
        self.assertEqual(accounts.sso_user(self.cfg, h, "127.0.0.1"), "u_risk")
        self.assertIsNone(accounts.sso_user(self.cfg, h, "10.9.9.9"))  # 不是從代理來的，標頭不算數
        self.assertIsNone(accounts.sso_user(self.cfg, {"X-Forwarded-User": "stranger"}, "127.0.0.1"))

    def test_account_changes_go_through_review(self):
        admin, risk, pm = (governance.user_of(self.s, u) for u in ("u_admin", "u_risk", "u_pm"))
        with self.assertRaises(governance.Forbidden):
            governance.submit(self.s, pm, "users", "u_new", {"name": "新同仁", "role": "pm", "enabled": True})
        ch = governance.submit(self.s, admin, "users", "u_new", {"name": "新同仁", "role": "pm", "enabled": True})
        self.assertEqual((ch["risk"], ch["status"]), ("高", "待覆核"))
        with self.assertRaises(governance.Forbidden):  # 系統管理員不能核准（職務分離）
            governance.decide(self.s, admin, ch["id"], True)
        governance.decide(self.s, risk, ch["id"], True)
        self.assertIn("u_new", self.s.snapshot()["users"])
        with self.assertRaises(governance.Invalid) as e:  # 最後一位管理員不能停用
            governance.submit(self.s, admin, "users", "u_admin", {"name": "林管理員", "role": "admin", "dept": "資訊處", "enabled": False})
        self.assertIn("系統管理員", str(e.exception))
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, admin, "users", "u_x", {"name": "x", "role": "nope"})
        # 密碼政策：只有管理員能送、屬高風險、數值要合理
        pol = dict(self.s.snapshot()["settings"]["security"], min_len=14)
        with self.assertRaises(governance.Forbidden):
            governance.submit(self.s, governance.user_of(self.s, "u_data"), "settings", "security", pol)
        self.assertEqual(governance.submit(self.s, admin, "settings", "security", pol)["risk"], "高")
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, admin, "settings", "security", dict(pol, min_len=4))

    def test_disabled_account_cannot_login(self):
        accounts.set_password(self.s, self.cfg, "u_pm", GOOD)
        token, _ = accounts.login(self.s, self.cfg, "u_pm", GOOD)
        self.s.put("users", "u_pm", {"id": "u_pm", "name": "陳專員", "role": "pm", "enabled": False}, "t")
        cfg = self.s.snapshot()
        self.assertIsNone(accounts.session(self.s, cfg, token))
        with self.assertRaises(accounts.Denied):
            accounts.login(self.s, cfg, "u_pm", GOOD)


class AuditChainTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        for i in range(6):
            self.s.audit({"name": "甲", "role_name": "主管"}, "核准變更", f"單 {i}", "內容")

    def test_chain_detects_edit_delete_and_insert(self):
        v = self.s.audit_verify()
        self.assertEqual((v["ok"], v["count"], len(v["head"])), (True, 6, 64))
        self.s.x("UPDATE audit SET detail='改過' WHERE id=3")
        v = self.s.audit_verify()
        self.assertEqual((v["ok"], v["broken_at"]), (False, 3))
        self.assertIn("被改過", v["reason"])
        self.s.x("UPDATE audit SET detail='內容' WHERE id=3")
        self.assertTrue(self.s.audit_verify()["ok"])
        self.s.x("DELETE FROM audit WHERE id=4")
        v = self.s.audit_verify()
        self.assertEqual((v["ok"], v["broken_at"]), (False, 5))
        self.assertIn("刪除", v["reason"])

    def test_signed_chain_cannot_be_recomputed_without_the_key(self):
        os.environ["FP_AUDIT_KEY"] = "k1"
        try:
            s = Store(":memory:")
            s.audit("system", "a")
            s.audit("system", "b")
            self.assertTrue(s.audit_verify()["signed"] and s.audit_verify()["ok"])
            os.environ["FP_AUDIT_KEY"] = "other"
            self.assertFalse(s.audit_verify()["ok"])
        finally:
            del os.environ["FP_AUDIT_KEY"]

    def test_old_database_is_sealed_and_upgraded(self):
        s = Store(":memory:")
        s.x("INSERT INTO audit(at,who,role,action,target,detail) VALUES('2026-01-01 00:00:00','舊','','舊紀錄','','')")
        s._seal()
        self.assertTrue(s.audit_verify()["ok"])
        s.reset({k: v for k, v in seed.CONFIG.items()})
        s.x("DELETE FROM docs WHERE coll='users' AND id='u_admin'")
        s._snap = None
        self.assertEqual(s.ensure(seed.CONFIG, ("roles", "users", "policies")), ["users/u_admin"])
        self.assertIn("u_admin", s.snapshot()["users"])


class LoginApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server.make_store(":memory:", reset=True)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def client(self):
        return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def call(self, op, method, path, body=None, user="u_pm", **headers):
        h = {"Content-Type": "application/json", "X-User": user, "X-FP-Request": "1"}
        h.update({k.replace("_", "-"): v for k, v in headers.items()})
        h = {k: v for k, v in h.items() if v is not None}
        req = urllib.request.Request(self.base + path, method=method, data=json.dumps(body).encode() if body is not None else None, headers=h)
        try:
            with op.open(req) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if "json" in r.headers.get("Content-Type", "") else raw.decode("utf-8-sig")), r.headers
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read()), e.headers

    def test_full_login_flow(self):
        a, b, anon = self.client(), self.client(), self.client()
        accounts._ip_fails.clear()
        # 示範模式：可切換身分；跨站請求一律擋
        code, boot, hdr = self.call(a, "GET", "/api/bootstrap", user="u_admin")
        self.assertEqual((code, boot["auth"]["mode"], boot["user"]["admin"]), (200, "demo", True))
        self.assertIn("frame-ancestors 'none'", hdr["Content-Security-Policy"])
        self.assertEqual(self.call(a, "POST", "/api/simulate", {"n": 1}, Origin="https://evil.example")[0], 403)
        self.assertEqual(self.call(a, "POST", "/api/security/mode", {"mode": "accounts", "password": GOOD}, user="u_pm")[0], 403)
        self.assertEqual(self.call(a, "POST", "/api/security/mode", {"mode": "accounts", "password": "weak"}, user="u_admin")[0], 422)
        self.assertEqual(self.call(a, "POST", "/api/reset", {"confirm": "no"}, user="u_audit")[0], 403)  # 稽核唯讀
        try:
            # 切到帳號密碼：管理員設好自己的密碼，當場登入
            code, r, _ = self.call(a, "POST", "/api/security/mode", {"mode": "accounts", "password": GOOD}, user="u_admin")
            self.assertEqual((code, r["mode"]), (200, "accounts"))
            code, boot, _ = self.call(a, "GET", "/api/bootstrap", user="u_risk")  # X-User 不再有用
            self.assertEqual((code, boot["user"]["id"], boot["auth"]["mode"]), (200, "u_admin", "accounts"))
            self.assertEqual(self.call(anon, "GET", "/api/bootstrap", user="u_admin")[0:2], (401, {"error": "請先登入", "auth": "accounts"}))
            self.assertEqual(self.call(a, "POST", "/api/reset", {"confirm": "RESET"})[0], 403)  # 示範功能關閉
            self.assertEqual(self.call(a, "POST", "/api/accounts/u_pm/unlock", {}, X_FP_Request=None)[0], 403)  # 少了本站標頭
            self.assertEqual(self.call(a, "PUT", "/api/cfg/campaigns/K1", {"body": {}})[0], 403)  # 管理員不能改業務設定
            # 發臨時密碼 → 對方登入 → 被要求先改密碼 → 改完才能用
            code, t, _ = self.call(a, "POST", "/api/accounts/u_pm/temp", {})
            self.assertEqual(code, 200)
            self.assertEqual(self.call(a, "POST", "/api/accounts/u_admin/temp", {})[0], 403)
            self.assertEqual(self.call(b, "POST", "/api/auth/login", {"user": "u_pm", "password": "nope"})[0], 401)
            code, r, hdr = self.call(b, "POST", "/api/auth/login", {"user": "u_pm", "password": t["password"]})
            self.assertEqual((code, r["user"]["role"]), (200, "pm"))
            self.assertIn("HttpOnly; SameSite=Strict", hdr["Set-Cookie"])
            code, r, _ = self.call(b, "GET", "/api/bootstrap")
            self.assertEqual((code, r.get("must_change")), (403, True))
            self.assertEqual(self.call(b, "POST", "/api/auth/password", {"old": t["password"], "new": "short"})[0], 422)
            self.assertEqual(self.call(b, "POST", "/api/auth/password", {"old": t["password"], "new": "Maple-Bridge-4471"})[0], 200)
            self.assertEqual(self.call(b, "GET", "/api/bootstrap")[1]["user"]["id"], "u_pm")
            self.assertEqual(self.call(b, "POST", "/api/accounts/u_mgr/temp", {})[0], 403)  # 不是管理員
            # 帳號清單：管理員看全部，一般同仁只看自己；回應裡沒有任何密碼資料
            code, lst, _ = self.call(a, "GET", "/api/accounts")
            self.assertEqual(len(lst["items"]), 6)
            self.assertEqual({i["id"] for i in self.call(b, "GET", "/api/accounts")[1]["items"]}, {"u_pm"})
            self.assertNotIn("hash", json.dumps(lst))
            # 查看客戶資料留軌跡；稽核可驗證、可匯出
            self.assertEqual(self.call(b, "GET", "/api/customer/C001")[0], 200)
            code, au, _ = self.call(a, "GET", "/api/audit?action=" + urllib.request.quote("查看客戶資料"))
            self.assertEqual([(x["who"], x["target"]) for x in au["items"]], [("陳專員", "C001")])
            self.assertTrue(self.call(a, "GET", "/api/audit/verify")[1]["ok"])
            code, csv, hdr = self.call(a, "GET", "/api/audit/export")
            self.assertIn("attachment", hdr["Content-Disposition"])
            self.assertIn("發臨時密碼", csv)
            self.assertIn("最後一筆指紋", csv)
            self.assertNotIn(t["password"], csv)
            # 強制登出、登出
            self.assertEqual(self.call(a, "POST", "/api/accounts/u_pm/revoke", {})[0], 200)
            self.assertEqual(self.call(b, "GET", "/api/bootstrap")[0], 401)
        finally:
            code, r, _ = self.call(a, "POST", "/api/security/mode", {"mode": "demo"})
        self.assertEqual((code, r["mode"]), (200, "demo"))
        self.assertEqual(self.call(anon, "GET", "/api/bootstrap", user="u_mgr")[1]["user"]["id"], "u_mgr")


if __name__ == "__main__":
    unittest.main()
