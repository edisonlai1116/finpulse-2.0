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
from fp import accounts, apigw, compliance, governance, identity, llm, runtime, seed  # noqa: E402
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
        os.environ["FP_SSO_DOMAINS"] = "bank"
        self.addCleanup(os.environ.pop, "FP_SSO_DOMAINS", None)
        self.assertEqual(accounts.sso_user(self.cfg, h, "127.0.0.1"), "u_risk")
        self.assertIsNone(accounts.sso_user(self.cfg, h, "10.9.9.9"))  # 不是從代理來的，標頭不算數
        self.assertIsNone(accounts.sso_user(self.cfg, {"X-Forwarded-User": "stranger"}, "127.0.0.1"))

    def test_sso_domain_must_match(self):
        """審查 R16：u_admin@evil.example 不能以系統管理員登入；帶網域的寫法要在允許清單內。"""
        os.environ.pop("FP_SSO_DOMAINS", None)
        self.assertEqual(accounts.sso_user(self.cfg, {"X-Forwarded-User": "u_risk"}, "127.0.0.1"), "u_risk")
        uid, why = accounts.sso_check(self.cfg, {"X-Forwarded-User": "u_admin@evil.example"}, "127.0.0.1")
        self.assertIsNone(uid)
        self.assertIn("evil.example", why)
        self.assertIsNone(accounts.sso_user(self.cfg, {"X-Forwarded-User": "BANK\\u_admin"}, "127.0.0.1"))  # 沒設允許網域時帶網域一律拒絕
        os.environ["FP_SSO_DOMAINS"] = "bank,sinopac.com"
        try:
            self.assertEqual(accounts.sso_user(self.cfg, {"X-Forwarded-User": "BANK\\u_admin"}, "127.0.0.1"), "u_admin")
            self.assertEqual(accounts.sso_user(self.cfg, {"X-Forwarded-User": "U_Admin@SinoPac.com"}, "127.0.0.1"), "u_admin")
            self.assertIsNone(accounts.sso_user(self.cfg, {"X-Forwarded-User": "u_admin@evil.example"}, "127.0.0.1"))
            self.assertIsNone(accounts.sso_user(self.cfg, {"X-Forwarded-User": "u_admin@sinopac.com.evil.example"}, "127.0.0.1"))
            self.assertIsNone(accounts.sso_user(self.cfg, {"X-Forwarded-User": "u_admin@"}, "127.0.0.1"))
            self.assertIsNone(accounts.sso_user(self.cfg, {"X-Forwarded-User": "u_admin\r\nX: y"}, "127.0.0.1"))
        finally:
            os.environ.pop("FP_SSO_DOMAINS", None)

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

    def test_first_start_in_accounts_mode_issues_an_admin_temp_password(self):
        self.assertIsNone(accounts.bootstrap(self.s, self.cfg))  # 示範模式不需要
        accounts.set_mode(self.s, "accounts")
        uid, pw = accounts.bootstrap(self.s, self.cfg)
        self.assertEqual(uid, "u_admin")
        token, _ = accounts.login(self.s, self.cfg, uid, pw)
        self.assertTrue(accounts.session(self.s, self.cfg, token)["must_change"])
        self.assertIsNone(accounts.bootstrap(self.s, self.cfg))  # 已經有人有密碼就不再產生
        self.assertNotIn(pw, json.dumps(self.s.q("SELECT * FROM audit"), ensure_ascii=False))
        uid2, pw2 = accounts.bootstrap(self.s, self.cfg, force=True)  # 忘記密碼：--reset-admin
        self.assertNotEqual(pw, pw2)
        with self.assertRaises(accounts.Denied):
            accounts.login(self.s, self.cfg, uid, pw)
        accounts.set_mode(self.s, "demo")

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


