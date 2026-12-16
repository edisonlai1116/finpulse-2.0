"""「有什麼優惠」泛問與「您也可以問」（ROADMAP 00-0：示範時最常被問的一句不能答成某家酒店的蛋糕）。

- 泛問（沒有別的對象）才由活動查詢接；點名店家、卡片、通路、地區、分期、辦卡的照原本的情境。
- 情境回覆的 ask 項目＝「您也可以問」：點了就當客戶的話送出，每一句都要答得出來。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fp import apigw, connectors, governance, runtime, seed  # noqa: E402
from fp.store import Store  # noqa: E402


class PromoAnyTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.s.reset(seed.CONFIG)
        connectors.DRILL.clear()

    def ask(self, cid, *qs, channel="cust"):
        sess, r = {}, None
        for q in qs:
            r = runtime.turn(self.s, cid, q, channel=channel, log=False, session=sess)
        return r["meta"]["skills"], runtime.reply_text(r), r

    def test_bare_promo_goes_to_campaigns(self):
        for cid, q in [("C001", "有什麼優惠"), ("C002", "刷卡有什麼優惠"), ("C003", "信用卡有什麼優惠"), ("C001", "你們現在有什麼優惠嗎"),
                       ("C002", "永豐信用卡最近有哪些活動"), ("C001", "我的卡有什麼優惠？"), ("C002", "最近有啥優惠"), ("C001", "年底有什麼優惠")]:
            sk, t, _ = self.ask(cid, q)
            self.assertEqual(sk, ["campaign"], q)
            self.assertNotIn("歐華", t, q)
            self.assertNotIn("Debit", t, q)
        _, t, _ = self.ask("C002", "刷卡有什麼優惠")
        self.assertIn("其他卡片目前進行中的活動", t)  # 手上的卡沒有活動：列出別張卡的（客戶主動問的）

    def test_named_subject_keeps_its_own_answer(self):
        cases = {("C001", "歐華酒店有什麼優惠"): ["kb"], ("C001", "生日有什麼優惠"): ["kb"], ("C001", "幣倍卡有什麼優惠"): ["kb"],
                 ("C001", "日本有什麼優惠"): ["overseas"], ("C001", "餐廳有什麼優惠"): ["domestic"], ("C003", "網購有什麼優惠"): ["domestic"],
                 ("C001", "Apple Pay 有什麼優惠"): ["pay_promo"], ("C001", "分期有什麼優惠"): ["install"], ("C002", "辦卡有什麼優惠"): ["reco"],
                 ("C001", "大戶有什麼優惠"): ["tier"]}
        for (cid, q), want in cases.items():
            sk, _, _ = self.ask(cid, q)
            self.assertEqual(sk, want, q)

    def test_more_phrasings(self):
        for cid, q in [("C001", "優惠"), ("C002", "有優惠嗎"), ("C003", "最新優惠"), ("C001", "有什麼優會"), ("C001", "有甚麼優恵"),
                       ("C002", "有咩優惠"), ("C002", "我想知道優惠"), ("C002", "給我看優惠")]:
            sk, _, _ = self.ask(cid, q)
            self.assertEqual(sk, ["campaign"], q)
        for cid, q, want in [("C001", "日本刷卡有優惠嗎", "overseas"), ("C002", "網購有沒有優惠", "domestic"), ("C001", "幣倍卡有優惠嗎", "kb")]:
            sk, _, _ = self.ask(cid, q)
            self.assertEqual(sk, [want], q)

    def test_follow_ups_answer_just_that(self):
        sk, t, _ = self.ask("C001", "有什麼優惠", "到什麼時候")
        self.assertEqual(sk, ["campaign"])
        self.assertIn("活動到 12/31", t)
        self.assertNotIn("您的任務進度", t)
        sk, t, _ = self.ask("C001", "有什麼優惠", "那要怎麼登錄")
        self.assertIn("您的任務進度", t)
        self.assertNotIn("最高 6%", t)  # 不再整段重複
        _, t, _ = self.ask("C003", "有什麼優惠", "怎麼完成任務")
        self.assertIn("已完成", t)
        sk, t, r = self.ask("C002", "有什麼優惠", "那幣倍卡呢")
        self.assertEqual(sk, ["campaign"])
        self.assertIn("您目前沒有幣倍卡", t)
        self.assertNotIn("第一條", t)  # 不接官網條文碎片
        self.assertIn("看全部信用卡", r["reply"]["actions"])
        sk, t, _ = self.ask("C002", "幣倍卡有什麼活動")  # 直接問沒持有的卡：照舊由知識庫（題庫 k16）
        self.assertEqual(sk, ["kb"])

    def test_bad_bare_trigger_rejected(self):
        cfg = self.s.snapshot()
        body = dict(cfg["skills"]["campaign"], bare_triggers=["RECO"])
        with self.assertRaises(governance.Invalid):
            governance.validate(cfg, "skills", body)


class SuggestTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.s.reset(seed.CONFIG)
        connectors.DRILL.clear()

    def test_every_suggestion_is_answerable(self):
        """設定裡每一句「您也可以問」，三位示範客戶問了都要答得出來（不是知識缺口、不是範圍外）。"""
        cfg = self.s.snapshot()
        asks = {it["ask"] for sk in cfg["skills"].values() for it in sk.get("reply", []) if it.get("ask") and "{" not in it["ask"]}
        self.assertGreaterEqual(len(asks), 5)
        for q in sorted(asks):
            for cid in ("C001", "C002", "C003"):
                r = runtime.turn(self.s, cid, q, channel="cust", log=False, session={})
                t = runtime.reply_text(r)
                self.assertTrue(r["meta"].get("ok"), f"{cid}「{q}」答不出來：{t[:80]}")
                self.assertNotIn("沒有把握答對", t, q)
                self.assertFalse(r["meta"].get("out_of_scope"), q)

    def test_reply_and_v1_carry_suggestions(self):
        r = runtime.turn(self.s, "C001", "有什麼優惠", channel="cust", log=False, session={})
        self.assertEqual(r["reply"]["asks"], ["怎麼完成任務？", "我的卡有什麼權益？", "出國刷哪張最划算？"])  # 林先生任務還沒完成：先給「怎麼完成任務」
        pub = apigw.public_reply(dict(r, conv_id=1, session_id="s"), {"disclosure": "AI"})
        self.assertEqual(pub["suggestions"], r["reply"]["asks"])
        props = apigw.openapi("0", {})["components"]["schemas"]["ChatResponse"]["properties"]
        self.assertIn("suggestions", props)

    def test_no_suggestions_when_high_risk_or_handoff(self):
        r = runtime.turn(self.s, "C003", "這筆不是我刷的", channel="cust", log=False, session={})
        self.assertEqual(r["reply"]["asks"], [])
        r = runtime.turn(self.s, "C001", "轉真人", channel="cust", log=False, session={})
        self.assertEqual(r["reply"]["asks"], [])

    def test_submit_rejects_unanswerable_suggestion(self):
        cfg = self.s.snapshot()
        good = dict(cfg["skills"]["campaign"], reply=cfg["skills"]["campaign"]["reply"] + [{"ask": "點數可以換什麼？"}])
        governance.precheck(cfg, "skills", "campaign", good, store=self.s)  # 答得出來：可以送
        for q in ("信用卡可以付房租嗎？", "今天天氣如何", "謝謝"):  # 知識缺口、範圍外、寒暄都不算答得出來
            bad = dict(cfg["skills"]["campaign"], reply=cfg["skills"]["campaign"]["reply"] + [{"ask": q}])
            with self.assertRaises(governance.Invalid) as e:
                governance.precheck(cfg, "skills", "campaign", bad, store=self.s)
            self.assertIn(q, str(e.exception))

    def test_click_suggestion_continues(self):
        sess = {}
        runtime.turn(self.s, "C002", "我的卡有什麼權益", channel="cust", log=False, session=sess)
        r = runtime.turn(self.s, "C002", "機場停車怎麼用？", channel="cust", log=False, session=sess)
        self.assertTrue(r["meta"].get("ok"))
        self.assertIn("停車", runtime.reply_text(r))


if __name__ == "__main__":
    unittest.main()
