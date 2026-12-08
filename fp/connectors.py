"""資料連接器：平台和行內核心系統之間唯一的接口。

工具不直接讀資料表，一律透過連接器。這裡有三樣東西：

1. 介面規格（`SYSTEMS`、`OPS`）：每個行內系統要提供哪些查詢與寫入、路徑、欄位與型別、錯誤怎麼回、
   時間預算多少。IT 照這份規格接真系統即可；畫面上的「核心系統介接」與下載的 OpenAPI 都從這裡產生，
   規格只有這一份（不要另外手寫文件）。
2. 兩種實作，方法完全相同，工具與情境都不用改：
   - `MockBank`：PoC 的模擬資料（3 位示範客戶＋由客戶編號產生的模擬母體）。
   - `HttpBank`：照規格用 HTTP 呼叫行內系統（或閘道）。設環境變數 `FP_CORE_URL` 就改用它；
     有逾時、讀取重試一次、寫入帶 Idempotency-Key、連續失敗自動斷路、回應先過欄位檢查才交給工具。
3. 出事怎麼辦：查不到時丟 `Unavailable`（逾時、5xx、斷路中、回應不合規格），回合裡的情境改回
   「查不到、請稍後或轉專員」，不猜數字；某個系統掛了只影響用到它的回答（`_Partial`）。
   示範模式可以「演練斷線」（`drill()`），只影響經 `bank()` 取得的連接器，背景計算不受影響。

合約測試在 `fp/contract.py`（對任何實作都能跑：`python tools/connector_check.py 網址`）。
"""
import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque

from . import expr, population


# ---------------------------------------------------------------- 錯誤

class ConnectorError(Exception):
    """連接器錯誤的共同父類別。system：哪個行內系統（白話名稱在 SYSTEMS）。"""
    code = "connector_error"

    def __init__(self, msg, system="", op=""):
        super().__init__(msg)
        self.system, self.op = system, op


class NotFound(ConnectorError, KeyError):
    """查無此客戶（HTTP 404）。也是 KeyError，舊的 `except KeyError` 照樣接得住。"""
    code = "not_found"

    def __str__(self):
        return self.args[0] if self.args else "找不到"


class Unavailable(ConnectorError):
    """系統暫時無法回應：逾時、連不上、5xx、斷路中、回應不合規格。回答時不能猜，改請客戶稍後或轉專員。"""
    code = "core_unavailable"


# ---------------------------------------------------------------- 介面規格

# 每個行內系統：白話名稱、負責什麼、客戶 360 檔裡哪些欄位由它提供（MockBank 演練斷線時，這些欄位會「查不到」）
SYSTEMS = {
    "cif": {"name": "客戶主檔", "what": "基本資料、等級、資產級距、行銷同意、往來年資",
            "keys": ("id", "name", "age", "gender", "county", "job", "tone", "consent", "rm", "years", "salary", "fx_account", "tier", "band",
                     "channel_pref", "interests", "assets", "loans", "pay_type", "monthly", "active", "archetype")},
    "cards": {"name": "發卡系統", "what": "持有的卡、額度、已用額度、卡片狀態（暫停／正常）", "keys": ("cards", "frozen")},
    "billing": {"name": "帳務系統", "what": "本期帳單、繳款、電子帳單設定、交易明細", "keys": ("bill", "ebill", "tx")},
    "benefits": {"name": "權益系統", "what": "機場接送、貴賓室剩餘次數，年費減免進度", "keys": ("benefits", "fee_progress")},
    "campaigns": {"name": "活動登錄", "what": "已登錄的活動、本期加碼回饋累積", "keys": ("registered", "reward")},
    "points": {"name": "紅利點數", "what": "點數餘額與即將到期", "keys": ("points",)},
}
PLATFORM_KEYS = ("samples", "followups", "simulated")  # 示範用欄位（範例問題），不是行內系統的資料

STR, INT, NUM, BOOL, DATE = "str", "int", "num", "bool", "date"


def F(t, desc, req=True, sub=None):
    """一個欄位：型別、說明、是否必填、子欄位（obj／obj[] 用）。"""
    return {"type": t, "desc": desc, "required": req, "sub": sub}


PROFILE = {
    "id": F(STR, "客戶代號（與請求路徑相同）"), "name": F(STR, "稱呼（例如「林先生」）；不含全名、身分證字號"),
    "tier": F("enum:大大|大戶|大戶Plus", "DAWHO 等級"), "tone": F(STR, "回覆語氣偏好（簡潔／親切）", False),
    "consent": F(BOOL, "是否同意行銷"), "age": F(INT, "年齡", False), "years": F(INT, "往來年資", False),
    "salary": F(BOOL, "是否為薪轉戶", False), "fx_account": F(BOOL, "是否有外幣帳戶", False), "rm": F(STR, "專屬理專（沒有為空字串）", False),
    "assets": F("map<num>", "各類資產餘額（新台幣，可為級距中位數）"), "loans": F("map<num>", "各類貸款餘額", False),
    "channel_pref": F(STR, "偏好聯絡管道", False), "interests": F("str[]", "興趣標籤", False),
    "gender": F(STR, "性別", False), "county": F(STR, "居住縣市", False), "job": F(STR, "職業類別", False), "band": F(STR, "資產級距", False),
    "pay_type": F(STR, "繳款習慣", False), "monthly": F(NUM, "月平均刷卡金額", False), "active": F(BOOL, "近期是否有刷卡", False),
    "archetype": F(STR, "模擬客群（只有模擬母體有）", False),
}
CARD = {"id": F(STR, "卡片商品代號，對應平台商品設定（行內代碼不同時在連接器裡對照）"), "limit": F(INT, "額度（元）"), "used": F(INT, "已用額度（元）"),
        "status": F("enum:正常|暫停", "卡片狀態；暫停＝客戶自行暫停交易")}
