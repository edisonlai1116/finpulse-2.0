"""多 Agent 交接（主線 8 第一步）：同一段對話換 Agent 接手時，客戶講過的脈絡（地區）帶過去；交接留紀錄、看得到。"""
import copy
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fp import live, runtime, seed  # noqa: E402
from fp.store import Store  # noqa: E402


class HandoffTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.s.reset(seed.CONFIG)
        self.addCleanup(self.s.close)
        self.cfg = copy.deepcopy(self.s.snapshot())
        self.cfg["agents"]["fx"]["status"] = "已上架"

    def ask(self, sess, q, ch="staff", log=False):
        return runtime.turn(self.s, "C001", q, channel=ch, cfg=self.cfg, session=sess, log=log)

    def text(self, r):
        return " ".join(b["text"] for b in r["reply"]["blocks"])

    def test_three_agents_carry_region(self):
        sess = {}
        r1 = self.ask(sess, "下週去東京，刷哪張卡最划算？")
        self.assertEqual(r1["meta"]["agents"], ["信用卡 Agent"])
        self.assertIsNone(r1["reply"]["agent_handoff"])
        r2 = self.ask(sess, "那匯率現在多少？")
        self.assertEqual(r2["meta"]["agents"], ["外匯 Agent"])
        self.assertIn("JPY", self.text(r2))  # 沒說日本，仍報日圓
        h = r2["reply"]["agent_handoff"]
        self.assertEqual((h["from"], h["to"], h["carried"]), ("信用卡 Agent", "外匯 Agent", {"地區": "日本"}))
        self.assertNotIn("from_id", h)  # 對客回覆只帶名稱，代號只在執行軌跡
        self.assertEqual(r2["trace"]["agent_handoff"]["to_id"], "fx")
        self.assertTrue(any(sp["name"] == "agent.handoff" for sp in r2["spans"]))
        r3 = self.ask(sess, "那最近走勢怎麼樣？")
        self.assertEqual(r3["meta"]["agents"], ["市場資訊 Agent"])
        self.assertIn("日圓近一個月", self.text(r3))
        self.assertEqual(r3["reply"]["agent_handoff"]["from"], "外匯 Agent")
        r4 = self.ask(sess, "那這張卡額度夠嗎？")
        self.assertEqual(r4["reply"]["agent_handoff"]["to"], "信用卡 Agent")
        self.assertEqual(r4["reply"]["agent_handoff"]["carried"], {})
        self.assertEqual(sess["handoffs"], 3)

    def test_carry_expires_and_explicit_region_wins(self):
        sess = {}
        self.ask(sess, "下週去東京，刷哪張卡最划算？")
        for q in ("這期帳單多少", "點數有多少", "額度還剩多少"):
            self.ask(sess, q)
        r = self.ask(sess, "那匯率現在多少？")
        self.assertIn("USD", self.text(r))  # 隔太多句就不沿用
        self.assertEqual(r["reply"]["agent_handoff"]["carried"], {})
        sess = {}
        self.ask(sess, "下週去東京，刷哪張卡最划算？")
        r = self.ask(sess, "韓元匯率多少")
        self.assertIn("KRW", self.text(r))  # 客戶這句自己講的優先
        self.assertEqual(r["reply"]["agent_handoff"]["carried"], {})

    def test_currency_follows_region(self):
        sess = {}
        self.ask(sess, "下個月去歐洲刷哪張卡好？")
        r = self.ask(sess, "那匯率現在多少？")
        self.assertIn("EUR", self.text(r))  # 帶過去歐洲就要報歐元，不能默默換成美元（獨立審查）
        cfg = copy.deepcopy(self.cfg)
        cfg["settings"]["business"]["fx"].pop("KRW")
        r = runtime.turn(self.s, "C001", "韓元匯率多少", channel="staff", cfg=cfg, session={}, log=False)
        self.assertIn("依官網公告", " ".join(b["text"] for b in r["reply"]["blocks"]))
        self.assertNotIn("USD", " ".join(b["text"] for b in r["reply"]["blocks"]))

    def test_no_carry_without_setting(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["skills"]["fx_rate"].pop("carry", None)
        sess = {}
        runtime.turn(self.s, "C001", "下週去東京，刷哪張卡最划算？", channel="staff", cfg=cfg, session=sess, log=False)
        r = runtime.turn(self.s, "C001", "那匯率現在多少？", channel="staff", cfg=cfg, session=sess, log=False)
        self.assertIn("USD", " ".join(b["text"] for b in r["reply"]["blocks"]))  # 情境沒設 carry 就不帶
        self.assertEqual(r["reply"]["agent_handoff"]["carried"], {})

    def test_customer_channel_and_live_board(self):
        sess = {}
        r1 = self.ask(sess, "下週去東京，刷哪張卡最划算？", ch="cust", log=True)
        r2 = runtime.turn(self.s, "C001", "那匯率現在多少？", channel="cust", cfg=self.cfg, session_id=r1["session_id"], log=True)
        self.assertEqual(r2["reply"]["agent_handoff"]["to"], "外匯 Agent")
        f = live.focus(self.s, self.s.snapshot(), r2["conv_id"])
        self.assertTrue(any("由信用卡 Agent交接" in st["text"] and "日本" in st["text"] for st in f["steps"]))
        row = self.s.q("SELECT reply FROM conversations WHERE id=?", (r2["conv_id"],))[0]
        self.assertEqual(json.loads(row["reply"])["agent_handoff"]["carried"], {"地區": "日本"})

    def test_v1_does_not_expose_handoff(self):
        from fp import apigw
        sess = {}
        self.ask(sess, "下週去東京，刷哪張卡最划算？", ch="cust")
        r = self.ask(sess, "那匯率現在多少？", ch="cust")
        self.assertIn("agent_handoff", r["reply"])
        out = apigw.public_reply(r, self.cfg["channels"]["cust"], cfg=self.cfg)
        self.assertNotIn("agent_handoff", json.dumps(out, ensure_ascii=False))  # 對外 API 是承諾：這次不加欄位
        self.assertEqual(out["agents"], ["外匯 Agent"])


if __name__ == "__main__":
    unittest.main()
