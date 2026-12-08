"""測試紀錄的保存與還原：只留人真的問過的、換版後放得回去、沒變不重寫、金鑰不外露。"""
import io
import json
import os
import sys
import unittest
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fp import backup, metrics, runtime, seed  # noqa: E402
from fp.store import Store  # noqa: E402


def fresh():
    s = Store()
    s.reset(seed.CONFIG)
    return s


class MemTarget:
    """假的保存位置（代替 GitHub）。"""
    def __init__(self):
        self.raw, self.puts = None, []

    def get(self):
        return self.raw

    def put(self, raw, message):
        self.raw = raw
        self.puts.append(message)
        return True


CFG = {"ok": True, "repo": "me/finpulse-records", "token": "ghp_secret_token_123", "branch": "main", "path": "finpulse/test-records.json.gz", "every": 300}


class BackupTest(unittest.TestCase):
    def setUp(self):
        backup.STATE.update(fingerprint="", last_ok="", last_error="", restored=None)

    def test_keeps_only_real_questions_and_restores_after_redeploy(self):
        a = fresh()
        metrics.simulate(a, 10)  # 模擬流量：不保存
        r1 = runtime.turn(a, "C001", "下週去東京，刷哪張卡最划算？額度夠嗎？", session={})
        runtime.turn(a, "C002", "信用卡可以付房租嗎", session={})  # 知識缺口
        a.x("INSERT INTO events(at,conv_id,type,data) VALUES(?,?,?,?)", ("t", r1["conv_id"], "feedback", json.dumps({"value": "down"})))
        t = MemTarget()
        self.assertTrue(backup.save(a, CFG, t))
        self.assertFalse(backup.save(a, CFG, t))  # 沒有新資料：不重寫
        self.assertEqual(len(t.puts), 1)
        data = backup.unpack(t.raw)
        self.assertEqual([c["text"] for c in data["tables"]["conversations"]], ["下週去東京，刷哪張卡最划算？額度夠嗎？", "信用卡可以付房租嗎"])
        self.assertEqual({e["conv_id"] for e in data["tables"]["traces"]}, {c["id"] for c in data["tables"]["conversations"]})
        # 換版：全新的資料庫（新版設定），從備份放回來；模擬流量不再產生
        b = fresh()
        counts = backup.restore_on_start(b, CFG, t)
        self.assertEqual(counts["conversations"], 2)
        self.assertEqual(b.q("SELECT question FROM kb_gaps")[0]["question"], "信用卡可以付房租嗎")
        self.assertTrue(b.q("SELECT 1 FROM events WHERE type='feedback' AND conv_id=?", (r1["conv_id"],)))
        self.assertTrue(b.q("SELECT spans FROM traces WHERE conv_id=?", (r1["conv_id"],)))
        self.assertTrue(b.q("SELECT 1 FROM audit WHERE action='還原測試紀錄'"))
        # 新的對話接在後面，編號不撞
        r3 = runtime.turn(b, "C003", "年費可以減免嗎？", session={})
        self.assertGreater(r3["conv_id"], max(c["id"] for c in data["tables"]["conversations"]))
        # 已經有實際對話就不再還原（不會重複）
        self.assertIsNone(backup.restore_on_start(b, CFG, t))
        self.assertEqual(b.q("SELECT COUNT(*) n FROM conversations")[0]["n"], 3)

    def test_restore_tolerates_schema_changes(self):
        a = fresh()
        runtime.turn(a, "C001", "這期卡費多少？", session={})
        data = backup.dump(a)
        data["tables"]["conversations"][0]["column_from_future"] = "x"  # 新版多的欄位：忽略
        del data["tables"]["conversations"][0]["usage_kind"]  # 舊版少的欄位：用預設值
        data["tables"]["audit"] = [{"id": 999, "action": "偽造"}]  # 不在清單的表：不放
        b = fresh()
        counts = backup.load(b, backup.unpack(backup.pack(data)))
        self.assertEqual(counts["conversations"], 1)
        self.assertNotIn("audit", counts)
        self.assertFalse(b.q("SELECT 1 FROM audit WHERE action='偽造'"))
        with self.assertRaises(ValueError):
            backup.unpack(backup.pack({"format": 99, "tables": {}}))

    def test_github_requests_and_token_never_leaks(self):
        calls = []

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def opener(req, timeout=0):
            calls.append((req.get_method(), req.full_url, dict(req.header_items()), req.data))
            if req.get_method() == "GET" and "raw" in req.get_header("Accept"):
                return Resp(b"raw-bytes")
            if req.get_method() == "GET":
                return Resp(json.dumps({"sha": "abc123"}).encode())
            return Resp(b"{}")
        g = backup.GitHub(CFG, opener)
        self.assertEqual(g.get(), b"raw-bytes")
        g.put(b"hello", "測試")
        put = [c for c in calls if c[0] == "PUT"][0]
        body = json.loads(put[3])
        self.assertEqual((body["sha"], body["branch"]), ("abc123", "main"))
        self.assertIn("/repos/me/finpulse-records/contents/finpulse/test-records.json.gz", put[1])
        self.assertEqual(put[2]["Authorization"], "Bearer " + CFG["token"])

        def denied(req, timeout=0):
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden " + CFG["token"], {}, io.BytesIO(b""))
        with self.assertRaises(RuntimeError) as e:
            backup.GitHub(CFG, denied).get()
        self.assertNotIn(CFG["token"], str(e.exception))
        self.assertIn("權限", str(e.exception))
        # 失敗記在狀態裡，不會讓服務掛掉；狀態也不含金鑰
        a = fresh()
        runtime.turn(a, "C001", "這期卡費多少？", session={})

        class Broken(MemTarget):
            def put(self, raw, message):
                raise RuntimeError("金鑰沒有寫入這個 repo 的權限")
        self.assertFalse(backup.save(a, CFG, Broken()))
        self.assertIn("備份失敗", backup.STATE["last_error"])
        self.assertNotIn(CFG["token"], json.dumps(backup.status(a), ensure_ascii=False))

    def test_config_needs_repo_and_token(self):
        self.assertFalse(backup.config({})["ok"])
        self.assertFalse(backup.config({"FP_BACKUP_REPO": "x", "FP_BACKUP_TOKEN": "t"})["ok"])
        c = backup.config({"FP_BACKUP_REPO": "me/r", "FP_BACKUP_TOKEN": "t", "FP_BACKUP_EVERY": "5"})
        self.assertTrue(c["ok"])
        self.assertEqual(c["every"], 60)  # 最快一分鐘一次


if __name__ == "__main__":
    unittest.main()