STATEMENT = {"card": F(STR, "帳單所屬卡片代號"), "amount": F(NUM, "本期應繳總額"), "min": F(NUM, "最低應繳"), "due": F(DATE, "繳款截止日"),
             "autopay": F(BOOL, "是否自動扣繳"), "ebill": F(BOOL, "是否為電子帳單"),
             "paid": F(NUM, "本期已入帳的繳款金額（選填；沒提供時回答「查不到有沒有入帳」）", False)}
TX = {"date": F(DATE, "交易日"), "merchant": F(STR, "特店名稱"), "category": F(STR, "消費類別"), "amount": F(NUM, "金額（新台幣）"),
      "card": F(STR, "刷哪張卡（卡片商品代號）"), "region": F(STR, "海外交易的國家或地區代碼（國內不帶）", False)}
BENEFITS = {"remaining": F("obj", "今年各項權益剩餘次數", sub={"pickup": F(INT, "機場接送"), "lounge": F(INT, "機場貴賓室")}),
            "fee_progress": F("obj", "年費減免進度", sub={"done": F(INT, "已達成次數（或筆數）"), "need": F(INT, "需要幾次；0＝不適用"),
                                                     "by_card": F("obj[]", "各卡年費減免累計（選填；沒提供時只回答公開的減免條件）", False,
                                                                  sub={"card": F(STR, "卡片商品代號"), "fee_month": F(STR, "下次收年費的月份 YYYY-MM"),
                                                                       "times": F(INT, "收年費前 12 個月內目前累計消費次數"), "amount": F(NUM, "同期間累計消費金額（元）")})})}
CAMPAIGNS = {"registered": F("str[]", "已登錄的活動代號（對應平台活動設定）"),
             "reward": F("obj", "本期加碼回饋", sub={"month": F(NUM, "本期已累積（元）"), "cap": F(NUM, "本期上限（元）")})}
POINTS = {"balance": F(INT, "點數餘額"), "expiring": F(INT, "即將到期點數")}
WRITE_OK = {"ok": F(BOOL, "是否完成"), "status": F(STR, "辦理後的狀態（例如「暫停」）"), "request_id": F(STR, "行內交易序號，供對帳與稽核")}

ERRORS = [("404", "查無此客戶（或客戶不屬於這個通路）", "平台回「查不到」，不重試"),
          ("409", "狀態不允許（例如卡片已經暫停）", "平台照實告訴客戶，不重試"),
          ("429／503", "忙碌或維護中", "讀取重試一次；仍失敗就回「稍後再試或轉專員」"),
          ("逾時", "超過時間預算＋1 秒", "同上；連續 5 次失敗暫停呼叫 30 秒（斷路），避免拖垮行內系統")]

# 查詢類：平台每一則對話依需要呼叫；寫入類：只在客戶按「同意」之後、由代辦流程呼叫（`fp/actions.py`），一定帶 Idempotency-Key
OPS = [
    {"id": "profile", "system": "cif", "kind": "read", "method": "GET", "path": "/customers/{cid}/profile", "title": "客戶基本資料",
     "returns": {"type": "object", "fields": PROFILE}, "budget_ms": 300, "used_by": "幾乎每一則：稱呼、等級加碼、推薦條件"},
    {"id": "cards", "system": "cards", "kind": "read", "method": "GET", "path": "/customers/{cid}/cards", "title": "持有的卡與額度",
     "returns": {"type": "array", "fields": CARD}, "budget_ms": 300, "used_by": "額度、刷哪張、卡片管理、推薦（已持有就不推）"},
    {"id": "statement", "system": "billing", "kind": "read", "method": "GET", "path": "/customers/{cid}/statement", "title": "本期帳單",
     "returns": {"type": "object", "fields": STATEMENT}, "budget_ms": 400, "used_by": "這期卡費、最低應繳、繳款日、電子帳單"},
    {"id": "transactions", "system": "billing", "kind": "read", "method": "GET", "path": "/customers/{cid}/transactions",
     "query": {"since": "YYYY-MM-DD 起（含）", "month": "YYYY-MM 該月"}, "title": "交易明細",
     "returns": {"type": "array", "fields": TX}, "budget_ms": 600, "used_by": "上個月花多少、消費分析、推薦條件"},
    {"id": "benefits", "system": "benefits", "kind": "read", "method": "GET", "path": "/customers/{cid}/benefits", "title": "權益剩餘次數與年費減免",
     "returns": {"type": "object", "fields": BENEFITS}, "budget_ms": 400, "used_by": "貴賓室、機場接送、免年費進度"},
    {"id": "campaigns", "system": "campaigns", "kind": "read", "method": "GET", "path": "/customers/{cid}/campaigns", "title": "活動登錄與加碼回饋",
     "returns": {"type": "object", "fields": CAMPAIGNS}, "budget_ms": 400, "used_by": "要不要登錄、加碼回饋累積、活動任務"},
    {"id": "points", "system": "points", "kind": "read", "method": "GET", "path": "/customers/{cid}/points", "title": "紅利點數",
     "returns": {"type": "object", "fields": POINTS}, "budget_ms": 300, "used_by": "點數餘額與到期"},
    {"id": "freeze", "system": "cards", "kind": "write", "method": "POST", "path": "/customers/{cid}/cards/{card}/freeze", "title": "暫停卡片交易",
     "returns": {"type": "object", "fields": WRITE_OK}, "budget_ms": 800, "used_by": "盜刷、遺失：客戶按同意後", "consent": True},
    {"id": "unfreeze", "system": "cards", "kind": "write", "method": "POST", "path": "/customers/{cid}/cards/{card}/unfreeze", "title": "恢復卡片交易",
     "returns": {"type": "object", "fields": WRITE_OK}, "budget_ms": 800, "used_by": "找到卡片：客戶按同意後（正式環境加交易驗證）", "consent": True},
    {"id": "ebill", "system": "billing", "kind": "write", "method": "POST", "path": "/customers/{cid}/ebill", "title": "改成電子帳單",
     "body": {"enabled": "true"}, "returns": {"type": "object", "fields": WRITE_OK}, "budget_ms": 800, "used_by": "活動任務、免年費條件：客戶按同意後", "consent": True},
]
OP = {o["id"]: o for o in OPS}


