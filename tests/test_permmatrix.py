"""角色 × 功能權限實測（fp/permmatrix.py）：每個角色真的呼叫每個入口，和權限基準表逐格比對。

這組測試失敗代表「誰能用什麼」變了：
- 新增 API：在 fp/permmatrix.py 的 LABELS 寫名稱與分類，跑 python -m fp.permmatrix --write-baseline，提交時寫明誰能用、為什麼。
- 不是預期的改變：就是權限漏洞（例如忘了檢查角色），請修程式，不要改權限基準表。
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("FP_POP_N", "2000")

import server  # noqa: E402
from fp import compliance, permmatrix  # noqa: E402


class PermMatrixTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.res = permmatrix.run(force=True)
        cls.s = permmatrix.summarize(cls.res)

    def test_every_route_is_labeled_and_matches_baseline(self):
        self.assertEqual(self.s["unlabeled"], [], "新增的 API 要在 fp/permmatrix.py 的 LABELS 寫名稱與分類")
        self.assertEqual(self.s["errors"], [], "不帶參數亂送不能讓伺服器出錯")
        self.assertEqual(self.s["diff"], [], "實測結果和權限基準表（fp/perm_baseline.json）不一致：預期的改變請重新產生並寫明原因；不是預期的就是權限漏洞\n"
                         + "\n".join(f"{d['kind']} {d['label']} {d['key']} {d['roles']}" for d in self.s["diff"]))
        self.assertTrue(self.s["match"])
        self.assertGreater(self.s["entries"], 150)
        self.assertEqual(len(self.res["roles"]), 7)

    def test_least_privilege_basics(self):
        c = self.res["cells"]
        self.assertTrue(self.s["auditor_write_blocked"])
        front = {k.split(" ", 1)[0] + " " + k.split(" ", 1)[1] for k in (x["key"] for x in self.s["tester_api"])}
        allowed_front = {f"{m} {p}" for m, p in server.FRONT_API}
        for k in front:  # 試用同仁通過的每個入口都在白名單裡（或是自己的登入／登出／改密碼）
            m, p = k.split(" ", 1)
            ok = any(m == fm and (p == fp_ or (fp_.endswith("/") and p.startswith(fp_))) for fm, fp_ in server.FRONT_API) or p.startswith("/api/auth/")
            self.assertTrue(ok, k)
        self.assertGreaterEqual(len(front), len(allowed_front) - 1)
        # 職務分離：系統管理員不能核准變更、不能改業務設定；送審人不能核准自己的
        for k in ("POST /api/changes/{n}/approve#中", "POST /api/changes/{n}/approve#高", "PUT /api/cfg/products/{x}", "PUT /api/cfg/guardrails/{x}"):
            self.assertEqual(c[k]["admin"][0], "n", k)
        self.assertEqual(permmatrix.allowed(c["POST /api/changes/{n}/approve#高"]), ["risk"])
        self.assertEqual(permmatrix.allowed(c["PUT /api/cfg/settings/security"]), ["admin"])
        self.assertEqual(permmatrix.allowed(c["PUT /api/cfg/users/{x}"]), ["admin"])
        self.assertEqual(sorted(permmatrix.allowed(c["GET /api/audit"])), ["admin", "auditor", "risk"])
        for k in ("POST /api/kb/gaps", "POST /api/unmatched/ignore"):  # 權限實測找到、這次收緊的
            self.assertEqual(sorted(permmatrix.allowed(c[k])), ["data", "pm"], k)
        # 要看對象的：每次建一筆新的再測（獨立審查：不能拿不存在的編號就當成「可以」）
        self.assertEqual(permmatrix.allowed(c["POST /api/learn/{n}/accept"]), ["data", "manager", "pm"])
        self.assertEqual(permmatrix.allowed(c["POST /api/rollback"]), ["pm"])
        for k in ("PUT /api/cfg/roles/{x}", "PUT /api/cfg/policies/{x}"):
            self.assertEqual(permmatrix.allowed(c[k]), [], k)
        self.assertEqual(permmatrix.allowed(c["GET /download/package"]), ["admin"])
        self.assertTrue(self.s["tester_ok"])
        self.assertEqual(self.s["admin_approve"], [])
        self.assertEqual(self.s["stale"], [])
        # 示範工具在正式登入（帳號密碼）下每個角色都用不到
        self.assertIn("POST /api/reset", [x["key"] for x in self.s["demo_closed"]])
        # 所有後台角色都能用的動作都要寫原因
        self.assertEqual([x["key"] for x in self.s["open_all"] if not x["why"]], [])

    def test_detects_role_change_from_live_config(self):
        st = server.make_store(":memory:", reset=True)
        cfg = st.snapshot()
        cfg["roles"]["manager"] = dict(cfg["roles"]["manager"], approve=["中", "高"])  # 有人把主管改成能核准高風險
        res = permmatrix.run(force=True, cfg=cfg)
        diff = permmatrix.compare(res)
        more = {d["key"] for d in diff if d["kind"] == "多開放"}
        self.assertIn("POST /api/changes/{n}/approve#高", more)
        self.assertIn("POST /api/package/{n}/approve", more)
        self.assertIn("POST /api/security/mode/decide", more)
        self.assertFalse(permmatrix.summarize(res)["match"])

    def test_cloud_host_env_does_not_leak_into_probe(self):
        """雲端主機的環境變數（RENDER）、監控推送不能帶進子程序：否則整站上鎖 503，被誤判成「可以」（獨立審查必修）。"""
        old = {k: os.environ.get(k) for k in ("RENDER", "OTEL_EXPORTER_OTLP_ENDPOINT")}
        os.environ.update(RENDER="1", OTEL_EXPORTER_OTLP_ENDPOINT="http://127.0.0.1:9/v1/traces")
        try:
            res = permmatrix.run(force=True)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.assertTrue(permmatrix.summarize(res)["match"])
        self.assertEqual(permmatrix._classify(503, b'{"error": "locked"}')[0], "e")  # 忙碌／上鎖一律無法判定，不能算通過
        self.assertEqual(permmatrix._classify(429, b"{}")[0], "e")

    def test_policy_risk_change_is_not_misread(self):
        st = server.make_store(":memory:", reset=True)
        cfg = st.snapshot()
        cfg["policies"]["products"] = dict(cfg["policies"]["products"], risk="高", editors=["data"])  # 改了某一類的風險與編輯者
        res = permmatrix.run(force=True, cfg=cfg)
        keys = {d["key"] for d in permmatrix.compare(res)}
        self.assertTrue(keys <= {"PUT /api/cfg/products/{x}", "DELETE /api/cfg/products/{x}", "POST /api/rollback"}, keys)  # 不會誤報主管的中風險核准被收回

    def test_save_csv_and_compliance(self):
        st = server.make_store(":memory:", reset=True)
        self.assertIsNone(permmatrix.load(st))
        permmatrix.save(st, self.res)
        back = permmatrix.load(st)
        self.assertEqual(back["cells"], self.res["cells"])
        csv = permmatrix.to_csv(back)
        self.assertTrue(csv.startswith("﻿分類,功能,入口"))
        self.assertIn("核准高風險變更單", csv)
        self.assertNotIn("Cookie", csv)
        rows = compliance.assess(st, st.snapshot())
        txt = json.dumps(rows, ensure_ascii=False)
        self.assertIn("權限實測", txt)
        self.assertNotIn("還沒有「每個角色 × 每個寫入 API」的自動權限測試", txt)


if __name__ == "__main__":
    unittest.main()
