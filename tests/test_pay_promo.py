"""「Apple Pay 有什麼優惠」（ROADMAP 00-0「認不出的常見問法」最後一個剩項）。

點名行動支付又問優惠：列出卡片的行動支付加碼（商品欄位 pay_bonus）、活動資料庫裡指定這個支付的活動（merchants）、
官網擷取的活動筆記裡今天仍在期間內的支付活動；都查得到出處，沒有就照實說。問綁定方式照舊由知識庫回答。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fp import connectors, runtime, seed, tools  # noqa: E402
from fp.store import Store  # noqa: E402


class PayPromoTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.s.reset(seed.CONFIG)
        self.cfg = self.s.snapshot()
        connectors.DRILL.clear()

    def ask(self, q, cid="C001", down=None):
        bank = connectors.MockBank(self.cfg, drill=False, down=down) if down else None
        r = runtime.turn(self.s, cid, q, cfg=self.cfg, log=False, session={}, review=False, rollout=False, bank=bank)
        return runtime.reply_text(r), r

    def test_apple_pay_lists_card_bonus_and_live_campaign_notes(self):
        t, r = self.ask("Apple Pay 有什麼優惠")
        self.assertEqual(r["meta"]["skills"], ["pay_promo"])
        self.assertIn("SPORT 卡**綁 Apple Pay", r["reply"]["blocks"][1]["text"])
        self.assertIn("您目前沒有這張卡", t)
        self.assertIn("〈支付綁定 有PAY賺回饋〉，到 12/31：完成登錄後", t)  # 附活動內容
        self.assertIn("您的幣倍卡不適用", t)  # 官網排除卡別：林先生的幣倍卡不能參加、DAWHO 卡可以
        self.assertNotIn("萬元驚喜抽", t)  # 官網活動期間 8/1–10/31，已經結束
        self.assertIn("查看活動入口", r["reply"]["actions"])

    def test_named_card_only_talks_about_that_card(self):
        t, _ = self.ask("DAWHO卡 LINE Pay 有加碼嗎", cid="C002")
        self.assertIn("DAWHO 卡本身沒有綁 LINE Pay 的加碼", t)
        self.assertNotIn("DAWAY GO", t)

    def test_named_excluded_card_does_not_get_the_campaign(self):
        t, _ = self.ask("SPORT 卡 Apple Pay 加碼要登錄嗎", cid="C002")
        self.assertIn("SPORT 卡綁 Apple Pay", t)
        self.assertNotIn("有PAY賺回饋", t)  # 官網寫明 SPORT 卡不適用

    def test_binding_question_stays_with_knowledge(self):
        t, r = self.ask("Apple Pay 怎麼綁")
        self.assertEqual(r["meta"]["skills"], ["kb"])
        self.assertNotIn("加碼 3%", t)

    def test_cards_down_still_lists_public_promos(self):
        t, _ = self.ask("LINE Pay 有加碼嗎", down={"cards": "演練"})
        self.assertIn("DAWAY GO LINE Pay 加碼", t)
        self.assertNotIn("您目前沒有這張卡", t)  # 查不到持卡，不說客戶有沒有

    def test_period_parser_does_not_guess(self):
        self.assertEqual(tools._note_period("| 活動期間 | 2026/10/1-12/31 |"), ("2026-10-01", "2026-12-31"))
        self.assertEqual(tools._note_period("- 活動期間：2026/10/1-2027/1/31"), ("2026-10-01", "2027-01-31"))
        self.assertIsNone(tools._note_period("活動期間依官網公告"))


if __name__ == "__main__":
    unittest.main()
