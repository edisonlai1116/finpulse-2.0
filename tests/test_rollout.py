"""灰度發布與 A/B：新文案先給一部分客戶 → 看數字 → 全量或退回；分組固定、走變更單、退回立即生效。"""
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

os.environ.setdefault("FP_POP_N", "30000")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402
from fp import governance, population, report, rollout, runtime  # noqa: E402

NEW = {"簡潔": "這期帳單 {bill}，想讓每月負擔輕一點，可以先算算分期每期要繳多少（年化費率依公告，需經審核）。",
       "親切": "{name}，這期帳單 {bill}，想讓每個月輕鬆一點的話，可以先算算分期每期要繳多少（年化費率依公告，需經審核）。"}


def doc(**kw):
    d = {"name": "分期試算新文案", "coll": "offers", "target": "O6", "patch": {"copy": NEW}, "percent": 10, "status": "灰度中"}
    d.update(kw)
    return d


class RolloutTest(unittest.TestCase):
    def setUp(self):
        self.s = server.make_store(":memory:", reset=True)
        self.pm, self.mgr = governance.user_of(self.s, "u_pm"), governance.user_of(self.s, "u_mgr")

    def start(self, **kw):
        ch = governance.submit(self.s, self.pm, "rollouts", "G1", doc(**kw))
        self.assertEqual((ch["status"], ch["risk"]), ("待覆核", "中"))  # 新文案要給客戶看到，主管核准才生效
        governance.decide(self.s, self.mgr, ch["id"], True)
        return self.s.snapshot()["rollouts"]["G1"]

    def test_split_is_stable_and_only_adds_people_when_percent_grows(self):
        r = {"id": "G1", "percent": 10}
        ids = [population.cid_of(n) for n in range(1, 4001)]
        b10 = {c for c in ids if rollout.arm(r, c) == "B"}
        self.assertTrue(330 < len(b10) < 470, len(b10))
        self.assertEqual(b10, {c for c in ids if rollout.arm(r, c) == "B"})  # 同一個人永遠同一組
        b25 = {c for c in ids if rollout.arm(dict(r, percent=25), c) == "B"}
        self.assertTrue(b10 <= b25)  # 比例調高：原本在新版的人不會被換回原版

    def test_validation(self):
        with self.assertRaises(governance.Invalid):  # 禁用詞：照原本文案的規則擋
            governance.submit(self.s, self.pm, "rollouts", "G1", doc(patch={"copy": dict(NEW, 簡潔="保證核准，馬上分期")}))
        with self.assertRaises(governance.Invalid):  # 灰度只能換文字，不能偷改條件或狀態
            governance.submit(self.s, self.pm, "rollouts", "G1", doc(patch={"status": "草稿"}))
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, self.pm, "rollouts", "G1", doc(percent=100))
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, self.pm, "rollouts", "G1", doc(target="O99"))
        self.start()
        with self.assertRaises(governance.Invalid):  # 同一則內容不能同時跑兩個灰度
            governance.submit(self.s, self.pm, "rollouts", "G2", doc(name="另一版"))

    def test_customer_sees_own_arm_and_evals_stay_on_original(self):
        self.start()
        cfg = self.s.snapshot()
        r = cfg["rollouts"]["G1"]
        pool = [x["id"] for x in population._q("SELECT id FROM population WHERE offer=? LIMIT 400", ("帳單分期試算",))]
        if not pool:
            population.index(self.s, cfg)
            pool = [x["id"] for x in population._q("SELECT id FROM population WHERE offer=? LIMIT 400", ("帳單分期試算",))]
        b = next(c for c in pool if rollout.arm(r, c) == "B")
        a = next(c for c in pool if rollout.arm(r, c) == "A")
        hb, ha = runtime.home(self.s, b, log=True)["top"], runtime.home(self.s, a, log=True)["top"]
        self.assertIn("想讓", hb["text"])
        self.assertEqual(hb["rollout"]["arm"], "新版")
        self.assertNotIn("想讓", ha["text"])
        self.assertEqual(ha["rollout"]["arm"], "原版")
        self.assertEqual(len(self.s.q("SELECT 1 FROM ab_log WHERE exp='G1' AND kind='shown'")), 2)
        res = runtime.turn(self.s, b, "這期卡費多少？")
        conv = self.s.q("SELECT ab FROM conversations WHERE id=?", (res["conv_id"],))[0]
        self.assertEqual(conv["ab"], ",G1:B,")
        # 評測傳入設定副本：照原版跑，題庫結果不受灰度分組影響
        res = runtime.turn(self.s, b, "這期卡費多少？", cfg=cfg, log=False)
        self.assertNotIn("想讓", runtime.reply_text(res))

    def test_numbers_then_full_rollout(self):
        r = self.start()
        sim = rollout.simulate(self.s, self.s.snapshot(), r, n=1500)
        self.assertGreater(sim["new"], 100)
        st = rollout.stats(self.s, self.s.snapshot(), r)
        b, a = st["arms"]
        self.assertEqual((b["name"], a["name"]), ("新版", "原版"))
        self.assertEqual(b["shown"], sim["new"])
        self.assertTrue(st["caveat"])  # 模擬流量一定標示，不能當成果
        self.assertIn(st["effect"]["state"], ("還分不出來", "新版較好", "新版較差"))
        self.assertTrue(all(x["state"] in ("沒有變差", "變差") for x in st["safety"]))
        # 接著發問的人數與該組人數成比例；轉真人與答不出有實際數字（審查 R9：兩組都 40 則、都是 0% 看不出什麼）
        self.assertGreater(a["conv"], b["conv"])
        self.assertTrue(a["handoff"] > 0 and a["ok"] < a["conv"] and a["down"] > 0, a)
        # 全量：一張變更單，核准後原本的文案換成新版，舊的留在版本紀錄
        ch = governance.submit(self.s, self.pm, "rollouts", "G1", dict(r, status="已全量"))
        self.assertEqual(ch["status"], "待覆核")
        self.assertEqual(self.s.snapshot()["offers"]["O6"]["copy"]["簡潔"][:4], "本期帳單")
        governance.decide(self.s, self.mgr, ch["id"], True)
        cfg = self.s.snapshot()
        self.assertEqual(cfg["offers"]["O6"]["copy"], NEW)
        self.assertEqual(cfg["rollouts"]["G1"]["status"], "已全量")
        self.assertFalse(rollout.active(cfg))
        self.assertEqual(len(self.s.versions("offers", "O6")), 2)
        self.assertTrue(self.s.q("SELECT 1 FROM audit WHERE action='分批上線全面上線'"))
        self.assertIn("送出時的數字", ch["detail"])  # 主管核准時看得到當下的比較
        with self.assertRaises(governance.Invalid):  # 結束的灰度不能再改
            governance.submit(self.s, self.pm, "rollouts", "G1", dict(cfg["rollouts"]["G1"], status="灰度中", percent=20))

    def test_locks_while_running(self):
        r = self.start()
        with self.assertRaises(governance.Invalid):  # 比例只能往上調
            governance.submit(self.s, self.pm, "rollouts", "G1", dict(r, percent=5))
        with self.assertRaises(governance.Invalid):  # 試用中不能改新版內容（兩組數字會混在一起）
            governance.submit(self.s, self.pm, "rollouts", "G1", dict(r, patch={"copy": {"簡潔": "本期帳單 {bill}，要不要試算分期？（需經審核）"}}))
        o6 = dict(self.s.snapshot()["offers"]["O6"])
        with self.assertRaises(governance.Invalid):  # 目標文案鎖住，避免全面上線時蓋掉別人的修正
            governance.submit(self.s, self.pm, "offers", "O6", dict(o6, copy=dict(o6["copy"], 親切="{name}，本期帳單 {bill}（需經審核）。")))
        ok = governance.submit(self.s, self.pm, "offers", "O6", dict(o6, type="服務方案"))  # 文案以外的欄位照常可以改
        self.assertEqual(ok["status"], "待覆核")
        ch = governance.submit(self.s, self.pm, "rollouts", "G1", dict(r, percent=25))
        self.assertIn("10% → 25%", ch["detail"])

    def test_only_changed_tone_and_clicks_need_impression(self):
        old = self.s.snapshot()["offers"]["O6"]["copy"]
        ch = governance.submit(self.s, self.pm, "rollouts", "G1", doc(patch={"copy": {"親切": NEW["親切"]}}))
        governance.decide(self.s, self.mgr, ch["id"], True)
        cfg = self.s.snapshot()
        r = cfg["rollouts"]["G1"]
        b = next(population.cid_of(n) for n in range(1, 5000) if rollout.arm(r, population.cid_of(n)) == "B")
        mine = rollout.apply(cfg, b)[0]["offers"]["O6"]["copy"]
        self.assertEqual((mine["簡潔"], mine["親切"]), (old["簡潔"], NEW["親切"]))  # 沒改的語氣照原版
        self.assertEqual(rollout.log(self.s, cfg, b, "offers", "O6", "click"), 0)  # 沒看過的點擊不算
        self.assertEqual(rollout.log(self.s, cfg, b, "offers", "O6", "shown"), 1)
        for _ in range(5):
            rollout.log(self.s, cfg, b, "offers", "O6", "click")
        cnt, mixed = rollout._counts(self.s, "G1")
        self.assertEqual((cnt["B"]["shown"], cnt["B"]["clicked"], mixed), (1, 1, 0))  # 依客戶算，重複點擊只算一次
        self.assertEqual(rollout._z(150, 2, 0, 50), rollout._z(2, 2, 0, 50))  # 點擊數不會超過看過的人數

    def test_rollback_is_immediate(self):
        r = self.start()
        ch = governance.submit(self.s, self.pm, "rollouts", "G1", dict(r, status="已退回"))
        self.assertEqual((ch["status"], ch["risk"]), ("已生效", "低"))  # 止血不用等覆核，仍留稽核
        cfg = self.s.snapshot()
        self.assertFalse(rollout.active(cfg))
        self.assertEqual(rollout.apply(cfg, "S0000001")[1], {})
        self.assertNotEqual(cfg["offers"]["O6"]["copy"], NEW)
        ch = governance.submit(self.s, self.pm, "rollouts", "G3", doc(name="再試一次"))
        self.assertEqual(ch["risk"], "中")  # 開新的仍要覆核

    def test_auto_stop_when_new_version_hurts_service(self):
        r = self.start()
        with self.s.lock:  # 新版 100 則全部轉真人、原版 100 則都沒有 → 新版明顯變差（自動改回要每組至少 100 則）
            for i in range(200):
                cur = self.s.db.execute("INSERT INTO conversations(session_id,at,channel,customer_id,text,reply,agents,skills,ok,risk,handoff,latency_ms,tokens,cost,guards,review_reason,review_status,simulated)"
                                        " VALUES(?,'2026-11-30 10:00:00','cust',?,'q','{}','','',1,'低',?,0,0,0,'[]','','',1)", ("s%d" % i, "S%07d" % i, 1 if i < 100 else 0))
                self.s.db.execute("INSERT INTO ab_conv(conv_id,exp,arm) VALUES(?,?,?)", (cur.lastrowid, "G1", "B" if i < 100 else "A"))
            self.s.db.commit()
        st = rollout.stats(self.s, self.s.snapshot(), r)
        self.assertEqual(st["advice"]["level"], "bad")
        out = rollout.guard(self.s)
        self.assertEqual([x["id"] for x in out], ["G1"])
        doc = self.s.snapshot()["rollouts"]["G1"]
        self.assertEqual(doc["status"], "已退回")
        self.assertIn("轉真人率", doc["stopped"])
        ch = governance.get_change(self.s, out[0]["change"])
        self.assertEqual((ch["status"], ch["by_name"]), ("已生效", "分批上線自動防護"))
        self.assertTrue(self.s.q("SELECT 1 FROM audit WHERE action='分批上線自動改回原版' AND detail LIKE '%轉真人率%'"))
        self.assertEqual(rollout.guard(self.s), [])  # 退回後不再重複處理
        poc = dict(self.s.snapshot()["settings"]["poc"])
        poc["ab"] = dict(poc["ab"], auto_stop="yes")
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, governance.user_of(self.s, "u_data"), "settings", "poc", poc)

    def test_report_has_first_contact_resolution(self):
        for i in range(3):
            runtime.turn(self.s, "C001", "這期卡費多少？", session_id="s1")
        runtime.turn(self.s, "C002", "這筆不是我刷的", session_id="s2")  # 高風險轉真人：這段不算一次解決
        d = report.build(self.s, self.s.snapshot())
        c = next(x for x in d["checks"] if x["id"] == "fcr")
        self.assertEqual((d["values"]["fcr"], d["sessions"], c["state"]), (50.0, 2, "樣本不足"))
        self.assertIn("星展", c["why"])
        self.assertIsNone(report.check_targets({"targets": {k: 1 for k, *_ in report.TARGETS if k != "fcr"}}))  # 舊設定沒有這一項也能存


