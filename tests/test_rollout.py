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
        self.assertIn(st["effect"]["state"], ("差異不明顯", "新版較好", "新版較差"))
        self.assertTrue(all(x["state"] in ("沒有變差", "變差") for x in st["safety"]))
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
        self.assertTrue(self.s.q("SELECT 1 FROM audit WHERE action='灰度全量'"))
        with self.assertRaises(governance.Invalid):  # 結束的灰度不能再改
            governance.submit(self.s, self.pm, "rollouts", "G1", dict(cfg["rollouts"]["G1"], status="灰度中", percent=20))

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

    def test_report_has_first_contact_resolution(self):
        for i in range(3):
            runtime.turn(self.s, "C001", "這期卡費多少？", session_id="s1")
        runtime.turn(self.s, "C002", "這筆不是我刷的", session_id="s2")  # 高風險轉真人：這段不算一次解決
        d = report.build(self.s, self.s.snapshot())
        c = next(x for x in d["checks"] if x["id"] == "fcr")
        self.assertEqual((d["values"]["fcr"], d["sessions"], c["state"]), (50.0, 2, "樣本不足"))
        self.assertIn("星展", c["why"])
        self.assertIsNone(report.check_targets({"targets": {k: 1 for k, *_ in report.TARGETS if k != "fcr"}}))  # 舊設定沒有這一項也能存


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
        # 首頁推薦被點：記在客戶分到的那一組
        cid = population.cid_of(1)
        for n in range(1, 3000):
            cid = population.cid_of(n)
            top = runtime.home(server.STORE, cid)["top"]
            if top and top["offer_id"] == "O6":
                break
        before = server.STORE.q("SELECT COUNT(*) n FROM ab_log WHERE kind='click'")[0]["n"]
        self.call("POST", "/api/events", {"conv_id": None, "type": "cta_click", "data": {"cta": "試算分期", "offer": "帳單分期試算", "customer": cid}}, user="u_test")
        self.assertEqual(server.STORE.q("SELECT COUNT(*) n FROM ab_log WHERE kind='click'")[0]["n"], before + 1)


if __name__ == "__main__":
    unittest.main()
