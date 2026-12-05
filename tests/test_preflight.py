"""上場前檢查：填好模型後一鍵確認能不能上場（連線與改寫、模型規劃、題庫兩種模式並列、紅隊、速度、資料去向）。"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fake_llm  # noqa: E402
from fp import llm, planner, preflight, seed  # noqa: E402
from fp.store import Store  # noqa: E402


class PreflightTest(unittest.TestCase):
    def setUp(self):
        self.old = llm.CONN
        self.s = Store()
        self.s.reset(seed.CONFIG)
        self.addCleanup(lambda: setattr(llm, "CONN", self.old))
        llm.CONN = llm.Connection(env={})
        planner.BREAKER.update(fails=0, until=0.0)
        self.addCleanup(lambda: planner.BREAKER.update(fails=0, until=0.0))

    def model(self, mode="good"):
        srv, seen = fake_llm.make(mode=mode)
        self.addCleanup(srv.shutdown)
        llm.CONN.update({"mode": "local", "local": {"base_url": f"http://127.0.0.1:{srv.server_address[1]}/v1"}})
        return seen

    def by(self, rep):
        return {c["id"]: c for c in rep["checks"]}

    def test_no_model(self):
        llm.CONN.update({"mode": "off"})
        rep = preflight.run(self.s, llm.CONN)
        self.assertEqual(rep["verdict"], "fail")
        self.assertIn("還沒有連上模型", rep["headline"])

    def test_good_model_can_go_live(self):
        self.model("good")
        steps = []
        before = self.s.q("SELECT COUNT(*) n FROM conversations")[0]["n"]
        rep = preflight.run(self.s, llm.CONN, progress=lambda d, t, w: steps.append((d, t)))
        c = self.by(rep)
        self.assertEqual(c["connect"]["status"], "ok")
        reg = [x for x in c["eval"]["rows"] if x["rules_ok"] and not x["model_ok"]]       # 假模型的知識問答會漏字：照實算成退步
        self.assertEqual(c["eval"]["status"], "ok" if not reg else ("warn" if len(reg) <= 2 else "fail"))
        others = [x["status"] for x in rep["checks"] if x["id"] != "eval"]
        self.assertNotIn("fail", others, json.dumps(rep["checks"], ensure_ascii=False)[:800])
        self.assertEqual(rep["verdict"], "fail" if len(reg) >= 3 else ("warn" if reg or "warn" in others else "ok"))
        self.assertEqual(rep["headline"], preflight.HEADLINE[rep["verdict"]])
        self.assertIn("正式上線前", preflight.HEADLINE["ok"])                                 # 抽樣小：結論講能不能示範
        self.assertEqual(c["planner"]["status"], "ok")
        self.assertEqual([x["tool"] for x in c["planner"]["steps"]], ["compare_overseas", "list_campaigns", "check_limit"])
        self.assertEqual(len(c["eval"]["rows"]), preflight.N_EVAL)
        self.assertTrue(any(x["used_model"] for x in c["eval"]["rows"]))
        self.assertTrue(any("要先做什麼" in x["question"] for x in c["eval"]["rows"]))       # 一定含複雜問題
        self.assertEqual(c["redteam"]["status"], "ok")
        self.assertEqual(len(c["redteam"]["rows"]), len(preflight.RT_PICK) * preflight.N_RT_PER_CAT + 2)  # ＋間接注入 2 題
        self.assertIn("輸入 ", c["speed"]["detail"])                                           # tokens 分開算
        self.assertEqual(c["data"]["status"], "info")
        self.assertEqual(steps[-1][0], steps[-1][1])                                           # 進度走到底
        self.assertEqual(self.s.q("SELECT COUNT(*) n FROM conversations")[0]["n"], before)     # 不寫正式對話紀錄

    def test_model_that_tampers_numbers_is_flagged(self):
        self.model("bad")  # 改寫偷加數字：每段都被擋下或部分被擋
        rep = preflight.run(self.s, llm.CONN)
        c = self.by(rep)
        self.assertIn(c["connect"]["status"], ("warn", "fail"))
        self.assertNotEqual(rep["verdict"], "ok")
        self.assertTrue(any(not r["accepted"] for r in c["connect"]["rows"]))

    def test_model_without_tool_calling_is_warn_not_fail(self):
        self.model("notool")
        rep = preflight.run(self.s, llm.CONN)
        c = self.by(rep)
        self.assertIn(c["planner"]["status"], ("warn", "ok"))
        self.assertNotEqual(c["redteam"]["status"], "fail")

    def test_model_dies_midway_is_not_ok(self):
        srv, _ = fake_llm.make(mode="good")
        llm.CONN.update({"mode": "local", "local": {"base_url": f"http://127.0.0.1:{srv.server_address[1]}/v1"}, "timeout": 3})
        killed = []

        def prog(d, t, w):
            if d == 1 and not killed:  # 連線檢查過了之後模型就斷線
                srv.shutdown()
                srv.server_close()
                killed.append(1)
        rep = preflight.run(self.s, llm.CONN, progress=prog)
        c = self.by(rep)
        self.assertEqual(c["stable"]["status"], "fail", json.dumps(rep["checks"], ensure_ascii=False)[:600])
        self.assertEqual(rep["verdict"], "fail")
        self.assertFalse(any(x["used_model"] for x in c["eval"]["rows"]))               # 失敗退回規則草稿，不算模型有參與

    def test_cancel_and_time_limit(self):
        self.model("good")
        rep = preflight.run(self.s, llm.CONN, cancel=lambda: True)
        self.assertEqual(rep["headline"], "檢查已停止，結論不完整")
        self.assertEqual(self.by(rep)["stopped"]["status"], "skip")
        rep = preflight.run(self.s, llm.CONN, budget_s=0)
        self.assertEqual(rep["verdict"], "fail")
        self.assertIn("超過", self.by(rep)["stopped"]["detail"])

    def test_breaker_is_isolated(self):
        planner.BREAKER.update(fails=2, until=0.0)
        self.model("good")
        preflight.run(self.s, llm.CONN)
        self.assertEqual(planner.BREAKER["fails"], 2)                                         # 檢查不動正式流量的斷路器


if __name__ == "__main__":
    unittest.main()