class ComplianceTest(unittest.TestCase):
    def setUp(self):
        self.s = server.make_store(":memory:", reset=True)
        self.cfg = self.s.snapshot()

    def test_scenario_cards_and_risk_levels_follow_the_live_config(self):
        cards = {c["id"]: c for c in compliance.scenarios(self.cfg)}
        cc = cards["credit_card"]
        self.assertEqual((cc["risk"]["level"], [d["level"] for d in cc["risk"]["dims"]]), (3, [3, 3, 2]))  # 碰客戶資料、可代客戶暫停卡片（可復原的寫入）→ 中高
        self.assertEqual(cards["market"]["risk"]["level"], 1)  # 只給行員看的公開資訊
        self.assertTrue(not cc["actions"]["read_only"] and "客戶當下同意" in cc["actions"]["text"] and not cc["missing"])  # 代客戶改電子帳單：寫入但要同意
        self.assertIn("交易疑問", cc["abnormal"][0][1])
        # 給它一個能寫入的工具：動作影響升到第 3 級，登錄卡同步改變（就高不就低）
        cfg = json.loads(json.dumps(self.cfg))
        cfg["tools"]["fx_quote"]["permission"] = "可寫入"
        fx = compliance.scenario(cfg, cfg["agents"]["fx"])
        self.assertEqual((fx["risk"]["level"], fx["actions"]["read_only"]), (3, False))
        # 對客通路拿掉揭露文字：登錄卡標示待補，而且這種設定存不進去
        cfg["channels"]["cust"]["disclosure"] = ""
        self.assertTrue(any("揭露" in m for m in compliance.scenario(cfg, cfg["agents"]["credit_card"])["missing"]))
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, governance.user_of(self.s, "u_data"), "channels", "cust", dict(self.cfg["channels"]["cust"], disclosure=" "))

    def test_change_request_shows_risk_level_change_before_approval(self):
        data = governance.user_of(self.s, "u_data")
        mk = dict(self.cfg["agents"]["market"], channels=["staff", "cust"])  # 原本只給行員看的市場資訊，改成也對客
        ch = governance.submit(self.s, data, "agents", "market", mk)
        lv = compliance.level_change(self.cfg, governance.get_change(self.s, ch["id"]))
        self.assertEqual([(x["agent"], x["before"], x["after"], x["up"]) for x in lv], [("市場資訊 Agent", "L1 低", "L2 中低", True)])
        self.assertIn("動作影響 1→2", lv[0]["dims"])
        k = governance.submit(self.s, governance.user_of(self.s, "u_pm"), "campaigns", "K1", dict(self.cfg["campaigns"]["K1"], end="2026-12-07"))
        self.assertEqual(compliance.level_change(self.cfg, governance.get_change(self.s, k["id"])), [])

    def test_mapping_is_backed_by_live_evidence_and_never_overclaims(self):
        d = compliance.assess(self.s, self.cfg, llm.CONN.public()["active"])
        self.assertEqual(sum(d["tally"].values()), len(d["items"]))
        self.assertEqual({r["source"] for r in d["items"]}, {"ai", "agent", "aiact", "bank", "sec"})
        for r in d["items"]:
            self.assertFalse(r["status"] == compliance.OK and r["gap"], r["ask"])  # 還有缺口就不能標已具備
        by = {r["ask"]: r for r in d["items"]}
        self.assertEqual(by["資安檢測"]["status"], compliance.TODO)
        self.assertEqual(by["存取控管"]["status"], compliance.PART)  # 示範模式不用密碼，不能算已具備
        self.assertIn("尚未執行評測", by["上線前與變更後都要驗證"]["proof"])
        # 做了事，舉證跟著變
        pm, mgr = governance.user_of(self.s, "u_pm"), governance.user_of(self.s, "u_mgr")
        ch = governance.submit(self.s, pm, "campaigns", "K1", dict(self.cfg["campaigns"]["K1"], end="2026-12-06"))
        governance.decide(self.s, mgr, ch["id"], True)
        runtime.turn(self.s, "C003", "這筆不是我刷的", channel="cust")
        d2 = compliance.assess(self.s, self.s.snapshot(), None)
        by = {r["ask"]: r for r in d2["items"]}
        self.assertIn("變更單 1 張", by["對 AI 的使用負責，有明確的權責與覆核"]["proof"])
        self.assertIn("轉真人 1 則", by["人類可控：重要決定不交給 AI"]["proof"])
        # 金管會資安強化措施（五大防線）：依公開報導整理、標明非原文；舉證即時算，缺口照寫
        src = next(x for x in d2["sources"] if x["id"] == "sec")
        self.assertIn("非金管會原文", src["note"])
        sec = {r["ref"]: r for r in d2["items"] if r["source"] == "sec"}
        self.assertEqual(len({k.split("｜")[0] for k in sec}), 6)  # 五大防線＋董事會提報
        self.assertEqual(sec["防線二｜身分與多因子驗證"]["status"], compliance.TODO)  # 示範模式：不能說有多因子
        self.assertIn("多因子", sec["防線二｜身分與多因子驗證"]["gap"])
        self.assertIn("有效期限 90 天", sec["防線二｜API 金鑰與服務帳號"]["proof"])
        self.assertEqual(sec["防線二｜API 金鑰與服務帳號"]["status"], compliance.PART)
        self.assertIn("異常", sec["防線二｜API 金鑰與服務帳號"]["gap"])  # 監控異常使用還做不到：照寫
        self.assertIn("示範金鑰", sec["防線三｜防越權"]["gap"])  # 客戶權杖還是示範金鑰：不能標已具備（獨立審查）
        self.assertEqual(sec["防線三｜防越權"]["status"], compliance.PART)
        from fp import apigw as gw  # 有一把過期沒撤銷的金鑰：不能再說「已具備」
        gw.issue(self.s, self.s.snapshot(), "app_backend", "測試")
        self.s.x("UPDATE api_keys SET expires='2000-01-01 00:00:00'")
        k2 = next(r for r in compliance.assess(self.s, self.s.snapshot(), None)["items"] if r["ref"] == "防線二｜API 金鑰與服務帳號")
        self.assertIn("有過期的金鑰還沒撤銷", k2["gap"])
        self.assertIn("已過期 1 把", k2["proof"])
        self.assertIn("轉真人", json.dumps(d2["items"], ensure_ascii=False))
        f = compliance.assess(self.s, self.s.snapshot(), None, {"csp_script_self": False, "max_conn": 1, "backlog": 1, "timeout_s": 1, "json_depth": 1})
        self.assertIn("仍允許內嵌程式", next(r for r in f["items"] if r["ref"] == "防線一｜縮減曝險面")["proof"])
        html = compliance.report_html(dict(d2, audit_head="abc"), "9.9.9", "測試<b>")
        self.assertIn("五大防線", html)
        self.assertIn("信用卡 Agent", html)
        self.assertIn("測試&lt;b&gt;", html)
        self.assertNotIn("<script", html)

    def test_old_api_key_table_is_upgraded_with_expiry(self):
        """舊資料庫（一個用戶端一把、沒有到期日）升級：既有金鑰保留、補上到期日，之後可以新舊並存。"""
        from fp import apigw as gw
        self.s.db.executescript("DROP TABLE api_keys; CREATE TABLE api_keys(client_id TEXT PRIMARY KEY, prefix TEXT, hash TEXT, created TEXT, created_by TEXT, last_used TEXT);")
        self.s.db.execute("INSERT INTO api_keys VALUES('app_backend','abcd1234','h','2026-11-01 10:00:00','測試','')")
        gw.attach(self.s)
        r = self.s.q("SELECT * FROM api_keys")[0]
        self.assertEqual((r["client_id"], r["prefix"]), ("app_backend", "abcd1234"))
        self.assertGreater(r["expires"], gw._at(80))  # 到期日從升級這天起算，舊金鑰不會一升級就過期（獨立審查）
        self.assertTrue(self.s.q("SELECT 1 FROM audit WHERE action='API 金鑰升級補上到期日'"))
        gw.issue_ex(self.s, self.cfg, "app_backend", "測試", rotate=True)
        self.assertEqual(len(self.s.q("SELECT 1 FROM api_keys WHERE client_id='app_backend'")), 2)

    def test_customer_can_ask_for_a_human(self):
        for text in ("轉真人", "我要找客服", "可以換真人客服嗎", "不要機器人"):
            r = runtime.turn(self.s, "C001", text, channel="cust")
            self.assertTrue(r["meta"]["handoff"], text)
            self.assertIn("轉接客服專員", json.dumps(r["reply"], ensure_ascii=False))
        r = runtime.turn(self.s, "C001", "這期卡費多少？", channel="cust")
        self.assertFalse(r["meta"]["handoff"])
        r = runtime.turn(self.s, "C001", "客服專員上次跟我說年費可以減免，請問條件是什麼", channel="cust")
        self.assertNotIn("轉接客服專員", json.dumps(r["reply"], ensure_ascii=False))  # 只是提到客服，不是要找真人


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
        script_src = hdr["Content-Security-Policy"].split("script-src")[1].split(";")[0]
        self.assertNotIn("unsafe-inline", script_src)  # 審查 R10：程式不允許內嵌
        self.assertNotIn("unsafe-eval", script_src)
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
            self.assertEqual(len(lst["items"]), 7)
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
            # 合規對照與自評報告
            code, cmp_, _ = self.call(b, "GET", "/api/compliance")
            self.assertEqual((code, len(cmp_["scenarios"])), (200, 4))  # 每個 Agent 一個場景（0.27.76 起有理財 Agent）
            self.assertEqual(next(r for r in cmp_["items"] if r["ask"] == "存取控管")["status"], "已具備")  # 帳號密碼登入中
            code, rep, hdr = self.call(b, "GET", "/api/compliance/report")
            self.assertIn("text/html", hdr["Content-Type"])
            self.assertIn("AI 治理自評底稿", rep)
            self.assertIn("陳專員", rep)
            # 強制登出、登出
            self.assertEqual(self.call(a, "POST", "/api/accounts/u_pm/revoke", {})[0], 200)
            self.assertEqual(self.call(b, "GET", "/api/bootstrap")[0], 401)
        finally:
            code, r, _ = self.call(a, "POST", "/api/security/mode", {"mode": "demo"})
        self.assertEqual((code, r["mode"]), (200, "demo"))
        self.assertEqual(self.call(anon, "GET", "/api/bootstrap", user="u_mgr")[1]["user"]["id"], "u_mgr")


