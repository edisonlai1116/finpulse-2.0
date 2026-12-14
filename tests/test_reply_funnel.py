"""Agent 回覆裡的導流按鈕記成推薦成效（ROADMAP 00-0 理財 Agent 剩項：舉證外匯 × 理財接力帶動多少換匯）。
情境回覆項目設了 offer（例如外匯／理財說「換匯也算進升級任務」＋「前往換匯」）：看到記一次曝光（規則記 skill:情境代號），
點了、完成了照一般推薦歸因；成效頁顯示「對話回覆：情境名稱（哪個 Agent）」，對外 API 的按鈕帶 offer_id。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fp import apigw, charter, connectors, funnel, integrity, runtime, seed  # noqa: E402
from fp.store import Store  # noqa: E402


class ReplyFunnelTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.s.reset(seed.CONFIG)
        connectors.DRILL.clear()

    def test_fx_relay_button_counts_through_conversion(self):
        cfg = charter.as_published(self.s.snapshot(), "fx")
        r = runtime.turn(self.s, "C001", "換 3 萬日圓要多少台幣", cfg=cfg, session={})
        self.assertEqual(r["reply"]["action_offers"]["前往換匯"], {"offer": "O11", "goal": "線上換匯"})
        rows = self.s.q("SELECT rule, stage, conv_id FROM reco_funnel WHERE offer='O11'")
        self.assertEqual([(x["rule"], x["stage"]) for x in rows], [("skill:fx_rate", "shown")])
        self.assertEqual(rows[0]["conv_id"], r["conv_id"])
        funnel.click(self.s, cfg, "C001", "O11", "chat", r["conv_id"])
        c = funnel.convert(self.s, cfg, "C001", "O11", "app")
        self.assertTrue(c["attributed"])
        self.assertEqual(c["rule"], "對話回覆：匯率查詢（外匯 Agent）")
        b = funnel.board(self.s, cfg)
        row = next(x for x in b["rules"] if x["id"] == "skill:fx_rate")
        self.assertEqual((row["shown"], row["click"], row["convert"]), (1, 1, 1))
        self.assertTrue(row["reply"])
        self.assertEqual(row["offer_id"], "")  # 不開「試新文案」（說法在情境回覆裡改）
        self.assertEqual(row["goal"], "線上換匯")

    def test_plain_fx_redirect_not_counted(self):
        r = runtime.turn(self.s, "C001", "泰銖匯率", session={})  # 外匯 Agent 未上架：只導去換匯頁，不是推薦
        self.assertEqual(r["reply"].get("action_offers"), {})
        self.assertFalse(self.s.q("SELECT 1 FROM reco_funnel WHERE offer='O11'"))

    def test_preview_and_eval_not_logged(self):
        cfg = charter.as_published(self.s.snapshot(), "fx")
        runtime.turn(self.s, "C001", "換 3 萬日圓要多少台幣", cfg=cfg, session={}, log=False)  # 評測、影子試跑不記
        self.assertFalse(self.s.q("SELECT 1 FROM reco_funnel WHERE offer='O11'"))

    def test_tier_button_and_v1_offer_id(self):
        r = runtime.turn(self.s, "C001", "我是什麼等級？", session={})
        self.assertIn("前往換匯", r["reply"]["action_offers"])
        out = apigw.public_reply(r, {}, cfg=self.s.snapshot())
        it = next(x for x in out["action_items"] if x["id"] == "前往換匯")
        self.assertEqual(it["offer_id"], "O11")
        self.assertIn("offer_id", apigw.openapi("x", ["cust"], self.s.snapshot())["components"]["schemas"]["ActionItem"]["properties"])

    def test_not_counted_for_staff_quiet_or_no_consent(self):
        r = runtime.turn(self.s, "C001", "我是什麼等級？", channel="staff", session={})
        self.assertEqual(r["reply"]["action_offers"], {})  # 行員按按鈕不是客戶點擊
        sess = {}
        runtime.turn(self.s, "C001", "這筆不是我刷的", session=sess)
        r = runtime.turn(self.s, "C001", "我是什麼等級？", session=sess)
        self.assertEqual(r["reply"]["action_offers"], {})  # 處理過盜刷：這段對話不推銷
        self.assertFalse(self.s.q("SELECT 1 FROM reco_funnel WHERE offer='O11'"))
        cfg = self.s.snapshot()
        cfg["mock_customers"]["C001"] = dict(cfg["mock_customers"]["C001"], consent=False)
        r = runtime.turn(self.s, "C001", "我是什麼等級？", session={}, cfg=cfg)
        self.assertEqual(r["reply"]["action_offers"], {})  # 沒有行銷同意

    def test_wealth_answers_fx_upgrade_when_fx_not_published(self):
        r = runtime.turn(self.s, "C001", "換一萬美金可以升級嗎", session={})
        t = runtime.reply_text(r)
        self.assertEqual(r["meta"]["skills"], ["tier"])  # 外匯 Agent 還沒上架：升級那一半由理財 Agent 答，不只導去換匯頁
        self.assertIn("324,500", t)
        self.assertIn("前往換匯", r["reply"]["action_offers"])
        r = runtime.turn(self.s, "C001", "換10萬韓元能升大戶Plus嗎", session={})
        self.assertEqual(r["meta"]["skills"], ["tier"])
        self.assertIn("還不到", runtime.reply_text(r))
        cfg = charter.as_published(self.s.snapshot(), "fx")
        r = runtime.turn(self.s, "C001", "換一萬美金可以升級嗎", session={}, cfg=cfg, log=False)
        self.assertEqual(r["meta"]["skills"], ["fx_rate"])  # 上架後照舊由外匯 Agent 接手

    def test_integrity_ref(self):
        users = integrity.used_by(self.s.snapshot(), "offers", "O11")  # 刪除 O11 前查得到情境在用
        self.assertTrue(any("等級" in str(u) or "匯率" in str(u) for u in users), users)

if __name__ == "__main__":
    unittest.main()
