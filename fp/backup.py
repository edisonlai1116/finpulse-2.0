"""測試紀錄的保存與還原：雲端示範站（Render 免費方案）的硬碟是暫時的，換版或閒置休眠後重新啟動，資料庫就清空。
主管與同仁實際問過的問題要一直留著，才能拿來迭代，所以：

- 要留的只有「人真的問過的」：實際對話（不含啟動時的模擬流量與示範腳本自動送出的）、它們的執行軌跡、事件（👍👎、推薦點擊…）、
  對外代號、知識缺口、聽不懂的說法、代辦同意紀錄、評測結果。設定不備份——換版時用新版本的設定，才吃得到新功能。
- 稽核紀錄不備份：雜湊鏈只能由 Store.audit() 寫，搬來搬去會斷；正式環境的稽核由行內資料庫保存。
- 存到哪裡：環境變數設定的私有 GitHub repo（FP_BACKUP_REPO＝owner/name、FP_BACKUP_TOKEN＝只能寫那個 repo 的金鑰）。
  每隔幾分鐘（FP_BACKUP_EVERY，預設 300 秒）有新資料才寫一次，收到關機訊號時再寫一次；每次寫入都是一個 commit，自然留有歷史。
  啟動時資料庫是空的就先從那裡還原，還原完沒有任何對話才產生模擬流量。
- 金鑰只在記憶體與環境變數，不寫進設定庫、稽核、畫面與錯誤訊息。
- 內容是壓縮過的 JSON（表格 → 列）。還原時只放目前資料表有的欄位，換版加欄位或少欄位都不會壞。
正式環境不需要這個：資料在行內資料庫，由資料庫自己的備份機制負責。
"""
import base64
import gzip
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import rollup
from .store import now

FORMAT = 1
# (資料表, 篩選條件)：只留真的有人問的；{ids} 會換成要留的對話編號
TABLES = [
    ("conversations", "simulated=0"),
    ("traces", "conv_id IN ({ids})"),
    ("events", "conv_id IN ({ids})"),
    ("conv_refs", "conv_id IN ({ids})"),
    ("kb_gaps", "1=1"),
    ("unmatched", "1=1"),
    ("consents", "1=1"),
    ("cust_prefs", "1=1"),
    ("reco_funnel", "simulated=0"),
    ("evalruns", "id IN (SELECT id FROM evalruns ORDER BY id DESC LIMIT 20)"),
]

STATE = {"configured": False, "repo": "", "path": "", "last_ok": "", "last_error": "", "last_size": 0, "last_counts": {},
         "restored": None, "fingerprint": "", "running": False}
_LOCK = threading.Lock()


def config(env=None):
    env = os.environ if env is None else env
    repo, token = (env.get("FP_BACKUP_REPO") or "").strip(), (env.get("FP_BACKUP_TOKEN") or "").strip()
    try:
        every = max(60, int(env.get("FP_BACKUP_EVERY") or 300))
    except ValueError:
        every = 300
    ok = bool(repo and token and "/" in repo and len(repo) < 120)
    return {"ok": ok, "repo": repo, "token": token, "branch": (env.get("FP_BACKUP_BRANCH") or "main").strip(),
            "path": (env.get("FP_BACKUP_PATH") or "finpulse/test-records.json.gz").strip().lstrip("/"), "every": every}


# ---------------------------------------------------------------- 匯出／匯入（不管存到哪裡都一樣）

def _real_ids(store):
    return [r["id"] for r in store.q("SELECT id FROM conversations WHERE simulated=0 ORDER BY id")]


def dump(store):
    """要保留的資料 → dict。"""
    ids = _real_ids(store)
    idl = ",".join(str(int(i)) for i in ids) or "NULL"
    out = {"format": FORMAT, "at": now(), "tables": {}}
    for t, where in TABLES:
        rows = store.q(f"SELECT * FROM {t} WHERE " + where.replace("{ids}", idl))
        out["tables"][t] = [{k: (base64.b64encode(v).decode() if isinstance(v, bytes) else v) for k, v in r.items()} for r in rows]
    return out


