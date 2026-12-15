"""分批上線只給某一群客戶（客群／Persona）：不符合的客戶照看原版、不記曝光、不算進比較；對象試用期間不能改。"""
import os
import sys
import unittest

os.environ.setdefault("FP_POP_N", "30000")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402
from fp import governance, integrity, population, rollout, runtime  # noqa: E402

NEW = {"簡潔": "出國刷卡選幣倍卡：國外消費 2% 無上限，完成指定任務後精選通路再加碼 4%（每期上限 NT$800）。",
       "親切": "{name}，出國刷卡選幣倍卡：國外消費 2% 無上限，完成指定任務後精選通路再加碼 4%（每期上限 NT$800）。"}


def doc(**kw):
    d = {"name": "幣倍卡推薦只給旅遊族試新說法", "coll": "offers", "target": "O2", "patch": {"copy": NEW}, "percent": 99, "status": "灰度中", "audience": ["traveler"]}
    d.update(kw)
    return d


class RolloutAudienceTest(unittest.TestCase):
    def setUp(self):
        self.s = server.make_store(":memory:", reset=True)
        self.pm, self.mgr = governance.user_of(self.s, "u_pm"), governance.user_of(self.s, "u_mgr")
        rollout._AUD.clear()

    def start(self, **kw):
        ch = governance.submit(self.s, self.pm, "rollouts", "G1", doc(**kw))
        governance.decide(self.s, self.mgr, ch["id"], True)
        return self.s.snapshot()["rollouts"]["G1"]

    def test_validation(self):
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, self.pm, "rollouts", "G1", doc(audience=["nobody"]))
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, self.pm, "rollouts", "G1", doc(audience="traveler"))
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, self.pm, "rollouts", "G1", doc(audience=["traveler", "shopper", "delivery", "salary", "has_rm", "seg_hi"]))
        r = self.start(percent=50)
        with self.assertRaises(governance.Invalid):  # 試用中換對象：兩組數字會混在一起
            governance.submit(self.s, self.pm, "rollouts", "G1", dict(r, audience=["shopper"]))
        with self.assertRaises(governance.Invalid):  # 拿掉對象也一樣
            governance.submit(self.s, self.pm, "rollouts", "G1", dict(r, audience=[]))
        ch = governance.submit(self.s, self.pm, "rollouts", "G1", dict(r, percent=60))  # 擴大比例照常
        self.assertIn(ch["status"], ("已生效", "待覆核"))

    def test_only_audience_is_split(self):
        r = self.start()
        cfg = self.s.snapshot()
        self.assertTrue(rollout.eligible(cfg, r, "C001"))   # 林先生：旅遊族
        self.assertFalse(rollout.eligible(cfg, r, "C002"))  # 陳小姐：不是旅遊族
        _, arms = rollout.apply(cfg, "C002")
        self.assertEqual(arms, {})  # 不是對象：照看原版、不分組
        _, arms = rollout.apply(cfg, "C001")
        self.assertIn(arms.get("G1"), ("A", "B"))
        self.assertEqual(rollout.log(self.s, cfg, "C002", "offers", "O2", "shown"), 0)  # 不是對象：不記曝光
        self.assertEqual(rollout.log(self.s, cfg, "C001", "offers", "O2", "shown"), 1)
        res = runtime.turn(self.s, "C002", "這期卡費多少？")
        self.assertEqual(self.s.q("SELECT ab FROM conversations WHERE id=?", (res["conv_id"],))[0]["ab"], "")

    def test_simulation_only_picks_audience(self):
        r = self.start()
        cfg = self.s.snapshot()
        if not population._q("SELECT 1 FROM population WHERE personas IS NOT NULL LIMIT 1"):
            population.index(self.s, cfg)
        sim = rollout.simulate(self.s, cfg, r, n=200)
        ids = [x["customer_id"] for x in self.s.q("SELECT DISTINCT customer_id FROM ab_log WHERE exp='G1'")]
        self.assertTrue(ids)
        self.assertEqual(len(ids), sim["visitors"])
        self.assertTrue(all(rollout.eligible(cfg, r, c) for c in ids))
        ov = rollout.overview(self.s, cfg)
        it = next(i for i in ov["items"] if i["doc"]["id"] == "G1")
        self.assertEqual(it["audience"], ["旅遊族"])
        self.assertTrue(it["audience_size"] and 0 < it["audience_size"]["share"] < 100)
        self.assertIn("traveler", [a["id"] for a in ov["audiences"]])

    def test_persona_in_use_cannot_be_deleted(self):
        self.start()
        self.assertTrue(integrity.used_by(self.s.snapshot(), "personas", "traveler"))  # 試用中的對象：刪 Persona 前查得到誰在用

if __name__ == "__main__":
    unittest.main()