def validate(schema, value, path="回應"):
    """依規格檢查回應：缺必填、型別不對、列舉值以外、日期格式。回傳問題清單（空的表示合規格）。"""
    probs = []
    if schema["type"] == "array":
        if not isinstance(value, list):
            return [f"{path} 應為清單"]
        for i, v in enumerate(value[:500]):
            probs += _fields(schema["fields"], v, f"{path}[{i}]")
        return probs
    return _fields(schema["fields"], value, path)


def _fields(fields, v, path):
    if not isinstance(v, dict):
        return [f"{path} 應為物件"]
    probs = []
    for k, f in fields.items():
        if k not in v or v[k] is None:
            if f["required"]:
                probs.append(f"{path}.{k} 缺少（必填：{f['desc']}）")
            continue
        p = _type(f, v[k], f"{path}.{k}")
        if p:
            probs += p if isinstance(p, list) else [p]
    return probs


def _type(f, x, path):
    t = f["type"]
    isnum = lambda y: isinstance(y, (int, float)) and not isinstance(y, bool)
    if t == STR:
        return None if isinstance(x, str) else f"{path} 應為文字"
    if t == INT:
        return None if isinstance(x, int) and not isinstance(x, bool) else f"{path} 應為整數"
    if t == NUM:
        return None if isnum(x) else f"{path} 應為數字"
    if t == BOOL:
        return None if isinstance(x, bool) else f"{path} 應為 true／false"
    if t == DATE:
        return None if isinstance(x, str) and re.match(r"^\d{4}-\d{2}-\d{2}$", x) else f"{path} 應為日期 YYYY-MM-DD"
    if t == "str[]":
        return None if isinstance(x, list) and all(isinstance(y, str) for y in x) else f"{path} 應為文字清單"
    if t == "map<num>":
        return None if isinstance(x, dict) and all(isnum(y) for y in x.values()) else f"{path} 應為「名稱：數字」"
    if t == "obj":
        return _fields(f["sub"], x, path)
    if t == "obj[]":
        if not isinstance(x, list):
            return f"{path} 應為清單"
        return [p for i, y in enumerate(x[:100]) for p in _fields(f["sub"], y, f"{path}[{i}]")]
    if t.startswith("enum:"):
        ok = t[5:].split("|")
        return None if x in ok else f"{path} 應為 {'／'.join(ok)} 之一（收到「{str(x)[:20]}」）"
    return None