def pack(data):
    return gzip.compress(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def unpack(raw):
    data = json.loads(gzip.decompress(raw).decode("utf-8"))
    if not isinstance(data, dict) or data.get("format") != FORMAT or not isinstance(data.get("tables"), dict):
        raise ValueError("備份檔格式不對")
    return data


def load(store, data):
    """把備份放回資料庫（已有的不重複放）。回傳各表放了幾列。只認得 TABLES 列的表與目前存在的欄位。"""
    counts = {}
    allowed = {t for t, _ in TABLES}
    with store.lock:
        for t, rows in (data.get("tables") or {}).items():
            if t not in allowed or not isinstance(rows, list):
                continue
            cols = [r[1] for r in store.db.execute(f"PRAGMA table_info({t})").fetchall()]
            n = 0
            for r in rows:
                if not isinstance(r, dict):
                    continue
                keep = [c for c in cols if c in r]
                if not keep:
                    continue
                cur = store.db.execute(f"INSERT OR IGNORE INTO {t}({','.join(keep)}) VALUES({','.join('?' * len(keep))})", [r[c] for c in keep])
                n += cur.rowcount
            counts[t] = n
        store.db.commit()
    rollup.invalidate(store)  # 還原的對話編號可能比監控計數器的水位線小：整份重算
    return counts


def fingerprint(store):
    """有沒有新資料：對話、事件、缺口、說法的數量與最後編號。沒變就不用再寫一次。"""
    q = lambda sql: store.q(sql)[0]["v"]  # noqa: E731
    return "|".join(str(q(s)) for s in ("SELECT COALESCE(MAX(id),0) v FROM conversations WHERE simulated=0",
                                        "SELECT COALESCE(MAX(id),0) v FROM events", "SELECT COALESCE(SUM(count),0) v FROM kb_gaps",
                                        "SELECT COALESCE(SUM(count),0) v FROM unmatched", "SELECT COUNT(*) v FROM consents",
                                        "SELECT COALESCE(SUM(CASE WHEN review_status='' THEN 0 ELSE 1 END),0) v FROM conversations WHERE simulated=0"))


# ---------------------------------------------------------------- GitHub（contents API，只用標準函式庫）

class GitHub:
    API = "https://api.github.com"

    def __init__(self, cfg, opener=None):
        self.cfg, self.open = cfg, opener or urllib.request.urlopen
        self.API = (os.environ.get("FP_BACKUP_API") or self.API).rstrip("/")  # GitHub Enterprise（行內版）改這個

    def _url(self):
        return f"{self.API}/repos/{self.cfg['repo']}/contents/{urllib.parse.quote(self.cfg['path'])}"

    def _req(self, method, url, body=None, accept="application/vnd.github+json"):
        h = {"Authorization": "Bearer " + self.cfg["token"], "Accept": accept, "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "finpulse-backup"}
        if body is not None:
            h["Content-Type"] = "application/json"
        return urllib.request.Request(url, data=None if body is None else json.dumps(body).encode("utf-8"), headers=h, method=method)

    def _err(self, e):
        msg = str(getattr(e, "reason", e) or e)
        if isinstance(e, urllib.error.HTTPError):
            msg = {401: "金鑰無效或過期", 403: "金鑰沒有寫入這個 repo 的權限", 404: "找不到這個 repo（或金鑰看不到它）", 409: "分支衝突", 422: "內容被拒絕"}.get(e.code, f"HTTP {e.code}")
        return msg.replace(self.cfg["token"], "***") if self.cfg["token"] else msg

    def sha(self):
        """目前檔案的版本（更新時要帶）；沒有這個檔回 None。"""
        try:
            with self.open(self._req("GET", self._url() + "?ref=" + urllib.parse.quote(self.cfg["branch"])), timeout=20) as r:
                return json.loads(r.read().decode("utf-8")).get("sha")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise RuntimeError(self._err(e))
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise RuntimeError(self._err(e))

    def get(self):
        """下載備份檔內容（大檔也可以：用 raw 格式）。沒有回 None。"""
        try:
            with self.open(self._req("GET", self._url() + "?ref=" + urllib.parse.quote(self.cfg["branch"]), accept="application/vnd.github.raw"), timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise RuntimeError(self._err(e))
        except (urllib.error.URLError, OSError) as e:
            raise RuntimeError(self._err(e))

    def put(self, raw, message):
        body = {"message": message, "content": base64.b64encode(raw).decode(), "branch": self.cfg["branch"]}
        for _ in range(2):  # 別台剛好也寫過（sha 不對）：重拿一次再寫
            s = self.sha()
            if s:
                body["sha"] = s
            try:
                with self.open(self._req("PUT", self._url(), body), timeout=60) as r:
                    r.read()
                return True
            except urllib.error.HTTPError as e:
                if e.code in (409, 422) and _ == 0:
                    continue
                raise RuntimeError(self._err(e))
            except (urllib.error.URLError, OSError) as e:
                raise RuntimeError(self._err(e))
        return False


# ---------------------------------------------------------------- 排程

def _target(cfg):
    return GitHub(cfg) if cfg["ok"] else None


def restore_on_start(store, cfg=None, target=None):
    """啟動時：資料庫裡沒有任何實際對話，就從備份還原。回傳還原的各表筆數（沒有設定或沒有備份回 None）。"""
    cfg = cfg or config()
    STATE.update(configured=cfg["ok"], repo=cfg["repo"], path=cfg["path"])
    target = target or _target(cfg)
    if not target or _real_ids(store):
        return None
    try:
        raw = target.get()
        if not raw:
            STATE["restored"] = {"at": now(), "counts": {}, "note": "還沒有備份（第一次啟動）"}
            return None
        counts = load(store, unpack(raw))
        STATE["restored"] = {"at": now(), "counts": counts, "note": ""}
        STATE["fingerprint"] = fingerprint(store)
        store.audit("system", "還原測試紀錄", cfg["repo"], "、".join(f"{k} {v} 筆" for k, v in counts.items() if v) or "沒有資料")
        return counts
    except (RuntimeError, ValueError, OSError) as e:
        STATE["last_error"] = f"{now()} 還原失敗：{e}"
        return None


def save(store, cfg=None, target=None, reason="定時"):
    """有新資料才寫一次。回傳 True（寫了）／False（沒變或失敗）。"""
    cfg = cfg or config()
    target = target or _target(cfg)
    if not target:
        return False
    with _LOCK:
        fp = fingerprint(store)
        if fp == STATE["fingerprint"]:
            return False
        data = dump(store)
        raw = pack(data)
        counts = {t: len(v) for t, v in data["tables"].items()}
        try:
            target.put(raw, f"FinPulse 測試紀錄（{reason}）：對話 {counts.get('conversations', 0)} 則、事件 {counts.get('events', 0)} 筆、知識缺口 {counts.get('kb_gaps', 0)} 題")
        except RuntimeError as e:
            STATE["last_error"] = f"{now()} 備份失敗：{e}"
            return False
        STATE.update(fingerprint=fp, last_ok=now(), last_error="", last_size=len(raw), last_counts=counts)
        return True


def start(store, cfg=None):
    """背景每隔一段時間備份一次。"""
    cfg = cfg or config()
    if not cfg["ok"] or STATE["running"]:
        return False
    STATE["running"] = True

    def loop():
        while True:
            time.sleep(cfg["every"])
            try:
                save(store, cfg)
            except Exception as e:  # noqa: BLE001  備份出錯不影響主服務
                STATE["last_error"] = f"{now()} 備份失敗：{type(e).__name__}"
    threading.Thread(target=loop, daemon=True).start()
    return True


def status(store):
    real = store.q("SELECT COUNT(*) n FROM conversations WHERE simulated=0")[0]["n"]
    cfg = config()
    return {"configured": cfg["ok"], "repo": cfg["repo"], "path": cfg["path"], "every_s": cfg["every"], "real_conversations": real,
            "last_ok": STATE["last_ok"], "last_error": STATE["last_error"], "last_size": STATE["last_size"], "last_counts": STATE["last_counts"],
            "restored": STATE["restored"], "pending": bool(cfg["ok"]) and fingerprint(store) != STATE["fingerprint"]}
