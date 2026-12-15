"""持卡權益總覽（「我的卡有什麼權益」）：逐張列出回饋、貴賓室與接送剩餘次數、行動支付加碼、其他權益，
點名哪張講哪張、沒持有的卡講商品本身，手上沒有的權益要講（交叉銷售）；權益系統斷線只是不講次數。"""
import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fp import connectors, runtime, seed  # noqa: E402
from fp.store import Store  # noqa: E402


class PerksOverviewTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.s.reset(seed.CONFIG)
        connectors.DRILL.clear()

    def tearDown(self):
        connectors.DRILL.clear()

    def ask(self, cid, q, cfg=None, bank=None):
        r = runtime.turn(self.s, cid, q, channel="cust", log=False, session={}, cfg=cfg, bank=bank)
        return r["meta"]["skills"], runtime.reply_text(r), r["reply"].get("actions") or []

    def test_card_by_card(self):
        sk, t, acts = self.ask("C001", "我的卡有什麼權益")
        self.assertEqual(sk, ["perk_all"])
        self.assertIn("幣倍卡：回饋國內 1%、國外 2%；機場貴賓室每年 4 次（今年還有 4 次）", t)
        self.assertIn("機場外圍停車：一年 2 次，每次最長 5 天", t)
        self.assertNotIn("道路救援", t)  # 商品明寫不適用：不列成有
        self.assertNotIn("Debit", t)  # 不再被 Debit 卡的知識筆記接走
        self.assertEqual(t.count("機場接送"), 1)  # 接送次數是客戶一份，只講一次
        self.assertIn("大戶加碼（國外再 +2.5%）還差", t)
        self.assertIn("幫我改成電子帳單", acts)

    def test_lacking_perk_is_cross_sell(self):
        sk, t, _ = self.ask("C002", "我的卡有哪些福利")
        self.assertEqual(sk, ["perk_all"])
        self.assertIn("機場接送今年還有 2 次", t)
        self.assertIn("您手上的卡沒有的權益：機場貴賓室（幣倍卡有）", t)

    def test_tier_bonus_counts_on_both(self):
        _, t, _ = self.ask("C003", "我的卡有什麼權益")
        self.assertIn("國內 5%、國外 6%（含大戶Plus加碼）", t)

    def test_named_card_only_that_card(self):
        sk, t, _ = self.ask("C001", "幣倍卡有哪些權益")
        self.assertEqual(sk, ["perk_all"])
        self.assertNotIn("DAWHO 卡：", t)
        self.assertNotIn("沒有的權益", t)

    def test_not_held_card_public_info(self):
        sk, t, acts = self.ask("C001", "DAWAY卡有什麼權益")
        self.assertEqual(sk, ["perk_all"])
        self.assertIn("您目前沒有DAWAY 卡", t)
        self.assertNotIn("今年還有", t)  # 沒持有：不查客戶次數
        self.assertIn("看全部信用卡", acts)

    def test_specific_perk_goes_to_its_skill(self):
        self.assertEqual(self.ask("C001", "機場貴賓室有什麼權益")[0], ["benefit"])
        self.assertEqual(self.ask("C001", "我的卡有沒有旅平險")[0], ["perk"])
        self.assertNotIn("perk_all", self.ask("C001", "Debit卡有什麼權益")[0])

    def test_benefits_system_down_still_answers(self):
        cfg = copy.deepcopy(self.s.snapshot())
        bank = connectors.MockBank(cfg, drill=False, down={"benefits": "演練"})
        sk, t, _ = self.ask("C001", "我的卡有什麼權益", cfg=cfg, bank=bank)
        self.assertEqual(sk, ["perk_all"])
        self.assertIn("剩幾次暫時查不到", t)
        self.assertIn("機場外圍停車", t)

    def test_pm_new_perk_shows_without_code(self):
        cfg = copy.deepcopy(self.s.snapshot())
        cfg["glossary"]["PK_NEW"] = {"id": "PK_NEW", "name": "海外購物保障", "kind": "權益", "synonyms": ["海外購物保障"], "maps_to": "商品資料庫.其他權益", "value": "海外購物保障"}
        cfg["products"]["B"].setdefault("perks", {})["海外購物保障"] = "最高 NT$5 萬（依官網公告）"
        _, t, _ = self.ask("C001", "我的卡有什麼權益", cfg=cfg)
        self.assertIn("海外購物保障：最高 NT$5 萬", t)


if __name__ == "__main__":
    unittest.main()
