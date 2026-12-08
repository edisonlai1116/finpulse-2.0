"""年費減免還差幾筆（ROADMAP 00-0「認不出的常見問法」剩項）。

客戶最常問的是「我今年刷的夠不夠免年費」——答案因人而異：要看商品的減免條件（官網〈年費說明〉，商品欄位
fee_ebill、fee_spend、fee_times）和客戶自己的累計（權益系統 fee_progress.by_card）。查不到累計就只講公開條件，不猜。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fp import connectors, contract, population, runtime, seed  # noqa: E402
from fp.store import Store  # noqa: E402


class FeeWaiverTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.s.reset(seed.CONFIG)
        self.cfg = self.s.snapshot()
        connectors.DRILL.clear()

    def ask(self, q, cid="C001", down=None):
        bank = connectors.MockBank(self.cfg, drill=False, down=down) if down else None
        r = runtime.turn(self.s, cid, q, cfg=self.cfg, log=False, session={}, review=False, rollout=False, bank=bank)
        return runtime.reply_text(r), r

    def test_progress_per_card(self):
        t, r = self.ask("年費減免還差幾筆")
        self.assertEqual(r["meta"]["skills"], ["fee"])
        self.assertIn("永豐幣倍卡年費 NT$3,000：2026 年 5 月起已刷 5 次、NT$79,200，**已達免年費條件**", r["reply"]["blocks"][1]["text"])
        self.assertIn("再刷 8 次", t)  # DAWHO 卡：2026/11 起 4 筆（和交易明細一致）
        self.assertIn("NT$150,000", t)
        self.assertIn("幫我改成電子帳單", r["reply"]["actions"])
        self.assertIn("大戶加碼", t)  # 改電子帳單同時是 DAWHO 大戶加碼任務的一項
        acc = [a for a in r["trace"]["accesses"] if a["source"] == "權益系統"]
        self.assertTrue(acc, "執行軌跡要看得到查了權益系統")

    def test_ebill_already_waived(self):
        self.cfg["mock_customers"]["C001"]["ebill"] = True
        t, r = self.ask("免年費還要刷幾次")
        self.assertIn("您已使用電子帳單，**申請期間免年費**", r["reply"]["blocks"][1]["text"])
        self.assertNotIn("再刷", t)
        self.assertNotIn("幫我改成電子帳單", r["reply"]["actions"])

    def test_only_fee_amount_does_not_need_benefits(self):
        t, r = self.ask("幣倍卡年費多少", down={"benefits": "演練"})
        self.assertIn("NT$3,000", t)
        self.assertNotIn("查不到", t)
        self.assertNotIn("已刷", t)

    def test_benefits_down_gives_public_conditions(self):
        t, r = self.ask("年費減免還差幾筆", down={"benefits": "演練"})
        self.assertIn("累計暫時查不到", t)
        self.assertIn("NT$36,000 或不限金額 12 次", t)
        self.assertNotIn("再刷", t)
        self.assertNotIn("已達免年費條件", t)

    def test_not_held_card_answers_public_only(self):
        t, r = self.ask("雙幣那張年費減免條件", cid="C002")
        self.assertIn("您目前沒有幣倍卡", t)
        self.assertIn("NT$36,000", t)
        self.assertNotIn("已刷", t)

    def test_spec_and_contract(self):
        bank = connectors.MockBank(self.cfg)
        val = bank.spec_read("benefits", "C001")
        self.assertEqual(connectors.validate(connectors.OP["benefits"]["returns"], val), [])
        self.assertEqual(contract._consistency("benefits", val, {"A", "B"}), [])
        neg = {"remaining": {"pickup": 0, "lounge": 0}, "fee_progress": {"done": 0, "need": 0, "by_card": [{"card": "A", "fee_month": "2027/11", "times": -1, "amount": 1}]}}
        self.assertEqual(len(contract._consistency("benefits", neg, {"A"})), 2)
        bad = {"remaining": {"pickup": 0, "lounge": 0}, "fee_progress": {"done": 0, "need": 0, "by_card": [{"card": "A", "fee_month": "2027-11", "times": "4", "amount": 1}]}}
        self.assertTrue(connectors.validate(connectors.OP["benefits"]["returns"], bad))
        sch = connectors.openapi()
        self.assertIn("by_card", str(sch))

    def test_population_progress_matches_transactions(self):
        bank = connectors.MockBank(self.cfg)
        sid = population.cid_of(7)
        c = bank.customer(sid)
        fp = bank.fee_progress(sid)
        self.assertEqual({b["card"] for b in fp["by_card"]}, {k["id"] for k in c["cards"]})
        for b in fp["by_card"]:
            y, m = int(b["fee_month"][:4]), b["fee_month"][5:7]
            start = "%04d-%s-01" % (y - 1, m)
            tx = [t for t in c["tx"] if t["card"] == b["card"] and t["date"] >= start]
            self.assertEqual(b["times"], len(tx))
            self.assertEqual(b["amount"], int(sum(t["amount"] for t in tx)))


if __name__ == "__main__":
    unittest.main()