class RolloutV1Test(unittest.TestCase):
    """正式 App 走對外 API：取推薦、回報看到與點擊。"""

    def test_v1_recommendation_and_events(self):
        s = server.make_store(":memory:", reset=True)
        from fp import apigw
        key = apigw.issue(s, s.snapshot(), "app_backend", "測試")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        pm, mgr = governance.user_of(s, "u_pm"), governance.user_of(s, "u_mgr")
        governance.decide(s, mgr, governance.submit(s, pm, "rollouts", "G1", doc())["id"], True)

        def v1(method, path, body=None):
            req = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                         headers={"Content-Type": "application/json", "Authorization": "Bearer " + key})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())
        try:
            cid = next(population.cid_of(n) for n in range(1, 4000) if (runtime.home(s, population.cid_of(n))["top"] or {}).get("offer_id") == "O6")
            from fp import identity
            tok = identity.sign(cid)  # App 登入系統簽的客戶身分權杖（審查 R4）
            self.assertEqual(v1("GET", f"/v1/recommendation?customer_id={cid}")[1]["error"]["code"], "customer_token_required")
            code, o = v1("GET", f"/v1/recommendation?customer_token={tok}")
            self.assertEqual((code, o["recommendation"]["offer_id"]), (200, "O6"))
            self.assertEqual(v1("POST", "/v1/events", {"customer_token": tok, "offer_id": "O6", "type": "click"})[1]["recorded"], 0)
            self.assertEqual(v1("POST", "/v1/events", {"customer_token": tok, "offer_id": "O6", "type": "impression"})[1]["recorded"], 1)
            self.assertEqual(v1("POST", "/v1/events", {"customer_token": tok, "offer_id": "O6", "type": "click"})[1]["recorded"], 1)
            self.assertEqual(v1("POST", "/v1/events", {"customer_token": tok, "offer_id": "O6", "type": "view"})[0], 400)
            spec = v1("GET", "/v1/openapi.json")[1]
            self.assertIn("/v1/events", spec["paths"])
            self.assertIn("offer_id", spec["components"]["schemas"]["Recommendation"]["properties"])
        finally:
            srv.shutdown()


class RolloutApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = server.make_store(":memory:", reset=True)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def call(self, method, path, body=None, user="u_pm"):
        req = urllib.request.Request(self.base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json", "X-User": user, "X-FP-Request": "1"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_flow(self):
        code, ch = self.call("PUT", "/api/cfg/rollouts/G1", {"body": doc()})
        self.assertEqual((code, ch["status"]), (200, "待覆核"))
        self.assertEqual(self.call("POST", f"/api/changes/{ch['id']}/approve", {}, user="u_mgr")[0], 200)
        self.assertEqual(self.call("GET", "/api/rollouts", user="u_test")[0], 403)  # 試用同仁看不到後台
        code, sim = self.call("POST", "/api/rollouts/G1/simulate", {"n": 300})
        self.assertEqual(code, 200)
        code, o = self.call("GET", "/api/rollouts")
        it = o["items"][0]
        self.assertEqual(it["doc"]["percent"], 10)
        self.assertEqual((it["target_name"], it["stats"]["arms"][0]["shown"] + it["stats"]["arms"][1]["shown"]), ("帳單分期試算", sim["visitors"]))
        # 首頁推薦被點：記在客戶分到的那一組。試用同仁只能看三位示範客戶（審查 R14），所以另開一個以 C002 首頁推薦（O4）為對象的分批上線
        code, ch2 = self.call("PUT", "/api/cfg/rollouts/G2", {"body": doc(name="王道帳戶新文案", target="O4")})
        self.assertEqual(self.call("POST", f"/api/changes/{ch2['id']}/approve", {}, user="u_mgr")[0], 200)
        cid = "C002"
        self.assertEqual(runtime.home(server.STORE, cid)["top"]["offer_id"], "O4")
        offer = server.STORE.snapshot()["offers"]["O4"]
        ev = {"conv_id": None, "type": "cta_click", "data": {"cta": offer["cta"], "offer": offer["name"], "customer": cid}}
        before = server.STORE.q("SELECT COUNT(*) n FROM ab_log WHERE kind='click'")[0]["n"]
        self.call("POST", "/api/events", ev, user="u_test")
        self.assertEqual(server.STORE.q("SELECT COUNT(*) n FROM ab_log WHERE kind='click'")[0]["n"], before)  # 沒看過就點：不算
        self.assertEqual(self.call("GET", f"/api/home?customer={population.cid_of(1)}&channel=cust", user="u_test")[0], 403)  # 模擬母體客戶：試用同仁看不到
        code, h = self.call("GET", f"/api/home?customer={cid}&channel=cust", user="u_test")  # 試用同仁看到首頁：算一次曝光，回應不帶內部欄位
        self.assertEqual(set(h), {"top", "insights"})  # 「為您整理」只有要顯示的字（talk.app_view），沒有依據與條件
        self.assertFalse({"why", "score", "rollout", "rule_id"} & set(h["top"]))
        self.call("POST", "/api/events", ev, user="u_test")
        self.assertEqual(server.STORE.q("SELECT COUNT(*) n FROM ab_log WHERE kind='click'")[0]["n"], before + 1)
        self.call("GET", f"/api/home?customer={cid}&channel=cust")  # 後台同仁預覽：不算曝光
        self.assertEqual(server.STORE.q("SELECT COUNT(*) n FROM ab_log WHERE customer_id=? AND kind='shown'", (cid,))[0]["n"], 1)

if __name__ == "__main__":
    unittest.main()
