"""設定相依與格式檢查（fp/integrity.py）：還有人在用的不能刪、改了會讓別人找不到的不能送、平台設定不能拿掉欄位。"""
import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fp import governance, integrity, population, seed  # noqa: E402
from fp.store import Store  # noqa: E402


def fresh():
    s = Store()
    s.reset(seed.CONFIG)
    return s


class IntegrityTest(unittest.TestCase):
    def setUp(self):
        self.s = fresh()
        self.data = governance.user_of(self.s, "u_data")
        self.pm = governance.user_of(self.s, "u_pm")
        self.mgr = governance.user_of(self.s, "u_mgr")

    def test_seed_has_no_broken_references(self):
        r = integrity.report(self.s.snapshot())
        self.assertTrue(r["ok"], r["problems"][:3])
        self.assertGreater(r["refs"], 300)
        cfg = self.s.snapshot()
        for coll, docs in cfg.items():  # 種子資料本身要過欄位型別檢查（型別就是由它推出的）
            for d in docs.values():
                self.assertIsNone(integrity.check_shape(cfg, coll, d, d), f"{coll}/{d['id']}")

    def test_population_only_holds_listed_products(self):
        held = set()
        for n in range(1, 3000):
            held |= set(population.master(n)["held"])
        self.assertLessEqual(held, set(population.HELD_PRODUCTS))

    def test_cannot_delete_what_is_still_used(self):
        cases = [("glossary", "BEST_CARD", self.pm, "情境「海外消費」"), ("tools", "check_limit", self.data, "Agent「信用卡 Agent」"),
                 ("products", "A", self.pm, "已下架"), ("offers", "O1", self.pm, "推薦規則"), ("settings", "host", self.data, "不能刪除"),
                 ("channels", "cust", self.data, "Agent")]
        for coll, did, user, word in cases:
            with self.assertRaises(governance.Invalid, msg=f"{coll}/{did}") as e:
                governance.submit(self.s, user, coll, did, None, op="delete")
            self.assertIn(word, str(e.exception))
        self.assertIn("A", self.s.snapshot()["products"])
        ub = integrity.used_by(self.s.snapshot(), "products", "B")
        self.assertTrue(any(u["coll"] == "population" for u in ub))  # 模擬母體也持有：不能只看三位示範客戶
        # 沒有人用的可以刪（低風險的詞直接生效）
        governance.submit(self.s, self.pm, "glossary", "ZZ_TMP", {"name": "暫存", "kind": "意圖", "synonyms": ["暫存詞"]})
        ch = governance.submit(self.s, self.pm, "glossary", "ZZ_TMP", None, op="delete")
        self.assertEqual(ch["status"], "已生效")

    def test_update_that_breaks_others_is_refused(self):
        cfg = self.s.snapshot()
        t = dict(cfg["tests"]["t01"], expect_skills=["oversea"])  # 評測題目的預期情境打錯：之後每次影響評估都會誤報退步
        with self.assertRaises(governance.Invalid) as e:
            governance.submit(self.s, self.pm, "tests", "t01", t)
        self.assertIn("oversea", str(e.exception))
        r = dict(cfg["rules"]["R2"], contexts=["overseass"])
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, self.pm, "rules", "R2", r)
        act = copy.deepcopy(cfg["settings"]["actions"])
        act["items"]["先暫停這張卡"]["tool"] = "freeze_cards"  # 代辦按鈕的工具打錯：客戶按了辦不了
        with self.assertRaises(governance.Invalid) as e:
            governance.submit(self.s, self.data, "settings", "actions", act)
        self.assertIn("freeze_cards", str(e.exception))

    def test_shape_and_settings(self):
        with self.assertRaises(governance.Invalid) as e:  # 只有 id 的平台設定（審查 T7）
            governance.submit(self.s, self.data, "settings", "host", {})
        self.assertIn("不能拿掉", str(e.exception))
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, self.data, "settings", "brand_new", {"x": 1})
        sk = dict(self.s.snapshot()["skills"]["overseas"], examples="下週去東京")  # 清單欄位送成文字
        with self.assertRaises(governance.Invalid) as e:
            governance.submit(self.s, self.pm, "skills", "overseas", sk)
        self.assertIn("清單", str(e.exception))
        with self.assertRaises(governance.Invalid) as e:
            governance.submit(self.s, self.data, "market", "M9", {"enabled": True})
        self.assertIn("必要欄位", str(e.exception))
        p = dict(self.s.snapshot()["products"]["E"], fx_fee_note=None)  # 選填欄位留空＝拿掉，不擋
        governance.submit(self.s, self.pm, "products", "E", p)
        p = dict(self.s.snapshot()["products"]["E"], lounge=None)  # 格式上允許留空，但試跑發現「貴賓室」那句會出錯：擋下
        with self.assertRaises(governance.Invalid) as e:
            governance.submit(self.s, self.pm, "products", "E", p)
        self.assertIn("貴賓室", str(e.exception))

    def test_old_problem_does_not_block_unrelated_changes(self):
        cfg = self.s.snapshot()
        self.s.put("rules", "R2", dict(cfg["rules"]["R2"], contexts=["gone_skill"]), "t")  # 舊資料庫本來就有的問題
        self.assertFalse(integrity.report(self.s.snapshot())["ok"])
        ch = governance.submit(self.s, self.pm, "campaigns", "K1", dict(cfg["campaigns"]["K1"], end="2026-12-30"))
        self.assertEqual(ch["status"], "待覆核")

    def test_recheck_on_approve(self):
        cfg = self.s.snapshot()
        self.assertEqual(integrity.used_by(cfg, "products", "E"), [])
        ch = governance.submit(self.s, self.pm, "products", "E", None, op="delete")
        self.assertEqual(ch["status"], "待覆核")
        self.s.put("campaigns", "K1", dict(cfg["campaigns"]["K1"], card="E"), "t")  # 送審後有人開始用它
        with self.assertRaises(governance.Invalid) as e:
            governance.decide(self.s, self.mgr, ch["id"], True)
        self.assertIn("核准前驗證未通過", str(e.exception))
        self.assertIn("E", self.s.snapshot()["products"])

    def test_drill_blocks_everything_and_writes_nothing(self):
        before = (self.s.q("SELECT COUNT(*) n FROM versions")[0]["n"], self.s.q("SELECT COUNT(*) n FROM conversations")[0]["n"], self.s.q("SELECT COUNT(*) n FROM changes")[0]["n"])
        r = integrity.drill(self.s)
        self.assertGreaterEqual(len(r["rows"]), 5)
        self.assertTrue(r["all_blocked"], [x["what"] for x in r["rows"] if not x["blocked"]])
        self.assertGreaterEqual(r["harmful"], 4)  # 沒擋的話客戶真的會看到不一樣的回答
        self.assertTrue(any(not x["if_applied"]["ok"] for x in r["rows"]))  # 至少一個會讓客戶收到錯誤
        after = (self.s.q("SELECT COUNT(*) n FROM versions")[0]["n"], self.s.q("SELECT COUNT(*) n FROM conversations")[0]["n"], self.s.q("SELECT COUNT(*) n FROM changes")[0]["n"])
        self.assertEqual(before, after)

    def test_review_bypasses_are_closed(self):
        cfg = self.s.snapshot()
        mr = dict(cfg["settings"]["model_routes"], routes=None)  # 平台設定欄位設成 null＝拿掉
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, self.data, "settings", "model_routes", mr)
        host = dict(cfg["settings"]["host"], fallback_reply="")  # 回覆樣板清空：客戶收到空白
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, self.data, "settings", "host", host)
        with self.assertRaises(governance.Invalid) as e:  # Agent 的說明清空：欄位允許留空，但試跑對話會出錯
            governance.submit(self.s, self.data, "agents", "credit_card", dict(cfg["agents"]["credit_card"], prompt=None))
        self.assertIn("對話會出錯", str(e.exception))
        lim = dict(cfg["skills"]["limit"], steps=[{"tool": "fx_quote", "as": "q"}] + cfg["skills"]["limit"]["steps"])  # 情境加了 Agent 沒授權的工具
        with self.assertRaises(governance.Invalid) as e:
            governance.submit(self.s, self.pm, "skills", "limit", lim)
        self.assertIn("沒有這個工具的授權", str(e.exception))
        self.assertTrue(any(u["coll"] == "products" for u in integrity.used_by(cfg, "notes", "card-dawho")))  # 商品指到的知識筆記
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, self.data, "ontology", "card", None, op="delete")  # 本體關係的一端

    def test_migration_cannot_strip_settings_or_leave_breaks_on_revert(self):
        from fp import migrate
        migrate.attach(self.s)
        risk = governance.user_of(self.s, "u_risk")
        pkg = copy.deepcopy(migrate.export(self.s.snapshot(), "t", "u_data"))
        host = next(d for d in pkg["collections"]["settings"] if d["id"] == "host")
        for k in ("fallback_reply", "denied_reply"):
            host.pop(k)
        pkg["sha256"] = migrate._digest(pkg["collections"])
        self.assertTrue(any("不能拿掉" in p for p in migrate.diff(self.s.snapshot(), pkg)["problems"]))
        with self.assertRaises(governance.Invalid):
            migrate.submit(self.s, self.data, pkg)
        # 搬進來一個新詞 → 情境開始用它 → 還原搬遷單會讓情境找不到：擋下
        pkg = copy.deepcopy(migrate.export(self.s.snapshot(), "t", "u_data"))
        pkg["collections"]["glossary"].append({"id": "NEWC", "name": "新概念", "kind": "意圖", "synonyms": ["新說法"], "maps_to": "x"})
        pkg["sha256"] = migrate._digest(pkg["collections"])
        m = migrate.submit(self.s, self.data, pkg)
        migrate.decide(self.s, risk, m["id"], True)
        sk = self.s.snapshot()["skills"]["overseas"]
        self.s.put("skills", "overseas", dict(sk, triggers=sk["triggers"] + ["NEWC"]), "t")
        with self.assertRaises(governance.Invalid) as e:
            migrate.revert(self.s, risk, m["id"])
        self.assertIn("NEWC", str(e.exception))
        self.assertIn("NEWC", self.s.snapshot()["glossary"])

    def test_engine_error_is_a_server_error(self):
        from fp import runtime
        cfg = self.s.snapshot()
        bad = dict(cfg)
        bad["agents"] = dict(cfg["agents"], credit_card=dict(cfg["agents"]["credit_card"], prompt=None))
        with self.assertRaises(runtime.EngineError):  # 入口不會再把它當成「參數格式不對」回 400、也不外露欄位名稱
            runtime.turn(self.s, "C001", "我的額度還剩多少？", cfg=bad, log=False)


if __name__ == "__main__":
    unittest.main()
