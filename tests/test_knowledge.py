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


class FollowUpTest(unittest.TestCase):
    """多輪追問、只寫「見 某篇」的段落、寒暄、評測的檢索檢查。"""

    def setUp(self):
        from fp import llm
        llm.CONN = llm.Connection(env={"FP_LOCAL_LLM_URL": "http://127.0.0.1:9/v1"})
        self.s = server.make_store(":memory:", reset=True)

    def talk(self, qs, cid="C002"):
        sess, out = {}, []
        for q in qs:
            out.append(runtime.turn(self.s, cid, q, session=sess, log=True))
        return out

    def test_omitted_subject_is_carried_from_previous_turn(self):
        a, b = self.talk(["幣倍卡機場貴賓室可以用幾次", "那年費呢"])
        self.assertIn("免年費", runtime.reply_text(b))
        self.assertIn("36,000", runtime.reply_text(b))  # 幣倍卡的減免門檻（DAWHO 卡是 150,000）
        self.assertNotIn("150,000", runtime.reply_text(b))
        self.assertIn("永豐幣倍卡", b["trace"]["understand"]["carried"])
        self.assertEqual(b["trace"]["retrieval"]["top"], "《永豐幣倍卡》〈年費〉")
        self.assertEqual(self.s.q("SELECT text FROM conversations ORDER BY id DESC LIMIT 1")[0]["text"], "那年費呢", "紀錄保留客戶原句")

    def test_omitted_topic_is_carried_when_only_a_name_is_said(self):
        r = self.talk(["幣倍卡年費多少", "那SPORT卡呢"])[-1]
        self.assertEqual(r["trace"]["retrieval"]["top"], "《永豐SPORT卡》〈年費〉")
        self.assertIn("年費多少", r["trace"]["understand"]["carried"])

    def test_no_carry_without_a_matching_section_or_after_other_topics(self):
        r = self.talk(["幣倍卡機場貴賓室可以用幾次", "那要怎麼申請"])[-1]
        self.assertFalse(r["trace"]["understand"]["carried"], "那篇沒有對得上的段落就不硬湊")
        r = self.talk(["幣倍卡年費多少", "這期卡費多少？", "上個月刷了多少？", "那年費呢"])[-1]
        self.assertFalse(r["trace"]["understand"]["carried"], "隔了兩題以上就不承接")
        r = self.talk(["幣倍卡年費多少", "這期卡費多少？"])[-1]
        self.assertEqual(r["meta"]["skills"], ["bill"], "完整的問題不受上一題影響")

    def _kb_only_fx_fee(self):
        """0.26.4 起國外交易手續費由商品欄位的情境回答；這裡把那個情境拿掉（停用的情境會回「尚未開放」），測知識庫本身的引用規則。"""
        self.s.delete("skills", "fx_fee")

    def test_fx_fee_is_answered_from_product_fields(self):
        r = self.talk(["幣倍卡國外交易手續費多少"])[0]
        self.assertEqual(r["meta"]["skills"], ["fx_fee"])
        self.assertIn("1.5%", runtime.reply_text(r))
        self.assertTrue(any(a["source"] == "商品資料庫" and "國外交易手續費" in a["what"] for a in r["trace"]["accesses"]))

    def test_pointer_section_is_resolved_to_the_note_it_points_at(self):
        self._kb_only_fx_fee()
        a, b = self.talk(["幣倍卡國外交易手續費多少", "那年費呢"])
        self.assertIn("1.5%", runtime.reply_text(a))
        self.assertEqual(a["trace"]["retrieval"]["top"], "《海外刷卡手續費》〈手續費多少〉")
        self.assertIn("免年費", runtime.reply_text(b), "對象仍是客戶點名的幣倍卡，不是被引用的那篇")
        r = self.talk(["幣倍卡有海外回饋嗎"])[0]
        self.assertEqual(r["trace"]["retrieval"]["top"], "《永豐幣倍卡》〈回饋〉")

    def test_named_card_is_not_answered_from_another_card(self):
        r = self.talk(["保倍卡機場貴賓室"])[0]
        self.assertNotIn("免費 4 次", runtime.reply_text(r), "幣倍卡的權益不能拿來回答保倍卡")
        self.assertFalse(r["trace"].get("retrieval"))
        self._kb_only_fx_fee()
        r = self.talk(["DAWAY卡國外手續費多少"])[0]
        self.assertEqual(r["trace"]["retrieval"]["top"], "《海外刷卡手續費》〈手續費多少〉", "卡片筆記沒寫、常見問題有寫 → 引用常見問題")
        self.assertEqual(self.talk(["DAWAY卡國外回饋多少"])[0]["trace"]["retrieval"]["top"], "《永豐DAWAY卡》〈回饋〉")

    def test_smalltalk_gets_a_short_reply_and_is_not_logged_as_a_gap(self):
        for q, want in (("謝謝", "不客氣"), ("你好", "您好"), ("好的，謝謝！", "不客氣"), ("OK", "好的")):
            r = self.talk([q])[0]
            self.assertIn(want, runtime.reply_text(r), q)
            self.assertTrue(r["meta"]["ok"] and not r["meta"]["skills"], q)
        self.assertEqual(self.s.q("SELECT * FROM kb_gaps"), [])
        self.assertEqual(self.s.q("SELECT * FROM unmatched"), [])
        self.assertEqual(self.talk(["好的 那額度還剩多少"])[0]["meta"]["skills"], ["limit"], "夾著問題就照一般問題處理")
        a, b, c = self.talk(["下週去東京，刷哪張卡最划算？額度夠嗎？", "好", "大概 5 萬"], cid="C001")
        self.assertIn("好的", runtime.reply_text(b))
        self.assertEqual(c["meta"]["skills"], ["limit"], "寒暄不會打斷等待中的追問")

    def test_eval_separates_retrieval_from_answer(self):
        from fp import evals
        res = evals.run(self.s, save=False)
        d = {x["key"]: x for x in evals.dims(res["rows"])}
        self.assertEqual(d["retrieved"]["passed"], d["retrieved"]["total"])
        self.assertGreaterEqual(d["retrieved"]["total"], 12)
        k14 = next(r for r in res["rows"] if r["id"] == "k14")
        self.assertTrue(k14["ok"] and k14["retrieval"][0] == "《永豐幣倍卡》〈年費〉")
        t = {"id": "x1", "customer": "C002", "turns": ["幣倍卡年費多少"], "expect_contains": ["一萬元"]}
        row = evals.run_one(self.s, self.s.snapshot(), t)
        self.assertFalse(row["ok"])
        self.assertIn("檢索沒找對", row["why"])
        self.assertIs(row["checks"]["retrieved"], False)


