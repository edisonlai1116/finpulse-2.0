"""稽核鏈外部錨點（審查 V11）：刪最後幾筆、整條重算、整條換掉都驗得出來；示範重置看得出是重置；錨點不含稽核內容。"""
import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402
from fp import anchor, llm, observe, seed  # noqa: E402
from fp.store import Store  # noqa: E402

KEY = "audit-key-for-tests-0123456789-abcdef"


def _env(**kw):
    e = {k: v for k, v in os.environ.items() if k not in ("FP_AUDIT_ANCHOR", "FP_AUDIT_KEY")}
    e.update(kw)
    return e


class AnchorTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.s.reset(seed.CONFIG)
        for i in range(12):
            self.s.audit({"name": "黃經理", "role_name": "業務主管"}, "核准變更", f"#{i}", f"機密內容{i}")

    def test_tail_delete_caught_only_with_anchor(self):
        anchor.emit(self.s, "periodic")
        self.s.x("DELETE FROM audit WHERE id > (SELECT MAX(id) - 2 FROM audit)")
        self.s.audit("someone", "照常操作")  # 刪完之後又有人操作，剩下的鏈仍然接得起來
        self.assertTrue(self.s.audit_verify()["ok"], "只靠雜湊鏈抓不到刪尾（這就是要錨點的原因）")
        ck = anchor.check(self.s)
        self.assertFalse(ck["ok"])
        self.assertIn("錨點記過這一筆", ck["problems"][0]["what"])
        probs = anchor.tick(self.s)
        self.assertTrue(probs)
        self.assertFalse(anchor.status(self.s)["chain_ok"])
        anchor.tick(self.s)  # 同一個問題一小時只告警一次
        n = self.s.q("SELECT COUNT(*) n FROM audit WHERE action='告警：稽核紀錄驗證失敗'")[0]["n"]
        self.assertEqual(n, len({p["what"] for p in probs}))

    def test_recompute_without_key_caught(self):
        anchor.emit(self.s, "periodic")
        rows = self.s.q("SELECT * FROM audit ORDER BY id")
        prev = ""
        with self.s.lock:  # 有資料庫權限、沒有金鑰的人：改一筆後整條重算
            for r in rows:
                if r["id"] == rows[3]["id"]:
                    r["detail"] = "被改過"
                h = Store._digest(prev, r)
                self.s.db.execute("UPDATE audit SET detail=?, prev=?, hash=? WHERE id=?", (r["detail"], prev, h, r["id"]))
                prev = h
            self.s.db.commit()
        self.assertTrue(self.s.audit_verify()["ok"])
        ck = anchor.check(self.s)
        self.assertFalse(ck["ok"])
        self.assertIn("整條重算", ck["problems"][0]["what"])

    def test_reset_is_explained_and_clean_run_ok(self):
        anchor.emit(self.s, "periodic")
        self.assertTrue(anchor.check(self.s)["ok"])
        self.assertEqual(anchor.tick(self.s, full=True), [])
        self.s.reset(seed.CONFIG)  # 示範重置：先送「重置」錨點再清空
        self.s.audit("system", "重置示範資料")
        ck = anchor.check(self.s)
        self.assertTrue(ck["ok"], ck)
        self.assertGreaterEqual(ck["explained"], 1)
        self.assertEqual(anchor.tick(self.s), [])
        self.assertTrue(self.s.q("SELECT 1 FROM audit_anchors WHERE event='reset'"))

    def test_external_file_survives_db_tamper_and_signature(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "anchors.jsonl")
        with mock.patch.dict(os.environ, _env(FP_AUDIT_ANCHOR="file:" + path, FP_AUDIT_KEY=KEY), clear=True):
            s = Store(":memory:")
            s.reset(seed.CONFIG)
            for i in range(5):
                s.audit("u", "核准變更", str(i), "機密內容甲乙丙")
            a = anchor.emit(s, "periodic")
            self.assertTrue(a["sig"])
            line = open(path, encoding="utf-8").read()
            self.assertNotIn("機密內容甲乙丙", line)  # 錨點只有序號、筆數、指紋
            self.assertTrue(anchor.check(s)["ok"])
            # 有資料庫權限的人：刪尾＋把資料庫裡的錨點一起刪掉 → 外部檔案那份仍然抓得到
            s.x("DELETE FROM audit WHERE id = (SELECT MAX(id) FROM audit)")
            s.x("DELETE FROM audit_anchors")
            ck = anchor.check(s)
            self.assertFalse(ck["ok"])
            self.assertEqual(ck["external_checked"], 1)
            # 外部那份被改過：簽章對不上
            forged = json.loads(line)
            forged["seq"] = forged["seq"] - 1
            with open(path, "a", encoding="utf-8") as f:
                f.write("2026-12-04T10:00:00Z pod-1 " + json.dumps(forged, ensure_ascii=False) + "\n")
            self.assertTrue(any("簽章" in p["what"] for p in anchor.check(s)["problems"]))

    def test_offline_tool(self):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
        import audit_anchor_check
        d = tempfile.mkdtemp()
        db, path = os.path.join(d, "t.db"), os.path.join(d, "anchors.log")
        with mock.patch.dict(os.environ, _env(FP_AUDIT_ANCHOR="file:" + path), clear=True):
            s = Store(db)
            s.reset(seed.CONFIG)
            for i in range(4):
                s.audit("u", "act", str(i))
            anchor.emit(s, "periodic")
            self.assertTrue(audit_anchor_check.run(db, path)["ok"])
            s.x("DELETE FROM audit WHERE id = (SELECT MAX(id) FROM audit)")
            s.close()
            r = audit_anchor_check.run(db, path)
        self.assertFalse(r["ok"])
        self.assertTrue(r["chain"]["ok"])
        self.assertIn("鏈尾被刪", r["problems"][0]["what"])

    def test_unsigned_or_forged_reset_not_trusted(self):
        with mock.patch.dict(os.environ, _env(FP_AUDIT_KEY=KEY), clear=True):
            s = Store(":memory:")
            for i in range(4):
                s.audit("u", "act", str(i))
            a = anchor.emit(s, "periodic")
            cur = anchor.tail(s)
            get = lambda q: dict(s.q("SELECT id, hash FROM audit WHERE id=?", (q,))[0]) if s.q("SELECT 1 FROM audit WHERE id=?", (q,)) else None  # noqa: E731
            old = dict(a, genesis="舊鏈", seq=3)
            old["sig"] = anchor.sign(old, KEY)
            p, _, _ = anchor.check_anchors(get, cur, [old])
            self.assertIn("換掉", p[0]["what"])
            forged = {"type": anchor.TYPE, "v": 1, "at": "x", "seq": 999999, "count": 1, "head": "", "genesis": "舊鏈", "event": "reset"}  # 沒簽章的「重置」
            p, _, explained = anchor.check_anchors(get, cur, [old, forged])
            self.assertEqual(explained, 0)
            self.assertTrue(any("換掉" in x["what"] for x in p))
            self.assertTrue(any("沒有簽章" in x["what"] for x in p))
            forged["sig"] = anchor.sign(forged, KEY)  # 有正確簽章的重置才能解釋
            p, _, explained = anchor.check_anchors(get, cur, [old, forged])
            self.assertEqual(p, [])
            self.assertGreaterEqual(explained, 1)

    def test_two_connections_do_not_fork_chain(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "t.db")
        a, b = Store(path), Store(path)
        a.db.execute("PRAGMA busy_timeout=5000")
        b.db.execute("PRAGMA busy_timeout=5000")

        def w(s, tag):
            for i in range(150):
                s.audit("u", tag, str(i))
        ts = [threading.Thread(target=w, args=(x, t)) for x, t in ((a, "A"), (b, "B"))]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertTrue(a.audit_verify()["ok"])  # 多台共用資料庫：先拿寫入鎖再讀上一筆，鏈不分叉
        a.close()
        b.close()

    def test_prod_refuses_auto_reset_of_used_db(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "p.db")
        s = server.make_store(path, reset=True)
        s.audit("u", "核准變更", "#1")
        s.x("DELETE FROM docs")
        s.close()
        with mock.patch.dict(os.environ, {"FP_ENV": "prod"}):
            with self.assertRaises(SystemExit):
                server.make_store(path)
        s = Store(path)
        self.assertTrue(s.q("SELECT 1 FROM audit WHERE action='核准變更'"))  # 稽核沒被清掉
        s.close()

    def test_parse_line_with_log_prefix(self):
        a = anchor.parse_line('2026-12-04T10:00:00Z stdout F {"type": "finpulse.audit_anchor", "seq": 3}')
        self.assertEqual(a["seq"], 3)
        self.assertIsNone(anchor.parse_line('{"type": "other"}'))
        self.assertIsNone(anchor.parse_line("not json {"))

    def test_sinks_parse(self):
        ok, bad = anchor.sinks({"FP_AUDIT_ANCHOR": "log, file:/var/log/a.jsonl, https://siem/x, http://evil.example/x, <請填入>"})
        self.assertEqual([k for k, _ in ok], ["log", "file", "http"])
        self.assertEqual(len(bad), 2)
        self.assertFalse(any("siem" in x for x in anchor.describe({"FP_AUDIT_ANCHOR": "https://siem/x"})))

    def test_drill_on_copy(self):
        n0 = self.s.q("SELECT COUNT(*) n FROM audit")[0]["n"]
        with mock.patch.dict(os.environ, _env(), clear=True):
            d = anchor.drill(self.s)
        self.assertEqual(len(d["cases"]), 5)
        by = {c["name"]: c for c in d["cases"]}
        self.assertTrue(by["改一筆內容"]["chain_ok"])
        self.assertTrue(by["刪中間一筆"]["chain_ok"])
        tail = by["刪最後兩筆，之後照常寫入"]
        self.assertFalse(tail["chain_ok"])
        self.assertTrue(tail["caught"])
        self.assertTrue(by["改一筆後整條重算"]["caught"])
        self.assertFalse(by["刪最後兩筆，連資料庫裡的錨點一起改"]["caught"])  # 沒送到外部就照實說抓不到
        with mock.patch.dict(os.environ, _env(FP_AUDIT_ANCHOR="log", FP_AUDIT_KEY=KEY), clear=True):
            d = anchor.drill(self.s)
        self.assertFalse(d["cases"][-1]["caught"])  # 只送日誌平台：平台讀不回來，第五種要靠離線比對（照實寫）
        self.assertIn("離線比對", d["cases"][-1]["anchor"])
        with mock.patch.dict(os.environ, _env(FP_AUDIT_ANCHOR="file:" + os.path.join(tempfile.mkdtemp(), "a.jsonl"), FP_AUDIT_KEY=KEY), clear=True):
            d = anchor.drill(self.s)
        self.assertTrue(all(c["caught"] for c in d["cases"]))
        self.assertTrue({c["name"]: c for c in d["cases"]}["改一筆後整條重算"]["chain_ok"])  # 有金鑰時重算不出來
        self.assertEqual(self.s.q("SELECT COUNT(*) n FROM audit")[0]["n"], n0)  # 不動正式紀錄


