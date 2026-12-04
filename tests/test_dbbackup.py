"""資料庫備份與還原演練（審查 V10）：線上備份檔完整、被改過驗得出來、只留最近幾份、多台一天只備份一次、
還原指令不覆蓋既有檔案、WAL 有開；監控、上線檢查、交接包都看得到。"""
import os
import shutil
import sys
import tempfile
import time
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402
from fp import dbbackup, governance, handoff, observe, readiness, runtime, seed  # noqa: E402
from fp.store import Store  # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import db_backup  # noqa: E402


class DbBackupTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.s = Store(os.path.join(self.d, "fp.db"))
        self.addCleanup(self.s.close)
        self.s.reset(seed.CONFIG)
        runtime.turn(self.s, "C001", "東京刷哪張卡", channel="cust")
        self.s.audit("測試", "測試動作", "a", "b")
        self.old = {k: os.environ.pop(k, None) for k in ("FP_DB_BACKUP_DIR", "FP_DB_BACKUP_KEEP", "FP_DB_BACKUP_HOUR")}
        self.addCleanup(self._env)

    def _env(self):
        for k, v in self.old.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v

    def test_wal(self):
        self.assertEqual(self.s.q("PRAGMA journal_mode")[0]["journal_mode"], "wal")

    def test_backup_verify_and_tamper(self):
        m = dbbackup.backup(self.s, os.path.join(self.d, "bk"), "t")
        self.assertEqual(oct(os.stat(m["path"]).st_mode & 0o777), "0o600", "備份含個資：只給程式帳號")
        v = dbbackup.verify(m["path"])
        self.assertTrue(v["ok"], v)
        self.assertEqual(len(v["steps"]), 6)
        with open(m["path"], "r+b") as f:  # 改掉一個位元組
            f.seek(5000)
            f.write(b"X")
        v2 = dbbackup.verify(m["path"])
        self.assertFalse(v2["ok"])
        self.assertFalse(v2["steps"][0]["ok"])

    def test_prune(self):
        bk = os.path.join(self.d, "bk")
        for i in range(4):
            m = dbbackup.backup(self.s, bk)
            os.rename(m["path"], os.path.join(bk, f"finpulse-2026120{i}-020000.db"))
            os.rename(m["path"][:-3] + ".json", os.path.join(bk, f"finpulse-2026120{i}-020000.json"))
        open(os.path.join(bk, "別的檔案.db"), "w").close()
        gone = dbbackup.prune(bk, 2)
        self.assertEqual(gone, ["finpulse-20261200-020000.db", "finpulse-20261201-020000.db"])
        self.assertTrue(os.path.exists(os.path.join(bk, "別的檔案.db")), "只刪平台自己產生的備份")

    def test_schedule_once_per_day(self):
        os.environ["FP_DB_BACKUP_DIR"] = os.path.join(self.d, "bk")
        os.environ["FP_DB_BACKUP_HOUR"] = "0"
        r1 = dbbackup.run_scheduled(self.s)
        self.assertTrue(r1 and r1["ok"])
        self.assertIsNone(dbbackup.run_scheduled(self.s), "今天已經備份過（另一台也一樣看得到）")
        self.assertGreater(dbbackup.last_ok_ts(self.s), 0)
        self.assertTrue(self.s.q("SELECT 1 FROM audit WHERE action='資料庫備份'"))

    def test_restore_cli(self):
        m = dbbackup.backup(self.s, os.path.join(self.d, "bk"))
        target = os.path.join(self.d, "restored.db")
        self.assertEqual(db_backup.main(["restore", m["path"], "--to", target]), 0)
        self.assertTrue(os.path.isfile(target))
        self.assertEqual(db_backup.main(["restore", m["path"], "--to", target]), 2, "不覆蓋既有檔案")
        r = Store(target)
        self.addCleanup(r.close)
        self.assertTrue(r.audit_verify()["ok"])
        self.assertEqual(db_backup.main(["verify", m["path"]]), 0)

    def test_restore_refuses_stale_wal(self):
        m = dbbackup.backup(self.s, os.path.join(self.d, "bk"))
        target = os.path.join(self.d, "fp2.db")
        open(target + "-wal", "wb").write(b"old")
        self.assertEqual(db_backup.main(["restore", m["path"], "--to", target]), 2, "旁邊殘留的 -wal 會蓋掉還原的內容")
        self.assertFalse(os.path.exists(target))

    def test_backup_under_writes_and_clean_dir(self):
        import threading
        stop = []
        w = Store(self.s.path)
        self.addCleanup(w.close)

        def writer():
            while not stop:
                w.x("INSERT INTO events(at, conv_id, type, data) VALUES('2026-12-04 10:00:00', NULL, 'x', '{}')")
                time.sleep(0.005)
        t = threading.Thread(target=writer)
        t.start()
        try:
            t0 = time.time()
            m = dbbackup.backup(self.s, os.path.join(self.d, "bk"))
            self.assertLess(time.time() - t0, 10, "寫入不斷時也要做得完")
        finally:
            stop.append(1)
            t.join()
        self.assertTrue(dbbackup.verify(m["path"], try_answer=False)["ok"])
        left = sorted(os.listdir(os.path.join(self.d, "bk")))
        self.assertEqual([f for f in left if f.endswith(("-wal", "-shm"))], [], "備份目錄不留 -wal／-shm")
        self.assertEqual(self.s.q("PRAGMA secure_delete")[0]["secure_delete"], 1)

    def test_drill_without_dir_leaves_nothing(self):
        r = dbbackup.drill(self.s, "t")
        self.assertTrue(r["verify"]["ok"])
        self.assertFalse(r["kept"])

    def test_visible(self):
        cfg = self.s.snapshot()
        self.assertIn("FinPulseBackupStale", [a["name"] for a in observe.alerts(cfg)])
        self.assertIn("finpulse_db_backup_last_success_seconds", observe.render(self.s))
        ids = {i["id"]: i for i in readiness.checks(self.s, cfg, {}, env={})}
        self.assertFalse(ids["db_backup"]["ok"])
        self.assertTrue(ids["db_wal"]["ok"])
        self.assertTrue(readiness.checks(self.s, cfg, {}, env={"FP_DB_BACKUP_DIR": "/backup"})[[i["id"] for i in readiness.checks(self.s, cfg, {}, env={})].index("db_backup")]["ok"])
        self.assertIn("資料庫壞了怎麼救", handoff._checklist(readiness.report(self.s, cfg, {})))
        names = [e[0] for e in handoff.ENV]
        for k in ("FP_DB_BACKUP_DIR", "FP_DB_BACKUP_KEEP", "FP_DB_BACKUP_HOUR", "FP_DB_WAL"):
            self.assertIn(k, names)


class RouteTest(unittest.TestCase):
    def setUp(self):
        server.make_store(":memory:", reset=True)
        self.addCleanup(server.STORE.close)

    def req(self, role):
        u = next(x for x in server.STORE.snapshot()["users"].values() if x["role"] == role)
        return types.SimpleNamespace(user=governance.user_of(server.STORE, u["id"]), auth_mode="demo", body={}, query={}, headers={}, client_ip="127.0.0.1")

    def test_roles(self):
        with self.assertRaises(governance.Forbidden):
            server.dbbackup_drill(self.req("pm"))
        r = server.dbbackup_drill(self.req("admin"))
        self.assertTrue(r["verify"]["ok"], r)
        self.assertTrue(server.STORE.q("SELECT 1 FROM audit WHERE action='資料庫備份與還原演練'"))
        g = server.dbbackup_get(self.req("pm"))
        self.assertFalse(g["can_drill"])
        self.assertTrue(g["drill"])
        time.sleep(0)


if __name__ == "__main__":
    unittest.main()
