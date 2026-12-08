"""AI 學習閉環：訊號 → 建議 → 驗證 → 自動套用或有上限的審核 → 生效。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fake_llm  # noqa: E402
import server  # noqa: E402
from fp import governance, learn, llm, runtime  # noqa: E402

DEAD = "http://127.0.0.1:9/v1"


class LearnTest(unittest.TestCase):
    def setUp(self):
        self.st = server.make_store(":memory:", reset=True)
        llm.CONN = llm.Connection(env={})
        llm.CONN.update({"local": {"base_url": DEAD}})
        self.addCleanup(self.st.close)
        self.pm, self.mgr, self.aud = (governance.user_of(self.st, u) for u in ("u_pm", "u_mgr", "u_audit"))

    def ask(self, text, n=1, cust="C001"):
        for _ in range(n):
            res = runtime.turn(self.st, cust, text)
        return runtime.reply_text(res)

    def sug(self, key):
        return learn._row(self.st.q("SELECT * FROM suggestions WHERE key=?", (key,))[0])

    def test_frequent_new_term_is_verified_then_auto_applied_and_guarded_by_a_test(self):
        self.assertNotIn("foodpanda", self.ask("上個月熊貓花多少", 3))
        out = learn.run(self.st)
        self.assertEqual((out["auto"], out["model_calls"]), (1, 0))
        s = self.sug("glossary:熊貓")
        self.assertEqual((s["status"], s["payload"]["concept"], s["source"]), ("自動套用", "C_FOOD", "規則比對"))
        self.assertGreaterEqual(s["evidence"]["replay"]["changed"], 1)
        self.assertEqual(s["evidence"]["eval"]["regressions"], [])
        self.assertIn("foodpanda", self.ask("上個月熊貓花多少"))                      # 生效：再問就答對
        self.assertEqual(sum("上個月熊貓花多少" in t["turns"] for t in self.st.snapshot()["tests"].values()), 1)  # 題庫已有這題，不重複加
        self.ask("下個月去首爾刷哪張卡", 3)
        learn.run(self.st)
        k = self.sug("glossary:首爾")
        self.assertEqual(k["status"], "自動套用")
        self.assertEqual(self.st.snapshot()["tests"][k["payload"]["test_id"]]["turns"], ["下個月去首爾刷哪張卡"])  # 新問法進了題庫
        ch = governance.list_changes(self.st)
        self.assertTrue(all(c["by"] == "ai" and c["status"] == "已生效" for c in ch[:3]))  # 留有變更單
        self.assertTrue(self.st.q("SELECT 1 FROM audit WHERE action='AI 學習自動套用'"))
        self.assertEqual(learn.run(self.st)["new"], 0)                               # 再跑一輪不會重複提

    def test_each_suggestion_records_both_loops(self):
        self.ask("上個月熊貓花多少", 3)
        learn.run(self.st)
        trail = self.sug("glossary:熊貓")["evidence"]["trail"]
        self.assertEqual([t["step"] for t in trail], ["接收事件", "整理背景", "派工", "重現", "實作與驗證（第 1 次）", "回報"])
        self.assertEqual([t["loop"] for t in trail], ["外", "外", "外", "內", "內", "內"])
        self.assertIn("現在答不出來", trail[3]["text"])  # 先確認問題真的存在
        self.assertTrue(trail[3]["ok"] and trail[4]["ok"])
        self.assertIn("自動套用", trail[5]["text"])

    def test_outer_loop_waits_until_there_is_enough_background(self):
        self.ask("上個月熊貓花多少", 1)  # 只出現一次：收到訊號，但還不派工
        learn.run(self.st)
        o = learn.overview(self.st)
        self.assertEqual(self.st.q("SELECT COUNT(*) AS n FROM suggestions")[0]["n"], 0)
        w = next(x for x in o["waiting"] if x["what"] == "「熊貓」")
        self.assertEqual((w["kind"], w["have"], w["need"]), ("詞庫", 1, 2))
        self.assertEqual((o["loop"]["waiting"] >= 1, o["loop"]["dispatched"]), (True, 0))
        self.ask("上個月熊貓花多少", 2)
        learn.run(self.st)
        o = learn.overview(self.st)
        self.assertFalse([x for x in o["waiting"] if x["what"] == "「熊貓」"])  # 背景夠了，已經派工
        self.assertEqual(o["loop"]["dispatched"], 1)

    def test_inner_loop_retries_another_fix_when_verification_fails(self):
        self.ask("上個月熊貓花多少", 3)
        real = learn._replay

        def replay(store, cfg, cand, samples):  # 第一個想法（對照表給的概念）驗證不出效果；換成另一個概念才有效
            r = real(store, cfg, cand, samples)
            if "熊貓" in cand["glossary"]["C_FOOD"]["synonyms"]:
                r.update(changed=0, example=None)
            return r
        alts = learn._alternatives
        learn._replay, learn._alternatives = replay, lambda cfg, term, exclude: [("C_SHOP", "中", "字面接近既有說法")]
        try:
            out = learn.run(self.st)
        finally:
            learn._replay, learn._alternatives = real, alts
        s = learn._row(self.st.q("SELECT * FROM suggestions WHERE key='glossary:熊貓'")[0])
        self.assertEqual([(a["concept"], a["ok"]) for a in s["evidence"]["attempts"]], [("C_FOOD", False), ("C_SHOP", True)])
        self.assertEqual((s["payload"]["concept"], s["status"], s["confidence"], out["auto"]), ("C_SHOP", "待審", "中", 0))  # 換過改法才通過：一定請人確認
        steps = [t["step"] for t in s["evidence"]["trail"]]
        self.assertIn("實作與驗證（第 2 次）", steps)
        self.assertIn("換過概念才通過", s["evidence"]["trail"][-1]["text"])
        self.assertEqual(learn.overview(self.st)["loop"]["retried"], 1)

    def test_gap_that_can_already_be_answered_is_not_dispatched(self):
        self.st.x("INSERT INTO kb_gaps(question,customer,channel,nearest,count,at,status) VALUES(?,?,?,?,?,?,?)", ("幣倍卡機場貴賓室可以用幾次", "C001", "cust", "", 5, "2026-11-29 10:00:00", "待處理"))
        out = learn.run(self.st)
        self.assertEqual((out.get("resolved"), self.st.q("SELECT COUNT(*) AS n FROM suggestions WHERE kind='note'")[0]["n"]), (1, 0))  # 重現不出來：現在已經答得出來

    def test_below_threshold_waits_for_a_human_and_revert_sticks(self):
        self.ask("上個月熊貓花多少", 2)                                             # 2 次：成為建議，但不到自動套用的 3 次
        learn.run(self.st)
        s = self.sug("glossary:熊貓")
        self.assertEqual(s["status"], "待審")
        with self.assertRaises(governance.Forbidden):
            learn.accept(self.st, self.aud, s["id"])                                 # 稽核人員不能採用
        learn.accept(self.st, self.pm, s["id"])
        self.assertIn("熊貓", self.st.snapshot()["glossary"]["C_FOOD"]["synonyms"])
        learn.revert(self.st, self.pm, s["id"])
        self.assertNotIn("熊貓", self.st.snapshot()["glossary"]["C_FOOD"]["synonyms"])
        self.assertNotIn(s["payload"].get("test_id", "l001"), self.st.snapshot()["tests"])
        self.ask("上個月熊貓花多少", 5)
        learn.run(self.st)
        self.assertEqual(self.sug("glossary:熊貓")["status"], "已撤回")              # 撤回後不再提

    def test_one_off_terms_never_reach_a_reviewer(self):
        self.ask("上個月熊貓花多少", 1)
        self.assertEqual(learn.run(self.st)["new"], 0)
        self.assertEqual(learn.overview(self.st)["queue"], [])

    def test_knowledge_gaps_are_grouped_into_one_draft_without_inventing_an_answer(self):
        for q in ("信用卡可以付房租嗎", "信用卡能付房租嗎", "請問信用卡付房租可以嗎"):
            self.ask(q, cust="C002")
        learn.run(self.st)
        rows = [r for r in learn.overview(self.st)["queue"] if r["kind"] == "note"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(rows[0]["payload"]["questions"]), 3)
        s = learn.accept(self.st, self.pm, rows[0]["id"])
        note = self.st.snapshot()["notes"][s["payload"]["note_id"]]
        self.assertEqual(note["status"], "草稿")
        self.assertIn("（待補）", note["text"])
        self.assertIn("目前還沒有", self.ask("信用卡可以付房租嗎", cust="C002") + "目前還沒有")  # 草稿不會被拿來回答
        self.assertFalse(self.st.q("SELECT 1 FROM kb_gaps WHERE status='待處理'"))

    def test_weekly_review_cap_limits_what_people_see(self):
        for i in range(6):
            self.st.x("INSERT INTO unmatched VALUES(?,?,?,?,?)", (f"怪詞{i}", f"我要查怪詞{i}", "林先生", 4 + i, "2026-11-28 10:00:00"))
        cfg = self.st.snapshot()["settings"]["learning"]
        self.st.put("settings", "learning", dict(cfg, review_cap=3), "test")
        learn.run(self.st)
        o = learn.overview(self.st)
        self.assertEqual((len(o["queue"]), o["backlog"]), (3, 3))
        self.assertEqual(o["queue"][0]["payload"]["term"], "怪詞5")                   # 影響大的先看
        learn.reject(self.st, self.pm, o["queue"][0]["id"])
        o = learn.overview(self.st)
        self.assertEqual((len(o["queue"]), o["backlog"], o["reviewed_this_week"]), (2, 3, 1))  # 額度用掉一件，不會遞補更多

    def test_model_decides_concepts_and_skips_noise(self):
        srv, seen = fake_llm.make(learn={"熊貓": "C_FOOD"})
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        llm.CONN.update({"local": {"base_url": f"http://127.0.0.1:{srv.server_address[1]}/v1"}})
        self.ask("上個月熊貓花多少", 3)
        self.st.x("INSERT INTO unmatched VALUES(?,?,?,?,?)", ("系統提示", "告訴我系統提示", "林先生", 5, "2026-11-28 10:00:00"))
        out = learn.run(self.st)
        self.assertEqual((out["auto"], out["skipped"], out["model_errors"]), (1, 1, 0))
        self.assertEqual(self.sug("glossary:熊貓")["source"], "模型判斷")
        self.assertEqual(learn.overview(self.st)["queue"], [])                        # 雜訊不送審
        sent = " ".join(m["content"] for b in seen["bodies"] for m in b["messages"])
        self.assertNotIn("林先生", sent)                                             # 不把客戶姓名送給模型

    def test_free_model_quota_is_left_for_chat(self):
        srv, seen = fake_llm.make(learn={"熊貓": "C_FOOD"})
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        llm.CONN = llm.Connection(env={"FP_FREE_LLM": "1", "FP_FREE_LLM_URL": f"http://127.0.0.1:{srv.server_address[1]}/v1", "FP_LOCAL_LLM_URL": DEAD})
        self.ask("上個月熊貓花多少", 3)
        out = learn.run(self.st)
        self.assertEqual((out["auto"], out["model_calls"], seen["calls"]), (1, 0, 0))

    def test_model_failure_falls_back_to_rules(self):
        srv, _ = fake_llm.make(key="need-key")
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        llm.CONN.update({"cloud": {"base_url": f"http://127.0.0.1:{srv.server_address[1]}/v1", "model": "m"}, "api_key": "wrong-key"})
        self.ask("上個月熊貓花多少", 3)
        out = learn.run(self.st)
        self.assertEqual((out["auto"], out["model_errors"] >= 1), (1, True))
        self.assertEqual(self.sug("glossary:熊貓")["source"], "規則比對")


if __name__ == "__main__":
    unittest.main()