class GraphTest(unittest.TestCase):
    """知識圖譜：由現有資料導出、沿著關係回答、圖上的接近程度。"""

    def setUp(self):
        from fp import llm
        llm.CONN = llm.Connection(env={"FP_LOCAL_LLM_URL": "http://127.0.0.1:9/v1"})
        self.s = server.make_store(":memory:", reset=True)

    def ask(self, q, cid="C002"):
        return runtime.turn(self.s, cid, q, session={}, log=False)

    def test_graph_is_derived_from_existing_data_and_every_edge_has_a_source(self):
        from fp import graph
        g = graph.build(self.s.snapshot())
        rel = lambda s, r, t: any(e["s"] == s and e["rel"] == r and e["t"] == t for e in g["edges"])  # noqa: E731
        self.assertTrue(rel("card:B", "applies", "campaign:K1") and rel("campaign:K1", "where", "region:OV"))
        self.assertTrue(rel("tier:大戶Plus", "bonus", "card:A") and rel("card:B", "described", "note:card-dual"))
        self.assertTrue(rel("note:card-dual", "links", "note:faq-fx-fee") and rel("region:JP", "part_of", "region:OV"))
        self.assertTrue(rel("offer:O5", "based_on", "campaign:K2"), "推薦規則的條件提到哪個活動，圖上就有一條關係")
        self.assertTrue(all(e["src"] and e["s"] in g["nodes"] and e["t"] in g["nodes"] for e in g["edges"]))
        self.assertNotIn("note:script-overseas", graph.build(self.s.snapshot(), "cust")["nodes"], "內部筆記不進對客的圖")
        self.assertNotIn("campaign:K3", graph.build(self.s.snapshot(), "cust")["nodes"], "還沒發布的活動不進對客的圖")

    def test_graph_follows_the_change_of_data(self):
        from fp import graph
        cfg = self.s.snapshot()
        cfg["campaigns"]["K1"]["end"] = "2026-11-01"  # 活動結束 → 對客的圖上就沒有這個活動，也不會沿著它回答
        self.assertNotIn("campaign:K1", graph.build(cfg, "cust")["nodes"])
        self.assertIsNone(graph.answer(cfg, "幣倍卡有什麼活動"))

    def test_relation_questions_are_answered_along_edges(self):
        r = self.ask("幣倍卡有什麼活動")
        self.assertEqual((r["trace"]["retrieval"]["top"], r["trace"]["retrieval"]["via"]), ("《幣倍卡精選通路加碼》〈概要〉", "graph"))
        self.assertIn("適用活動→ 幣倍卡精選通路加碼", r["trace"]["retrieval"]["path"])
        self.assertTrue(any(a["source"] == "關聯圖" for a in r["trace"]["accesses"]) if "accesses" in r["trace"] else True)
        r = self.ask("幣倍卡的活動上限多少")
        self.assertEqual(r["trace"]["retrieval"]["top"], "《幣倍卡精選通路加碼》〈活動期間與上限〉", "圖指到那一篇，再由問題挑段落")
        r = self.ask("幣倍卡精選通路加碼適用哪張卡")
        self.assertIn("適用 永豐幣倍卡", runtime.reply_text(r).replace("*", ""))
        r = self.ask("大戶Plus刷DAWHO卡回饋多少")
        txt = runtime.reply_text(r)
        self.assertIn("完成指定任務後加碼 4%", txt, "條件寫在筆記裡，圖只負責指到那一段")
        self.assertNotIn("2.5%", txt, "只留問到的那個等級")
        self.assertIn("來源：DAWHO現金回饋信用卡〈回饋〉", txt)
        self.assertIn("沒有加碼", runtime.reply_text(self.ask("大大刷DAWHO卡有加碼嗎")))

    def test_two_cards_are_compared_side_by_side_and_followup_is_not_carried(self):
        sess = {}
        r = runtime.turn(self.s, "C002", "DAWHO卡和幣倍卡差在哪", session=sess, log=False)
        txt = runtime.reply_text(r)
        for want in ("年費：NT$3,000", "機場貴賓室：無／一年 4 次", "幣倍卡精選通路加碼", "來源：DAWHO現金回饋信用卡、永豐幣倍卡〈商品比較〉"):
            self.assertIn(want, txt)
        self.assertNotIn("＋4%", txt, "等級加碼有條件，比較表不寫沒有條件的數字")
        r = runtime.turn(self.s, "C002", "那年費呢", session=sess, log=False)
        self.assertFalse(r["trace"]["understand"]["carried"], "剛比完兩張卡，「那…呢」不知道指哪一張")

    def test_graph_stays_out_of_ordinary_questions(self):
        from fp import graph
        cfg = self.s.snapshot()
        for q in ("幣倍卡年費多少", "大戶卡年費多少", "SPORT卡有活動嗎", "保倍卡跟幣倍卡哪張好", "大戶Plus 要怎麼升級", "這期卡費多少"):
            self.assertIsNone(graph.answer(cfg, q), q)
        self.assertEqual(self.ask("DAWAY卡升級DAWAY GO要什麼條件")["trace"]["retrieval"]["via"], "keyword", "檢索找得到就不用圖")  # 「LINE Pay 加碼多少」0.27.64 起由情境「行動支付優惠」回答
        self.assertEqual(self.ask("DAWAY卡有什麼優惠")["trace"]["retrieval"]["top"], "《永豐DAWAY卡》〈概要〉", "檢索找不到時，圖指回說明這個活動的筆記")

    def test_affinity_explains_itself_and_is_available_to_rules(self):
        from fp import expr, graph, reco
        from fp.connectors import MockBank
        cfg = self.s.snapshot()
        bank = MockBank(cfg)
        top = graph.affinity(cfg, bank, "C001")[0]
        self.assertEqual((top["name"], top["score"]), ("幣倍卡精選通路加碼", 1.0))
        self.assertIn("消費地區", top["path"])
        self.assertTrue(all(a["key"] not in ("A", "B") for a in graph.affinity(cfg, bank, "C001") if a["type"] == "card"), "已經持有的卡不列")
        fn = reco._funcs(cfg, bank, "C002", cfg["settings"]["business"]["today"])
        self.assertGreater(fn["affinity"]("B"), fn["affinity"]("C"))
        self.assertEqual(fn["affinity"]("A"), 0)
        expr.validate("affinity('C') > 0.5 and f.has['A']", reco.RULE_FUNCS)
        old, graph.SCORER = graph.SCORER, lambda g, start: {n: (1.0 if n == "card:D" else 0.1) for n in g["nodes"]}  # 換成別的分數來源（例如 GNN）
        try:
            self.assertEqual(graph.affinity(cfg, bank, "C002")[0]["name"], "SPORT 卡")
        finally:
            graph.SCORER = old
        v = graph.view(cfg, bank, "C001")
        self.assertIn("永豐保倍卡", v["orphans"])
        self.assertEqual(v["types"][0], {"id": "customer", "name": "客戶", "count": 1})