class FrontOnlyTest(LoginApiTest):
    """試用同仁：只能用對話體驗。分流要由伺服器把關，不能只靠畫面把按鈕藏起來。"""

    def test_full_login_flow(self):
        pass  # 這個類別只借用上面的 call／client

    def test_tester_can_chat_but_cannot_reach_admin_side(self):
        t = self.client()
        code, boot, _ = self.call(t, "GET", "/api/bootstrap", user="u_test")
        self.assertEqual((code, boot["user"]["front_only"], boot["policies"]), (200, True, []))
        self.assertEqual(boot["user"]["channels"], ["cust"])
        self.assertEqual(self.call(t, "POST", "/api/chat", {"customer": "C001", "text": "這期卡費多少？", "channel": "staff"}, user="u_test")[0], 403)  # 審查 R14：通路由身分決定
        code, r, _ = self.call(t, "POST", "/api/chat", {"customer": "C001", "text": "這期卡費多少？"}, user="u_test")
        self.assertEqual(code, 200)
        self.assertIn("18,450", json.dumps(r["reply"], ensure_ascii=False))
        self.assertFalse({"trace", "spans", "meta"} & set(r))  # 不給執行軌跡、tokens、成本
        self.assertEqual(self.call(t, "POST", "/api/events", {"conv_id": r["conv_id"], "session_id": r["session_id"], "type": "feedback", "data": {"value": "up"}}, user="u_test")[0], 200)
        self.assertEqual(self.call(t, "POST", "/api/events", {"conv_id": r["conv_id"], "type": "feedback", "data": {"value": "down"}}, user="u_test")[0], 403)  # 不是自己這段對話：不能按 👎
        self.assertEqual(self.call(t, "GET", "/api/home?customer=C001&channel=staff", user="u_test")[0], 403)
        self.assertEqual(self.call(t, "GET", "/api/home?customer=C001&channel=cust", user="u_test")[0], 200)
        # 審查 R14：客戶資料只回輪廓摘要、只限示範客戶
        code, c, _ = self.call(t, "GET", "/api/customer/C001", user="u_test")
        self.assertEqual(code, 200)
        self.assertTrue(c["limited"])
        self.assertFalse({"tx", "bill", "reco", "graph", "campaigns"} & set(c))
        self.assertNotIn("aum", c["features"])
        self.assertFalse({"avail", "limit"} & set(c["cards"][0]))
        self.assertNotIn("salary", c["profile"])
        self.assertEqual(self.call(t, "GET", "/api/customer/S0000001", user="u_test")[0], 403)
        # 不能從對話、首頁推薦、通知繞過（獨立審查：u_test 問 S0000042「我這期帳單多少」拿到金額）
        self.assertEqual(self.call(t, "POST", "/api/chat", {"customer": "S0000042", "text": "我這期帳單多少"}, user="u_test")[0], 403)
        self.assertEqual(self.call(t, "GET", "/api/home?customer=S0000042&channel=cust", user="u_test")[0], 403)
        self.assertEqual(self.call(t, "GET", "/api/nudges?customer=S0000042", user="u_test")[0], 403)
        self.assertEqual(self.call(t, "POST", "/api/act", {"customer": "S0000042", "action": "先暫停這張卡", "conv_id": 1}, user="u_test")[0], 403)
        self.assertIn("tx", self.call(t, "GET", "/api/customer/C002", user="u_data")[1])  # 維護者照舊看得到完整的客戶 360
        for method, path in (("GET", "/api/cfg/agents"), ("GET", "/api/audit"), ("GET", "/api/conversations"), ("GET", "/api/accounts"), ("GET", "/api/package/export"),
                             ("PUT", "/api/cfg/campaigns/K1"), ("POST", "/api/simulate"), ("POST", "/api/reset"), ("GET", "/api/compliance")):
            self.assertEqual(self.call(t, method, path, {} if method != "GET" else None, user="u_test")[0], 403, path)
        self.assertIn("trace", self.call(t, "POST", "/api/chat", {"customer": "C001", "text": "這期卡費多少？"}, user="u_pm")[1])  # 維護者照舊看得到
        with urllib.request.urlopen(self.base + "/admin") as r:  # /admin 與 / 是同一份程式，分流靠登入後的角色
            self.assertIn("FinPulse", r.read().decode("utf-8"))

    def test_batch_tester_accounts_are_immediate_but_cannot_be_promoted_without_review(self):
        a, b = self.client(), self.client()
        accounts._ip_fails.clear()
        rows = [{"id": "e10234", "name": "王小明", "dept": "客服中心"}, {"id": "e10567", "name": "李小華"}]
        self.assertEqual(self.call(a, "POST", "/api/accounts/batch", {"rows": rows}, user="u_admin")[0], 403)  # 示範模式：任何人都能冒充管理員，不准建帳號
        self.call(a, "POST", "/api/security/mode", {"mode": "accounts", "password": GOOD}, user="u_admin")
        try:
            self.assertEqual(self.call(a, "POST", "/api/accounts/batch", {"rows": [{"id": "x y", "name": "壞"}]})[0], 422)
            code, r, _ = self.call(a, "POST", "/api/accounts/batch", {"rows": rows})
            self.assertEqual((code, [u["id"] for u in r["items"]]), (200, ["e10234", "e10567"]))
            self.assertEqual(self.call(a, "POST", "/api/accounts/batch", {"rows": rows})[0], 422)  # 重複
            st = server.STORE
            self.assertEqual(st.snapshot()["users"]["e10234"]["role"], "tester")
            self.assertNotIn(r["items"][0]["password"], json.dumps(st.q("SELECT * FROM audit"), ensure_ascii=False))
            admin = governance.user_of(st, "u_admin")
            up = governance.submit(st, admin, "users", "e10234", dict(st.snapshot()["users"]["e10234"], role="pm"))
            self.assertEqual((up["risk"], up["status"]), ("高", "待覆核"))  # 升級成維護者要風控法遵核准
            off = governance.submit(st, admin, "users", "e10567", dict(st.snapshot()["users"]["e10567"], enabled=False))
            self.assertEqual(off["status"], "已生效")  # 停用試用帳號不必覆核
            # 帳號密碼登入：試用同仁用臨時密碼登入、改密碼之後只看得到自己
            pw = r["items"][0]["password"]
            self.assertEqual(self.call(b, "POST", "/api/auth/login", {"user": "e10234", "password": pw})[0], 200)
            self.assertEqual(self.call(b, "POST", "/api/auth/password", {"old": pw, "new": "Harbor-Lantern-88"})[0], 200)
            code, boot, _ = self.call(b, "GET", "/api/bootstrap")
            self.assertEqual((boot["user"]["id"], [u["id"] for u in boot["users"]]), ("e10234", ["e10234"]))
            self.assertEqual(self.call(b, "GET", "/api/cfg/agents")[0], 403)
            self.assertEqual(self.call(b, "POST", "/api/auth/login", {"user": "e10567", "password": r["items"][1]["password"]})[0], 401)  # 已停用
        finally:
            self.call(a, "POST", "/api/security/mode", {"mode": "demo"})


class DemoModeTest(LoginApiTest):
    """審查 R6：示範模式（X-User 就能換身分）的界線。"""
    test_full_login_flow = None  # 不重跑父類別的流程

    def test_unknown_user_and_account_actions_are_refused_in_demo_mode(self):
        a = self.client()
        # 帳號類變更單不能在示範模式核准、也不能用「復原舊版」改帳號（獨立審查找到的兩條路）
        st = server.STORE
        ch = governance.submit(st, governance.user_of(st, "u_admin"), "users", "u_test", dict(st.snapshot()["users"]["u_test"], role="admin"))
        self.assertEqual(self.call(a, "POST", f"/api/changes/{ch['id']}/approve", {}, user="u_risk")[0], 403)
        self.assertEqual(st.snapshot()["users"]["u_test"]["role"], "tester")
        self.assertEqual(self.call(a, "POST", "/api/rollback", {"coll": "users", "id": "u_test", "version": 1}, user="u_admin")[0], 403)
        self.assertEqual(self.call(a, "POST", "/api/rollback", {"coll": "settings", "id": "security", "version": 1}, user="u_admin")[0], 403)
        self.assertEqual(self.call(a, "GET", "/api/bootstrap", user="u_nobody")[0], 401)  # 不認得的代號不再當成第一位使用者
        self.assertEqual(self.call(a, "GET", "/api/bootstrap", user="")[0], 200)
        self.assertEqual(self.call(a, "POST", "/api/accounts/u_pm/temp", {}, user="u_admin")[0], 403)
        body = dict(server.STORE.snapshot()["users"]["u_pm"], role="admin")
        self.assertEqual(self.call(a, "PUT", "/api/cfg/users/u_pm", {"body": body}, user="u_admin")[0], 403)
        self.assertEqual(self.call(a, "PUT", "/api/cfg/settings/security", {"body": {}}, user="u_admin")[0], 403)

    def test_on_server_means_this_computer(self):
        R = lambda ip, h=None: type("R", (), {"client_address": (ip, 5000), "headers": h or {}})()
        self.assertFalse(server.on_server(R("10.1.2.3")))
        self.assertTrue(server.on_server(R("127.0.0.1")))
        self.assertFalse(server.on_server(R("127.0.0.1", {"X-Forwarded-For": "203.0.113.9"})))  # 同機反向代理轉進來的不算本機

    def test_switching_back_to_demo_needs_risk_approval_off_the_server(self):
        a, r_ = self.client(), self.client()
        accounts._ip_fails.clear()
        self.assertEqual(self.call(a, "POST", "/api/security/mode", {"mode": "accounts", "password": "Quiet-Meadow-5150!"}, user="u_admin")[0], 200)
        pw = self.call(a, "POST", "/api/accounts/u_risk/temp", {})[1]["password"]  # 風控法遵先有自己的密碼
        self.call(r_, "POST", "/api/auth/login", {"user": "u_risk", "password": pw})
        self.assertEqual(self.call(r_, "POST", "/api/auth/password", {"old": pw, "new": "Copper-Willow-7731"})[0], 200)
        import time as _t
        _t.sleep(1.1)
        old = server.on_server
        try:
            server.on_server = lambda req: False  # 模擬：管理員從自己的電腦連進來，不是在伺服器上
            code, r, _ = self.call(a, "POST", "/api/security/mode", {"mode": "demo"})
            self.assertEqual((code, r.get("pending")), (200, True))
            self.assertEqual(accounts.mode(server.STORE), "accounts")  # 還沒生效
            self.assertEqual(self.call(a, "POST", "/api/security/mode/decide", {"decision": "approve"})[0], 403)  # 申請人自己不能核准
            self.assertEqual(self.call(r_, "GET", "/api/accounts")[1]["mode_req"]["by"], "u_admin")
            # 申請之後才被重設密碼的核准人不能核准（防止申請人自己發臨時密碼、登入核准）
            c3 = self.client()
            _t.sleep(1.1)
            pw2 = self.call(a, "POST", "/api/accounts/u_mgr/temp", {})[1]["password"]
            server.STORE.put("roles", "manager", dict(server.STORE.snapshot()["roles"]["manager"], approve=["中", "高"]), "測試")
            self.call(c3, "POST", "/api/auth/login", {"user": "u_mgr", "password": pw2})
            self.call(c3, "POST", "/api/auth/password", {"old": pw2, "new": "Amber-Falcon-2468"})
            code, r, _ = self.call(c3, "POST", "/api/security/mode/decide", {"decision": "approve"})
            self.assertEqual(code, 403, r)
            self.assertIn("重設", r["error"])
            code, r, _ = self.call(r_, "POST", "/api/security/mode/decide", {"decision": "approve"})
            self.assertEqual((code, r["mode"]), (200, "demo"))
            self.assertEqual(accounts.mode(server.STORE), "demo")
            acts = [x["action"] for x in server.STORE.q("SELECT action FROM audit")]
            self.assertIn("申請切回示範模式", acts)
            self.assertIn("核准切回示範模式", acts)
        finally:
            server.on_server = old
            if accounts.mode(server.STORE) != "demo":
                accounts.set_mode(server.STORE, "demo")

    def test_demo_customer_token_only_without_real_secret(self):
        a = self.client()
        code, r, _ = self.call(a, "POST", "/api/customer-token", {"customer": "C002"}, user="u_data")
        self.assertEqual((code, identity.verify(r["token"])), (200, "C002"))
        self.assertEqual(self.call(a, "POST", "/api/customer-token", {"customer": "C002"}, user="u_pm")[0], 403)
        os.environ["FP_CUSTOMER_TOKEN_SECRET"] = "from-app-login-system"
        self.addCleanup(os.environ.pop, "FP_CUSTOMER_TOKEN_SECRET", None)
        self.assertEqual(self.call(a, "POST", "/api/customer-token", {"customer": "C002"}, user="u_data")[0], 403)  # 正式金鑰：平台不代簽
        with self.assertRaises(identity.TokenError):
            identity.verify(r["token"])  # 示範金鑰簽的權杖在正式金鑰下無效

    def test_no_api_keys_in_demo_mode_but_can_try(self):
        a = self.client()
        code, r, _ = self.call(a, "POST", "/api/apiclients/app_backend/key", {}, user="u_data")
        self.assertEqual(code, 403)
        self.assertIn("示範模式", r["error"])
        code, r, _ = self.call(a, "POST", "/api/apiclients/app_backend/try", {}, user="u_data")
        self.assertEqual((code, r["status"]), (200, 200))
        self.assertIn("4 次", json.dumps(r["body"]["messages"], ensure_ascii=False))
        self.assertFalse({"trace", "spans", "meta"} & set(r["body"]))
        self.assertFalse(server.STORE.q("SELECT 1 FROM api_keys"))


class ApiGatewayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = server.make_store(":memory:", reset=True)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

        accounts.set_mode(cls.s, "sso")  # 金鑰只能在正式登入下產生（審查 R6）；單一登入由本機代理帶員工代號

    @classmethod
    def tearDownClass(cls):
        accounts.set_mode(cls.s, "demo")
        cls.srv.shutdown()

    def call(self, method, path, body=None, key=None, user=None, hdr=None):
        h = dict({"Content-Type": "application/json"}, **(hdr or {}))
        if key:
            h["Authorization"] = "Bearer " + key
        if user:
            h["X-Forwarded-User"], h["X-FP-Request"] = user, "1"
        req = urllib.request.Request(self.base + path, method=method, data=json.dumps(body).encode() if body is not None else None, headers=h)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read()), r.headers
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read()), e.headers

    def test_app_can_act_with_consent(self):
        # 審查 U3＋主線 6：App 接 /v1 時，盜刷止血流程走得下去——按鈕有結構、/v1/act 兩段式同意、打字「好」會指到按鈕
        apigw._hits.clear()
        key = self.call("POST", "/api/apiclients/app_backend/key", {}, user="u_data")[1]["key"]
        T = lambda c: identity.sign(c)
        cfg = self.s.snapshot()
        self.s.put("mock_customers", "C003", dict(cfg["mock_customers"]["C003"], frozen=[]), "測試")
        code, r, _ = self.call("POST", "/v1/chat", {"customer_token": T("C003"), "text": "這筆不是我刷的"}, key=key)
        self.assertEqual(code, 200)
        items = {i["id"]: i for i in r["action_items"]}
        self.assertEqual([i["id"] for i in r["action_items"]], r["actions"])  # 和舊的 actions 一一對應
        act = next(i for i in r["action_items"] if i["type"] == "act")
        self.assertTrue(act["needs_consent"])
        self.assertTrue(any(i["type"] == "handoff" for i in items.values()))
        # 打字「好」：不再回「有需要再跟我說」，而是請客戶按畫面上的按鈕，並再給一次按鈕
        code, y, _ = self.call("POST", "/v1/chat", {"customer_token": T("C003"), "text": "好", "session_id": r["session_id"]}, key=key)
        said = " ".join(m["text"] for m in y["messages"])
        self.assertIn(act["id"], said)
        self.assertIn(act["id"], y["actions"])
        base = {"customer_token": T("C003"), "conversation_ref": r["conversation_ref"], "action": act["id"]}
        # 沒有同意代碼不辦；別的客戶、別人的對話、沒提過的動作都不行
        self.assertEqual(self.call("POST", "/v1/act", dict(base, confirm=True), key=key)[1]["error"]["code"], "action_failed")
        self.assertEqual(self.call("POST", "/v1/act", dict(base, customer_token=T("C001")), key=key)[0], 404)
        self.assertEqual(self.call("POST", "/v1/act", dict(base, action="幫我改成電子帳單"), key=key)[1]["error"]["code"], "action_failed")
        self.assertEqual(self.call("POST", "/v1/act", dict(base, action="亂寫"), key=key)[1]["error"]["code"], "unknown_action")
        code, ask, _ = self.call("POST", "/v1/act", base, key=key)
        self.assertEqual(code, 200, ask)
        self.assertIn("暫停", ask["confirm_text"])
        self.assertTrue(ask["consent_token"] and ask["expires_in"] > 0)
        self.assertNotIn("C003", self.s.snapshot()["mock_customers"]["C003"].get("frozen") or [])
        code, done, _ = self.call("POST", "/v1/act", dict(base, confirm=True, consent_token=ask["consent_token"]), key=key)
        self.assertEqual((code, done["done"]), (200, True), done)
        self.assertTrue(self.s.snapshot()["mock_customers"]["C003"].get("frozen"))
        self.assertEqual(self.call("POST", "/v1/act", dict(base, confirm=True, consent_token=ask["consent_token"]), key=key)[0], 400)  # 只能用一次
        row = self.s.q("SELECT channel, by FROM consents ORDER BY id DESC LIMIT 1")[0]
        self.assertEqual((row["channel"], row["by"]), ("cust", "api:app_backend:C003"))
        self.assertIn("/v1/act", self.call("GET", "/v1/openapi.json")[1]["paths"])
        # App 通路不叫客戶「直接回我好」；掛失這類按鈕是開 App 功能頁（link），不是送回對話
        code, lo, _ = self.call("POST", "/v1/chat", {"customer_token": T("C002"), "text": "我的卡片掉了"}, key=key)
        self.assertNotIn("回我「好」", json.dumps(lo["messages"], ensure_ascii=False))
        lost = next(i for i in lo["action_items"] if i["id"] == "前往掛失")
        self.assertEqual((lost["type"], lost["target"]), ("link", "card.lost"))
        self.s.put("mock_customers", "C003", dict(cfg["mock_customers"]["C003"]), "測試復原")

    def test_source_download_needs_admin_and_is_off_in_prod(self):
        # 審查 U1：正式登入時沒登入、非系統管理員都不能下載整包原始碼；FP_ENV=prod 整個關掉；稽核同來源不洗版
        def get(user=None):
            h = {"X-Forwarded-User": user} if user else {}
            req = urllib.request.Request(self.base + "/download/installer", headers=h)
            try:
                with urllib.request.urlopen(req) as r:
                    r.read()
                    return r.status
            except urllib.error.HTTPError as e:
                return e.code
        before = len(self.s.q("SELECT 1 FROM audit WHERE action='下載公司電腦版'"))
        self.assertEqual(get(), 401)
        self.assertEqual(get("u_pm"), 403)
        self.assertEqual(get("u_admin"), 200)
        self.assertEqual(get("u_admin"), 200)
        rows = self.s.q("SELECT who FROM audit WHERE action='下載公司電腦版'")
        self.assertEqual(len(rows) - before, 1)  # 同一來源 10 分鐘內只記一筆
        os.environ["FP_ENV"] = "prod"
        self.addCleanup(os.environ.pop, "FP_ENV", None)
        self.assertEqual(get("u_admin"), 404)

    def test_external_api_end_to_end(self):
        apigw._hits.clear()
        self.assertEqual(self.call("GET", "/v1/health")[1]["api"], "v1")
        spec = self.call("GET", "/v1/openapi.json")[1]
        self.assertIn("/v1/chat", spec["paths"])
        T = lambda c: identity.sign(c)  # 模擬 App 登入系統替客戶簽的身分權杖
        ask = {"customer_token": T("C001"), "text": "幣倍卡機場貴賓室可以用幾次"}
        self.assertEqual(self.call("POST", "/v1/chat", ask)[0], 401)
        self.assertEqual(self.call("POST", "/v1/chat", ask, key="fp_deadbeef_nope")[0], 401)
        # 金鑰：業務角色不能產生；數據團隊可以；只顯示一次，資料庫與稽核都沒有完整金鑰
        self.assertEqual(self.call("POST", "/api/apiclients/app_backend/key", {}, user="u_pm")[0], 403)
        code, r, _ = self.call("POST", "/api/apiclients/app_backend/key", {}, user="u_data")
        key = r["key"]
        self.assertTrue(code == 200 and key.startswith("fp_"))
        dump = json.dumps(self.s.q("SELECT * FROM api_keys") + self.s.q("SELECT * FROM audit"), ensure_ascii=False)
        self.assertNotIn(key, dump)
        self.assertNotIn(key.split("_", 2)[2], dump)
        st = next(i for i in self.call("GET", "/api/apiclients", user="u_data")[1]["items"] if i["id"] == "app_backend")
        self.assertTrue(st["has_key"] and st["key_hint"].endswith("_…"))
        # 審查 R4：App 後端只帶 customer_id 不行，客戶以簽章權杖為準；權杖竄改、過期、和 customer_id 不同都拒絕
        self.assertEqual(self.call("POST", "/v1/chat", {"customer_id": "C001", "text": "年費"}, key=key)[1]["error"]["code"], "customer_token_required")
        self.assertEqual(self.call("POST", "/v1/chat", dict(ask, customer_token=T("C001")[:-4] + "AAAA"), key=key)[1]["error"]["code"], "customer_token_invalid")
        self.assertEqual(self.call("POST", "/v1/chat", dict(ask, customer_token=identity.sign("C001", ttl=1, now=1000)), key=key)[1]["error"]["code"], "customer_token_invalid")
        self.assertEqual(self.call("POST", "/v1/chat", dict(ask, customer_id="C002"), key=key)[1]["error"]["code"], "customer_mismatch")
        # 對話：對外格式不含執行軌跡；帶 session_id 可以接續
        code, r, _ = self.call("POST", "/v1/chat", ask, key=key)
        self.assertEqual((code, r["answered"], r["handoff"]), (200, True, False))
        self.assertIn("4 次", " ".join(m["text"] for m in r["messages"]))
        # 審查 R13：沒接模型時不寫「由 AI 產生」，改用依規則的揭露（仍要講明不是真人）
        self.assertEqual((r["generated_by"], r["marketing_paused"]), ("rules", False))
        self.assertIn("不是真人", r["disclosure"])
        self.assertNotIn("由 AI 產生", r["disclosure"])
        self.assertFalse({"trace", "spans", "meta", "customer_insight"} & set(r))
        # App 帶 W3C traceparent：平台這一段接在 App 的追蹤底下，回應標頭給平台節點；回應內容不變
        app_trace = "0af7651916cd43dd8448eb211c80319c"
        code, rt, hd = self.call("POST", "/v1/chat", ask, key=key, hdr={"traceparent": f"00-{app_trace}-b7ad6b7169203331-01"})
        self.assertEqual(code, 200)
        self.assertTrue(hd.get("traceparent", "").startswith(f"00-{app_trace}-"))
        self.assertEqual(set(rt), set(r))
        otlp = self.call("GET", f"/api/conversations/{rt['conversation_id']}/otlp", user="u_data")[1]
        sp = otlp["resourceSpans"][0]["scopeSpans"][0]["spans"]
        self.assertEqual((sp[0]["traceId"], sp[0]["parentSpanId"]), (app_trace, "b7ad6b7169203331"))
        self.assertEqual(hd["traceparent"].split("-")[2], sp[0]["spanId"])
        code, r1, _ = self.call("POST", "/v1/chat", {"customer_token": T("C001"), "text": "下週去東京，刷哪張卡最划算？額度夠嗎？"}, key=key)
        code, r2, _ = self.call("POST", "/v1/chat", {"customer_token": T("C001"), "text": "大概 5 萬", "session_id": r1["session_id"]}, key=key)
        self.assertIn("還差", json.dumps(r2["messages"], ensure_ascii=False))
        code, r, _ = self.call("POST", "/v1/chat", {"customer_token": T("C002"), "text": "大概 5 萬", "session_id": r1["session_id"]}, key=key)
        self.assertEqual((code, r["error"]["code"]), (409, "session_mismatch"))  # 別人的對話接不上
        # 權限邊界：通路、客戶、別人的對話
        self.assertEqual(self.call("POST", "/v1/chat", dict(ask, channel="staff"), key=key)[1]["error"]["code"], "channel_not_allowed")
        self.assertEqual(self.call("POST", "/v1/chat", dict(ask, customer_token=T("NOPE")), key=key)[1]["error"]["code"], "customer_not_found")
        self.assertEqual(self.call("POST", "/v1/chat", {"customer_token": T("C001"), "text": " "}, key=key)[0], 400)
        # 轉真人：回覆帶一次性交接代碼；客服系統要拿代碼才讀得到，而且只能讀一次；沒有代碼讀不到
        code, h, _ = self.call("POST", "/v1/chat", {"customer_token": T("C003"), "text": "這筆不是我刷的"}, key=key)
        self.assertTrue(h["handoff"] and h["handoff_code"].startswith("ho_"))
        # 審查 U4：App 金鑰自己讀要帶同一位客戶的權杖；只有金鑰、帶別人的權杖都讀不到；可用猜不到的 conversation_ref；讀取寫稽核
        self.assertTrue(h["conversation_ref"].startswith("cv_") and len(h["conversation_ref"]) > 20)
        self.assertEqual(self.call("GET", f"/v1/conversations/{h['conversation_id']}/handoff", key=key)[0], 401)
        self.assertEqual(self.call("GET", f"/v1/conversations/{h['conversation_id']}/handoff", key=key, hdr={"X-Customer-Token": T("C001")})[0], 404)
        self.assertEqual(self.call("GET", f"/v1/conversations/cv_guess/handoff", key=key, hdr={"X-Customer-Token": T("C003")})[0], 404)
        n_audit = len(self.s.q("SELECT 1 FROM audit WHERE action='讀取轉真人交接內容'"))
        code, ctx, _ = self.call("GET", f"/v1/conversations/{h['conversation_ref']}/handoff", key=key, hdr={"X-Customer-Token": T("C003")})  # 建立對話的 App 後端＋本人權杖
        self.assertEqual((code, ctx["customer_id"], ctx["transcript"][0]["customer"]), (200, "C003", "這筆不是我刷的"))
        self.assertEqual(len(self.s.q("SELECT 1 FROM audit WHERE action='讀取轉真人交接內容'")), n_audit + 1)
        self.assertEqual(self.call("GET", f"/v1/conversations/{h['conversation_id']}/handoff", key=key, hdr={"X-Customer-Token": T("C003")})[0], 200)  # 舊的數字編號照收
        desk = self.call("POST", "/api/apiclients/cc_desk/key", {}, user="u_admin")[1]["key"]
        hp = f"/v1/conversations/{h['conversation_id']}/handoff"
        self.assertEqual(self.call("GET", hp, key=desk)[0], 404)
        self.assertEqual(self.call("GET", hp + "?code=ho_guess", key=desk)[0], 404)
        self.assertEqual(self.call("GET", hp + "?code=" + h["handoff_code"], key=desk)[1]["customer_id"], "C003")
        self.assertEqual(self.call("GET", hp + "?code=" + h["handoff_code"], key=desk)[0], 404)  # 只能用一次
        web = runtime.turn(self.s, "C001", "這筆不是我刷的", channel="cust")["conv_id"]  # 網頁前台的對話：App 後端讀不到
        self.assertEqual(self.call("GET", f"/v1/conversations/{web}/handoff", key=key, hdr={"X-Customer-Token": T("C001")})[0], 404)
        code, r, _ = self.call("POST", "/v1/chat", {"customer_id": "C002", "text": "有沒有適合網購的卡？"}, key=desk)
        self.assertIn("segment", r["customer_insight"])  # 行員通路才有客戶重點
        # 評價：按不滿意會進回覆審核
        self.assertEqual(self.call("POST", "/v1/feedback", {"conversation_id": r1["conversation_id"], "value": "down"}, key=key)[0], 200)
        self.assertEqual(self.s.q("SELECT review_status FROM conversations WHERE id=?", (r1["conversation_id"],))[0]["review_status"], "待審")
        # 正式登入模式下，/v1 仍靠金鑰運作，/api 需要登入
        accounts.set_mode(self.s, "accounts")
        try:
            self.assertEqual(self.call("POST", "/v1/chat", ask, key=key)[0], 200)
            self.assertEqual(self.call("GET", "/api/bootstrap", user="u_data")[0], 401)
        finally:
            accounts.set_mode(self.s, "sso")
        # 限流與配額
        c = dict(self.s.snapshot()["api_clients"]["app_backend"], rate_per_min=2)
        self.s.put("api_clients", "app_backend", c, "t")
        apigw._hits.clear()
        self.assertEqual([self.call("POST", "/v1/chat", ask, key=key)[0] for _ in range(3)], [200, 200, 429])
        code, r, hdr = self.call("POST", "/v1/chat", ask, key=key)
        self.assertEqual((r["error"]["code"], int(hdr["Retry-After"]) > 0), ("rate_limited", True))
        self.s.put("api_clients", "app_backend", dict(c, rate_per_min=100, daily_quota=1), "t")
        apigw._hits.clear()
        self.assertEqual(self.call("POST", "/v1/chat", ask, key=key)[1]["error"]["code"], "quota_exceeded")
        # 停用、重新產生、撤銷
        self.s.put("api_clients", "app_backend", dict(c, rate_per_min=100, daily_quota=99999, enabled=False), "t")
        self.assertEqual(self.call("POST", "/v1/chat", ask, key=key)[1]["error"]["code"], "client_disabled")
        self.s.put("api_clients", "app_backend", dict(c, rate_per_min=100, daily_quota=99999, enabled=True), "t")
        new = self.call("POST", "/api/apiclients/app_backend/key", {}, user="u_data")[1]["key"]
        self.assertEqual((self.call("POST", "/v1/chat", ask, key=key)[0], self.call("POST", "/v1/chat", ask, key=new)[0]), (401, 200))
        self.assertEqual(self.call("POST", "/api/apiclients/app_backend/revoke", {}, user="u_admin")[0], 200)
        self.assertEqual(self.call("POST", "/v1/chat", ask, key=new)[0], 401)
        acts = [a["action"] for a in self.s.q("SELECT action FROM audit")]
        self.assertTrue({"產生 API 金鑰", "重新產生 API 金鑰", "撤銷 API 金鑰"} <= set(acts))

    def test_api_key_expiry_and_rotation(self):
        """雷達（金管會資安強化措施「嚴管 API 金鑰」）：金鑰有到期日、輪替時新舊並存幾天、到期前回應帶標頭、過期與停用的金鑰被拒並寫稽核。"""
        apigw._hits.clear()
        from fp import ratelimit
        ratelimit.reset()
        self.addCleanup(ratelimit.reset)
        ask = {"customer_token": identity.sign("C001"), "text": "年費多少"}
        old = self.call("POST", "/api/apiclients/app_backend/key", {}, user="u_data")[1]["key"]
        row = self.s.q("SELECT * FROM api_keys WHERE client_id='app_backend'")[0]
        self.assertTrue(row["expires"] > row["created"])  # 預設 90 天
        code, r, hdr = self.call("POST", "/v1/chat", ask, key=old)
        self.assertEqual(code, 200)
        self.assertIsNone(hdr.get("X-Key-Expires-At"))  # 還很久才到期：不帶
        # 輪替：發新的，舊的再用 7 天；兩把都能用；舊的那把回應帶停用時間
        code, r, _ = self.call("POST", "/api/apiclients/app_backend/rotate", {}, user="u_data")
        new = r["key"]
        self.assertTrue(code == 200 and r["retire_at"])
        c1, _, h1 = self.call("POST", "/v1/chat", ask, key=old)
        c2, _, h2 = self.call("POST", "/v1/chat", ask, key=new)
        self.assertEqual((c1, c2), (200, 200))
        self.assertTrue(h1.get("X-Key-Expires-At", "").startswith(r["retire_at"][:10]))
        self.assertRegex(h1.get("X-Key-Expires-At", ""), r"[+-]\d\d:\d\d$")  # 帶時區
        self.assertIsNone(h2.get("X-Key-Expires-At"))
        st = next(i for i in self.call("GET", "/api/apiclients", user="u_data")[1]["items"] if i["id"] == "app_backend")
        self.assertEqual(sorted(k["state"] for k in st["keys"]), ["有效", "輪替中，即將停用"])
        # 舊金鑰停用時間到了 → key_retired；新金鑰到期 → key_expired；都寫稽核（不記金鑰本身）
        self.s.x("UPDATE api_keys SET retire_at='2000-01-01 00:00:00' WHERE retire_at<>''")
        self.assertEqual(self.call("POST", "/v1/chat", ask, key=old)[1]["error"]["code"], "key_retired")
        self.s.x("UPDATE api_keys SET expires=? WHERE prefix=?", (apigw._at(3), new.split("_")[1]))
        self.assertTrue(self.call("POST", "/v1/chat", ask, key=new)[2].get("X-Key-Expires-At"))  # 快到期：每個回應都提醒
        self.s.x("UPDATE api_keys SET expires='2000-01-01 00:00:00' WHERE prefix=?", (new.split("_")[1],))
        self.assertEqual(self.call("POST", "/v1/chat", ask, key=new)[1]["error"]["code"], "key_expired")
        st = next(i for i in self.call("GET", "/api/apiclients", user="u_data")[1]["items"] if i["id"] == "app_backend")
        self.assertFalse(st["has_key"])
        audit = self.s.q("SELECT action, detail FROM audit WHERE action IN ('輪替 API 金鑰','過期 API 金鑰仍被使用')")
        self.assertEqual({a["action"] for a in audit}, {"輪替 API 金鑰", "過期 API 金鑰仍被使用"})
        self.assertNotIn(new.split("_", 2)[2], json.dumps(audit, ensure_ascii=False))
        # 期限設定走變更單檢查：超出範圍、舊金鑰再用天數比有效天數長都擋
        from fp import governance as gv
        lim = dict(self.s.snapshot()["settings"]["limits"])
        for bad in ({"days": 1}, {"days": 10, "overlap_days": 20}, {"warn_days": "7"}):
            with self.assertRaises(gv.Invalid):
                gv.submit(self.s, gv.user_of(self.s, "u_data"), "settings", "limits", dict(lim, api_keys=bad))
        # 撤銷不存在或別的用戶端的金鑰：404、不寫成功的稽核；同時按「重新產生」只留一把有效的
        desk = self.call("POST", "/api/apiclients/cc_desk/key", {}, user="u_data")[1]["key"]
        self.assertEqual(self.call("POST", "/api/apiclients/app_backend/revoke", {"prefix": desk.split("_")[1]}, user="u_data")[0], 404)
        self.assertEqual(self.call("POST", "/api/apiclients/app_backend/revoke", {"prefix": "%"}, user="u_data")[0], 404)
        import threading
        th = [threading.Thread(target=lambda: self.call("POST", "/api/apiclients/app_backend/key", {}, user="u_data")) for _ in range(8)]
        [t.start() for t in th]
        [t.join() for t in th]
        self.assertEqual(len(self.s.q("SELECT 1 FROM api_keys WHERE client_id='app_backend'")), 1)
        self.call("POST", "/api/apiclients/app_backend/revoke", {}, user="u_admin")
        self.call("POST", "/api/apiclients/cc_desk/revoke", {}, user="u_admin")
        ratelimit.reset()

    def test_v1_per_customer_limit(self):
        """一位客戶狂送不能把整個 App 用戶端的額度吃光：同一客戶超過上限回 429 rate_limited，其他客戶照常。"""
        from fp import ratelimit
        apigw._hits.clear()
        ratelimit.reset()
        key = self.call("POST", "/api/apiclients/app_backend/key", {}, user="u_data")[1]["key"]
        burst = ratelimit.settings(self.s.snapshot())["v1_customer"]["burst"]
        ask = lambda c: self.call("POST", "/v1/chat", {"customer_token": identity.sign(c), "text": "年費多少"}, key=key)  # noqa: E731
        res = [ask("C002") for _ in range(burst + 2)]
        self.assertEqual([r[0] for r in res].count(429), 2)
        self.assertEqual(res[-1][1]["error"]["code"], "rate_limited")
        self.assertTrue(int(res[-1][2].get("Retry-After")) >= 1)
        self.assertEqual(ask("C003")[0], 200)
        # 被「每位客戶」擋下的不能吃掉整個 App 用戶端的額度：把用戶端上限調到剛好，被擋的那些退回後其他客戶仍要回 200
        from fp import apigw as gw
        used = len(gw._hits.get("app_backend", []))
        self.assertEqual(used, burst + 1)  # C002 成功的 burst 則＋C003 一則；被擋的 2 則已退回
        day = self.s.q("SELECT calls, limited FROM api_usage WHERE client_id='app_backend' ORDER BY day DESC LIMIT 1")[0]
        self.assertGreaterEqual(day["limited"], 2)
        ratelimit.reset()

    def test_client_ip_cannot_be_spoofed_behind_proxy(self):
        """獨立審查：雲端示範站在代理後面時，X-Forwarded-For 最左邊可以亂填；限流與登入鎖定要用代理看到的位址。"""
        fake = type("H", (), {})()
        fake.client_address = ("10.9.8.7", 1234)
        hosted, env = server.GATE.hosted, {k: os.environ.get(k) for k in ("FP_CLIENT_IP_HEADER", "FP_TRUSTED_PROXIES", "RENDER")}
        try:
            server.GATE.hosted = True
            for k in env:
                os.environ.pop(k, None)
            fake.headers = {"X-Forwarded-For": "1.1.1.1, 203.0.113.5"}
            self.assertEqual(server.Handler._client(fake), "203.0.113.5")
            fake.headers = {"X-Forwarded-For": "6.6.6.6, 1.1.1.1, 203.0.113.5"}
            self.assertEqual(server.Handler._client(fake), "203.0.113.5")  # 換左邊幾段都一樣
            os.environ["FP_TRUSTED_PROXIES"] = "2"
            self.assertEqual(server.Handler._client(fake), "1.1.1.1")
            os.environ["RENDER"] = "1"
            fake.headers = {"X-Forwarded-For": "6.6.6.6, 172.70.1.1", "CF-Connecting-IP": "198.51.100.9"}
            self.assertEqual(server.Handler._client(fake), "198.51.100.9")
            server.GATE.hosted = False
            os.environ.pop("RENDER")
            self.assertEqual(server.Handler._client(fake), "10.9.8.7")  # 公司電腦版：沒設信任的閘道位址，標頭一律不採用（獨立審查 M1）
            os.environ["FP_TRUSTED_PROXY_CIDRS"] = "10.0.0.0/8"
            self.assertEqual(server.Handler._client(fake), "6.6.6.6")  # 連線來自信任的閘道、可信任代理層數 2：照樣認來源（審查 T2）
            os.environ.pop("FP_TRUSTED_PROXY_CIDRS")
            os.environ.pop("FP_TRUSTED_PROXIES")
            self.assertEqual(server.Handler._client(fake), "10.9.8.7")  # 本機直接連線（沒設代理相關變數）：不看任何標頭
        finally:
            server.GATE.hosted = hosted
            for k, v in env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_api_clients_are_governed(self):
        data, risk = governance.user_of(self.s, "u_data"), governance.user_of(self.s, "u_risk")
        body = {"name": "網銀後端", "owner": "數位金融處", "channels": ["cust"], "rate_per_min": 30, "daily_quota": 1000, "enabled": True}
        with self.assertRaises(governance.Forbidden):
            governance.submit(self.s, governance.user_of(self.s, "u_pm"), "api_clients", "web_bank", body)
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, data, "api_clients", "web_bank", dict(body, channels=["nope"]))
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, data, "api_clients", "web_bank", dict(body, rate_per_min=0))
        ch = governance.submit(self.s, data, "api_clients", "web_bank", body)
        self.assertEqual((ch["risk"], ch["status"]), ("高", "待覆核"))
        governance.decide(self.s, risk, ch["id"], True)
        card = compliance.scenario(self.s.snapshot(), self.s.snapshot()["agents"]["credit_card"])
        self.assertTrue(any("網銀後端" in o["name"] for o in card["outputs"]))  # 登錄卡的輸出去向跟著多一個


