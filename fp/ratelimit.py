"""使用者層限流（審查 S2）：同一個人連續狂送，不讓他把伺服器或模型額度吃光，也不影響其他人。

三種，都是「權杖桶」：桶子最多裝 burst 個、每分鐘補 per_min 個；每則請求拿一個，拿不到回 429＋Retry-After。
- chat：管理平台與對話體驗的 /api/chat，依「登入身分＋來源位址」計（示範模式大家共用身分，所以再分來源位址）。
- act：代客戶辦理 /api/act（發同意代碼與確認），同上。
- customer_view：查看單一客戶資料 /api/customer/…，依「登入身分＋來源位址」計（審查 R14：一秒讀完幾十位客戶）。
- embed_start：App 嵌入頁拿開啟票換工作階段 /embed/api/start，依來源位址計「失敗」的次數（票猜不到，這層只擋拿亂碼一直試；
  手機網路很多人共用同一個位址，成功的不算，免得擋到真的客戶）。
- v1_customer：對外 API /v1/chat 依「客戶」計。App 後端是一個用戶端代表所有客戶，用戶端的每分鐘上限（apigw）
  管總量；這一層管單一客戶，避免一位客戶（或被盜用的權杖）把整個 App 的額度用完。

門檻放在 settings/limits（走變更單），沒有設定就用 DEFAULTS。環境變數 FP_RATE_LIMIT=0 整個關掉（只給容量實測的子程序用）。
這是應用程式內的一層；依來源 IP 的連線數與速率要放在前端閘道或 WAF（見 docs/ARCHITECTURE.md「限流分三層」）。
狀態只在這個程序的記憶體裡；多台機器時改用共用的快取（例如 Redis 的 INCR＋EXPIRE），介面不變。
"""
import math
import os
import threading
import time

DEFAULTS = {"chat": {"per_min": 30, "burst": 15}, "act": {"per_min": 20, "burst": 10}, "v1_customer": {"per_min": 20, "burst": 10},
            "customer_view": {"per_min": 30, "burst": 20}, "embed_start": {"per_min": 20, "burst": 10},
            "sso_login": {"per_min": 20, "burst": 10}}
NAMES = {"chat": "對話（每位使用者）", "act": "代客戶辦理（每位使用者）", "v1_customer": "對外 API 對話（每位客戶）", "customer_view": "查看客戶資料（每位使用者）", "embed_start": "App 嵌入頁開啟失敗（每個來源位址）", "sso_login": "行內單一登入導頁（每個來源位址）"}
MAX_KEYS = 50000  # 記憶體上限：超過就丟掉最久沒用的
_lock = threading.Lock()
_buckets = {}  # (kind, key) -> [tokens, last_ts]
_stats = {}    # kind -> {"ok": n, "limited": n, "last_limited": ts}


def enabled():
    return os.environ.get("FP_RATE_LIMIT", "1") not in ("0", "off", "false")


def settings(cfg):
    st = {k: dict(v) for k, v in DEFAULTS.items()}
    for k, v in ((cfg or {}).get("settings", {}).get("limits") or {}).items():
        if k in st and isinstance(v, dict):
            for f in ("per_min", "burst"):
                if isinstance(v.get(f), (int, float)) and v[f] > 0:
                    st[k][f] = v[f]
    return st


def check(cfg, kind, key, now=None):
    """拿一個權杖。回傳 (通過與否, 要等幾秒)。"""
    if not enabled():
        return True, 0
    lim = settings(cfg)[kind]
    rate, cap = lim["per_min"] / 60.0, float(lim["burst"])
    t = time.time() if now is None else now
    k = (kind, str(key))
    with _lock:
        b = _buckets.get(k)
        if b is None:
            if len(_buckets) >= MAX_KEYS:
                for old in sorted(_buckets, key=lambda x: _buckets[x][1])[:MAX_KEYS // 10]:
                    del _buckets[old]
            b = _buckets[k] = [cap, t]
        b[0] = min(cap, b[0] + (t - b[1]) * rate)
        b[1] = t
        s = _stats.setdefault(kind, {"ok": 0, "limited": 0, "last_limited": 0})
        if b[0] >= 1:
            b[0] -= 1
            s["ok"] += 1
            return True, 0
        s["limited"] += 1
        s["last_limited"] = t
        return False, max(1, math.ceil((1 - b[0]) / rate - 1e-9))


def peek(cfg, kind, key, now=None):
    """只看還有沒有額度、不扣（「只算失敗次數」的限流用：先 peek，失敗了才 check 扣一個）。"""
    if not enabled():
        return True, 0
    lim = settings(cfg)[kind]
    rate, cap = lim["per_min"] / 60.0, float(lim["burst"])
    t = time.time() if now is None else now
    with _lock:
        b = _buckets.get((kind, str(key)))
        left = cap if b is None else min(cap, b[0] + (t - b[1]) * rate)
    return (True, 0) if left >= 1 else (False, max(1, math.ceil((1 - left) / rate - 1e-9)))


def status(cfg):
    """給「系統架構」容量評估卡：每種限流的門檻與這個程序啟動以來擋下幾次。"""
    st = settings(cfg)
    with _lock:
        stats = {k: dict(v) for k, v in _stats.items()}
    return {"enabled": enabled(), "items": [
        {"kind": k, "name": NAMES[k], "per_min": st[k]["per_min"], "burst": st[k]["burst"],
         "ok": stats.get(k, {}).get("ok", 0), "limited": stats.get(k, {}).get("limited", 0),
         "last_limited": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stats[k]["last_limited"])) if stats.get(k, {}).get("last_limited") else ""}
        for k in DEFAULTS]}


def reset():
    with _lock:
        _buckets.clear()
        _stats.clear()
