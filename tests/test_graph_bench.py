"""評分方式擂台：藏卡不外洩、結果可重現、和基準比有信賴區間、不改任何設定。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402
from fp import graph_bench  # noqa: E402
from fp.connectors import MockBank  # noqa: E402


class GraphBenchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store = server.make_store(":memory:", reset=True)
        cls.cfg = cls.store.snapshot()
        cls.rep = graph_bench.run(cls.cfg, n=400)

    def test_shape_and_repeatable(self):
        self.assertGreater(self.rep["tested"], 30)
        self.assertEqual([r["id"] for r in self.rep["rows"]], [m[0] for m in graph_bench.METHODS])
        again = graph_bench.run(self.cfg, n=400)
        self.assertEqual([r["mrr"] for r in again["rows"]], [r["mrr"] for r in self.rep["rows"]])
        base = self.rep["rows"][0]
        self.assertEqual((base["vs_base"], base["sig"]), (0, "差不多"))
        for r in self.rep["rows"]:
            self.assertTrue(0 < r["mrr"] <= 1)
            self.assertTrue(r["ci"][0] <= r["vs_base"] <= r["ci"][1])
        self.assertIn("模擬", self.rep["caveat"])

    def test_hidden_card_does_not_leak(self):
        sid = next(e["customer"] for e in self.rep["examples"])
        plain = MockBank(self.cfg).customer(sid)
        h = plain["cards"][int(sid[1:]) % len(plain["cards"])]["id"]
        c = graph_bench._Hidden(self.cfg, {sid: h}).customer(sid)
        self.assertNotIn(h, [k["id"] for k in c["cards"]])
        self.assertFalse(any(t.get("card") == h for t in c["tx"]))
        self.assertNotEqual(c["bill"]["card"], h)
        self.assertIn(h, [k["id"] for k in MockBank(self.cfg).customer(sid)["cards"]])  # 原資料沒被改到

    def test_learning_signals_used(self):
        knn = next(r for r in self.rep["rows"] if r["id"] == "knn")
        pop = self.rep["rows"][0]
        self.assertGreater(knn["mrr"], pop["mrr"])  # 相似客戶應該贏過只看熱門度（模擬母體的持卡和消費結構有關）


if __name__ == "__main__":
    unittest.main()
