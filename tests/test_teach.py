"""答不出來時「直接教它聽懂」（使用者 2026-12-09：「答不出來後不知道要怎麼調整知識庫跟詞庫」）。

「商務艙刷什麼」不是缺內容，是換了說法：選一下「商務艙」＝機票與旅遊、「刷什麼」＝刷卡比較，在設定副本上試答，滿意再送詞庫變更單。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fp import diagnose, semantic, seed  # noqa: E402
from fp.store import Store  # noqa: E402


class TeachTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.s.reset(seed.CONFIG)
        self.cfg = self.s.snapshot()

    def test_view_lists_unknown_words_and_what_it_asks(self):
        v = diagnose.teach_view(self.cfg, "商務艙刷什麼")
        self.assertEqual(v["hits"], [])
        self.assertEqual([w["word"] for w in v["words"]], ["商務艙", "刷什麼"])
        self.assertEqual(v["words"][1]["suggest"][0]["id"], "BEST_CARD")
        self.assertTrue(any(c["id"] == "C_TRAVEL" for c in v["concepts"]))
        v = diagnose.teach_view(self.cfg, "我想問Netflix扣款用哪張卡回饋高")
        self.assertNotIn("INVEST", [s["id"] for w in v["words"] for s in w["suggest"]])  # 「netflix」不能因為含 etf 被建議成投資

    def test_try_shows_before_and_after_without_changing_settings(self):
        r = diagnose.teach_try(self.s, self.cfg, "商務艙刷什麼", "C001", [{"word": "商務艙", "concept": "C_TRAVEL"}, {"word": "刷什麼", "concept": "BEST_CARD"}])
        self.assertTrue(r["before"]["gap"])
        self.assertTrue(r["after"]["ok"])
        self.assertIn("旅遊消費", r["after"]["text"])
        self.assertTrue(r["changed"])
        self.assertNotIn("商務艙", self.s.snapshot()["glossary"]["C_TRAVEL"]["synonyms"])  # 只在副本上試
        self.assertFalse(self.s.q("SELECT 1 FROM conversations"))

    def test_try_tells_when_content_is_missing(self):
        r = diagnose.teach_try(self.s, self.cfg, "房租要怎麼付比較好", "C002", [{"word": "房租", "concept": "POINTS"}])
        self.assertTrue(r["after"]["gap"] or r["after"]["ok"])
        if r["after"]["gap"]:
            self.assertIn("缺的是內容", r["hint"])

    def test_plan_rejects_bad_words(self):
        with self.assertRaises(diagnose.TeachError):
            diagnose.teach_plan(self.cfg, [{"word": "刷", "concept": "BEST_CARD"}])
        with self.assertRaises(diagnose.TeachError):
            diagnose.teach_plan(self.cfg, [{"word": "外送", "concept": "C_SHOP"}])  # 已經是外送平台的說法
        with self.assertRaises(diagnose.TeachError):
            diagnose.teach_plan(self.cfg, [{"word": "商務艙", "concept": ""}])
        with self.assertRaises(diagnose.TeachError):
            diagnose.teach_plan(self.cfg, [{"word": "商務艙", "concept": "NOPE"}])

    def test_ai_proposes_and_verifies(self):
        r = diagnose.propose(self.s, self.cfg, "商務艙刷什麼", "C001")
        b = r["best"]
        self.assertEqual([(p["concept"], p["words"]) for p in b["plan"]], [("C_TRAVEL", ["商務艙"]), ("BEST_CARD", ["刷什麼"])])  # 商務艙：交易明細「航空商務艙」屬於旅遊
        self.assertEqual(b["confidence"], "高")
        self.assertIn("旅遊消費", b["after"]["text"])
        self.assertTrue(r["before"]["gap"])

    def test_ai_suggests_new_category_from_data(self):
        b = diagnose.propose(self.s, self.cfg, "健身房刷哪張", "C002")["best"]
        p = b["plan"][0]
        self.assertTrue(p["new"])
        self.assertEqual((p["new"]["name"], p["new"]["kind"], p["new"]["value"]), ("運動", "消費類別", "運動"))
        self.assertIn("健身房", p["new"]["synonyms"])
        self.assertIn("運動消費", b["after"]["text"])
        self.assertEqual(p["new"]["id"], diagnose.new_concept(self.cfg, "運動", [])["id"])  # 代號由類別名稱算出，每次都一樣

    def test_ai_keeps_the_smallest_plan_and_drafts_missing_content(self):
        b = diagnose.propose(self.s, self.cfg, "高爾夫球場刷哪張比較好", "C003")["best"]
        self.assertEqual([p["words"] for p in b["plan"]], [["高爾夫球場"]])  # 「比較好」教不教答案都一樣：不教
        r = diagnose.propose(self.s, self.cfg, "信用卡可以付房租嗎", "C002")
        self.assertIsNone(r["best"])
        self.assertTrue(r["content_gap"])
        self.assertEqual(r["draft"]["title"], "付房租")
        self.assertIn("（待補", r["draft"]["text"])  # AI 只擬骨架、不寫答案

    def test_ascii_words_match_whole_words_only(self):
        U = semantic.understand(self.cfg, "Netflix 扣款用哪張卡")
        self.assertNotIn("INVEST", U["ids"])
        self.assertIn("INVEST", semantic.understand(self.cfg, "ETF 可以買嗎")["ids"])
        self.assertIn("C_CVS", semantic.understand(self.cfg, "7-11刷哪張")["ids"])

    def test_airline_tickets_are_travel_spending(self):
        U = semantic.understand(self.cfg, "買機票刷哪張卡")
        self.assertEqual(U["category"], "旅遊")


if __name__ == "__main__":
    unittest.main()