def openapi(base="https://核心系統閘道"):
    """把介面規格輸出成 OpenAPI 3.0（給行內核心系統或 API 閘道團隊）。"""
    def sch(fields):
        props, req = {}, []
        for k, f in fields.items():
            t = f["type"]
            if t == "obj":
                s = sch(f["sub"])
            elif t == "obj[]":
                s = {"type": "array", "items": sch(f["sub"])}
            elif t == "str[]":
                s = {"type": "array", "items": {"type": "string"}}
            elif t == "map<num>":
                s = {"type": "object", "additionalProperties": {"type": "number"}}
            elif t.startswith("enum:"):
                s = {"type": "string", "enum": t[5:].split("|")}
            else:
                s = {STR: {"type": "string"}, INT: {"type": "integer"}, NUM: {"type": "number"}, BOOL: {"type": "boolean"},
                     DATE: {"type": "string", "format": "date"}}[t]
            s["description"] = f["desc"]
            props[k] = s
            if f["required"]:
                req.append(k)
        return {"type": "object", "properties": props, "required": req}
    paths = {}
    for o in OPS:
        params = [{"name": "cid", "in": "path", "required": True, "schema": {"type": "string"}, "description": "客戶代號（平台與核心系統約定的去識別化代號）"}]
        if "{card}" in o["path"]:
            params.append({"name": "card", "in": "path", "required": True, "schema": {"type": "string"}, "description": "卡片商品代號"})
        for q, d in (o.get("query") or {}).items():
            params.append({"name": q, "in": "query", "required": False, "schema": {"type": "string"}, "description": d})
        if o["kind"] == "write":
            params.append({"name": "Idempotency-Key", "in": "header", "required": True, "schema": {"type": "string"},
                           "description": "同一個鍵重送只會辦一次，回第一次的結果（平台以同意紀錄產生）"})
        body = sch(o["returns"]["fields"])
        op = {"operationId": o["id"], "summary": f"{SYSTEMS[o['system']]['name']}：{o['title']}", "description": f"平台用在：{o['used_by']}。時間預算 {o['budget_ms']} ms。"
              + ("寫入類：只在客戶當下按同意之後呼叫；正式環境另加交易驗證（OTP／裝置綁定）。" if o["kind"] == "write" else ""),
              "parameters": params, "tags": [SYSTEMS[o["system"]]["name"]],
              "responses": {"200": {"description": "成功", "content": {"application/json": {"schema": {"type": "array", "items": body} if o["returns"]["type"] == "array" else body}}},
                            "404": {"description": "查無此客戶"}, "503": {"description": "忙碌或維護中（平台讀取重試一次）"}}}
        if o["kind"] == "write":
            op["responses"]["409"] = {"description": "狀態不允許（例如已經暫停）"}
            if o.get("body"):
                op["requestBody"] = {"content": {"application/json": {"schema": {"type": "object", "properties": {"enabled": {"type": "boolean"}}}}}}
        paths.setdefault(o["path"], {})[o["method"].lower()] = op
    return {"openapi": "3.0.3", "info": {"title": "FinPulse 核心系統介接規格", "version": "1",
                                         "description": "FinPulse Agent 平台向行內核心系統（或 API 閘道）取資料與代客戶辦理的介面。"
                                                        "平台只透過這幾個端點取用必要欄位，不複製客戶資料；認證用服務帳號（Authorization: Bearer），"
                                                        "每個請求帶 X-Request-Id 與 traceparent 方便對帳。實作完成後用 tools/connector_check.py 跑合約測試。"},
            "servers": [{"url": base}], "paths": paths,
            "components": {"securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}}, "security": [{"bearer": []}]}


# ---------------------------------------------------------------- 演練（示範模式：假裝某個系統斷線）

DRILL = {}  # system -> {"mode": "down"|"timeout", "until": 秒}
_drill_lock = threading.Lock()


def drill(system, mode, minutes=5):
    """開始或結束一次斷線演練（只存在這個程序的記憶體，時間到自動結束）。mode=""：結束。"""
    if system not in SYSTEMS:
        raise ValueError(f"沒有這個系統：{system}")
    with _drill_lock:
        if not mode:
            DRILL.pop(system, None)
        else:
            if mode not in ("down", "timeout"):
                raise ValueError("演練方式只有 down（斷線）與 timeout（逾時）")
            DRILL[system] = {"mode": mode, "until": time.time() + max(0.5, min(30.0, float(minutes))) * 60}
    return drills()


def drills():
    now = time.time()
    with _drill_lock:
        for k in [k for k, v in DRILL.items() if v["until"] < now]:
            DRILL.pop(k, None)
        return {k: {"mode": v["mode"], "left_s": int(v["until"] - now)} for k, v in DRILL.items()}


def _drilled(system):
    d = DRILL.get(system)
    if not d or d["until"] < time.time():
        return None
    return d["mode"]


# ---------------------------------------------------------------- 統計（畫面「核心系統介接」的實測欄）

class _Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.ops = {}

    def add(self, op, ms, err=""):
        with self.lock:
            s = self.ops.setdefault(op, {"n": 0, "err": 0, "last_err": "", "last_err_at": "", "lat": deque(maxlen=500)})
            s["n"] += 1
            if ms is not None:  # 沒真的打出去（演練、斷路中）不算進回應時間
                s["lat"].append(ms)
            if err:
                s["err"] += 1
                s["last_err"], s["last_err_at"] = err[:80], time.strftime("%Y-%m-%d %H:%M:%S")

    def view(self):
        with self.lock:
            out = {}
            for k, s in self.ops.items():
                lat = sorted(s["lat"])
                out[k] = {"n": s["n"], "err": s["err"], "last_err": s["last_err"], "last_err_at": s["last_err_at"],
                          "p95_ms": round(lat[min(len(lat) - 1, int(len(lat) * 0.95))], 1) if lat else None}
            return out

    def reset(self):
        with self.lock:
            self.ops.clear()


STATS = _Stats()


class _Partial(dict):
    """客戶 360 檔，但有幾個系統查不到：讀到那些欄位就丟 Unavailable（不能當成 0 或「沒有」來回答）。"""

    def __init__(self, data, down):
        super().__init__(data)
        self.down = down  # 欄位 -> (system, 原因)

    def _miss(self, k):
        sysid, why = self.down[k]
        raise Unavailable(f"{SYSTEMS[sysid]['name']}暫時查不到（{why}）", sysid)

    def __getitem__(self, k):
        if k in self.down:
            self._miss(k)
        return dict.__getitem__(self, k)

    def get(self, k, default=None):
        if k in self.down:
            self._miss(k)
        return dict.get(self, k, default)


def _key_system(k):
    for sid, s in SYSTEMS.items():
        if k in s["keys"]:
            return sid
    return ""


# ---------------------------------------------------------------- 實作一：模擬資料

class MockBank:
    """模擬的核心系統：發卡、帳務、活動登錄、客戶 360。資料全部是示意的。
    drill=True（經 bank() 取得、真的在服務客戶的）才會受斷線演練影響。"""

    name = "mock"
    remote = False

    def __init__(self, cfg, drill=False, down=None):
        self.cfg = cfg
        self.drill = drill
        self.force = dict(down or {})  # 只對這一個連接器假裝斷線（影響範圍演練用，不動全站的 DRILL）：system -> 原因
        expr.CARD_NAMES.update({p["id"]: p.get("short") or p["name"] for p in cfg.get("products", {}).values()})

    def _raw(self, cid):
        c = self.cfg.get("mock_customers", {}).get(cid)
        sid = None if c else population.norm(cid)
        if sid:  # 模擬母體：由客戶編號當場產生，不存明細
            c = population.build(sid, self.cfg["settings"]["business"])
        if not c:
            raise NotFound(f"找不到客戶 {cid}", "cif")
        return c

    def _down(self):
        """演練中斷線的系統 -> 原因。逾時的演練真的等一下（像真的逾時），只等一次。"""
        if self.force:
            return dict(self.force)
        if not self.drill or not DRILL:
            return {}
        out = {}
        for sid in list(DRILL):
            m = _drilled(sid)
            if m:
                out[sid] = "逾時" if m == "timeout" else "斷線"
        if "逾時" in out.values() and not getattr(self, "_waited", False):
            self._waited = True
            time.sleep(1.0)
        return out

    def _need(self, system):
        d = self._down()
        if system in d:
            if not self.force:  # 影響範圍演練（只加在自己身上的斷線）不算進這台伺服器的實測數字
                STATS.add("drill:" + system, None, d[system] + "（演練）")
            raise Unavailable(f"{SYSTEMS[system]['name']}暫時查不到（{d[system]}）", system)

    def customer(self, cid):
        c = self._raw(cid)
        d = self._down()
        if not d:
            return c
        if "cif" in d:
            raise Unavailable(f"客戶主檔暫時查不到（{d['cif']}）", "cif")
        return _Partial(c, {k: (_key_system(k), d[_key_system(k)]) for k in list(c) + ["frozen"] if _key_system(k) in d})

    def customers(self):
        return list(self.cfg.get("mock_customers", {}).values())

    def cards(self, cid):
        self._need("cards")
        out = []
        fz = self.frozen(cid)
        for k in self.customer(cid)["cards"]:
            p = self.cfg["products"].get(k["id"], {})
            out.append({"id": k["id"], "name": p.get("name", k["id"]), "limit": k["limit"], "used": k["used"], "avail": k["limit"] - k["used"],
                        "frozen": k["id"] in fz})
        return out

    def frozen(self, cid):
        """暫停交易中的卡（發卡系統的卡片狀態）。"""
        self._need("cards")
        return list(self.customer(cid).get("frozen") or [])

    def target_card(self, cid):
        """暫停／恢復的對象：最近一筆交易的那張卡；沒有交易就用第一張。"""
        c = self.customer(cid)
        held = [k["id"] for k in c["cards"]]
        last = (c.get("tx") or [{}])[-1].get("card")
        return last if last in held else (held[0] if held else "")

    def statement(self, cid):
        self._need("billing")
        return dict(self.customer(cid)["bill"])

    def transactions(self, cid, since=None, month=None):
        self._need("billing")
        tx = self.customer(cid)["tx"]
        if month:
            tx = [t for t in tx if t["date"].startswith(month)]
        if since:
            tx = [t for t in tx if t["date"] >= since]
        return tx

    def registered(self, cid):
        self._need("campaigns")
        return list(self.customer(cid).get("registered", []))

    def profile(self, cid):
        c = self.customer(cid)
        return {k: dict.get(c, k) for k in ("id", "name", "age", "tone", "consent", "rm", "years", "salary", "fx_account", "channel_pref", "interests", "assets", "tier",
                                           "gender", "county", "job", "band", "loans", "pay_type", "monthly", "ebill", "active")}

    def rewards(self, cid):
        self._need("campaigns")
        return dict(self.customer(cid)["reward"])

    def points(self, cid):
        self._need("points")
        return dict(self.customer(cid)["points"])

    def fee_progress(self, cid):
        """年費減免進度。模擬的權益系統：有 fee_months（各卡下次收年費的月份）就照官網「收年費當月前 12 個月」算各卡累計次數與金額，
        和交易明細一致（客戶自己數得出來）；正式環境由行內權益系統提供 by_card。"""
        self._need("benefits")
        c = self.customer(cid)
        out = dict(c["fee_progress"])
        fm = c.get("fee_months") or {}
        if fm:
            today = self.cfg["settings"]["business"]["today"] if self.cfg else "9999-12-31"
            rows = []
            for k in c.get("cards") or []:
                m = fm.get(k["id"])
                if not m:
                    continue
                y, mo = int(m[:4]), int(m[5:7])
                start = "%04d-%02d-01" % (y - 1, mo)  # 收年費當月前 12 個月：去年同月起
                tx = [t for t in c.get("tx") or [] if t.get("card") == k["id"] and start <= t["date"] < m + "-01" and t["date"] <= today]
                rows.append({"card": k["id"], "fee_month": m, "times": len(tx), "amount": int(sum(t["amount"] for t in tx))})
            out["by_card"] = rows
        return out

    def benefits(self, cid):
        self._need("benefits")
        return dict(self.customer(cid)["benefits"])

    # 規格裡的「回應」長相（合約測試與模擬核心系統用；平台內部仍用上面的方法）
    def spec_read(self, op, cid, **q):
        c = self.customer(cid)
        if op == "profile":
            self._need("cif")
            return {k: c[k] for k in PROFILE if k in c and c[k] is not None}
        if op == "cards":
            fz = self.frozen(cid)
            return [{"id": k["id"], "limit": k["limit"], "used": k["used"], "status": "暫停" if k["id"] in fz else "正常"} for k in c["cards"]]
        if op == "statement":
            return dict(self.statement(cid), ebill=bool(c.get("ebill")))
        if op == "transactions":
            return self.transactions(cid, since=q.get("since"), month=q.get("month"))
        if op == "benefits":
            return {"remaining": self.benefits(cid), "fee_progress": self.fee_progress(cid)}
        if op == "campaigns":
            return {"registered": self.registered(cid), "reward": self.rewards(cid)}
        if op == "points":
            return self.points(cid)
        raise ValueError(op)


# ---------------------------------------------------------------- 實作二：照規格走 HTTP

class _Breaker:
    """每個系統各一個：連續失敗 N 次就暫停呼叫一段時間（斷路），時間到放一個請求試試。"""

    def __init__(self, fails=5, cool_s=30.0):
        self.fails, self.cool_s = fails, cool_s
        self.lock = threading.Lock()
        self.state = {}  # system -> {"n": 連續失敗, "open_until": 秒}

    def check(self, system):
        """0＝可以呼叫。斷路時間到之後只放一個請求試探（半開），它成功才全部恢復、失敗就再斷一輪。"""
        with self.lock:
            s = self.state.get(system)
            if not s or not s["open_until"]:
                return 0
            now = time.time()
            if s["open_until"] > now:
                return int(s["open_until"] - now) + 1
            if s.get("probing"):
                return 1
            s["probing"] = True
            return 0

    def ok(self, system):
        with self.lock:
            self.state.pop(system, None)

    def fail(self, system):
        """一次呼叫失敗（重試算在同一次裡）。"""
        with self.lock:
            s = self.state.setdefault(system, {"n": 0, "open_until": 0})
            if s.get("probing"):  # 試探的那一個也失敗：再斷一輪
                s.update(open_until=time.time() + self.cool_s, probing=False, n=0)
                return
            s["n"] += 1
            if s["n"] >= self.fails:
                s["open_until"], s["n"] = time.time() + self.cool_s, 0

    def view(self):
        with self.lock:
            now = time.time()
            return {k: max(1, int(v["open_until"] - now)) for k, v in self.state.items() if v["open_until"] > now or v.get("probing")}

    def reset(self):
        with self.lock:
            self.state.clear()


BREAKER = _Breaker()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """不跟轉址：避免把服務帳號金鑰（Authorization）帶到別的主機。轉址一律當成失敗。"""

    def redirect_request(self, *a, **k):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class _Lazy(_Partial):
    """HttpBank 的客戶 360：先只有客戶主檔，讀到哪個系統的欄位才去查那個系統（「你好」只打一次客戶主檔）。
    查不到的系統記成缺，之後讀到那些欄位就丟 Unavailable。"""

    def __init__(self, bank, cid, data):
        dict.__init__(self, data)
        self.down, self.bank, self.cid, self.loaded = {}, bank, cid, {"cif", ""}

    def _ensure(self, k):
        sid = _key_system(k)
        if sid in self.loaded:
            return
        self.loaded.add(sid)
        try:
            dict.update(self, self.bank._fetch(sid, self.cid))
        except Unavailable as e:
            why = str(e).split("（")[-1].rstrip("）") if "（" in str(e) else "暫時查不到"
            self.down.update({kk: (sid, why) for kk in SYSTEMS[sid]["keys"]})
        except NotFound:
            self.down.update({kk: (sid, "查無資料") for kk in SYSTEMS[sid]["keys"]})

    def __getitem__(self, k):
        self._ensure(k)
        return _Partial.__getitem__(self, k)

    def get(self, k, default=None):
        self._ensure(k)
        return _Partial.get(self, k, default)

    def __contains__(self, k):
        self._ensure(k)
        return dict.__contains__(self, k)


class HttpBank(MockBank):
    """照介面規格呼叫行內系統（或 API 閘道）。方法與 MockBank 相同，工具與情境不用改。

    一個回合建立一個（`bank(cfg)`），同一回合內同一個查詢只打一次（快取在這個物件上）。
    金鑰只從環境變數讀（FP_CORE_TOKEN），不寫進設定庫、稽核或畫面。"""

    name = "http"
    remote = True

    def __init__(self, cfg, base=None, token=None, timeout=None, drill=False):
        super().__init__(cfg, drill=drill)
        self.base = (base or os.environ.get("FP_CORE_URL", "")).rstrip("/")
        if not re.match(r"^https?://", self.base):
            raise ValueError("FP_CORE_URL 要以 http:// 或 https:// 開頭")
        self.token = token if token is not None else os.environ.get("FP_CORE_TOKEN", "")
        host = urllib.parse.urlparse(self.base).hostname or ""
        if self.token and self.base.startswith("http://") and host not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("帶服務帳號金鑰時，FP_CORE_URL 要用 https://（只有本機測試可以用 http）")
        self.timeout = float(timeout or os.environ.get("FP_CORE_TIMEOUT") or 0) or None
        self._cache = {}
        self._lock = threading.Lock()

    # -- HTTP

    def _url(self, op, cid, card=None, **q):
        p = OP[op]["path"].replace("{cid}", urllib.parse.quote(str(cid), safe="")).replace("{card}", urllib.parse.quote(str(card or ""), safe=""))
        qs = urllib.parse.urlencode({k: v for k, v in q.items() if v})
        return self.base + p + ("?" + qs if qs else "")

    def _send(self, op, url, body=None, key=None):
        o = OP[op]
        h = {"Accept": "application/json", "X-Request-Id": uuid.uuid4().hex, "User-Agent": "FinPulse-connector/1"}
        if self.token:
            h["Authorization"] = "Bearer " + self.token
        if key:
            h["Idempotency-Key"] = key
        data = None
        if o["method"] == "POST":
            h["Content-Type"] = "application/json"
            data = json.dumps(body or {}).encode()
        req = urllib.request.Request(url, data=data, method=o["method"], headers=h)
        to = self.timeout or (o["budget_ms"] / 1000 + 1.0)
        try:
            with _OPENER.open(req, timeout=to) as r:
                raw = r.read(4 * 1024 * 1024 + 1)
                if len(raw) > 4 * 1024 * 1024:
                    raise Unavailable("回應太大", o["system"], op)
                return r.status, raw
        except urllib.error.HTTPError as e:
            return e.code, e.read(64 * 1024)

    def _call(self, op, cid, card=None, body=None, key=None, **q):
        o = OP[op]
        sysid = o["system"]
        ck = (op, cid, card, tuple(sorted(q.items())))
        if o["kind"] == "read":
            with self._lock:
                if ck in self._cache:
                    return self._cache[ck]
        d = self._down()  # 斷線演練對 HTTP 版也有效（示範用）
        if sysid in d:
            STATS.add(op, None, d[sysid] + "（演練）")
            raise Unavailable(f"{SYSTEMS[sysid]['name']}暫時查不到（{d[sysid]}）", sysid, op)
        wait = BREAKER.check(sysid)
        if wait:
            STATS.add(op, None, "斷路中")
            raise Unavailable(f"{SYSTEMS[sysid]['name']}連續失敗，暫停呼叫 {wait} 秒", sysid, op)
        url = self._url(op, cid, card, **q)
        tries = 2  # 讀取重試一次；寫入帶 Idempotency-Key，重送也只會辦一次
        last = ""
        for i in range(tries):
            t0 = time.perf_counter()
            try:
                status, raw = self._send(op, url, body, key)
            except Unavailable as e:
                status, raw, last = 0, b"", str(e)
            except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as e:  # 逾時、連不上、回應壞掉
                status, raw = 0, b""
                last = "逾時" if "timed out" in str(e).lower() or isinstance(getattr(e, "reason", None), TimeoutError) or isinstance(e, TimeoutError) else "連不上"
            ms = (time.perf_counter() - t0) * 1000
            if status == 404:
                STATS.add(op, ms)
                BREAKER.ok(sysid)
                raise NotFound(f"找不到這張卡（{card}）" if card else f"找不到客戶 {cid}", sysid, op)
            if status == 409:
                STATS.add(op, ms)
                BREAKER.ok(sysid)
                raise ConnectorError(_msg(raw) or "目前狀態不允許這個動作", sysid, op)
            if 200 <= status < 300:
                try:
                    val = json.loads(raw.decode("utf-8"))
                except ValueError:
                    val, last = None, "回應不是 JSON"
                probs = validate(o["returns"], val) if last != "回應不是 JSON" else [last]
                if not probs:
                    STATS.add(op, ms)
                    BREAKER.ok(sysid)
                    if o["kind"] == "read":
                        with self._lock:
                            self._cache[ck] = val
                    return val
                last = "回應不合規格：" + probs[0]
                STATS.add(op, ms, last)
                BREAKER.fail(sysid)
                raise Unavailable(f"{SYSTEMS[sysid]['name']}回應不合規格", sysid, op)  # 格式錯不重試：重送也一樣錯
            last = last or (f"HTTP {status}" if status else "連不上")
            STATS.add(op, ms, last)
            if status and status < 500 and status != 429:
                break  # 4xx（除了 429）與轉址是請求本身的問題，重試沒有用
            if i + 1 < tries:
                time.sleep(0.1)
        BREAKER.fail(sysid)  # 一次呼叫（含重試）只算一次失敗
        raise Unavailable(f"{SYSTEMS[sysid]['name']}暫時查不到（{last}）", sysid, op)

    # -- 平台用的方法（與 MockBank 相同）

    def customer(self, cid):
        """客戶 360 檔：先查客戶主檔（查不到就整個查不到），其他系統讀到才查（_Lazy）。"""
        with self._lock:
            got = self._cache.get(("360", cid))
        if got is not None:
            return got
        c = dict(self._call("profile", cid))
        demo = self.cfg.get("mock_customers", {}).get(cid) or {}
        for k in PLATFORM_KEYS:  # 範例問題是平台的示範設定，不是行內資料
            if k in demo:
                c[k] = demo[k]
        c.setdefault("samples", [])
        c = _Lazy(self, cid, c)
        with self._lock:
            self._cache[("360", cid)] = c
        return c

    def _fetch(self, sysid, cid):
        """一個系統在客戶 360 檔裡的欄位。"""
        if sysid == "cards":
            ks = self._call("cards", cid)
            return {"cards": [{"id": k["id"], "limit": k["limit"], "used": k["used"]} for k in ks], "frozen": [k["id"] for k in ks if k.get("status") == "暫停"]}
        if sysid == "billing":
            st = dict(self._call("statement", cid))
            eb = bool(st.pop("ebill", False))
            return {"bill": st, "ebill": eb, "tx": sorted(self._call("transactions", cid), key=lambda t: t["date"])}
        if sysid == "benefits":
            b = self._call("benefits", cid)
            return {"benefits": dict(b["remaining"]), "fee_progress": dict(b["fee_progress"])}
        if sysid == "campaigns":
            b = self._call("campaigns", cid)
            return {"registered": list(b["registered"]), "reward": dict(b["reward"])}
        if sysid == "points":
            return {"points": dict(self._call("points", cid))}
        return {}

    def _raw(self, cid):
        return self.customer(cid)

    def _need(self, system):
        return None  # 各方法自己打對應端點，錯誤由 _call 丟

    def _get(self, op, cid, **q):
        """平台用的查詢：客戶主檔查得到、但某個系統回 404（例如沒有信用卡紀錄），當成「這個系統查不到」，不讓整則失敗、也不當成「沒有」。
        合約測試走 spec_read（直接 _call），查無此客戶仍要是 NotFound。"""
        try:
            return self._call(op, cid, **q)
        except NotFound:
            raise Unavailable(f"{SYSTEMS[OP[op]['system']]['name']}暫時查不到（查無資料）", OP[op]["system"], op)

    def cards(self, cid):
        out = []
        for k in self._get("cards", cid):
            p = self.cfg["products"].get(k["id"], {})
            out.append({"id": k["id"], "name": p.get("name", k["id"]), "limit": k["limit"], "used": k["used"], "avail": k["limit"] - k["used"],
                        "frozen": k.get("status") == "暫停"})
        return out

    def frozen(self, cid):
        return [k["id"] for k in self._get("cards", cid) if k.get("status") == "暫停"]

    def statement(self, cid):
        st = dict(self._get("statement", cid))
        st.pop("ebill", None)
        return st

    def transactions(self, cid, since=None, month=None):
        tx = sorted(self._get("transactions", cid), key=lambda t: t["date"])  # 一次取回、在這裡篩：同一回合只打一次
        if month:
            tx = [t for t in tx if t["date"].startswith(month)]
        if since:
            tx = [t for t in tx if t["date"] >= since]
        return tx

    def registered(self, cid):
        return list(self._get("campaigns", cid)["registered"])

    def rewards(self, cid):
        return dict(self._get("campaigns", cid)["reward"])

    def points(self, cid):
        return dict(self._get("points", cid))

    def fee_progress(self, cid):
        return dict(self._get("benefits", cid)["fee_progress"])

    def benefits(self, cid):
        return dict(self._get("benefits", cid)["remaining"])

    def spec_read(self, op, cid, **q):
        return self._call(op, cid, **q)

    def write(self, op, cid, card=None, key=None):
        """寫入類（只由代辦流程在客戶同意後呼叫）。key：Idempotency-Key（同一次同意重送只辦一次）。"""
        body = {"enabled": True} if op == "ebill" else {}
        return self._call(op, cid, card=card, body=body, key=key or uuid.uuid4().hex)


def _msg(raw):
    try:
        return str(json.loads(raw.decode("utf-8")).get("error", ""))[:80]
    except (ValueError, AttributeError, UnicodeDecodeError):
        return ""


# ---------------------------------------------------------------- 取得連接器

def mode():
    return "http" if os.environ.get("FP_CORE_URL") else "mock"


def bank(cfg, drill=True):
    """服務客戶用的連接器（一個回合一個）。設了 FP_CORE_URL 就照規格走 HTTP，否則用模擬資料。
    斷線演練只影響 drill=True 拿到的（對話、代辦）；管理畫面的客戶 360 面板用 drill=False，演練時還看得到客戶。"""
    if os.environ.get("FP_CORE_URL"):
        return HttpBank(cfg, drill=drill)
    return MockBank(cfg, drill=drill)


def status():
    """畫面「核心系統介接」：目前用哪一種、連到哪裡（不含金鑰）、各端點實測、斷路與演練。"""
    url = os.environ.get("FP_CORE_URL", "")
    st = STATS.view()
    by = {}
    for k, v in st.items():  # 端點（HTTP）或系統（演練）→ 依系統彙總
        sid = OP[k]["system"] if k in OP else k.split(":")[-1]
        b = by.setdefault(sid, {"n": 0, "err": 0, "last_err": "", "last_err_at": "", "p95_ms": None})
        b["n"] += v["n"]
        b["err"] += v["err"]
        if v["last_err_at"] > b["last_err_at"]:
            b["last_err"], b["last_err_at"] = v["last_err"], v["last_err_at"]
        if v["p95_ms"] is not None and k in OP:
            b["p95_ms"] = max(b["p95_ms"] or 0, v["p95_ms"])
    shown = re.sub(r"[?#].*$", "", re.sub(r"//[^/@]*@", "//", url)) if url else ""  # 不顯示帳密與網址參數（萬一有人把金鑰放在那裡）
    return {"mode": mode(), "url": shown, "token": bool(os.environ.get("FP_CORE_TOKEN")),
            "stats": st, "systems": by, "breaker": BREAKER.view(), "drills": drills()}
