"""設定庫與營運資料（SQLite）。

所有可管理的東西（Agent、情境、規則、護欄…）都是 docs 表裡的一份 JSON 文件，
每次變更留版本。對話、執行軌跡、事件、稽核紀錄另存。
"""
import json
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS docs(coll TEXT, id TEXT, body TEXT, version INTEGER, updated_at TEXT, updated_by TEXT, PRIMARY KEY(coll,id));
CREATE TABLE IF NOT EXISTS versions(coll TEXT, id TEXT, version INTEGER, body TEXT, at TEXT, by TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS changes(id INTEGER PRIMARY KEY AUTOINCREMENT, coll TEXT, doc_id TEXT, op TEXT, before TEXT, after TEXT,
  risk TEXT, title TEXT, detail TEXT, by TEXT, at TEXT, status TEXT, decided_by TEXT, decided_at TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, who TEXT, role TEXT, action TEXT, target TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS conversations(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, at TEXT, channel TEXT, customer_id TEXT,
  text TEXT, reply TEXT, agents TEXT, skills TEXT, ok INTEGER, risk TEXT, handoff INTEGER, latency_ms INTEGER, tokens INTEGER, cost REAL,
  guards TEXT, review_reason TEXT, review_status TEXT, review_by TEXT, review_note TEXT, simulated INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS traces(conv_id INTEGER PRIMARY KEY, spans TEXT);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, conv_id INTEGER, type TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, customer_id TEXT, channel TEXT, state TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS unmatched(term TEXT PRIMARY KEY, sample TEXT, customer TEXT, count INTEGER, at TEXT);
CREATE TABLE IF NOT EXISTS population(id TEXT PRIMARY KEY, name TEXT, age INTEGER, archetype TEXT, tier TEXT, segment TEXT, aum INTEGER, cards TEXT, personas TEXT, offer TEXT, consent INTEGER);
CREATE TABLE IF NOT EXISTS kb_gaps(question TEXT PRIMARY KEY, customer TEXT, channel TEXT, nearest TEXT, count INTEGER, at TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS kb_vectors(note_id TEXT, heading TEXT, hash TEXT, model TEXT, dim INTEGER, vec BLOB, at TEXT, PRIMARY KEY(note_id, heading));
CREATE TABLE IF NOT EXISTS judgeruns(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, by TEXT, model TEXT, summary TEXT, rows TEXT);
CREATE TABLE IF NOT EXISTS suggestions(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, key TEXT UNIQUE, title TEXT, payload TEXT, evidence TEXT,
  score REAL, confidence TEXT, source TEXT, status TEXT, at TEXT, decided_by TEXT, decided_at TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS learn_runs(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, by TEXT, conv_max INTEGER, summary TEXT);
CREATE TABLE IF NOT EXISTS evalruns(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, by TEXT, passed INTEGER, total INTEGER, rows TEXT);
"""


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


class Store:
    def __init__(self, path=":memory:"):
        self.path = path
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self._snap = None
        with self.lock:
            self.db.executescript(SCHEMA)
            self.db.commit()

    def close(self):
        with self.lock:
            self.db.close()

    # ---------- 基本 ----------
    def q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def x(self, sql, args=()):
        with self.lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur.lastrowid

    def is_empty(self):
        return not self.q("SELECT 1 FROM docs LIMIT 1")

    def reset(self, config, wipe=True):
        """載入初始設定。wipe=True 會清掉所有營運資料（對話、變更、稽核）。"""
        with self.lock:
            tables = ["docs", "versions"] + (["changes", "audit", "conversations", "traces", "events", "sessions", "unmatched", "evalruns", "kb_gaps", "suggestions", "learn_runs", "kb_vectors", "judgeruns"] if wipe else [])
            for t in tables:
                self.db.execute(f"DELETE FROM {t}")
            for coll, items in config.items():
                for doc in items:
                    body = json.dumps(doc, ensure_ascii=False)
                    self.db.execute("INSERT INTO docs VALUES(?,?,?,?,?,?)", (coll, doc["id"], body, 1, now(), "system"))
                    self.db.execute("INSERT INTO versions VALUES(?,?,?,?,?,?,?)", (coll, doc["id"], 1, body, now(), "system", "初始設定"))
            self.db.commit()
            self._snap = None

    # ---------- 設定文件 ----------
    def snapshot(self):
        """整份設定：{集合: {id: 文件}}。執行期只讀這份，不直接查表。"""
        with self.lock:
            if self._snap is None:
                snap = {}
                for r in self.db.execute("SELECT coll,id,body FROM docs ORDER BY rowid"):
                    snap.setdefault(r["coll"], {})[r["id"]] = json.loads(r["body"])
                self._snap = snap
            return self._snap

    def get(self, coll, id):
        return self.snapshot().get(coll, {}).get(id)

    def put(self, coll, id, body, by, note=""):
        with self.lock:
            row = self.db.execute("SELECT version FROM docs WHERE coll=? AND id=?", (coll, id)).fetchone()
            ver = (row["version"] + 1) if row else 1
            js = json.dumps(body, ensure_ascii=False)
            self.db.execute("INSERT OR REPLACE INTO docs VALUES(?,?,?,?,?,?)", (coll, id, js, ver, now(), by))
            self.db.execute("INSERT INTO versions VALUES(?,?,?,?,?,?,?)", (coll, id, ver, js, now(), by, note))
            self.db.commit()
            self._snap = None
            return ver

    def delete(self, coll, id):
        with self.lock:
            self.db.execute("DELETE FROM docs WHERE coll=? AND id=?", (coll, id))
            self.db.commit()
            self._snap = None

    def meta(self, coll):
        return {r["id"]: r for r in self.q("SELECT id,version,updated_at,updated_by FROM docs WHERE coll=?", (coll,))}

    def versions(self, coll, id):
        rows = self.q("SELECT version,body,at,by,note FROM versions WHERE coll=? AND id=? ORDER BY version DESC", (coll, id))
        for r in rows:
            r["body"] = json.loads(r["body"])
        return rows

    # ---------- 稽核 ----------
    def audit(self, user, action, target="", detail=""):
        who = user.get("name", "system") if isinstance(user, dict) else str(user)
        role = user.get("role_name", "") if isinstance(user, dict) else ""
        self.x("INSERT INTO audit(at,who,role,action,target,detail) VALUES(?,?,?,?,?,?)", (now(), who, role, action, target, detail))
