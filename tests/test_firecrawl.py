"""Firecrawl 轉接（tools/firecrawl_sinopac.py）：用假的 Firecrawl 服務測開工作、等結果、跟著 next 拿下一頁、舊版退回，以及轉成知識筆記。
不連網路：假服務跑在本機，官網頁面是寫死的範例。"""
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))
import firecrawl_sinopac as fc  # noqa: E402
import web_to_notes as w2n  # noqa: E402

B = "https://bank.sinopac.com/sinopacBT"
CARD_MD = ("# 永豐幣倍卡\n\n![卡面](https://bank.sinopac.com/x.png)\n\n海外實體消費最高 6% 現金回饋，[活動辦法](https://bank.sinopac.com/a.html)請見官網。"
           "持卡人刷卡享回饋，國外交易手續費 1.5%，年費首年免收，電子帳單期間免年費。信用卡回饋入帳依各期帳單。") * 3
LOAN_MD = "# 房屋貸款\n\n" + "\n\n".join(f"第 {i} 項：永豐銀行房屋貸款提供多種利率方案，申請條件與利率依官網公告為準，可洽各分行辦理（說明 {i}）。" for i in range(1, 6))
DOCS = [
    {"markdown": CARD_MD, "metadata": {"title": "永豐幣倍卡", "sourceURL": B + "/personal/credit-card/introduction/bankcard/cashback.html", "statusCode": 200}},
    {"markdown": LOAN_MD, "metadata": {"title": ["房屋貸款"], "sourceURL": B + "/personal/loan/mortgage.html", "statusCode": 200}},
    {"markdown": "信用卡約定條款 " * 40 + "持卡人應妥善保管信用卡。", "metadata": {"sourceURL": B + "/personal/credit-card/doc/%E7%B4%84%E5%AE%9A%E6%A2%9D%E6%AC%BE.pdf",
                                                                    "contentType": "application/pdf", "statusCode": 200}},
    {"markdown": "news", "metadata": {"title": "新聞稿", "sourceURL": B + "/news-center/2026.html", "statusCode": 200}},
    {"markdown": "x", "metadata": {"title": "外站", "sourceURL": "https://example.com/a", "statusCode": 200}},
    {"markdown": "not found", "metadata": {"title": "找不到", "sourceURL": B + "/gone.html", "statusCode": 404}},
]


class Fake(BaseHTTPRequestHandler):
    mode = "v2"  # v2／v1only／strict（不認得新參數回 400）
    polls = 0
    bodies = []

    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Fake.bodies.append((self.path, body))
        if Fake.mode == "v1only" and self.path.startswith("/v2/"):
            return self._send(404, {"error": "not found"})
        if Fake.mode == "strict" and "excludePaths" in body:
            return self._send(400, {"error": "Unrecognized key"})
        self._send(200, {"success": True, "id": "job1", "url": "http://x/v2/crawl/job1"})

    def do_GET(self):
        ver = self.path.split("/")[1]
        if self.path.endswith("/crawl/job1"):
            Fake.polls += 1
            if Fake.polls < 2:
                return self._send(200, {"status": "scraping", "total": 6, "completed": 2, "data": []})
            port = self.server.server_address[1]
            return self._send(200, {"status": "completed", "total": 6, "completed": 6, "data": DOCS[:3],
                                    "next": f"http://127.0.0.1:{port}/{ver}/crawl/job1?skip=3"})  # 完整網址
        if "skip=3" in self.path:
            return self._send(200, {"status": "completed", "data": DOCS[3:], "next": None})
        self._send(404, {})


class FirecrawlTest(unittest.TestCase):
    def setUp(self):
        Fake.polls, Fake.bodies = 0, []
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.api = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        Fake.mode = "v2"

    def run_crawl(self):
        ver, job = fc.start(self.api, 100, log=lambda *a, **k: None)
        return ver, fc.wait(self.api, ver, job, every=0, log=lambda *a, **k: None)

    def test_v2_crawl_follows_next_and_converts(self):
        ver, docs = self.run_crawl()
        self.assertEqual((ver, len(docs)), ("v2", 6))
        path, body = Fake.bodies[0]
        self.assertEqual(path, "/v2/crawl")
        self.assertTrue(body["url"].startswith("https://bank.sinopac.com/"))
        self.assertIn("pdf", body["scrapeOptions"]["parsers"])
        self.assertTrue(any("news-center" in x for x in body["excludePaths"]))
        out = fc.convert(docs, at="2026-12-04 10:00")
        by = {p["url"].rsplit("/", 1)[-1]: p for p in out["pages"]}
        self.assertEqual(set(by), {"cashback.html", "mortgage.html", "%E7%B4%84%E5%AE%9A%E6%A2%9D%E6%AC%BE.pdf"})  # 新聞稿、外站、404 不收
        self.assertEqual(by["cashback.html"]["area"], "信用卡")
        self.assertEqual(by["cashback.html"]["kind"], "卡片")
        self.assertNotIn("x.png", by["cashback.html"]["markdown"])  # 圖片與連結網址拿掉，只留文字
        self.assertIn("活動辦法請見官網", by["cashback.html"]["markdown"])
        self.assertEqual(by["mortgage.html"]["area"], "貸款")
        self.assertEqual(by["mortgage.html"]["title"], "房屋貸款")  # 標題是陣列也接得住
        pdf = by["%E7%B4%84%E5%AE%9A%E6%A2%9D%E6%AC%BE.pdf"]
        self.assertTrue(pdf["pdf"])
        self.assertEqual(pdf["title"], "約定條款")  # PDF 沒標題時用檔名
        self.assertEqual(out["areas"], {"信用卡": 2, "貸款": 1})

    def test_falls_back_to_v1_and_minimal_body(self):
        Fake.mode = "v1only"
        ver, docs = self.run_crawl()
        self.assertEqual((ver, len(docs)), ("v1", 6))
        self.assertNotIn("parsers", Fake.bodies[-1][1]["scrapeOptions"])  # v1 用最少參數
        Fake.mode, Fake.polls, Fake.bodies = "strict", 0, []
        ver, docs = self.run_crawl()
        self.assertEqual(ver, "v2")
        self.assertEqual([("excludePaths" in b) for _, b in Fake.bodies], [True, False])  # 400 之後用最少參數重送

    def test_notes_other_business_only_as_drafts(self):
        out = fc.convert(DOCS, at="2026-12-04 10:00")
        orig = w2n.card_names
        w2n.card_names = lambda: {}  # 不連官網
        try:
            notes, rep = w2n.build(out["pages"], [], "2026-12-04")
            self.assertFalse(any(n["source"].endswith("mortgage.html") for n in notes))  # 沒加 --all-site：只收信用卡
            self.assertTrue(any("非信用卡業務" in x["why"] for x in rep["off"]))
            notes, rep = w2n.build(out["pages"], [], "2026-12-04", all_site=True)
        finally:
            w2n.card_names = orig
        loan = [n for n in notes if n["source"].endswith("mortgage.html")][0]
        self.assertEqual(loan["status"], "草稿")  # 其他業務一律草稿，要有人發布才會被引用
        self.assertEqual(loan["aliases"], [])
        self.assertTrue({"官網擷取", "其他業務", "貸款"} <= set(loan["tags"]))
        card = [n for n in notes if n["source"].endswith("cashback.html")][0]
        self.assertEqual(card["status"], "已發布")
        self.assertTrue(all(n["id"].startswith("web-") for n in notes))
        self.assertEqual(rep["other"], 1)


if __name__ == "__main__":
    unittest.main()
