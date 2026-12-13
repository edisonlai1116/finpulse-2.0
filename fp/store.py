"""設定庫與營運資料（SQLite）。

所有可管理的東西（Agent、情境、規則、護欄…）都是 docs 表裡的一份 JSON 文件，
每次變更留版本。對話、執行軌跡、事件、稽核紀錄另存。
"""
import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_replies(id TEXT PRIMARY KEY, at REAL, owner TEXT, status TEXT, result TEXT, sid TEXT);
CREATE TABLE IF NOT EXISTS docs(coll TEXT, id TEXT, body TEXT, version INTEGER, updated_at TEXT, updated_by TEXT, PRIMARY KEY(coll,id));
CREATE TABLE IF NOT EXISTS versions(coll TEXT, id TEXT, version INTEGER, body TEXT, at TEXT, by TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS changes(id INTEGER PRIMARY KEY AUTOINCREMENT, coll TEXT, doc_id TEXT, op TEXT, before TEXT, after TEXT,
  risk TEXT, title TEXT, detail TEXT, by TEXT, at TEXT, status TEXT, decided_by TEXT, decided_at TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, who TEXT, role TEXT, action TEXT, target TEXT, detail TEXT, prev TEXT, hash TEXT);
CREATE TABLE IF NOT EXISTS conversations(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, at TEXT, channel TEXT, customer_id TEXT,
  text TEXT, reply TEXT, agents TEXT, skills TEXT, ok INTEGER, risk TEXT, handoff INTEGER, latency_ms INTEGER, tokens INTEGER, cost REAL,
  guards TEXT, review_reason TEXT, review_status TEXT, review_by TEXT, review_note TEXT, simulated INTEGER DEFAULT 0, ab TEXT DEFAULT '', usage_kind TEXT DEFAULT 'est', purged INTEGER DEFAULT 0, preview INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS traces(conv_id INTEGER PRIMARY KEY, spans TEXT);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, conv_id INTEGER, type TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, customer_id TEXT, channel TEXT, state TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS unmatched(term TEXT PRIMARY KEY, sample TEXT, customer TEXT, count INTEGER, at TEXT);
DROP TABLE IF EXISTS population;  -- 舊版把一萬位模擬客戶的索引放在這裡；現在在獨立的索引檔（見 fp/population.py）
CREATE TABLE IF NOT EXISTS conv_refs(ref TEXT PRIMARY KEY, conv_id INTEGER UNIQUE);
CREATE TABLE IF NOT EXISTS kb_gaps(question TEXT PRIMARY KEY, customer TEXT, channel TEXT, nearest TEXT, count INTEGER, at TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS kb_vectors(note_id TEXT, heading TEXT, hash TEXT, model TEXT, dim INTEGER, vec BLOB, at TEXT, PRIMARY KEY(note_id, heading));
CREATE TABLE IF NOT EXISTS judgeruns(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, by TEXT, model TEXT, summary TEXT, rows TEXT);
CREATE TABLE IF NOT EXISTS suggestions(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, key TEXT UNIQUE, title TEXT, payload TEXT, evidence TEXT,
  score REAL, confidence TEXT, source TEXT, status TEXT, at TEXT, decided_by TEXT, decided_at TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS learn_runs(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, by TEXT, conv_max INTEGER, summary TEXT);
CREATE TABLE IF NOT EXISTS nudges_sent(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, customer_id TEXT, rule_id TEXT, event TEXT, status TEXT, reason TEXT, text TEXT, ask TEXT, cta TEXT,
  opened_at TEXT, simulated INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS cust_prefs(customer_id TEXT, key TEXT, value TEXT, at TEXT, via TEXT, conv_id INTEGER, PRIMARY KEY(customer_id, key));
CREATE TABLE IF NOT EXISTS consents(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, customer_id TEXT, action TEXT, tool TEXT, shown TEXT, channel TEXT, conv_id INTEGER, by TEXT, result TEXT, asked_at TEXT, ask_id INTEGER, verified TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS consent_asks(id INTEGER PRIMARY KEY AUTOINCREMENT, hash TEXT UNIQUE, at TEXT, exp REAL, customer_id TEXT, action TEXT, channel TEXT, conv_id INTEGER, by TEXT, shown TEXT, used_at TEXT, target TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS redteam_runs(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, by TEXT, passed INTEGER, total INTEGER, report TEXT);
CREATE TABLE IF NOT EXISTS ab_log(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, exp TEXT, arm TEXT, customer_id TEXT, kind TEXT, conv_id INTEGER, simulated INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS ab_log_cust ON ab_log(exp, customer_id, kind);
CREATE TABLE IF NOT EXISTS ab_conv(conv_id INTEGER, exp TEXT, arm TEXT);
CREATE TABLE IF NOT EXISTS reco_funnel(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, customer_id TEXT, offer TEXT, rule TEXT, seg TEXT, tags TEXT, tone TEXT, arm TEXT,
  stage TEXT, via TEXT, conv_id INTEGER, simulated INTEGER DEFAULT 0);  -- 交叉銷售成效：推薦被看到 → 點擊 → 申辦／登錄（fp/funnel.py）
CREATE TABLE IF NOT EXISTS shadow_runs(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, conv_id INTEGER, agent TEXT, channel TEXT, simulated INTEGER DEFAULT 0,
  live_agents TEXT, live_skills TEXT, live_ok INTEGER, live_handoff INTEGER, live_ms INTEGER, sh_agents TEXT, sh_skills TEXT, sh_ok INTEGER, sh_handoff INTEGER, sh_ms INTEGER,
  sh_reply TEXT, error INTEGER DEFAULT 0, verdict TEXT DEFAULT '', verdict_by TEXT DEFAULT '');  -- 影子試跑：新 Agent 對同一句話的回答（不給客戶看），和現行回答並排比（fp/shadow.py）
CREATE INDEX IF NOT EXISTS shadow_agent ON shadow_runs(agent, id);
CREATE INDEX IF NOT EXISTS shadow_conv ON shadow_runs(conv_id);
CREATE INDEX IF NOT EXISTS funnel_cust ON reco_funnel(customer_id, offer, stage, at);
CREATE INDEX IF NOT EXISTS funnel_at ON reco_funnel(at, stage);
CREATE INDEX IF NOT EXISTS ab_conv_exp ON ab_conv(exp, conv_id);
CREATE INDEX IF NOT EXISTS events_conv ON events(conv_id, type);
CREATE TABLE IF NOT EXISTS evalruns(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, by TEXT, passed INTEGER, total INTEGER, rows TEXT);
CREATE TABLE IF NOT EXISTS rollup(k TEXT PRIMARY KEY, v REAL);  -- 監控的累計計數器（fp/rollup.py），由對話紀錄導出、可整份重算
CREATE TABLE IF NOT EXISTS audit_anchors(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, seq INTEGER, count INTEGER, head TEXT, genesis TEXT, event TEXT, sig TEXT, sinks TEXT);  -- 稽核鏈尾的錨點（fp/anchor.py）；示範重置也不清，才看得出重置過
CREATE INDEX IF NOT EXISTS conv_sim ON conversations(simulated);
CREATE INDEX IF NOT EXISTS conv_session ON conversations(session_id, id);  -- 對話接續時核對這段對話是哪個 API 用戶端開的
CREATE INDEX IF NOT EXISTS conv_review ON conversations(review_status);
CREATE INDEX IF NOT EXISTS conv_report ON conversations(simulated, session_id, ok, handoff, channel, skills, usage_kind, latency_ms, tokens, cost, review_status, at, guards);  -- 成效報告的彙總只讀這個索引，不讀問題與回覆全文（fp/report.py）
CREATE INDEX IF NOT EXISTS events_type ON events(type);
CREATE INDEX IF NOT EXISTS audit_action ON audit(action);
"""

# 要等舊資料庫補完欄位才能建的索引（保存期限，fp/retention.py）：conv_live 只放還沒去識別化的對話，夜間清理不必掃過幾年的舊資料
LATE = """
CREATE INDEX IF NOT EXISTS conv_live ON conversations(at) WHERE purged=0;
CREATE INDEX IF NOT EXISTS conv_at ON conversations(at);
CREATE INDEX IF NOT EXISTS events_at ON events(at);
CREATE INDEX IF NOT EXISTS nudges_at ON nudges_sent(at);
CREATE INDEX IF NOT EXISTS sessions_upd ON sessions(updated_at);
CREATE INDEX IF NOT EXISTS consents_at ON consents(at);
CREATE INDEX IF NOT EXISTS cust_prefs_at ON cust_prefs(at);
CREATE INDEX IF NOT EXISTS ab_log_at ON ab_log(at);
CREATE INDEX IF NOT EXISTS shadow_at ON shadow_runs(at);
CREATE TABLE IF NOT EXISTS sysmeta(k TEXT PRIMARY KEY, v TEXT);
"""


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


class Store:
    def __init__(self, path=":memory:"):
        self.path = path
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        if path != ":memory:" and os.environ.get("FP_DB_WAL", "1") != "0":
            # WAL：寫入先記在日誌檔，讀的人不用等寫的人（線上備份、離線比對工具讀資料庫時不擋客戶發問）；當機後自動重播，不會半套
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA busy_timeout=5000")
        self.db.execute("PRAGMA secure_delete=ON")  # 刪掉或去識別化的內容當場清零：空頁裡不殘留客戶原話，備份也不會帶出去
        self.lock = threading.RLock()
        self._snap = None
        self.on_audit = None  # 寫完一筆稽核後呼叫（fp/anchor.py 用來在幾秒內送出錨點）
        self.rev = 0  # 設定每重新載入一次就加一；畫面用它判斷手上的清單還是不是最新的
        with self.lock:
            self.db.executescript(SCHEMA)
            if "hash" not in [r["name"] for r in self.db.execute("PRAGMA table_info(audit)")]:  # 舊版資料庫：補上雜湊鏈欄位並回填
                self.db.execute("ALTER TABLE audit ADD COLUMN prev TEXT")
                self.db.execute("ALTER TABLE audit ADD COLUMN hash TEXT")
            if "asked_at" not in [r["name"] for r in self.db.execute("PRAGMA table_info(consents)")]:  # 舊版資料庫：同意紀錄補上「顯示確認的時間」
                self.db.execute("ALTER TABLE consents ADD COLUMN asked_at TEXT")
                self.db.execute("ALTER TABLE consents ADD COLUMN ask_id INTEGER")
            if "target" not in [r["name"] for r in self.db.execute("PRAGMA table_info(consent_asks)")]:  # 舊版資料庫：確認時就記下要辦哪幾張卡
                self.db.execute("ALTER TABLE consent_asks ADD COLUMN target TEXT DEFAULT ''")
            if "verified" not in [r["name"] for r in self.db.execute("PRAGMA table_info(consents)")]:  # 舊版資料庫：同意紀錄補上「用了哪種交易驗證」
                self.db.execute("ALTER TABLE consents ADD COLUMN verified TEXT DEFAULT ''")
            if "ab" not in [r["name"] for r in self.db.execute("PRAGMA table_info(conversations)")]:  # 舊版資料庫：補上灰度分組欄位
                self.db.execute("ALTER TABLE conversations ADD COLUMN ab TEXT DEFAULT ''")
            if "usage_kind" not in [r["name"] for r in self.db.execute("PRAGMA table_info(conversations)")]:  # 舊版資料庫：之前的用量與回覆時間是估算值，標成 est，不算進成效報告
                self.db.execute("ALTER TABLE conversations ADD COLUMN usage_kind TEXT DEFAULT 'est'")
            if "purged" not in [r["name"] for r in self.db.execute("PRAGMA table_info(conversations)")]:  # 舊版資料庫：保存期限到期去識別化的標記（fp/retention.py）
                self.db.execute("ALTER TABLE conversations ADD COLUMN purged INTEGER DEFAULT 0")
            if "preview" not in [r["name"] for r in self.db.execute("PRAGMA table_info(conversations)")]:  # 舊版資料庫：後台同仁在對話體驗預覽的標記（需求與驗收卡不算實際問題，fp/charter.py）
                self.db.execute("ALTER TABLE conversations ADD COLUMN preview INTEGER DEFAULT 0")
            self.db.executescript(LATE)
            self.db.commit()
            self._seal()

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

    def bump(self, insert_sql, insert_args, update_sql, update_args):
        """「沒有就新增、有就累加」一次做完（審查 U2）：先 INSERT OR IGNORE，沒新增到才 UPDATE。
        不用「先查再新增」——兩個請求同時問同一題時會撞唯一鍵。也不用 ON CONFLICT（舊版 SQLite 不支援）。"""
        with self.lock:
            cur = self.db.execute(insert_sql.replace("INSERT INTO", "INSERT OR IGNORE INTO", 1), insert_args)
            if cur.rowcount == 0:
                self.db.execute(update_sql, update_args)
            self.db.commit()
            return cur.rowcount == 1

    def is_empty(self):
        return not self.q("SELECT 1 FROM docs LIMIT 1")

    def reset(self, config, wipe=True):
        """載入初始設定。wipe=True 會清掉所有營運資料（對話、變更、稽核）。"""
        if wipe:
            from . import anchor
            anchor.before_reset(self)  # 清空稽核之前先送一個「重置」錨點：之後拿舊錨點來對，看得出是重置、不是被換掉
        with self.lock:
            tables = ["docs", "versions"] + (["changes", "audit", "conversations", "traces", "events", "sessions", "unmatched", "evalruns", "kb_gaps", "suggestions", "learn_runs", "kb_vectors", "judgeruns", "nudges_sent", "cust_prefs", "consents", "consent_asks", "redteam_runs", "ab_log", "ab_conv", "reco_funnel", "shadow_runs", "conv_refs", "rollup"] if wipe else [])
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
                self.rev += 1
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
    # 每筆紀錄帶著「上一筆的指紋」算出自己的指紋，串成一條鏈：中間任何一筆被改、被刪、被插入，後面全部對不起來。
    # 設了環境變數 FP_AUDIT_KEY 就用金鑰簽章（HMAC），只拿到資料庫的人也無法重算整條鏈。
    @staticmethod
    def _digest(prev, row):
        msg = "\x1f".join([prev or ""] + [str(row[k] or "") for k in ("at", "who", "role", "action", "target", "detail")]).encode("utf-8")
        key = os.environ.get("FP_AUDIT_KEY", "")
        return hmac.new(key.encode("utf-8"), msg, hashlib.sha256).hexdigest() if key else hashlib.sha256(msg).hexdigest()

    def _seal(self):
        """把還沒有指紋的紀錄（舊版留下的）接到鏈上。"""
        with self.lock:
            rows = self.db.execute("SELECT * FROM audit WHERE hash IS NULL ORDER BY id").fetchall()
            if not rows:
                return
            last = self.db.execute("SELECT hash FROM audit WHERE id < ? AND hash IS NOT NULL ORDER BY id DESC LIMIT 1", (rows[0]["id"],)).fetchone()
            prev = last["hash"] if last else ""
            for r in rows:
                h = self._digest(prev, r)
                self.db.execute("UPDATE audit SET prev=?, hash=? WHERE id=?", (prev, h, r["id"]))
                prev = h
            self.db.commit()

    def audit(self, user, action, target="", detail=""):
        who = user.get("name", "system") if isinstance(user, dict) else str(user)
        role = user.get("role_name", "") if isinstance(user, dict) else ""
        with self.lock:
            if self.db.in_transaction:
                self.db.commit()
            self.db.execute("BEGIN IMMEDIATE")  # 先拿資料庫的寫入鎖再讀上一筆：多台共用資料庫時鏈不會分叉（獨立審查）
            try:
                last = self.db.execute("SELECT hash FROM audit ORDER BY id DESC LIMIT 1").fetchone()
                prev = (last["hash"] if last else "") or ""
                row = {"at": now(), "who": who, "role": role, "action": action, "target": target, "detail": detail}
                cur = self.db.execute("INSERT INTO audit(at,who,role,action,target,detail,prev,hash) VALUES(?,?,?,?,?,?,?,?)",
                                      (row["at"], who, role, action, target, detail, prev, self._digest(prev, row)))
                rid = cur.lastrowid
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
        if self.on_audit:
            self.on_audit()
        return rid  # 稽核序號（資安告警推送時附上，值班人員照序號到稽核紀錄查）

    def audit_verify(self):
        """從第一筆驗到最後一筆。回傳 {ok, count, head, signed, broken_at, reason}。"""
        with self.lock:
            rows = self.db.execute("SELECT * FROM audit ORDER BY id").fetchall()
        prev, out = "", {"ok": True, "count": len(rows), "head": "", "signed": bool(os.environ.get("FP_AUDIT_KEY")), "broken_at": None, "reason": ""}
        for r in rows:
            if (r["prev"] or "") != prev:
                out.update(ok=False, broken_at=r["id"], reason="與上一筆接不起來（中間有紀錄被刪除或插入）")
                break
            if r["hash"] != self._digest(prev, r):
                out.update(ok=False, broken_at=r["id"], reason="內容與指紋不符（這一筆被改過）")
                break
            prev = r["hash"]
        out["head"] = prev
        return out

    def ensure(self, config, colls):
        """舊資料庫升級：把新版才有的系統文件（角色、帳號、政策、設定）補進去，已經有的不動。"""
        added = []
        with self.lock:
            for coll in colls:
                for doc in config.get(coll, []):
                    if not self.db.execute("SELECT 1 FROM docs WHERE coll=? AND id=?", (coll, doc["id"])).fetchone():
                        body = json.dumps(doc, ensure_ascii=False)
                        self.db.execute("INSERT INTO docs VALUES(?,?,?,?,?,?)", (coll, doc["id"], body, 1, now(), "system"))
                        self.db.execute("INSERT INTO versions VALUES(?,?,?,?,?,?,?)", (coll, doc["id"], 1, body, now(), "system", "版本升級時補上"))
                        added.append(f"{coll}/{doc['id']}")
            if added:
                self.db.commit()
                self._snap = None
        return added