class AnchorApiTest(unittest.TestCase):
    def setUp(self):
        server.make_store(":memory:", reset=True)
        llm.CONN = llm.Connection(env={})
        observe.reset()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self._down)

    def _down(self):
        self.srv.shutdown()
        self.srv.server_close()
        server.STORE.close()

    def get(self, path, user="u_audit"):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", path, headers={"X-User": user})
        r = c.getresponse()
        body = json.loads(r.read())
        c.close()
        return r.status, body

    def test_verify_drill_and_metrics(self):
        server.STORE.audit("u", "核准變更", "#1")
        anchor.emit(server.STORE, "periodic")
        st, v = self.get("/api/audit/verify")
        self.assertEqual(st, 200)
        self.assertTrue(v["ok"] and v["anchor"]["ok"] and v["chain_ok"])
        st, a = self.get("/api/audit")
        self.assertIn("anchor", a)
        self.assertGreaterEqual(a["anchor"]["anchors"], 1)
        st, d = self.get("/api/audit/drill")  # 稽核（唯讀）角色也能做：只讀副本
        self.assertEqual(st, 200)
        self.assertEqual(len(d["cases"]), 5)
        server.STORE.x("DELETE FROM audit WHERE id = (SELECT MAX(id) FROM audit)")
        st, v = self.get("/api/audit/verify")
        self.assertTrue(v["chain_ok"])
        self.assertFalse(v["ok"])
        anchor.tick(server.STORE)
        txt = observe.render(server.STORE)
        self.assertIn("finpulse_audit_chain_ok 0", txt)
        self.assertTrue(any(a["name"] == "FinPulseAuditTampered" and a["firing"] for a in observe.view(server.STORE, server.STORE.snapshot())["alerts"]))


if __name__ == "__main__":
    unittest.main()
