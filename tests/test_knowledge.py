"""知識庫的測試：筆記格式、檢索該答與不該答、治理、與資料夾同步。"""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import server  # noqa: E402
from fp import governance, knowledge, runtime, seed, semantic  # noqa: E402


def U(s, uid):
    return governance.user_of(s, uid)


class FormatTest(unittest.TestCase):
    def test_roundtrip_and_obsidian_style_properties(self):
        md = "---\ntype: 常見問題\naliases: [甲, 乙]\ntags:\n  - 海外\nstatus: 已發布\nchecked: 2026-11-27\n---\n# 標題\n\n概要文字，見 [[永豐幣倍卡|幣倍卡]]。\n\n## 小標\n- 一\n- 二\n"
        n = knowledge.parse_md(md, "/x/常見問題/測試筆記.md")
        self.assertEqual((n["title"], n["aliases"], n["tags"], n["status"]), ("測試筆記", ["甲", "乙"], ["海外"], "已發布"))
        self.assertTrue(n["id"].startswith("n-"))
        self.assertEqual(knowledge.links(n), ["永豐幣倍卡"])
        self.assertEqual([h for h, _ in knowledge.sections(n)], ["概要", "小標"])
        self.assertEqual(knowledge.comparable(knowledge.parse_md(knowledge.to_md(n), "/x/常見問題/測試筆記.md")), knowledge.comparable(n))

    def test_seed_vault_is_wellformed(self):
        ids = [n["id"] for n in seed.NOTES]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertGreaterEqual(len(ids), 10)
        for n in seed.NOTES:
            self.assertIn(n["type"], knowledge.TYPES, n["title"])
            self.assertTrue(n["source"] and n["checked"], n["title"])


class HealthTest(unittest.TestCase):
    """知識管理的健檢：太長的小節、新舊版本並存、沒有題目把關。"""

    def setUp(self):
        self.s = server.make_store(":memory:", reset=True)
        self.addCleanup(self.s.close)

    def issues(self, nid):
        return [i["text"] for h in knowledge.health(self.s.snapshot()) if h["id"] == nid for i in h["issues"]]

    def test_long_sections_duplicates_and_untested_notes_are_flagged(self):
        base = self.s.snapshot()["notes"]["card-dual"]
        self.assertFalse([t for t in self.issues("card-dual") if "超過" in t or "相近" in t or "題庫" in t])
        self.s.put("notes", "card-dual", dict(base, text=base["text"] + "\n\n## 其他說明\n\n" + "這是一段很長的說明。" * 60), "test")
        self.assertTrue(any("〈其他說明〉超過 500 字" in t for t in self.issues("card-dual")))
        self.s.put("notes", "card-dual-old", dict(base, id="card-dual-old", title="永豐幣倍卡（舊版）"), "test")
        self.assertTrue(any("《永豐幣倍卡》標題相近" in t for t in self.issues("card-dual-old")))
        self.s.put("notes", "n-pickup", dict(base, id="n-pickup", title="機場接送禮遇", aliases=[], type="常見問題", text="# 機場接送禮遇\n\n## 次數\n\n每年可使用機場接送 2 次。"), "test")
        self.assertTrue(any("題庫沒有任何一題" in t for t in self.issues("n-pickup")))
        tests = self.s.snapshot()["tests"]
        self.s.put("tests", "kx1", dict(tests["k01"], id="kx1", turns=["機場接送禮遇可以用幾次"], expect_contains=["2 次"]), "test")
        self.assertFalse(any("題庫沒有任何一題" in t for t in self.issues("n-pickup")))


class SearchTest(unittest.TestCase):
    def setUp(self):
        self.s = server.make_store(":memory:", reset=True)
        self.cfg = self.s.snapshot()
        self.addCleanup(self.s.close)

    def find(self, q, channel="cust"):
        return knowledge.search(self.cfg, q, semantic.understand(self.cfg, q), channel=channel)

    def test_answers_come_from_the_right_section(self):
        for q, title, head in [("幣倍卡機場貴賓室可以用幾次", "永豐幣倍卡", "機場貴賓室"), ("大戶Plus 要怎麼升級", "DAWHO大戶分級制度", "大戶Plus 怎麼升級"),
                               ("DAWHO 卡國外回饋多少", "DAWHO現金回饋信用卡", "回饋"), ("幣倍卡精選通路有哪些", "幣倍卡精選通路加碼", "精選通路")]:
            r = self.find(q)
            self.assertTrue(r["found"], q)
            self.assertEqual((r["top"]["title"], r["top"]["heading"]), (title, head), q)

    def test_refuses_what_the_notes_do_not_cover(self):
        for q in ["房貸利率現在多少", "定存利率多少", "信用卡可以繳稅嗎", "今天天氣好嗎", "怎麼申請信貸"]:
            self.assertFalse(self.find(q)["found"], q)

    def test_internal_notes_only_for_staff_and_expired_notes_are_ignored(self):
        self.assertFalse(self.find("海外選卡話術是什麼")["found"])
        self.assertTrue(self.find("海外選卡話術是什麼", "staff")["found"])
        n = dict(self.cfg["notes"]["card-dual"], valid_to="2026-11-01")
        self.s.put("notes", "card-dual", n, "test")
        self.cfg = self.s.snapshot()
        r = self.find("幣倍卡機場貴賓室可以用幾次")
        self.assertFalse(r["found"] and r["top"]["title"] == "永豐幣倍卡")
        self.assertTrue(any(h["title"] == "永豐幣倍卡" and "已過期" in h["issues"][0]["text"] for h in knowledge.health(self.cfg)))

    def test_agent_does_not_answer_with_the_wrong_card_and_logs_gaps(self):
        r = runtime.turn(self.s, "C002", "幣倍卡年費多少")
        text = runtime.reply_text(r)
        self.assertEqual(r["meta"]["skills"], ["kb"])
        self.assertIn("免年費", text)
        self.assertNotIn("3,000", text)
        r = runtime.turn(self.s, "C002", "房貸利率現在多少")
        self.assertFalse(r["meta"]["ok"])
        self.assertNotRegex(runtime.reply_text(r), r"\d+(\.\d+)?%")
        self.assertEqual(self.s.q("SELECT question,count FROM kb_gaps")[0]["question"], "房貸利率現在多少")
        self.assertIn("知識庫沒有答案", self.s.q("SELECT review_reason FROM conversations ORDER BY id DESC LIMIT 1")[0]["review_reason"])


