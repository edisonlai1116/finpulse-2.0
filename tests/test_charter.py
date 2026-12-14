"""每個 Agent 的需求與驗收卡＋上線簽核（fp/charter.py）。"""
import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fp import charter, connectors, evals, governance, integrity, runtime, seed, shadow  # noqa: E402
from fp.store import Store  # noqa: E402


class CharterTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.s.reset(seed.CONFIG)
        connectors.DRILL.clear()
        shadow.wait()

    def test_every_seed_agent_has_card_and_critical_tests_pass(self):
        """種子的四個 Agent 都有需求與驗收卡；關鍵錯誤題全部通過；讀寫權限由授權工具自動算。"""
        cfg = self.s.snapshot()
        for aid in cfg["agents"]:
            v = charter.view(self.s, cfg, aid)
            self.assertTrue(v["problem"], aid)
            crit = next(c for c in v["checks"] if c["id"] == "critical")
            self.assertEqual(crit["state"], "達標", (aid, crit))
            ev = next(c for c in v["checks"] if c["id"] == "eval_pass")
            self.assertEqual(ev["state"], "達標", (aid, ev))
        cc = charter.view(self.s, cfg, "credit_card")
        self.assertIn("暫停卡片交易（代客戶辦理）", cc["access"]["write"])
        self.assertTrue(any("轉真人" in h["text"] and h["auto"] for h in cc["human"]))
        self.assertEqual(charter.view(self.s, cfg, "market")["access"]["write"], [])

    def test_shadow_agent_not_ready_without_real_evidence(self):
        """外匯 Agent 影子試跑：驗收題目照「上架後」的設定跑而且通過，但沒有實際問題與評比 → 證據還不夠，不能說可以上線。"""
        cfg = self.s.snapshot()
        v = charter.view(self.s, cfg, "fx")
        self.assertEqual(v["phase"], "上線前驗收")
        self.assertEqual(v["tests"]["n"], 18)  # f01–f18
        self.assertEqual(v["decision"]["state"], "證據還不夠")
        self.assertIn("上線簽核【證據還不夠】外匯 Agent", v["signoff"])

    def test_simulated_shadow_runs_are_demo_only(self):
        """示範流量讓影子試跑有數字，但只能標「僅示範」，不能當上線證據。"""
        for q in ("可以換日圓嗎", "美金匯率多少"):
            runtime.turn(self.s, "C001", q, channel="cust", session_id="d1", simulated=True)
        shadow.wait()
        for r in self.s.q("SELECT id FROM shadow_runs"):
            shadow.verdict(self.s, r["id"], "better", "李分析師")
        v = charter.view(self.s, self.s.snapshot(), "fx")
        by = {c["id"]: c for c in v["checks"]}
        self.assertEqual(by["answer_rate"]["state"], "僅示範")
        self.assertEqual(by["shadow_ok"]["state"], "僅示範")
        self.assertEqual(by["answer_rate"]["shown"], 100.0)
        self.assertIsNone(by["answer_rate"]["value"])  # 不到門檻不放數字，只灰字標含示範的
        self.assertNotEqual(v["decision"]["state"], "符合驗收標準，可以上線")

    def test_ready_with_enough_real_evidence(self):
        """實際問題夠多、評比夠多、每項達標 → 可以上線；有一項未達標 → 還不能上線。"""
        cfg = copy.deepcopy(self.s.snapshot())
        cfg["agents"]["fx"]["charter"]["accept"]["min_n"] = 2
        self.s.put("agents", "fx", cfg["agents"]["fx"], "test")
        for i, q in enumerate(("可以換日圓嗎", "美金匯率多少", "那歐元呢")):
            runtime.turn(self.s, "C001", q, channel="cust", session_id="r1")
        shadow.wait()
        ids = [r["id"] for r in self.s.q("SELECT id FROM shadow_runs")]
        self.assertEqual(len(ids), 3)
        old = charter.MIN_JUDGED
        charter.MIN_JUDGED = 3
        try:
            for i in ids:
                shadow.verdict(self.s, i, "better", "李分析師")
            v = charter.view(self.s, self.s.snapshot(), "fx")
            self.assertEqual(v["decision"]["state"], "符合驗收標準，可以上線", v["checks"])
            shadow.verdict(self.s, ids[0], "worse", "李分析師")
            shadow.verdict(self.s, ids[1], "worse", "李分析師")
            v = charter.view(self.s, self.s.snapshot(), "fx")
            self.assertEqual(v["decision"]["state"], "還不能上線")
        finally:
            charter.MIN_JUDGED = old

    def test_critical_failure_blocks_and_fires_rollback(self):
        """關鍵錯誤題沒過：上架前「還不能上線」；上架後回滾條件「已觸發」。"""
        cfg = copy.deepcopy(self.s.snapshot())
        cfg["tests"]["f04"]["expect_contains"] = ["這句一定不會出現"]
        self.s.put("tests", "f04", cfg["tests"]["f04"], "test")
        v = charter.view(self.s, self.s.snapshot(), "fx")
        self.assertEqual(v["decision"]["state"], "還不能上線")
        crit = next(c for c in v["critical"] if any(t["id"] == "f04" for t in c["tests"]))
        self.assertTrue(crit["fail"])
        fx = dict(self.s.snapshot()["agents"]["fx"], status="已上架")
        self.s.put("agents", "fx", fx, "test")
        v = charter.view(self.s, self.s.snapshot(), "fx")
        self.assertEqual(v["phase"], "上線後監看")
        self.assertEqual(v["decision"]["state"], "已觸發回滾條件")
        self.assertTrue(any(r["metric"] == "critical" and r["state"] == "已觸發" for r in v["rollback"]["items"]))

    def test_staff_preview_not_real_evidence_after_launch(self):
        """上架後，後台同仁在對話體驗自己問（shadow_sim）不算實際問題：不能把卡片灌成「每一項都達標」（獨立審查 0.27.81）。"""
        cfg = copy.deepcopy(self.s.snapshot())
        fx = dict(cfg["agents"]["fx"], status="已上架")
        fx["charter"]["accept"]["min_n"] = 3
        self.s.put("agents", "fx", fx, "test")
        for i in range(4):
            runtime.turn(self.s, "C001", "美金匯率多少", channel="cust", session_id="p%d" % i, shadow_sim=True)
        v = charter.view(self.s, self.s.snapshot(), "fx")
        by = {c["id"]: c for c in v["checks"]}
        self.assertEqual(v["evidence"]["real"], 0)
        self.assertEqual(by["answer_rate"]["state"], "僅示範")
        self.assertIsNone(by["answer_rate"]["value"])
        self.assertNotIn("每一項都達標", v["decision"]["why"])
        self.assertTrue(v["signoff"].startswith("上線後監看"))
        for i in range(3):
            runtime.turn(self.s, "C001", "美金匯率多少", channel="cust", session_id="r%d" % i)
        v = charter.view(self.s, self.s.snapshot(), "fx")
        self.assertEqual(v["evidence"]["real"], 3)
        self.assertEqual(next(c for c in v["checks"] if c["id"] == "answer_rate")["state"], "達標")

    def test_change_order_shows_plain_diff(self):
        """覆核的人看得出改了什麼：門檻、關鍵錯誤題目、鎖定逐項白話列出。"""
        cfg = self.s.snapshot()
        fx = cfg["agents"]["fx"]
        after = copy.deepcopy(fx)
        after["charter"]["accept"]["answer_rate"] = 60
        after["charter"]["critical"][0]["tests"].remove("f05")
        _, detail = governance.describe(cfg, "agents", fx, after)
        self.assertIn("驗收門檻・答得出來率：80% → 60%", detail)
        self.assertIn("拿掉 f05", detail)
        self.assertNotIn("{", detail)

    def test_agent_tests_run_as_published_in_eval(self):
        """指定給還沒上架的 Agent 的題目，在全站題庫裡照「上架後」的設定跑（外匯 Agent 驗收題 f01–f06 都過）。"""
        cfg = self.s.snapshot()
        for tid in ("f01", "f02", "f03", "f04", "f05", "f06", "f07", "f08", "f09", "f10"):
            r = evals.run_one(self.s, cfg, cfg["tests"][tid])
            self.assertTrue(r["ok"], (tid, r["why"], r["reply"]))
        self.assertEqual(cfg["agents"]["fx"]["status"], shadow.STATUS)  # 沒有動到原設定

    def test_fx_prediction_not_answered(self):
        """不預測匯率走勢：外匯 Agent 未上架時導流也要先講不預測；問卡片的「適合」不受影響；行員問走勢仍交給市場資訊。"""
        r = runtime.turn(self.s, "C001", "日圓會漲嗎", channel="cust", log=False)
        self.assertEqual(r["meta"]["skills"], ["fx_redirect"])
        self.assertIn("不做預測", runtime.reply_text(r))
        r = runtime.turn(self.s, "C002", "有沒有適合網購的卡？", channel="cust", log=False)
        self.assertNotIn("不做預測", runtime.reply_text(r))
        r = runtime.turn(self.s, "C001", "最近日圓走勢怎麼樣？", channel="staff", log=False)
        self.assertEqual(r["meta"]["skills"], ["market"])

    def test_fx_wealth_relay(self):
        """外匯 × 理財接力：換匯金額對到 DAWHO 升級任務；沒有行銷同意不說；客戶主檔查不到只是不講這句、匯率照答。"""
        from fp import charter as ch, connectors as cn
        cfg = ch.as_published(self.s.snapshot(), "fx")
        r = runtime.turn(self.s, "C001", "換 3 萬日圓要多少台幣", channel="cust", cfg=cfg, log=False)
        self.assertIn("算進升大戶Plus的換匯任務", runtime.reply_text(r))
        c2 = copy.deepcopy(cfg)
        c2["mock_customers"]["C001"]["consent"] = False
        r = runtime.turn(self.s, "C001", "換 3 萬日圓要多少台幣", channel="cust", cfg=c2, log=False)
        self.assertNotIn("升大戶Plus", runtime.reply_text(r))
        bank = cn.MockBank(cfg, down={"cif": "演練"})
        r = runtime.turn(self.s, "C001", "換 3 萬日圓要多少台幣", channel="cust", cfg=cfg, log=False, bank=bank)
        txt = runtime.reply_text(r)
        self.assertIn("6,405", txt)
        self.assertNotIn("升大戶Plus", txt)

    def test_validate_and_locked_risk(self):
        """送單檢查：門檻範圍、題目要存在、回滾條件格式；鎖定後改門檻、改關鍵錯誤、解鎖是高風險；只改說明仍是中風險。"""
        cfg = self.s.snapshot()
        fx = cfg["agents"]["fx"]
        bad = copy.deepcopy(fx)
        bad["charter"]["accept"]["eval_pass"] = 120
        with self.assertRaises(governance.Invalid):
            governance.validate(cfg, "agents", bad)
        bad = copy.deepcopy(fx)
        bad["charter"]["critical"][0]["tests"].append("沒有這題")
        with self.assertRaises(governance.Invalid):
            governance.validate(cfg, "agents", bad)
        bad = copy.deepcopy(fx)
        bad["charter"]["rollback"].append({"metric": "cost", "op": ">", "value": 1})
        with self.assertRaises(governance.Invalid):
            governance.validate(cfg, "agents", bad)
        ok = copy.deepcopy(fx)
        ok["charter"]["problem"] = "改寫說明"
        governance.validate(cfg, "agents", ok)
        self.assertEqual(governance.risk_of(cfg, "agents", fx, ok), "中")
        for change in (lambda c: c["accept"].update(eval_pass=80), lambda c: c["critical"].pop(), lambda c: c.pop("locked"), lambda c: c["rollback"].pop()):
            after = copy.deepcopy(fx)
            change(after["charter"])
            self.assertEqual(governance.risk_of(cfg, "agents", fx, after), "高")
        unlocked = copy.deepcopy(fx)
        unlocked["charter"].pop("locked")
        later = copy.deepcopy(unlocked)
        later["charter"]["accept"]["eval_pass"] = 80
        self.assertEqual(governance.risk_of(cfg, "agents", unlocked, later), "中")  # 還沒鎖定：照一般中風險
        governance.validate(cfg, "agents", dict(fx, charter=None) if False else {k: v for k, v in fx.items() if k != "charter"})  # 沒有卡也能送

    def test_integrity_refs(self):
        """刪題目前查得到被哪個 Agent 的關鍵錯誤清單用到。"""
        cfg = self.s.snapshot()
        users = integrity.used_by(cfg, "tests", "f04")
        self.assertTrue(any(u.get("coll") == "agents" and u.get("id") == "fx" for u in users), users)


if __name__ == "__main__":
    unittest.main()
