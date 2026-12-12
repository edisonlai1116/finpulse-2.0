"""影子試跑（fp/shadow.py）：新 Agent 在真實問題上並行跑、不給客戶看，和現行回答並排比。"""
import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fp import connectors, governance, retention, runtime, seed, shadow  # noqa: E402
from fp.store import Store  # noqa: E402


class ShadowTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.s.reset(seed.CONFIG)
        connectors.DRILL.clear()
        shadow.wait()

    def ask(self, q, sid="s1", cid="C001", **kw):
        r = runtime.turn(self.s, cid, q, channel="cust", session_id=sid, **kw)
        shadow.wait()
        return r

    def test_live_answer_unchanged_and_shadow_recorded(self):
        """客戶看到的是現行回答（外匯 Agent 不接）；背景試答只記比較，不多一則對話、不記推薦曝光。"""
        self.assertEqual(self.s.snapshot()["agents"]["fx"]["status"], shadow.STATUS)
        n_conv = self.s.q("SELECT COUNT(*) n FROM conversations")[0]["n"]
        r = self.ask("可以換日圓嗎")
        self.assertEqual(r["meta"]["skills"], ["fx_redirect"])  # 現行：帶去換匯頁
        self.assertEqual(self.s.q("SELECT COUNT(*) n FROM conversations")[0]["n"], n_conv + 1)  # 影子版本不寫對話
        rows = self.s.q("SELECT * FROM shadow_runs")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["agent"], rows[0]["conv_id"]), ("fx", r["conv_id"]))
        self.assertIn("牌告參考匯率", rows[0]["sh_reply"])
        self.assertIn("fx_rate", rows[0]["sh_skills"])
        self.assertNotIn("牌告參考匯率", runtime.reply_text(r))

    def test_only_when_shadow_agent_used(self):
        self.ask("這期卡費多少？")
        self.assertEqual(self.s.q("SELECT COUNT(*) n FROM shadow_runs")[0]["n"], 0)  # 影子 Agent 沒接手：答案一樣，不用比

    def test_follow_up_uses_same_session_start(self):
        """影子版本從同一句話之前的對話狀態跑：接著問「美金匯率多少」「那歐元呢」要答對幣別（影子試跑抓到的問題，0.27.79 修）。"""
        for q in ("可以換日圓嗎", "美金匯率多少", "那歐元呢"):
            self.ask(q)
        replies = [r["sh_reply"] for r in self.s.q("SELECT sh_reply FROM shadow_runs ORDER BY id")]
        self.assertEqual(len(replies), 3)
        self.assertIn("日圓", replies[0])
        self.assertIn("美元", replies[1])
        self.assertIn("歐元", replies[2])

    def test_not_for_copies_or_unlogged(self):
        cfg = self.s.snapshot()
        runtime.turn(self.s, "C001", "可以換日圓嗎", cfg=cfg)  # 評測、紅隊、學習驗證：傳入設定副本，不跑影子
        runtime.turn(self.s, "C001", "可以換日圓嗎", log=False)
        shadow.wait()
        self.assertEqual(self.s.q("SELECT COUNT(*) n FROM shadow_runs")[0]["n"], 0)

    def test_simulated_marked(self):
        self.ask("可以換日圓嗎", simulated=True)
        sm = shadow.summary(self.s, "fx")
        self.assertEqual((sm["n"], sm["sim"], sm["enough"]), (1, 1, False))

    def test_summary_and_verdict(self):
        for q in ("可以換日圓嗎", "美金匯率多少"):
            self.ask(q)
        sm = shadow.summary(self.s, "fx")
        self.assertEqual((sm["n"], sm["live_ok"], sm["sh_ok"]), (2, 100, 100))
        self.assertTrue(sm["recent"][0]["q"] and sm["recent"][0]["live_text"])
        rid = sm["recent"][0]["id"]
        shadow.verdict(self.s, rid, "better", "李分析師")
        self.assertEqual(shadow.summary(self.s, "fx")["verdicts"]["better"], 1)
        with self.assertRaises(ValueError):
            shadow.verdict(self.s, rid, "很好", "x")
        with self.assertRaises(KeyError):
            shadow.verdict(self.s, 99999, "same", "x")

    def test_status_validation(self):
        cfg = self.s.snapshot()
        governance.validate(cfg, "agents", dict(cfg["agents"]["fx"], status="影子試跑"))
        with self.assertRaises(governance.Invalid):  # 影子試跑也真的會跑：情境用到的工具要先授權
            governance.validate(cfg, "agents", dict(cfg["agents"]["fx"], status="影子試跑", tools=[]))
        with self.assertRaises(governance.Invalid):
            governance.validate(cfg, "agents", dict(cfg["agents"]["fx"], status="試試看"))

    def test_after_promote_no_more_shadow(self):
        cfg = copy.deepcopy(self.s.snapshot())
        self.s.put("agents", "fx", dict(cfg["agents"]["fx"], status="已上架"), "test")
        r = self.ask("可以換日圓嗎")
        self.assertEqual(r["meta"]["skills"], ["fx_rate"])
        self.assertEqual(self.s.q("SELECT COUNT(*) n FROM shadow_runs")[0]["n"], 0)

    def test_fx_answers_after_promote(self):
        """外匯 Agent 上架後：「韓元現在多少」報韓元、「換 10 萬日圓要多少台幣」試算台幣（不當成刷卡金額）、「人民幣呢」照實說查得到哪些（獨立審查 0.27.79）。"""
        cfg = shadow.shadow_cfg(self.s.snapshot())
        ss = {}
        got = {}
        for q in ("可以換日圓嗎", "韓元現在多少", "換 10 萬日圓要多少台幣", "人民幣呢"):
            r = runtime.turn(self.s, "C001", q, cfg=cfg, log=False, session=ss)
            got[q] = (r["meta"]["skills"], runtime.reply_text(r))
        self.assertIn("1 韓元約兌新台幣", got["韓元現在多少"][1])
        self.assertEqual(got["換 10 萬日圓要多少台幣"][0], ["fx_rate"])
        self.assertIn("100,000 日圓約新台幣 21,350 元", got["換 10 萬日圓要多少台幣"][1])
        self.assertNotIn("臨時調額", got["換 10 萬日圓要多少台幣"][1])
        self.assertIn("查得到日圓、韓元、美元、歐元", got["人民幣呢"][1])
        self.assertIn("依官網公告", got["人民幣呢"][1])
        r = runtime.turn(self.s, "C001", "日本刷卡回饋多少", cfg=cfg, log=False, session={})
        self.assertNotEqual(r["meta"]["skills"], ["fx_rate"])  # 講刷卡就不是換匯

    def test_preview_counts_as_simulated(self):
        self.ask("可以換日圓嗎", shadow_sim=True)  # 後台同仁在對話體驗預覽
        self.assertEqual(shadow.summary(self.s, "fx")["sim"], 1)

    def test_retention_clears_reply_with_conversation(self):
        r = self.ask("可以換日圓嗎")
        with self.s.lock:
            retention._apply(self.s, "conv_content", "conversations", [r["conv_id"]])
            self.s.db.commit()
        row = self.s.q("SELECT sh_reply, conv_id FROM shadow_runs")[0]
        self.assertEqual((row["sh_reply"], row["conv_id"]), (retention.DEID_TEXT, None))
        self.assertIn("shadow", [k[0] for k in retention.RULES])


if __name__ == "__main__":
    unittest.main()