class VectorTest(unittest.TestCase):
    """語意向量檢索：預設關閉；開啟後補關鍵字找不到的換句話說，而且只靠向量找到的一定要模型確認。"""

    def setUp(self):
        import fake_llm
        from fp import llm, vectors
        self.llm, self.vectors = llm, vectors
        self.s = server.make_store(":memory:", reset=True)
        self.addCleanup(self.s.close)
        for nid in [k for k in self.s.snapshot()["notes"] if k.startswith("web-")]:  # 這組測的是語意檢索的機制：只用人工整理的筆記，結果才不隨官網擷取的內容變動
            self.s.delete("notes", nid)
        self.s._snap = None
        self.srv, self.seen = fake_llm.make(key="sk-x", model="gpt-x", cannot=("服務費", "房租"))
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/v1"
        llm.CONN = llm.Connection(env={"FP_LOCAL_LLM_URL": "http://127.0.0.1:9/v1"})
        self.addCleanup(lambda: setattr(llm, "CONN", llm.Connection(env={"FP_LOCAL_LLM_URL": "http://127.0.0.1:9/v1"})))
        vectors._CACHE.clear()

    def on(self):
        self.llm.CONN.update({"cloud": {"base_url": self.url, "model": "gpt-x"}, "api_key": "sk-x", "embed": {"model": "bge-m3"}})
        return self.vectors.sync(self.s)

    def ask(self, q, polish=True):
        r = runtime.turn(self.s, "C002", q, polish=polish)
        return runtime.reply_text(r), r

    def test_off_by_default_and_keyword_only_misses_a_paraphrase(self):
        self.assertFalse(self.vectors.status(self.s)["enabled"])
        self.assertIsNone(self.vectors.lookup(self.s, self.s.snapshot(), "機場休息室一年可以進去幾次"))
        text, r = self.ask("機場休息室一年可以進去幾次")
        self.assertIn("沒有把握", text)
        self.assertEqual(self.seen.get("embeds", 0), 0)

    def test_paraphrase_is_found_by_meaning_then_confirmed_by_the_model(self):
        out = self.on()
        self.assertEqual((out["total"], out["updated"]), (out["total"], out["total"]))
        text, r = self.ask("機場休息室一年可以進去幾次")
        self.assertIn("4 次", text)
        self.assertIn("來源：永豐幣倍卡〈機場貴賓室〉", text)
        self.assertTrue(any("語意相似" in a["result"] for a in r["trace"]["accesses"]))
        self.assertTrue(r["meta"]["ok"])
        self.assertIn("沒有把握", self.ask("機場休息室一年可以進去幾次", polish=False)[0])  # 沒有模型複核時不啟用（題庫基準不受影響）

    def test_vector_only_hit_is_dropped_when_the_model_says_it_cannot_answer(self):
        self.on()
        self.s.delete("skills", "fx_fee")  # 0.26.4 起這題由商品欄位情境回答；拿掉它才測得到「只靠向量」的路徑
        text, r = self.ask("出國刷卡會被收什麼服務費")     # 語意找得到段落，但假對話模型回「無法回答」
        self.assertIn("沒有把握", text)
        self.assertNotIn("來源：", text)
        self.assertFalse(r["meta"]["ok"])
        self.assertTrue(self.s.q("SELECT 1 FROM kb_gaps WHERE question LIKE '%服務費%'"))
        self.assertIn("沒有把握", self.ask("信用卡可以付房租嗎")[0])  # 語意找到不相干的段落、模型判斷答不了：照舊當成知識缺口

    def test_keyword_rank_breaks_ties_when_the_most_similar_section_is_wrong(self):
        self.on()
        cfg, q = self.s.snapshot(), "大戶要怎麼晉級到 Plus"
        vec = self.vectors.lookup(self.s, cfg, q)
        self.assertEqual(vec["hits"][0]["heading"], "DAWAY GO 怎麼升級")              # 假向量模型的第一名是錯的（別張卡的升級）
        from fp import semantic
        r = knowledge.search(cfg, q, semantic.understand(cfg, q), vec=vec)
        self.assertEqual((r["via"], r["top"]["title"], r["top"]["heading"]), ("vector", "DAWHO大戶分級制度", "大戶Plus 怎麼升級"))  # 關鍵字名次把對的段落排上來
        self.s.delete("skills", "tier")  # 0.27.76 起這題由理財 Agent 依客戶等級回答；拿掉它才測得到知識庫的排序
        self.assertIn("來源：DAWHO大戶分級制度〈大戶Plus 怎麼升級〉", self.ask(q)[0])

    def test_keyword_hits_keep_working_and_index_follows_note_changes(self):
        self.on()
        self.assertIn("來源：永豐幣倍卡〈年費〉", self.ask("幣倍卡年費多少")[0])
        n = self.s.snapshot()["notes"]["card-dual"]
        self.s.put("notes", "card-dual", dict(n, text=n["text"] + "\n\n## 道路救援\n\n每年 1 次免費道路救援。"), "test")
        out = self.vectors.sync(self.s)
        self.assertEqual((out["updated"], out["removed"]), (1, 0))                     # 只重算新增的小節
        self.s.put("notes", "card-dual", dict(n, status="草稿"), "test")
        self.assertGreater(self.vectors.sync(self.s)["removed"], 0)                    # 下架的筆記從索引移除

    def test_embedding_failure_falls_back_to_keywords(self):
        self.on()
        self.llm.CONN.update({"api_key": "wrong-key"})
        self.vectors._CACHE.clear()
        self.assertIn("來源：永豐幣倍卡〈年費〉", self.ask("幣倍卡年費多少", polish=False)[0])
        self.assertIsNone(self.vectors.lookup(self.s, self.s.snapshot(), "機場休息室一年可以進去幾次"))


