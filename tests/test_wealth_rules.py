"""DAWHO 等級規則給 PM 改（ROADMAP 00-0 理財 Agent 剩項）：商品頁下方的編輯畫面、改之前先試答、
格式檢查、改了換匯或資產門檻時列出還寫著舊數字的推薦文案與筆記。"""
import copy
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402
from fp import evals, governance  # noqa: E402


class WealthRulesTest(unittest.TestCase):
    def setUp(self):
        server.make_store(":memory:", reset=True)
        self.addCleanup(server.STORE.close)
        self.cfg = server.STORE.snapshot()
        self.w = copy.deepcopy(self.cfg["settings"]["wealth"])

    def req(self, role, body=None):
        u = next(x for x in self.cfg["users"].values() if x["role"] == role)
        return types.SimpleNamespace(user=governance.user_of(server.STORE, u["id"]), auth_mode="demo", body=body or {}, query={}, headers={}, client_ip="127.0.0.1")

    def lower_fx(self, n=3000):
        w = copy.deepcopy(self.w)
        for lv in w["levels"]:
            if lv.get("fx_min"):
                lv["fx_min"] = n
                lv["task"] = lv["task"].replace("NT$5,000", f"NT${n:,}")
        return w

    def test_pm_can_submit_and_manager_approves(self):
        ch = governance.submit(server.STORE, self.req("pm").user, "settings", "wealth", self.lower_fx())
        self.assertEqual(ch["risk"], "中")
        self.assertNotEqual(ch["status"], "已生效")  # 主管核准才生效
        with self.assertRaises(governance.Forbidden):
            governance.submit(server.STORE, self.req("tester").user, "settings", "wealth", self.lower_fx())

    def test_shape_checks(self):
        bad = copy.deepcopy(self.w)
        bad["levels"][2]["aum"] = 200000  # 比大戶還低
        with self.assertRaises(governance.Invalid):
            governance.validate(self.cfg, "settings", bad)
        bad = copy.deepcopy(self.w)
        bad["levels"][1]["need"] = "maybe"
        with self.assertRaises(governance.Invalid):
            governance.validate(self.cfg, "settings", bad)
        bad = copy.deepcopy(self.w)
        bad["levels"][1]["fx_min"] = 3000  # 任務說明還寫 NT$5,000
        with self.assertRaises(governance.Invalid) as e:
            governance.validate(self.cfg, "settings", bad)
        self.assertIn("任務說明", str(e.exception))
        bad = copy.deepcopy(self.w)
        bad["until"] = "12/31"
        with self.assertRaises(governance.Invalid):
            governance.validate(self.cfg, "settings", bad)
        governance.validate(self.cfg, "settings", self.lower_fx())

    def test_stale_copy_listed(self):
        st = evals.stale_mentions(self.cfg, self.w, self.lower_fx())
        ids = {(x["coll"], x["id"]) for x in st}
        self.assertIn(("notes", "tier-dawho"), ids)  # 知識筆記〈DAWHO大戶分級制度〉寫 NT$5,000
        self.assertNotIn(("offers", "O9"), ids)  # 推薦文案用 {fx_min_plus}，跟著規則變，不用列
        self.assertTrue(all(x["new"] == "NT$3,000" for x in st))
        self.assertEqual(evals.stale_mentions(self.cfg, self.w, copy.deepcopy(self.w)), [])

    def test_more_checks_and_plain_diff(self):
        bad = copy.deepcopy(self.w)
        bad["levels"][1]["fx_min"] = None  # 金額清空但說明還寫 NT$5,000
        with self.assertRaises(governance.Invalid):
            governance.validate(self.cfg, "settings", bad)
        bad = copy.deepcopy(self.w)
        bad["until"] = "2026-01-01"  # 比查核日早
        with self.assertRaises(governance.Invalid):
            governance.validate(self.cfg, "settings", bad)
        title, d = governance.describe(self.cfg, "settings", self.w, self.lower_fx())
        self.assertIn("大戶Plus換匯任務單筆：NT$5,000 → NT$3,000", d)
        self.assertNotIn('"tier"', d)

    def test_stale_ignores_other_amounts(self):
        w = copy.deepcopy(self.w)
        w["levels"][1]["aum"] = 250000  # 大戶 30 萬 → 25 萬：「限量 30 萬點」「合計 30 萬元」不是門檻
        st = evals.stale_mentions(self.cfg, self.w, w)
        self.assertTrue(all("大戶" in x["field"] for x in st))
        self.assertFalse([x for x in st if x["coll"] == "offers"])

    def test_offer_copy_follows_rules(self):
        from fp import reco
        cfg = copy.deepcopy(self.cfg)
        cfg["settings"]["wealth"] = self.lower_fx()
        self.assertEqual(reco.wealth_vars(cfg)["fx_min_plus"], 3000)
        for oid in ("O9", "O11"):
            self.assertTrue(any("{fx_min" in c for c in cfg["offers"][oid]["copy"].values()))

    def test_try_draft_answer(self):
        r = server.wealth_try(self.req("pm", {"doc": self.lower_fx(), "customer": "C002", "text": "怎麼升大戶Plus？"}))
        self.assertIn("NT$5,000", r["now"]["text"])
        self.assertIn("NT$3,000", r["draft"]["text"])
        self.assertNotIn("NT$5,000", r["draft"]["text"])
        self.assertTrue(r["stale"])
        self.assertEqual(server.STORE.snapshot()["settings"]["wealth"], self.w)  # 試答不改設定
        with self.assertRaises(governance.Forbidden):
            server.wealth_try(self.req("risk", {"doc": self.w, "customer": "C002", "text": "怎麼升大戶Plus？"}))
        bad = copy.deepcopy(self.w)
        bad["levels"][1]["fx_min"] = 3000
        with self.assertRaises(governance.Invalid):
            server.wealth_try(self.req("pm", {"doc": bad, "customer": "C002", "text": "怎麼升大戶Plus？"}))


if __name__ == "__main__":
    unittest.main()
