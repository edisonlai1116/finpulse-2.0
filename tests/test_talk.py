"""行員助理「這位客戶最近該聊什麼」（ROADMAP 00-0 Persona 與市場資訊更有感）：訊號由客戶資料算、說法由話題規則設定。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fp import connectors, governance, reco, runtime, seed, talk  # noqa: E402
from fp.store import Store  # noqa: E402


class TalkTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.s.reset(seed.CONFIG)
        self.cfg = self.s.snapshot()
        connectors.DRILL.clear()

    def pts(self, cid, down=None):
        bank = connectors.MockBank(self.cfg, drill=False, down=down)
        f = reco.features(self.cfg, connectors.MockBank(self.cfg, drill=False), cid)
        return talk.points(self.cfg, bank, cid, f)

    def test_c001_points_from_data(self):
        r = self.pts("C001")
        names = [x["name"] for x in r["items"]]
        self.assertEqual(names[0], "活動快到期還沒完成")
        self.assertIn("快出國了：刷哪張、額度夠不夠", names)
        self.assertLessEqual(len(r["items"]), talk.SHOW)
        self.assertIn("12/31", r["items"][0]["text"])
        self.assertTrue(all(x["why"] for x in r["items"]))  # 每則都有依據
        self.assertIn("日圓", r["market"]["title"])  # 旅遊族：聊匯率
        self.assertIn("不構成投資建議", r["market"]["say"])

    def test_c002_persona_driven(self):
        r = self.pts("C002")
        self.assertIn("網購", r["items"][0]["text"])
        self.assertIsNone(r["market"])  # 小資客群、不是旅遊族：不硬塞市場話題

    def test_paused_card_campaign_not_mentioned(self):
        self.cfg["mock_customers"]["C001"]["frozen"] = ["B"]
        r = self.pts("C001")
        self.assertNotIn("活動快到期還沒完成", [x["name"] for x in r["items"]])

    def test_system_down_skips_and_marks_partial(self):
        r = self.pts("C001", down={"campaigns": "斷線"})
        self.assertNotIn("活動快到期還沒完成", [x["name"] for x in r["items"]])
        self.assertTrue(r["partial"])

    def test_rule_is_config(self):
        t = dict(self.cfg["talks"]["T1"], enabled=False)
        self.cfg["talks"]["T1"] = t
        self.assertNotIn("活動快到期還沒完成", [x["name"] for x in self.pts("C001")["items"]])
        bad = dict(t, signal="nope")
        with self.assertRaises(governance.Invalid):
            governance.validate(self.cfg, "talks", bad)

    def test_staff_insight_has_talk(self):
        r = runtime.turn(self.s, "C001", "這期卡費多少", channel="staff", log=False, session={})
        ins = r["reply"]["insight"]
        self.assertTrue(ins["talk"])
        self.assertIn("日圓", ins["market"]["title"])
        cust = runtime.turn(self.s, "C001", "這期卡費多少", channel="cust", log=False, session={})
        self.assertIsNone(cust["reply"]["insight"])  # 客戶 App 看不到


if __name__ == "__main__":
    unittest.main()