class ImportTest(unittest.TestCase):
    def docx(self, body):
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("word/document.xml", '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>' + body + "</w:body></w:document>")
        return buf.getvalue()

    def test_word_headings_lists_and_tables_become_markdown_sections(self):
        from fp import importer
        p = lambda t, st="", num=False: f'<w:p><w:pPr>{f"<w:pStyle w:val={chr(34)}{st}{chr(34)}/>" if st else ""}{"<w:numPr/>" if num else ""}</w:pPr><w:r><w:t>{t}</w:t></w:r></w:p>'  # noqa: E731
        tbl = "<w:tbl>" + "".join("<w:tr>" + "".join(f"<w:tc>{p(c)}</w:tc>" for c in r) + "</w:tr>" for r in [["卡別", "年費"], ["正卡", "NT$3,000"]]) + "</w:tbl>"
        r = importer.convert("權益說明.docx", self.docx(p("永豐保倍卡權益", "Title") + p("回饋", "Heading1") + p("保費回饋最高 1.2%。") + p("需登錄", num=True) + p("年費", "1") + tbl))
        self.assertEqual((r["title"], r["sections"]), ("永豐保倍卡權益", ["回饋", "年費"]))
        self.assertIn("- 需登錄", r["text"])
        self.assertIn("| 正卡 | NT$3,000 |", r["text"])
        note = {"id": "x", "title": r["title"], "text": r["text"]}
        self.assertEqual([h for h, _ in knowledge.sections(note)][-2:], ["回饋", "年費"])   # 匯入後照小節切分，表格留在同一節

    def test_unsupported_files_are_refused_with_a_reason(self):
        from fp import importer
        for name, data, word in (("a.pdf", b"%PDF-1.7", "PDF"), ("a.docx", b"not a zip", "Word"), ("a.xlsx", b"x", "Excel"), ("a.pptx", b"x", "PowerPoint"), ("a.doc", b"x", "另存成 .docx"), ("a.zip", b"x", "支援的格式"),
                                 ("a.docx", self.docx('<!DOCTYPE x [<!ENTITY a "b">]>'), "")):
            with self.assertRaises(importer.Unsupported) as e:
                importer.convert(name, data)
            self.assertIn(word, str(e.exception))
        self.assertTrue(importer.convert("舊筆記.txt", "沒有小標的文字".encode("big5"))["warnings"])


    def pack(self, files):
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for name, xml in files.items():
                z.writestr(name, '<?xml version="1.0" encoding="UTF-8"?>' + xml)
        return buf.getvalue()

    def test_excel_sheets_become_sections_with_percent_and_date_restored(self):
        from fp import importer
        ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
        rel = '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Target="worksheets/sheet2.xml"/></Relationships>'
        data = self.pack({
            "xl/workbook.xml": f'<workbook {ns}><sheets><sheet name="手續費" sheetId="1" r:id="rId1"/><sheet name="內部" sheetId="2" state="hidden" r:id="rId2"/></sheets></workbook>',
            "xl/_rels/workbook.xml.rels": rel,
            "xl/sharedStrings.xml": f'<sst {ns}><si><t>項目</t></si><si><t>費率</t></si><si><t>生效日</t></si><si><r><t>國外交易</t></r><r><t>服務費</t></r><rPh><t>ㄍㄨㄛˊ</t></rPh></si></sst>',
            "xl/styles.xml": f'<styleSheet {ns}><numFmts><numFmt numFmtId="164" formatCode="yyyy/m/d"/></numFmts><cellXfs><xf numFmtId="0"/><xf numFmtId="10"/><xf numFmtId="164"/></cellXfs></styleSheet>',
            "xl/worksheets/sheet1.xml": f'<worksheet {ns}><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c><c r="D1" t="s"><v>2</v></c></row>'
                                        '<row r="2"><c r="A2" t="s"><v>3</v></c><c r="B2" s="1"><v>0.015</v></c><c r="C2"><v>100</v></c><c r="D2" s="2"><v>46023</v></c></row></sheetData></worksheet>',
            "xl/worksheets/sheet2.xml": f'<worksheet {ns}><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>不該匯入</t></is></c></row></sheetData></worksheet>'})
        r = importer.convert("費率表.xlsx", data)
        self.assertEqual((r["title"], r["sections"]), ("費率表", ["手續費"]))
        self.assertIn("| 項目 | 費率 |  | 生效日 |", r["text"])
        self.assertIn("| 國外交易服務費 | 1.5% | 100 | 2026-01-01 |", r["text"], "百分比與日期要還原成人看到的樣子，注音標記不算內容")
        self.assertNotIn("不該匯入", r["text"], "隱藏的工作表不匯入")

    def test_powerpoint_slides_become_sections(self):
        from fp import importer
        ns = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
        sp = lambda text, kind="": f'<p:sp><p:nvSpPr><p:nvPr>{f"<p:ph type={chr(34)}{kind}{chr(34)}/>" if kind else ""}</p:nvPr></p:nvSpPr><p:txBody>' + "".join(f"<a:p><a:r><a:t>{x}</a:t></a:r></a:p>" for x in text) + "</p:txBody></p:sp>"  # noqa: E731
        slide = lambda body: f'<p:sld {ns}><p:cSld><p:spTree>{body}</p:spTree></p:cSld></p:sld>'  # noqa: E731
        tbl = "<a:tbl>" + "".join("<a:tr>" + "".join(f"<a:tc><a:txBody><a:p><a:r><a:t>{c}</a:t></a:r></a:p></a:txBody></a:tc>" for c in r) + "</a:tr>" for r in [["通路", "回饋"], ["國外", "2%"]]) + "</a:tbl>"
        data = self.pack({
            "ppt/presentation.xml": f'<p:presentation {ns}><p:sldIdLst><p:sldId id="256" r:id="rId2"/><p:sldId id="257" r:id="rId1"/><p:sldId id="258" r:id="rId3"/></p:sldIdLst></p:presentation>',
            "ppt/_rels/presentation.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="slides/slide1.xml"/><Relationship Id="rId2" Target="slides/slide2.xml"/><Relationship Id="rId3" Target="slides/slide3.xml"/></Relationships>',
            "ppt/slides/slide2.xml": slide(sp(["幣倍卡權益"], "ctrTitle")),
            "ppt/slides/slide1.xml": slide(sp(["機場貴賓室"], "title") + sp(["一年免費 4 次", "單筆達 NT$30,000"], "body") + sp(["3"], "sldNum")),
            "ppt/slides/slide3.xml": slide(sp(["以官網公告為準"]) + f"<p:graphicFrame><a:graphic><a:graphicData>{tbl}</a:graphicData></a:graphic></p:graphicFrame>")})
        r = importer.convert("說明.pptx", data)
        self.assertEqual((r["title"], r["sections"]), ("幣倍卡權益", ["機場貴賓室", "第 3 頁"]), "依簡報的播放順序，封面當筆記名稱")
        self.assertIn("- 一年免費 4 次\n- 單筆達 NT$30,000", r["text"])
        self.assertIn("| 國外 | 2% |", r["text"])
        self.assertNotIn("- 3", r["text"], "頁碼不匯入")

    def test_web_page_keeps_the_article_and_drops_navigation(self):
        from fp import importer
        html = ('<html><head><title>永豐幣倍卡｜永豐銀行</title><script>var a="指令碼";</script><style>.a{}</style></head><body><nav><a>首頁</a></nav>'
                '<h1>永豐幣倍卡</h1><p>可選三種外幣。</p><h2>回饋</h2><ul><li>國內 <b>1%</b></li><li>國外 2%&nbsp;無上限</li></ul>'
                '<h3>費用</h3><table><tr><th>項目</th><th>金額</th></tr><tr><td>年費</td><td>首年免年費</td></tr></table><form><button>立即申辦</button></form><footer>版權所有</footer></body></html>')
        r = importer.convert("card.html", html.encode("utf-8"))
        self.assertEqual((r["title"], r["sections"]), ("永豐幣倍卡", ["回饋"]))
        self.assertIn("- 國內 1%\n- 國外 2% 無上限", r["text"])
        self.assertIn("### 費用", r["text"])
        self.assertIn("| 年費 | 首年免年費 |", r["text"])
        for bad in ("首頁", "指令碼", "立即申辦", "版權所有"):
            self.assertNotIn(bad, r["text"])
        big5 = '<html><head><meta charset="big5"><title>年費說明 - 永豐銀行</title></head><body><p>首年免年費。</p></body></html>'.encode("big5")
        self.assertEqual(importer.convert("a.htm", big5)["title"], "年費說明")

    def test_csv_and_numbered_plain_text(self):
        from fp import importer
        r = importer.convert("年費.csv", "卡別;年費;備註\n幣倍卡;0;\"電子帳單; 取消紙本\"\n".encode("cp950"))
        self.assertIn("| 幣倍卡 | 0 | 電子帳單; 取消紙本 |", r["text"])
        self.assertTrue(any("Big5" in w for w in r["warnings"]))
        txt = "分期付款約定事項\n\n一、申請資格\n持卡人年滿十八歲。\n\n二、分期期數\n可選 3、6、12 期，一、二期不適用。\n\n第三條 提前清償\n可隨時清償。\n"
        r = importer.convert("約定.txt", txt.encode("utf-8"))
        self.assertEqual((r["title"], r["sections"]), ("分期付款約定事項", ["一、申請資格", "二、分期期數", "第三條 提前清償"]))
        self.assertTrue(any("3 個小節" in w for w in r["warnings"]))
        self.assertEqual(importer.auto_headings("一、只有一個編號\n內文")[1], 0, "只有一個像標題的編號就不分段")

    def test_pdf_text_is_repaired_and_needs_an_optional_library(self):
        from unittest import mock
        from fp import importer
        pages = ["永豐銀⾏信⽤卡權益⼿冊\n第⼀條 年費\n正卡年費新臺幣三千元，申請電⼦帳單並取消紙本帳\n單期間免收年費，附卡⽐照辦理。\n- 1 -", "第⼆條 國外交易服務費\n加收百分之⼀點五。\n· 以收單地判斷\n2 / 2"]
        with mock.patch.object(importer, "_pdf_pages", return_value=pages):
            r = importer.convert("手冊.pdf", b"%PDF-1.7")
        self.assertEqual((r["title"], r["sections"]), ("永豐銀行信用卡權益手冊", ["第一條 年費", "第二條 國外交易服務費"]), "部首字元換回一般的字，才搜尋得到")
        self.assertIn("申請電子帳單並取消紙本帳單期間免收年費", r["text"], "被版面折斷的句子要接回去")
        self.assertIn("- 以收單地判斷", r["text"])
        self.assertNotIn("2 / 2", r["text"])
        self.assertTrue(any("對照原檔" in w for w in r["warnings"]))
        with mock.patch.dict(sys.modules, {"pypdf": None, "PyPDF2": None, "fitz": None}):
            with self.assertRaises(importer.Unsupported) as e:
                importer.convert("手冊.pdf", b"%PDF-1.7")
        self.assertIn("另存成 .docx", str(e.exception))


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
        head, mark, tail = base["text"].partition("\n## " + knowledge.OFFICIAL_MARK)  # 編輯加在人工整理的重點裡（官網原文那段重抓就會被覆蓋，不檢查）
        self.s.put("notes", "card-dual", dict(base, text=head + "\n\n## 其他說明\n\n" + "這是一段很長的說明。" * 60 + mark + tail), "test")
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
        # 「信用卡可以繳稅嗎」原本在這裡；官網全站擷取後知識庫真的有繳稅服務（卡友服務），改用「付房租」
        for q in ["房貸利率現在多少", "定存利率多少", "信用卡可以付房租嗎", "今天天氣好嗎", "怎麼申請信貸", "保倍卡可以用機場貴賓室嗎"]:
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
        self.assertIn("36,000", text)  # 答的是幣倍卡，不是她手上的 DAWHO 卡（150,000）
        self.assertNotIn("150,000", text)
        r = runtime.turn(self.s, "C002", "信用卡可以付房租嗎")
        self.assertFalse(r["meta"]["ok"])
        self.assertNotRegex(runtime.reply_text(r), r"\d+(\.\d+)?%")
        self.assertEqual(self.s.q("SELECT question,count FROM kb_gaps")[0]["question"], "信用卡可以付房租嗎")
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
        # 原本用「信用卡繳稅」當例子；官網全站擷取後知識庫已經有繳稅服務，改用知識庫沒有的「付房租」
        pm, mgr = U(self.s, "u_pm"), U(self.s, "u_mgr")
        note = {"title": "信用卡付房租", "type": "常見問題", "status": "已發布", "audience": "對客", "aliases": ["付房租"], "tags": [], "source": "", "source_level": "官網",
                "checked": "2026-11-27", "valid_from": "", "valid_to": "", "text": "# 信用卡付房租\n\n## 可以用信用卡付房租嗎\n- 可以，適用平台依官網公告。\n"}
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, pm, "notes", "n-rent", note)
        ch = governance.submit(self.s, pm, "notes", "n-rent", dict(note, source="測試"))
        self.assertEqual((ch["risk"], ch["status"]), ("中", "待覆核"))
        self.assertIn("沒有把握", runtime.reply_text(runtime.turn(self.s, "C002", "信用卡可以付房租嗎", log=False)))
        server._to_vault(governance.decide(self.s, mgr, ch["id"], True))
        self.assertIn("適用平台", runtime.reply_text(runtime.turn(self.s, "C002", "信用卡可以付房租嗎", log=False)))
        self.assertTrue(os.path.isfile(os.path.join(self.dir, "常見問題", "信用卡付房租.md")))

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
        a = population.build("S0000042", biz)
        population._cache.clear()
        self.assertEqual(json.dumps(a, ensure_ascii=False, sort_keys=True), json.dumps(population.build("S0000042", biz), ensure_ascii=False, sort_keys=True))
        self.assertEqual((population.norm("s42"), population.norm("42"), population.norm(" S0000042 ")), ("S0000042",) * 3)
        self.assertEqual([population.norm(x) for x in ("S0", "0", "X00001", "C001", "", str(population.N + 1), "S12345678")], [None] * 7)
        self.assertTrue(population.valid("S0000042") and not population.valid("S42"))
        for cid in ("S0000001", "S0500000", population.cid_of(population.N), "S0000077"):
            c = population.build(cid, biz)
            if any(k["id"] == "B" for k in c["cards"]):
                self.assertTrue(c["fx_account"], "持有幣倍卡一定要有外幣帳戶")
            r = runtime.turn(self.s, cid, "這期卡費多少？", log=False)
            self.assertIn("本期應繳", runtime.reply_text(r))
        self.assertIn("本期應繳", runtime.reply_text(runtime.turn(self.s, "s77", "這期卡費多少？", log=False)), "少打幾個零也找得到同一位")

    def test_detail_always_agrees_with_the_master_record(self):
        from fp import population
        biz = self.s.snapshot()["settings"]["business"]
        for n in (1, 42, 9999, 123456, 999999):
            m, c = population.master(n), population.build(population.cid_of(n), biz)
            self.assertEqual((c["name"], c["age"], c["county"], c["job"], c["tier"], c["salary"], c["pay_type"]), (m["name"], m["age"], m["county"], m["job"], m["tier"], m["salary"], m["pay"]))
            self.assertEqual(sum(c["assets"].values()), m["aum"], "資產各項加總要等於主檔的往來資產")
            self.assertEqual([k["id"] for k in c["cards"]], m["held"])
            self.assertEqual(sorted(c["loans"]), sorted(m["loans"]))
            if not m["active"]:
                self.assertEqual((c["tx"] and [t for t in c["tx"] if not t.get("region")], c["bill"]["amount"]), ([], 0), "近三個月沒刷卡的人不該有國內交易與帳單")
        self.assertEqual(population.master(42), population.master(42))
        self.assertNotIn("id_no", population.master(42))  # 不產生身分證字號、生日、地址、電話
        self.assertFalse({"id_no", "birthday", "phone", "address", "email"} & set(population.build("S0000042", biz)))

    def test_population_looks_like_a_retail_bank_customer_base(self):
        from collections import Counter
        from fp import population
        ms = [population.master(n) for n in range(1, 20001)]
        share = lambda f: sum(1 for m in ms if f(m)) / len(ms)  # noqa: E731
        aum = sorted(m["aum"] for m in ms)
        self.assertLess(aum[len(aum) // 2], 400_000, "多數客戶的往來資產不高")
        self.assertGreater(aum[int(len(aum) * 0.99)], 10_000_000, "少數客戶資產很高（長尾）")
        self.assertGreater(sum(aum[int(len(aum) * 0.9):]) / sum(aum), 0.5, "前一成客戶占了過半的資產")
        self.assertTrue(0.005 < share(lambda m: m["aum"] >= 10_000_000) < 0.03)
        self.assertTrue(0.45 < share(lambda m: m["tier"] == "大大") < 0.65 and 0.03 < share(lambda m: m["tier"] == "大戶Plus") < 0.12)
        self.assertTrue(0.70 < share(lambda m: m["active"]) < 0.85)
        self.assertTrue(0.03 < share(lambda m: m["pay"] == "使用循環") < 0.09 and share(lambda m: m["pay"] == "全額繳清") > 0.55)
        self.assertTrue(0.7 < share(lambda m: len(m["held"]) == 1) < 0.9)
        top = Counter(m["county"] for m in ms).most_common(6)
        self.assertEqual({c for c, _ in top}, {"新北市", "臺北市", "臺中市", "高雄市", "桃園市", "臺南市"})
        self.assertTrue(all(20 <= m["age"] <= 79 and 1 <= m["years"] <= m["age"] - 17 for m in ms))
        old, young = [m["aum"] for m in ms if m["age"] >= 55], [m["aum"] for m in ms if m["age"] < 30]
        self.assertGreater(sorted(old)[len(old) // 2], 3 * sorted(young)[len(young) // 2], "年紀大的資產中位數明顯較高")

    def test_index_supports_search_and_audience_counts(self):
        from fp import population
        st0 = population.index(self.s, n=1200)
        self.assertTrue(st0["ready"] and not st0["building"])
        st = population.stats(self.s)
        self.assertEqual((st["total"], sum(x["n"] for x in st["by_tier"]), sum(x["n"] for x in st["by_band"]), sum(x["n"] for x in st["by_age"])), (1200,) * 4)
        self.assertEqual(st["sample"], {"every": 1, "size": 1200})
        self.assertTrue(any(x["name"] == "幣倍卡推薦" for x in st["by_offer"]))
        self.assertEqual({x["name"] for x in st["by_segment"]} - {"小資客群", "理財客群", "高資產"}, set(), "客群依 Persona 規則算出來")
        self.assertEqual([x["name"] for x in st["by_ncards"]][0], "1 張")
        hit = population.search(self.s, tier="大戶Plus", card="A", limit=5)
        self.assertTrue(hit["count"] > 0 and all(x["tier"] == "大戶Plus" and "A" in x["cards"] for x in hit["items"]))
        self.assertEqual(population.search(self.s, q="s42")["items"][0]["id"], "S0000042")
        one = population.search(self.s, q="42")["items"][0]
        m = population.master(42)
        self.assertEqual((one["name"], one["county"], one["aum"], one["cards"]), (m["name"], m["county"], m["aum"], "、".join(m["held"])))
        by = population.search(self.s, county="臺北市", band="10–100 萬")
        self.assertTrue(by["count"] > 0 and all(x["county"] == "臺北市" and x["band"] == "10–100 萬" for x in by["items"]))
        self.assertEqual(population.search(self.s, offer="（無）")["count"], next(x["n"] for x in st["by_offer"] if x["name"] == "（無）"))

    def test_only_the_sample_is_scored_and_counts_are_scaled(self):
        from unittest import mock
        from fp import population
        with mock.patch.object(population, "SAMPLE_TARGET", 100):
            population.index(self.s, n=1000, force=True)
            st = population.stats(self.s)
            self.assertEqual(st["sample"], {"every": 10, "size": 100})
            self.assertEqual(sum(x["n"] for x in st["by_offer"]), 1000, "抽樣的人數放大回母體")
            r = population.search(self.s, offer=st["by_offer"][0]["name"])
            self.assertTrue(r["sampled"] and r["every"] == 10 and r["count"] * 10 == st["by_offer"][0]["n"])
            # 主檔沒變：只重算抽樣；客群定義變了：主檔要重算
            cfg = self.s.snapshot()
            sig = population.signature(cfg, 1000)
            cfg["rules"]["R2"]["enabled"] = False
            self.assertEqual(population.signature(cfg, 1000), sig)
            population.build_index(cfg, 1000)
            self.assertFalse(any(x["name"] == "幣倍卡推薦" for x in population.stats()["by_offer"]), "關掉規則後名單跟著變")
            cfg["personas"]["seg_mid"]["when"] = "f.aum >= 500000"
            self.assertNotEqual(population.signature(cfg, 1000), sig)
            before = next(x["n"] for x in st["by_segment"] if x["name"] == "理財客群")
            population.build_index(cfg, 1000)
            self.assertGreater(next(x["n"] for x in population.stats()["by_segment"] if x["name"] == "理財客群"), before)


if __name__ == "__main__":
    unittest.main()
