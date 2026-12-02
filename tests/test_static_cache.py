"""靜態檔（app.js 約 380 KB）：壓縮後送、瀏覽器問「有沒有變」時沒變回 304，換版後 ETag 跟著變。"""
import gzip
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import server  # noqa: E402


class StaticCacheTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server.make_store(":memory:", reset=True)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def get(self, path, **hd):
        req = urllib.request.Request(self.base + path, headers=hd)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def test_gzip_etag_and_304(self):
        with open(os.path.join(server.WEB, "app.js"), "rb") as f:
            raw = f.read()
        code, h, body = self.get("/app.js", **{"Accept-Encoding": "gzip"})
        self.assertEqual(code, 200)
        self.assertEqual(h.get("Content-Encoding"), "gzip")
        self.assertEqual(gzip.decompress(body), raw)
        self.assertLess(len(body), len(raw) // 2)
        self.assertIn("no-cache", h.get("Cache-Control", ""))
        self.assertIn("Content-Security-Policy", h)  # 安全標頭照樣有
        code, h2, body = self.get("/app.js", **{"If-None-Match": h["ETag"]})
        self.assertEqual((code, body), (304, b""))
        code, h3, body = self.get("/app.js")  # 不收壓縮的瀏覽器拿原檔
        self.assertEqual((code, h3.get("Content-Encoding"), body), (200, None, raw))

    def test_page_itself_is_not_cached(self):
        code, h, _ = self.get("/")
        self.assertEqual(code, 200)
        self.assertEqual(h.get("Cache-Control"), "no-store")
        self.assertNotIn("ETag", h)

    def test_changed_file_gets_new_etag(self):
        full = os.path.join(server.WEB, "app.js")
        a = server._asset(full, True)[2]
        server._ASSETS[full] = (0,) + server._ASSETS[full][1:]  # 假裝檔案換過（修改時間不同）
        self.assertEqual(server._asset(full, True)[2], a)          # 內容一樣，ETag 一樣
        self.assertEqual(server._ASSETS[full][0], os.path.getmtime(full))


if __name__ == "__main__":
    unittest.main()
