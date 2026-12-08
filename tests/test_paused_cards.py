"""「刷哪張」只推現在刷得過的卡（ROADMAP 00-0 第三項）＋帳務／活動登錄查不到時照樣比回饋、任務狀態照實說查不到。

客戶在店裡照著 App 的建議刷，結果那張卡暫停中刷不過，是最直接的負面體驗；
斷線時整則說「查不到」也不必要——基本回饋是公開的商品資料，只有任務完成狀態要照實說查不到。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fp import connectors, reco, runtime, seed  # noqa: E402
from fp.store import Store  # noqa: E402


class PausedCardTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.s.reset(seed.CONFIG)
        self.cfg = self.s.snapshot()
        connectors.DRILL.clear()

    def ask(self, q, frozen=(), cid="C001", down=None):
        self.cfg["mock_customers"][cid]["frozen"] = list(frozen)
        bank = connectors.MockBank(self.cfg, drill=False, down=down) if down else None
        r = runtime.turn(self.s, cid, q, cfg=self.cfg, log=False, session={}, review=False, rollout=False, bank=bank)
        return runtime.reply_text(r), r

    def test_paused_best_card_not_recommended(self):
        t, r = self.ask("下週去東京，刷哪張卡最划算？", frozen=["B"])
        first = t.splitlines()[0]
        self.assertIn("目前刷得過的是DAWHO 卡", first)
        self.assertNotIn("幣倍卡較划算", t)
        # 林先生還沒完成幣倍卡的指定任務：恢復後只有基本 2%，不能說成「恢復就比較划算」（獨立審查 2026-12-07）
        self.assertNotIn("會比較划算", t)
        self.assertIn("沒有列入比較（恢復並完成指定任務後，幣倍卡日本消費最高 6%）", t)
        self.assertEqual(t.count("暫停交易"), 1, t)  # 回覆自己講了，執行期不再重複加註
        offers = [x.get("offer") for x in (r["trace"].get("reco") or {}).get("list", [])]
        self.assertNotIn("幣倍卡精選通路加碼任務", offers)  # 暫停中那張卡的活動也不推

    def test_paused_card_better_after_restore(self):
        self.cfg["mock_customers"]["C001"]["registered"] = ["K1"]  # 已完成幣倍卡任務：恢復後真的比較划算
        t, _ = self.ask("下週去東京，刷哪張卡最划算？", frozen=["B"])
        self.assertIn("暫停交易中、刷不過", t)
        self.assertIn("恢復後幣倍卡日本消費是 6%，會比較划算", t)

    def test_named_not_held(self):
        t, _ = self.ask("雙幣那張年費多少", cid="C002")
        self.assertIn("您目前沒有幣倍卡", t)
        self.assertIn("NT$36,000", t)  # 答的是幣倍卡的條件，不是她手上的 DAWHO 卡（NT$150,000）
        self.assertNotIn("NT$150,000", t)
        t, _ = self.ask("雙幣那張能刷嗎", cid="C002")
        self.assertIn("您目前沒有幣倍卡", t)

    def test_loss_beats_status(self):
        t, r = self.ask("錢包掉了卡被停用了嗎", frozen=["B"])
        self.assertIn("lost", r["meta"]["skills"])
        self.assertNotIn("card_status", r["meta"]["skills"])
        self.assertNotIn("恢復這張卡", r["reply"]["actions"])

    def test_paused_worse_card_only_noted(self):
        t, _ = self.ask("下週去東京，刷哪張卡最划算？", frozen=["A"])
        self.assertTrue(t.startswith("幣倍卡較划算") or "**幣倍卡較划算" in t or "幣倍卡較划算" in t.splitlines()[0], t)
        self.assertIn("DAWHO 卡目前暫停交易中，沒有列入比較", t)
        self.assertNotIn("大戶加碼", t)  # 暫停中的卡不講它的等級加碼任務

    def test_domestic_paused(self):
        t, _ = self.ask("蝦皮買東西刷哪張？", frozen=["B"])
        self.assertIn("目前刷得過的是DAWHO 卡", t)
        self.assertIn("幣倍卡目前暫停交易中，沒有列入比較", t)

    def test_all_paused_one_merged_note(self):
        t, _ = self.ask("下週去東京，刷哪張卡最划算？", frozen=["A", "B"])
        self.assertEqual(t.count("提醒："), 1, t)
        self.assertIn("恢復全部卡片", t)

    def test_no_paused_unchanged(self):
        t, _ = self.ask("下週去東京，刷哪張卡最划算？")
        self.assertNotIn("暫停", t)
        self.assertIn("幣倍卡較划算", t)

    def test_billing_down_still_compares(self):
        t, r = self.ask("下週去東京，刷哪張卡最划算？", down={"billing": "斷線"})
        self.assertIn("幣倍卡較划算", t)
        self.assertIn("任務完成狀態暫時查不到", t)
        self.assertNotIn("還差", t)  # 查不到不能說成「還沒完成」
        self.assertIn("帳務系統", "、".join(r["trace"].get("degraded") or []))

    def test_campaigns_down_still_compares(self):
        t, _ = self.ask("下週去東京，刷哪張卡最划算？", down={"campaigns": "斷線"})
        self.assertIn("幣倍卡較划算", t)
        self.assertIn("加碼要完成指定任務才算", t)
        self.assertIn("系統暫時查不到", t)

    def test_unreg_campaign_skips_paused(self):
        self.cfg["mock_customers"]["C001"]["frozen"] = ["B"]
        f = reco._funcs(self.cfg, connectors.MockBank(self.cfg, drill=False), "C001", self.cfg["settings"]["business"]["today"])
        self.assertIsNone(f["unreg_campaign"]("JP"))


if __name__ == "__main__":
    unittest.main()
