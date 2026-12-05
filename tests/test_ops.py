"""成效報告、環境搬遷。"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402
from fp import evals, governance, metrics, migrate, report, runtime  # noqa: E402


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.s = server.make_store(":memory:", reset=True)

    def test_report_never_calls_simulated_or_thin_data_a_pass(self):
        d = report.build(self.s, self.s.snapshot())
        self.assertEqual((d["n"], d["caveat"]), (0, "還沒有對話紀錄。"))
        self.assertTrue(all(c["state"] in ("尚無資料", "樣本不足") for c in d["checks"] if c["id"] != "review_backlog"))
        for q in ("這期卡費多少？", "額度還剩多少？可以調高嗎？", "這筆不是我刷的"):
            runtime.turn(self.s, "C001", q, channel="cust")
        d = report.build(self.s, self.s.snapshot(), "real")
        self.assertEqual((d["n"], d["real"], d["simulated"]), (3, 3, 0))
        by = {c["id"]: c for c in d["checks"]}
        self.assertEqual(by["answer_rate"]["state"], "樣本不足")  # 三則對話不判定
        self.assertEqual(by["eval_pass"]["state"], "尚無資料")
        metrics.simulate(self.s, 60)
        evals.run(self.s, self.s.snapshot())
        d = report.build(self.s, self.s.snapshot())
        by = {c["id"]: c for c in d["checks"]}
        self.assertEqual((d["n"], d["simulated"]), (63, 60))
        self.assertIn("模擬流量", d["caveat"])
        self.assertEqual(by["answer_rate"]["state"], "僅示範")  # 含模擬流量：達到門檻也不算成果
        self.assertIn(report.build(self.s, self.s.snapshot(), "real")["checks"][0]["state"], ("樣本不足",))
        self.assertEqual(by["eval_pass"]["state"], "達標")
        # 沒有任何對話呼叫模型：回覆時間不判定（規則草稿很快，不能拿來說接上模型也達標）；用量是 0（審查 R2 追加）
        self.assertEqual((by["p95_latency_ms"]["state"], d["usage"]["tokens"], d["usage"]["cost"], d["usage"]["with_model"]), ("未使用模型", 0, 0, 0))
        self.assertEqual(sum(r["n"] for r in d["by_channel"]), 63)
        self.assertEqual(report.build(self.s, self.s.snapshot(), "real")["n"], 3)
        csv_, html_ = report.to_csv(d).decode("utf-8-sig"), report.to_html(d, "9.9", "測試<i>").decode("utf-8")
        self.assertIn("驗收指標", csv_)
        self.assertIn("模擬流量", csv_)
        self.assertIn("測試&lt;i&gt;", html_)

    def test_old_estimated_usage_not_counted(self):
        """舊版資料庫留下的估算用量（usage_kind=est）不算進成效報告，說明寫出有幾則。"""
        runtime.turn(self.s, "C001", "這期卡費多少？")
        self.s.x("INSERT INTO conversations(session_id,at,channel,customer_id,text,reply,agents,skills,ok,risk,handoff,latency_ms,tokens,cost,guards,review_reason,review_status,simulated)"
                 " VALUES('old','2026-11-01 10:00:00','cust','C001','舊問題','{}','','bill',1,'低',0,2500,781,0.15,'[]','','',0)")
        d = report.build(self.s, self.s.snapshot())
        self.assertEqual((d["n"], d["usage"]["tokens"], d["usage"]["cost"], d["usage"]["estimated_old"]), (2, 0, 0, 1))
        self.assertLess(d["usage"]["avg_latency_ms"], 2500)
        self.assertIn("估算值", d["cost_note"])

    def test_thresholds_are_settings_and_validated(self):
        data = governance.user_of(self.s, "u_data")
        doc = self.s.snapshot()["settings"]["poc"]
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, data, "settings", "poc", dict(doc, targets=dict(doc["targets"], answer_rate=180)))
        ch = governance.submit(self.s, data, "settings", "poc", dict(doc, targets=dict(doc["targets"], answer_rate=99)))
        governance.decide(self.s, governance.user_of(self.s, "u_mgr"), ch["id"], True)
        self.assertEqual(report.targets(self.s.snapshot())["answer_rate"], 99)


class MigrateTest(unittest.TestCase):
    def setUp(self):
        self.src = server.make_store(":memory:", reset=True)  # 來源環境：改一檔活動、加一張卡的筆記標籤、加一個詞
        cfg = self.src.snapshot()
        self.src.put("campaigns", "K1", dict(cfg["campaigns"]["K1"], end="2026-12-09"), "t")
        self.src.put("glossary", "NEWTERM", {"id": "NEWTERM", "name": "測試詞", "kind": "意圖", "synonyms": ["測試說法"], "maps_to": "測試"}, "t")
        self.pkg = json.loads(json.dumps(migrate.export(self.src.snapshot(), "9.9.9", "李分析師", "demo-site")))
        self.s = server.make_store(":memory:", reset=True)  # 目的環境
        self.data, self.risk = governance.user_of(self.s, "u_data"), governance.user_of(self.s, "u_risk")

    def test_package_excludes_local_things_and_detects_tampering(self):
        self.assertFalse({"users", "roles", "api_clients", "mock_customers", "policies"} & set(self.pkg["collections"]))
        self.assertNotIn("security", [d["id"] for d in self.pkg["collections"]["settings"]])
        d = migrate.diff(self.s.snapshot(), self.pkg)
        self.assertEqual((d["problems"], d["total"]), ([], 2))
        self.assertEqual({(i["coll"], i["id"], i["op"]) for i in d["items"]}, {("campaigns", "K1", "更新"), ("glossary", "NEWTERM", "新增")})
        bad = json.loads(json.dumps(self.pkg))
        bad["collections"]["campaigns"][0]["name"] = "被改過"
        self.assertIn("指紋", migrate.diff(self.s.snapshot(), bad)["problems"][0])
        with self.assertRaises(governance.Invalid):
            migrate.submit(self.s, self.data, bad)
        self.assertTrue(migrate.diff(self.s.snapshot(), {"kind": "x"})["problems"])

    def test_migration_needs_review_applies_as_a_whole_and_can_be_reverted(self):
        with self.assertRaises(governance.Forbidden):
            migrate.submit(self.s, governance.user_of(self.s, "u_pm"), self.pkg)
        m = migrate.submit(self.s, self.data, self.pkg, "示範站 → 公司電腦")
        self.assertEqual((m["status"], m["summary"]["added"], m["summary"]["changed"]), ("待覆核", 1, 1))
        self.assertEqual(self.s.snapshot()["campaigns"]["K1"]["end"], "2026-12-31")  # 還沒核准，什麼都沒變
        with self.assertRaises(governance.Forbidden):
            migrate.decide(self.s, governance.user_of(self.s, "u_mgr"), m["id"], True)  # 高風險，主管不夠
        out, notes = migrate.decide(self.s, self.risk, m["id"], True)
        cfg = self.s.snapshot()
        self.assertEqual((out["status"], cfg["campaigns"]["K1"]["end"], "NEWTERM" in cfg["glossary"]), ("已套用", "2026-12-09", True))
        self.assertIn("搬遷單", self.s.versions("campaigns", "K1")[0]["note"] + self.s.versions("campaigns", "K1")[-1]["note"])
        with self.assertRaises(governance.Invalid):
            migrate.decide(self.s, self.risk, m["id"], True)
        with self.assertRaises(governance.Invalid):
            migrate.submit(self.s, self.data, self.pkg)  # 已經一樣了
        # 套用後有人又改了 K1：還原時不動它，其他照還原
        self.s.put("campaigns", "K1", dict(cfg["campaigns"]["K1"], end="2026-12-20"), "t")
        out, _ = migrate.revert(self.s, self.risk, m["id"])
        cfg = self.s.snapshot()
        self.assertEqual((out["status"], out["reverted"], out["skipped"]), ("已還原", 1, ["campaigns／K1"]))
        self.assertNotIn("NEWTERM", cfg["glossary"])
        self.assertEqual(cfg["campaigns"]["K1"]["end"], "2026-12-20")
        acts = [a["action"] for a in self.s.q("SELECT action FROM audit")]
        self.assertTrue({"送出搬遷單", "核准搬遷單", "還原搬遷單"} <= set(acts))

    def test_one_invalid_document_blocks_the_whole_package(self):
        pkg = json.loads(json.dumps(self.pkg))
        pkg["collections"]["agents"][0]["tools"] = ["no_such_tool"]
        pkg["sha256"] = migrate._digest(pkg["collections"])
        with self.assertRaises(governance.Invalid) as e:  # 預覽就看得出整包套上去會有設定找不到工具，送不出去
            migrate.submit(self.s, self.data, pkg)
        self.assertIn("no_such_tool", str(e.exception))
        self.assertIn("no_such_tool", "；".join(migrate.diff(self.s.snapshot(), pkg)["problems"]))
        m = migrate.submit(self.s, self.data, self.pkg)  # 核准時再檢查一次（送出後內容被換掉、或環境在送審期間變了）
        self.s.x("UPDATE migrations SET payload=? WHERE id=?", (json.dumps(pkg["collections"], ensure_ascii=False), m["id"]))
        with self.assertRaises(governance.Invalid) as e:
            migrate.decide(self.s, self.risk, m["id"], True)
        self.assertIn("整包沒有套用", str(e.exception))
        self.assertEqual(self.s.snapshot()["campaigns"]["K1"]["end"], "2026-12-31")
        self.assertNotIn("NEWTERM", self.s.snapshot()["glossary"])
        self.assertEqual(migrate.get(self.s, m["id"])["status"], "待覆核")


if __name__ == "__main__":
    unittest.main()