class GovernanceAndVaultTest(unittest.TestCase):
    def setUp(self):
        self.s = server.make_store(":memory:", reset=True)
        self.dir = tempfile.mkdtemp()
        shutil.copytree(seed.VAULT, self.dir, dirs_exist_ok=True)
        server.VAULT = self.dir
        self.addCleanup(self._down)

    def _down(self):
        server.VAULT = None
        shutil.rmtree(self.dir, ignore_errors=True)
        self.s.close()

    def test_publishing_requires_source_and_review(self):
        pm, mgr = U(self.s, "u_pm"), U(self.s, "u_mgr")
        note = {"title": "信用卡繳稅", "type": "常見問題", "status": "已發布", "audience": "對客", "aliases": ["繳稅"], "tags": [], "source": "", "source_level": "官網",
                "checked": "2026-11-27", "valid_from": "", "valid_to": "", "text": "# 信用卡繳稅\n\n## 可以用信用卡繳稅嗎\n- 可以，適用稅目依官網公告。\n"}
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, pm, "notes", "n-tax", note)
        ch = governance.submit(self.s, pm, "notes", "n-tax", dict(note, source="測試"))
        self.assertEqual((ch["risk"], ch["status"]), ("中", "待覆核"))
        self.assertIn("沒有把握", runtime.reply_text(runtime.turn(self.s, "C002", "信用卡可以繳稅嗎", log=False)))
        server._to_vault(governance.decide(self.s, mgr, ch["id"], True))
        self.assertIn("稅目", runtime.reply_text(runtime.turn(self.s, "C002", "信用卡可以繳稅嗎", log=False)))
        self.assertTrue(os.path.isfile(os.path.join(self.dir, "常見問題", "信用卡繳稅.md")))

    def test_edits_made_in_the_folder_become_change_requests(self):
        p = os.path.join(self.dir, "信用卡", "永豐幣倍卡.md")
        with open(p, encoding="utf-8") as f:
            txt = f.read()
        with open(p, "w", encoding="utf-8") as f:
            f.write(txt.replace("一年免費 4 次", "一年免費 6 次"))
        d = knowledge.diff_vault(self.s.snapshot(), self.dir)
        self.assertEqual(([n["title"] for n in d["changed"]], d["new"]), (["永豐幣倍卡"], []))

        class Req:
            user, body, query = U(self.s, "u_pm"), {}, {}
        out = server.kb_sync(Req)
        self.assertEqual(out["items"][0]["status"], "待覆核")
        ask = lambda: runtime.reply_text(runtime.turn(self.s, "C002", "幣倍卡機場貴賓室可以用幾次", log=False))
        self.assertIn("4 次", ask())
        governance.decide(self.s, U(self.s, "u_mgr"), out["items"][0]["id"], True)
        self.assertIn("6 次", ask())
        self.assertIn("內文：新增 1 行、移除 1 行", json.dumps(governance.list_changes(self.s), ensure_ascii=False))




class PopulationTest(unittest.TestCase):
    def setUp(self):
        self.s = server.make_store(":memory:", reset=True)
        self.addCleanup(self.s.close)

    def test_same_id_always_gives_the_same_customer_and_agent_can_serve_them(self):
        from fp import population
        biz = self.s.snapshot()["settings"]["business"]
        a = population.build("S00042", biz)
        population._cache.clear()
        self.assertEqual(json.dumps(a, ensure_ascii=False, sort_keys=True), json.dumps(population.build("S00042", biz), ensure_ascii=False, sort_keys=True))
        self.assertFalse(population.valid("S10001") or population.valid("S00000") or population.valid("X00001"))
        for cid in ("S00001", "S05000", "S10000"):
            c = population.build(cid, biz)
            if any(k["id"] == "B" for k in c["cards"]):
                self.assertTrue(c["fx_account"], "持有幣倍卡一定要有外幣帳戶")
            r = runtime.turn(self.s, cid, "這期卡費多少？", log=False)
            self.assertIn("本期應繳", runtime.reply_text(r))

    def test_index_supports_search_and_audience_counts(self):
        from fp import population
        population.index(self.s, n=400)
        st = population.stats(self.s)
        self.assertEqual((st["total"], sum(x["n"] for x in st["by_tier"])), (400, 400))
        self.assertTrue(any(x["name"] == "幣倍卡推薦" for x in st["by_offer"]))
        hit = population.search(self.s, tier="大戶Plus", card="A", limit=5)
        self.assertTrue(hit["count"] > 0 and all(x["tier"] == "大戶Plus" and "A" in x["cards"] for x in hit["items"]))
        self.assertEqual(population.search(self.s, q="s00042")["items"][0]["id"], "S00042")


if __name__ == "__main__":
    unittest.main()
