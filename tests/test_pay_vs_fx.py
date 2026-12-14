"""出國刷卡還是先換外幣划算（ROADMAP 00-0 理財 Agent 剩項）：同一筆錢，刷卡＝現在拿得到的回饋減國外交易手續費，
換匯＝牌告買賣匯差、沒有回饋；外幣金額不能當成刷卡的台幣金額（「順便換 3 萬日圓」）。"""
import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fp import connectors, runtime, seed, tools  # noqa: E402
from fp.store import Store  # noqa: E402


class PayVsFxTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.s.reset(seed.CONFIG)
        connectors.DRILL.clear()

    def ask(self, cid, *qs, cfg=None, bank=None):
        sess, r = {}, None
        for q in qs:
            r = runtime.turn(self.s, cid, q, channel="cust", log=False, session=sess, cfg=cfg, bank=bank)
        return r["meta"]["skills"], runtime.reply_text(r), r

    def test_card_wins_with_numbers(self):
        sk, t, r = self.ask("C001", "去日本刷卡還是換日圓划算")
        self.assertEqual(sk, ["pay_vs_fx"])  # 不再同時出換匯導流與刷哪張
        self.assertIn("以在日本消費 NT$10,000 為例", t)
        self.assertIn("回饋約 NT$200（2%），國外交易手續費約 NT$150（以 1.5% 計），淨回饋約 NT$50", t)
        self.assertIn("多付約 NT$143（約 1.43%", t)
        self.assertIn("刷幣倍卡比較划算", t)
        self.assertIn("NT$193", t)
        self.assertIn("淨回饋可到約 NT$450", t)  # 活動完成任務後
        self.assertIn("不預測匯率", t)
        srcs = {a["source"] for a in r["trace"]["data_access"]} if "data_access" in r["trace"] else None
        if srcs is not None:
            self.assertIn("匯率系統（模擬）", srcs)

    def test_fx_wins_when_reward_below_fee(self):
        cfg = copy.deepcopy(self.s.snapshot())
        for p in cfg["products"].values():
            p["overseas"] = 1
        for k in cfg["campaigns"].values():
            k["status"] = "已下架"
        sk, t, _ = self.ask("C002", "刷卡還是換美金划算", cfg=cfg)
        self.assertEqual(sk, ["pay_vs_fx"])
        self.assertIn("淨多付約 NT$50", t)
        self.assertIn("先換美元比較划算", t)
        self.assertIn("刷卡的回饋沒有高過國外交易手續費", t)

    def test_campaign_capped_and_limit_short(self):
        sk, t, _ = self.ask("C001", "日本要刷 5 萬，刷卡還是換日圓划算")
        self.assertIn("以您預計的 NT$50,000 計", t)
        self.assertIn("NT$1,050", t)  # 加碼 4% 算到每期上限 NT$800：2,000＋800 − 750
        self.assertIn("刷DAWHO 卡比較划算", t)  # 淨回饋一樣：推額度刷得下的那張（幣倍卡只剩 3.2 萬）
        self.assertNotIn("不夠刷這一筆", t)
        sk, t, _ = self.ask("C002", "日本要刷 5 萬，刷卡還是換日圓划算")
        self.assertIn("不夠刷這一筆", t)
        self.assertNotIn("改刷其他卡", t)  # 只有一張卡

    def test_cash_question_no_fx_verdict(self):
        cfg = copy.deepcopy(self.s.snapshot())
        for p in cfg["products"].values():
            p["overseas"] = 1
        for k in cfg["campaigns"].values():
            k["status"] = "已下架"
        sk, t, _ = self.ask("C002", "帶美金現金去美國好還是刷卡好", cfg=cfg)
        self.assertEqual(sk, ["pay_vs_fx"])
        self.assertNotIn("比較划算", t)  # 即期匯差不能代表現鈔成本
        self.assertIn("現鈔牌告", t)

    def test_spoken_amounts(self):
        self.assertEqual(tools.cn_amount("3萬5"), 35000)
        self.assertEqual(tools.cn_amount("一萬五"), 15000)
        self.assertEqual(tools.cn_amount("2萬5千"), 25000)
        from fp import semantic
        cfg = self.s.snapshot()
        self.assertEqual(semantic.understand(cfg, "大概 2萬5")["amount"], 25000)
        self.assertEqual(semantic.understand(cfg, "日本要刷 30,000")["amount"], 30000)

    def test_followups(self):
        sk, t, _ = self.ask("C001", "去日本刷卡還是換日圓划算", "如果是 8 萬呢")
        self.assertEqual(sk, ["pay_vs_fx"])
        self.assertIn("NT$80,000", t)
        sk, t, _ = self.ask("C001", "去日本刷卡還是換日圓划算", "那歐元呢")
        self.assertEqual(sk, ["pay_vs_fx"])
        self.assertIn("先換歐元", t)
        self.assertIn("歐洲", t)

    def test_amount_carried_from_limit_followup(self):
        sk, t, _ = self.ask("C001", "下週去東京，刷哪張卡最划算？額度夠嗎？", "大概 5 萬", "那刷卡還是換日圓划算？")
        self.assertEqual(sk, ["pay_vs_fx"])
        self.assertIn("NT$50,000", t)

    def test_region_followup_keeps_comparison(self):
        sk, t, _ = self.ask("C001", "去日本刷卡還是換日圓划算", "那韓國呢")
        self.assertEqual(sk, ["pay_vs_fx"])
        self.assertIn("先換韓元", t)

    def test_missing_buy_rate_still_answers(self):
        cfg = copy.deepcopy(self.s.snapshot())
        cfg["settings"]["business"]["fx"]["JPY"].pop("buy")
        sk, t, _ = self.ask("C001", "去日本刷卡還是換日圓划算", cfg=cfg)
        self.assertEqual(sk, ["pay_vs_fx"])
        self.assertIn("依官網公告", t)
        self.assertIn("刷幣倍卡比較划算", t)  # 刷卡淨回饋是正的，換匯匯差一定 ≥ 0：刷卡一定比較省

    def test_campaign_system_down(self):
        bank = connectors.MockBank(self.s.snapshot(), down={"campaigns": "down"})  # 只讓這個連接器斷線，不動全站演練
        sk, t, _ = self.ask("C001", "去日本刷卡還是換日圓划算", bank=bank)
        self.assertEqual(sk, ["pay_vs_fx"])
        self.assertIn("暫時查不到", t)
        self.assertIn("刷幣倍卡比較划算", t)

    def test_not_triggered_when_not_overseas_fx(self):
        for q in ("刷卡還是用 LINE Pay 划算", "全聯付現還是刷卡划算", "刷卡還是換點數划算", "我想換卡，刷卡還是換一張新卡", "刷卡還是買外幣基金好"):
            sk, t, _ = self.ask("C001", q)
            self.assertNotIn("pay_vs_fx", sk, q)

    def test_foreign_amount_not_twd(self):
        cfg = self.s.snapshot()
        self.assertEqual(tools.foreign_spend(cfg, "在日本刷 3 萬日圓")[0], "spend")
        self.assertEqual(tools.foreign_spend(cfg, "日本刷哪張卡，順便換 3 萬日圓"), ("exchange", 6405))
        self.assertEqual(tools.foreign_spend(cfg, "日本刷哪張卡"), (None, 0))
        sk, t, _ = self.ask("C001", "日本刷哪張卡，順便換 3 萬日圓")
        self.assertIn("overseas", sk)
        self.assertIn("fx_redirect", sk)  # 換匯那一半也要答
        self.assertNotIn("NT$30,000", t)
        sk, t, _ = self.ask("C001", "在日本刷 3 萬日圓額度夠嗎")
        self.assertIn("NT$6,405", t)


if __name__ == "__main__":
    unittest.main()