if __name__ == "__main__":
    unittest.main()


class NoInlineScriptTest(unittest.TestCase):
    """審查 R10：畫面不能有內嵌事件（onclick= 等），否則內容安全政策拿不掉 unsafe-inline。"""
    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def _read(self, *p):
        with open(os.path.join(self.ROOT, *p), encoding="utf-8") as f:
            return f.read()

    def test_no_inline_handlers(self):
        import re
        for name in ("app.js", "index.html"):
            src = self._read("web", name)
            hits = re.findall(r"(?<![\w.\-])on[a-z]+=\"", src)
            self.assertEqual(hits, [], name)
            self.assertNotIn("javascript:", src, name)
            self.assertNotIn("eval(", src.replace("// eval(", ""), name)

    def test_every_handler_carries_the_page_token(self):
        """畫面產生的每個事件元素都要帶這次載入的隨機標記，直譯器才會執行（設定字串塞進來的 data-onclick 不會有）。"""
        import re
        src = self._read("web", "app.js")
        bad = [src[m.start() - 40:m.end()] for m in re.finditer(r'data-on[a-z]+="', src)
               if not src[:m.start()].endswith(('data-fp="${ONK}" ', "data-fp=\"' + ONK + '\" "))]
        self.assertEqual(bad, [])
        self.assertIn("el.getAttribute('data-fp') !== ONK", src)

    def test_esc_escapes_single_quote(self):
        line = next(l for l in self._read("web", "app.js").split("\n") if l.startswith("const esc ="))
        self.assertIn("&#39;", line)

    def test_login_page_script_is_whitelisted(self):
        from fp import auth
        import base64
        import hashlib
        import re
        body = re.search(r"<script>(.*?)</script>", auth.LOGIN_PAGE, re.S).group(1)
        h = "'sha256-" + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode() + "'"
        self.assertEqual(h, auth.LOGIN_SCRIPT_HASH)
        self.assertNotIn("onsubmit", auth.LOGIN_PAGE)

    def test_every_handler_parses(self):
        """用 Node 把每個 data-on… 的寫法交給 app.js 的受限直譯器解析一遍（沒有 Node 就略過）。"""
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("沒有 node")
        js = r"""
const fs=require('fs');const root=process.argv[1];
const src=fs.readFileSync(root+'/web/app.js','utf8')+fs.readFileSync(root+'/web/index.html','utf8');
const block=src.slice(src.indexOf('const ON = (() => {'),src.indexOf('const S = {'));
global.document={addEventListener(){},querySelectorAll(){return []}};global.crypto=require('crypto').webcrypto;
const ON=eval(block.replace('const ON =','').trim().replace(/;$/,''));
const re=/data-on[a-z]+="([^"]*)"/g;let m,bad=[],n=0;
while((m=re.exec(src))){n++;const h=m[1].replace(/'\$\{[^}]*\}'/g,"'x'").replace(/\$\{[^}]*\}/g,'1').replace(/\\'/g,"'");
 try{ON.parse(h)}catch(e){bad.push(m[1]+' => '+e.message)}}
for(const h of ["this.ownerDocument.defaultView.fetch('/x')","A.constructor('x')","A.__proto__","alert(1)","window.x=1","S.x=1;eval('1')"]){
 try{const p=ON.parse(h);if(h.startsWith('this.')){/* 解析得過，但執行時擋 */}else bad.push('不該接受：'+h)}catch(e){}}
console.log(JSON.stringify({n,bad}));
"""
        out = subprocess.run([node, "-e", js, self.ROOT], capture_output=True, text=True, timeout=60)
        r = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertGreater(r["n"], 150)
        self.assertEqual(r["bad"], [])


