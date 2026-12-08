"""答不出來的問題：拆成六個環節告訴 PM 要補哪裡、要請業務確認什麼。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402
from fp import diagnose, learn, runtime  # noqa: E402


def state(d):
    return {x["key"]: x["state"] for x in d["steps"]}


class DiagnoseTest(unittest.TestCase):
    def setUp(self):
        self.s = server.make_store(":memory:", reset=True)
        self.cfg = self.s.snapshot()

    def test_personal_question_needs_data_not_just_a_note(self):
        d = diagnose.diagnose(self.cfg, "有道路救援嗎")
        self.assertEqual((d["kind"], d["topic"]), ("因人而異", "道路救援"))
        st = state(d)
        self.assertEqual([st[k] for k in ("sem", "product", "customer", "skill")], ["need"] * 4)
        self.assertIn("只寫知識筆記答不出來", d["summary"])
        self.assertTrue(any("哪個系統" in a for a in d["asks"]) and any("哪些卡有" in a for a in d["asks"]))

    def test_general_question_points_to_knowledge(self):
        d = diagnose.diagnose(self.cfg, "信用卡可以付房租嗎")
        self.assertEqual((d["kind"], d["topic"]), ("一般知識", "付房租"))
        st = state(d)
        self.assertEqual((st["note"], st["customer"], st["skill"]), ("need", "skip", "skip"))

    def test_named_card_attribute_needs_product_field(self):
        d = diagnose.diagnose(self.cfg, "幣倍卡有道路救援嗎")
        self.assertEqual(d["kind"], "一般知識")
        self.assertEqual(state(d)["product"], "need")

    def test_everything_in_place_for_airport_pickup(self):
        d = diagnose.diagnose(self.cfg, "我的卡有機場接送嗎")
        self.assertTrue(all(x["state"] in ("ok", "skip") for x in d["steps"]), d["steps"])
        self.assertEqual(d["asks"], [])

    def test_gap_suggestion_carries_diagnosis(self):
        import json
        n = learn.settings(self.s.snapshot())["min_count"]
        for q in ["信用卡可以付房租嗎", "信用卡能付房租嗎", "請問信用卡付房租可以嗎"] * n:
            runtime.turn(self.s, "C001", q, channel="cust")
        self.assertTrue(self.s.q("SELECT 1 FROM kb_gaps"))
        learn.run(self.s, use_model=False)
        ev = [json.loads(r["evidence"]) for r in self.s.q("SELECT evidence FROM suggestions WHERE kind='note'")]
        self.assertTrue(ev)
        self.assertEqual(ev[0]["diagnosis"]["kind"], "一般知識")
        self.assertIn("診斷", [t["step"] for t in ev[0]["trail"]])

    def test_answerable_and_test_suggestion(self):
        self.assertTrue(diagnose.answerable(self.cfg, "我的卡有機場接送嗎"))
        self.assertFalse(diagnose.answerable(self.cfg, "信用卡可以付房租嗎"))
        d = diagnose.diagnose(self.cfg, "我的卡有機場接送嗎")
        self.assertEqual((d["test"]["expect_skills"], d["answerable"], d["in_tests"]), (["pickup"], True, False))
        self.assertTrue(diagnose.diagnose(self.cfg, "有機場接送嗎")["in_tests"])  # 題庫 k26 已有

    def test_fixed_gaps_close_themselves(self):
        from fp.store import now
        self.s.x("INSERT INTO kb_gaps VALUES(?,?,?,?,?,?,?)", ("我的卡有機場接送嗎", "林先生", "cust", "", 3, now(), "待處理"))
        self.s.x("INSERT INTO kb_gaps VALUES(?,?,?,?,?,?,?)", ("信用卡可以付房租嗎", "林先生", "cust", "", 1, now(), "待處理"))
        learn.run(self.s, use_model=False)
        st = {r["question"]: r["status"] for r in self.s.q("SELECT question, status FROM kb_gaps")}
        self.assertEqual(st, {"我的卡有機場接送嗎": "已補充", "信用卡可以付房租嗎": "待處理"})


if __name__ == "__main__":
    unittest.main()