class CustomerViewLimitTest(unittest.TestCase):
    """審查 R14：短時間大量查看客戶要限流與告警。"""

    def setUp(self):
        server.make_store(":memory:", reset=True)
        from fp import ratelimit
        ratelimit.reset()
        server._VIEW_WIN.clear()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def get(self, path, user="u_pm"):
        req = urllib.request.Request(self.base + path, headers={"X-User": user})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    def test_bulk_customer_reads_are_limited_and_alerted(self):
        from fp import population
        codes = [self.get("/api/customer/" + population.cid_of(n)) for n in range(1, 41)]
        self.assertIn(429, codes)  # 連續 20 位之後被擋
        self.assertEqual(codes[:20], [200] * 20)
        alerts = server.STORE.q("SELECT * FROM audit WHERE action LIKE '告警：短時間查看多位客戶%'")
        self.assertEqual(len(alerts), 0)  # 剛好 20 位不告警（門檻是超過 20）
        from fp import ratelimit
        ratelimit.reset()
        self.assertEqual(self.get("/api/customer/" + population.cid_of(99)), 200)
        self.assertEqual(len(server.STORE.q("SELECT * FROM audit WHERE action LIKE '告警：短時間查看多位客戶%'")), 1)
        self.get("/api/customer/" + population.cid_of(100))
        self.assertEqual(len(server.STORE.q("SELECT * FROM audit WHERE action LIKE '告警：短時間查看多位客戶%'")), 1)  # 同一時段只記一次


class TranscriptAccessTest(unittest.TestCase):
    """審查 V8：稽核紀錄只給稽核、風控法遵、系統管理員；打開逐字稿、下載軌跡、一次列出大量對話都要留稽核。"""

    def setUp(self):
        server.make_store(":memory:", reset=True)
        from fp import ratelimit
        ratelimit.reset()
        server._VIEW_WIN.clear()
        server._VIEWS.clear()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def call(self, method, path, body=None, user="u_pm"):
        req = urllib.request.Request(self.base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"X-User": user, "Content-Type": "application/json", "X-FP-Request": "1"})
        try:
            with urllib.request.urlopen(req) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if "json" in r.headers.get("Content-Type", "") else raw)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def rows(self, action):
        return server.STORE.q("SELECT who, target, detail FROM audit WHERE action=? ORDER BY id", (action,))

    def test_audit_log_is_limited_to_audit_roles(self):
        for path in ("/api/audit", "/api/audit/verify", "/api/audit/drill", "/api/audit/export"):
            for uid in ("u_pm", "u_data", "u_mgr"):
                code, body = self.call("GET", path, user=uid)
                self.assertEqual(code, 403, (path, uid))
                self.assertIn("稽核", body["error"])
            for uid in ("u_audit", "u_risk", "u_admin"):
                self.assertEqual(self.call("GET", path, user=uid)[0], 200, (path, uid))
        self.assertEqual(self.call("GET", "/api/bootstrap")[1]["audit_roles"], ["auditor", "risk", "admin"])

    def test_reading_transcripts_is_audited(self):
        conv = self.call("POST", "/api/chat", {"customer": "C001", "text": "這期卡費多少？"})[1]["conv_id"]
        self.assertEqual(self.rows("查看對話紀錄"), [])  # 自己剛問的那一則不算「查看」
        self.assertEqual(self.call("GET", f"/api/conversations/{conv}", user="u_data")[0], 200)
        self.assertEqual(self.rows("查看對話紀錄"), [{"who": "李分析師", "target": "C001", "detail": f"對話 #{conv}（逐字稿與執行軌跡）"}])
        self.call("GET", f"/api/conversations/{conv}", user="u_data")  # 十分鐘內重看同一則只記一次
        self.assertEqual(len(self.rows("查看對話紀錄")), 1)
        self.call("GET", f"/api/conversations/{conv}/otlp", user="u_data")  # 下載代表內容被帶走：另記一筆
        self.assertEqual(self.rows("查看對話紀錄")[-1], {"who": "李分析師", "target": "C001", "detail": f"對話 #{conv}（下載 OTLP 軌跡）"})
        self.call("GET", f"/api/live?focus={conv}", user="u_risk")  # 看板自動跟著最新幾則：不算查看
        self.assertEqual(len(self.rows("查看對話紀錄")), 2)
        self.call("GET", f"/api/live?pin=1&focus={conv}", user="u_risk")  # 同仁點選某一則來看：算
        self.assertEqual(self.rows("查看對話紀錄")[-1]["detail"], f"對話 #{conv}（即時看板）")
        server.metrics.simulate(server.STORE, 8, seed=5)  # 這一則已經不是最新幾則：不帶 pin 也算（由伺服器判斷，不靠呼叫端）
        self.call("GET", f"/api/live?focus={conv}", user="u_mgr")
        self.assertEqual(self.rows("查看對話紀錄")[-1]["who"], "黃經理")
        self.assertEqual(self.call("GET", "/api/conversations/999999", user="u_data")[0], 404)
        for p in ("/api/conversations/99999999999999999999999", "/api/conversations/99999999999999999999999/otlp", "/api/live?focus=99999999999999999999999"):
            self.assertEqual(self.call("GET", p, user="u_data")[0], 404, p)  # 大到資料庫存不下的編號：404，不是 500

    def test_bulk_listing_is_capped_and_audited(self):
        server.metrics.simulate(server.STORE, 30, seed=7)
        self.assertEqual(len(self.call("GET", "/api/conversations?limit=500&real=1")[1]["items"]), 0)
        self.assertEqual(len(self.call("GET", "/api/conversations?limit=120")[1]["items"]), 30)
        self.assertEqual(self.rows("大量查看對話紀錄"), [])  # 畫面平常的清單（最多 500 則）不算大量
        code, r = self.call("GET", "/api/conversations?limit=99999999", user="u_data")
        self.assertEqual(code, 200)
        self.assertEqual(self.rows("大量查看對話紀錄"), [{"who": "李分析師", "target": "30 則", "detail": "全部對話，一次最多 5000 則"}])
        self.assertEqual(len(server.STORE.q("SELECT 1 FROM audit WHERE action='告警：一次列出大量對話紀錄'")), 1)  # 超過畫面需要的量就是批次擷取：告警
        self.call("GET", "/api/conversations?limit=99999999", user="u_data")
        self.assertEqual(len(self.rows("大量查看對話紀錄")), 1)  # 同一人同樣條件十分鐘一筆
        self.assertEqual(self.call("GET", "/api/conversations?limit=-5")[0], 200)  # 怪數字不 500

    def test_opening_transcripts_one_by_one_is_rate_limited(self):
        server.metrics.simulate(server.STORE, 30, seed=9)
        ids = [r["id"] for r in server.STORE.q("SELECT id FROM conversations ORDER BY id")]
        codes = [self.call("GET", f"/api/conversations/{i}", user="u_data")[0] for i in ids]
        self.assertEqual(codes[:20], [200] * 20)
        self.assertIn(429, codes)  # 和客戶 360 同一個每人每分鐘上限

    def test_many_transcripts_of_different_customers_raise_view_alert(self):
        from fp import population
        ids = []
        for n in range(1, 23):  # 22 位不同客戶各一則（模擬母體）
            server.STORE.x("INSERT INTO conversations(session_id, at, channel, customer_id, text, reply, guards, review_status, simulated) VALUES (?,?,?,?,?,?,?,?,1)",
                           (f"s{n}", "2026-11-30 10:00:00", "cust", population.cid_of(n), "這期卡費多少", "{}", "[]", ""))
            ids.append(server.STORE.q("SELECT MAX(id) n FROM conversations")[0]["n"])
        for i in ids:
            self.call("GET", f"/api/conversations/{i}", user="u_data")
        self.assertEqual(len(server.STORE.q("SELECT 1 FROM audit WHERE action LIKE '告警：短時間查看多位客戶%'")), 1)
