"""模擬的行內核心系統（HTTP）：照 `fp/connectors.py` 的介面規格提供端點，資料來自模擬客戶。

用途：
- 證明平台可以「只換連接器」就改走 HTTP：`python tools/mock_core.py --port 9100`，再用
  `FP_CORE_URL=http://127.0.0.1:9100 python server.py` 啟動平台，對話、代辦全部經過這裡。
- 合約測試與故障測試：可以讓某個系統斷線（503）、變慢、回錯格式、回 500，看平台怎麼處理。
- 給行內核心系統團隊當參考實作：路徑、欄位、錯誤碼、Idempotency-Key 的行為都在這裡。

只用模擬資料；寫入只改這個程序記憶體裡的副本，不碰平台的資料庫。
"""
import copy
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from . import connectors, seed
from .store import Store

FAULTS = ("", "down", "slow", "bad", "error", "missing", "slow_write", "lost")  # slow_write：辦好了但回得慢；lost：辦好了就斷線（之後查也查不到）


class Core:
    def __init__(self, cfg=None, token=""):
        if cfg is None:
            s = Store(":memory:")
            s.reset(seed.CONFIG)
            cfg = s.snapshot()
        self.cfg = copy.deepcopy(cfg)
        self.bank = connectors.MockBank(self.cfg)
        self.token = token
        self.faults = {}  # system -> mode
        self.tripped = False
        self.slow_s = 3.0
        self.idem = {}  # Idempotency-Key -> (status, body)
        self.lock = threading.Lock()
        self.hits = {}

    def _route(self, method, path):
        for o in connectors.OPS:
            if o["method"] != method:
                continue
            pat = "^" + re.escape(o["path"]).replace(r"\{cid\}", "(?P<cid>[^/]+)").replace(r"\{card\}", "(?P<card>[^/]+)") + "$"
            m = re.match(pat, path)
            if m:
                return o, {k: unquote(v) for k, v in m.groupdict().items()}
        return None, None

    def handle(self, method, path, query, headers, body):
        if self.token and headers.get("Authorization") != "Bearer " + self.token:
            return 401, {"error": "unauthorized"}
        o, args = self._route(method, path)
        if not o:
            return 404, {"error": "no such endpoint"}
        with self.lock:
            self.hits[o["id"]] = self.hits.get(o["id"], 0) + 1
        f = self.faults.get(o["system"], "")
        if f == "down" or (f == "lost" and self.tripped):
            return 503, {"error": "maintenance"}
        if f == "error":
            return 500, {"error": "internal"}
        if f == "missing":  # 這個系統查無此客戶（例如只有簽帳金融卡、沒有信用卡）
            return 404, {"error": "not found"}
        if f == "slow" and o["kind"] == "read":
            time.sleep(self.slow_s)
        cid = args["cid"]
        try:
            if o["kind"] == "read":
                val = self.bank.spec_read(o["id"], cid, **{k: v[0] for k, v in query.items() if k in ("since", "month")})
            else:
                key = headers.get("Idempotency-Key", "")
                if not key:
                    return 400, {"error": "Idempotency-Key required"}
                with self.lock:
                    if key in self.idem:
                        return self.idem[key]
                    res = self._write(o["id"], cid, args.get("card"), body)
                    self.idem[key] = res
                if f == "slow_write":  # 辦好了但回得太慢：平台會逾時，要靠重查狀態才知道其實辦好了
                    time.sleep(self.slow_s)
                if f == "lost":  # 辦好了就斷線：之後這個系統查什麼都查不到
                    self.tripped = True
                    return 503, {"error": "maintenance"}
                return res
        except KeyError:
            return 404, {"error": "customer not found"}
        if f == "bad":  # 故意回不合規格的內容：拿掉第一個必填欄位
            req = [k for k, x in o["returns"]["fields"].items() if x["required"]]
            if isinstance(val, list):
                val = [{k: v for k, v in r.items() if k != req[0]} for r in val] or [{"oops": 1}]
            elif isinstance(val, dict):
                val = {k: v for k, v in val.items() if k != req[0]}
        return 200, val

    def _write(self, op, cid, card, body):
        c = self.cfg.get("mock_customers", {}).get(cid)
        if not c:
            self.bank._raw(cid)  # 模擬母體：查得到但不開放寫入
            return 409, {"error": "這位客戶不開放代辦（模擬母體）"}
        rid = "CORE-" + str(int(time.time() * 1000))
        if op in ("freeze", "unfreeze"):
            held = [k["id"] for k in c["cards"]]
            if card not in held:
                return 404, {"error": "card not found"}
            fz = list(c.get("frozen") or [])
            if op == "freeze":
                if card in fz:
                    return 409, {"error": "這張卡已經暫停了"}
                c["frozen"] = fz + [card]
                return 200, {"ok": True, "status": "暫停", "request_id": rid}
            if card not in fz:
                return 409, {"error": "這張卡目前沒有暫停"}
            c["frozen"] = [k for k in fz if k != card]
            return 200, {"ok": True, "status": "正常", "request_id": rid}
        if op == "ebill":
            if c.get("ebill"):
                return 409, {"error": "已經是電子帳單了"}
            c["ebill"] = bool((body or {}).get("enabled", True))
            return 200, {"ok": True, "status": "電子帳單", "request_id": rid}
        return 400, {"error": "unknown op"}


def make_handler(core):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _go(self, method):
            u = urlparse(self.path)
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(min(n, 65536)) if n else b""
            try:
                body = json.loads(raw.decode()) if raw else {}
            except ValueError:
                body = {}
            if u.path == "/_faults" and method == "POST":  # 測試用：設定故障（只有模擬核心系統有這個端點）
                core.tripped = False
                core.faults = {k: v for k, v in (body.get("faults") or {}).items() if k in connectors.SYSTEMS and v in FAULTS and v}
                core.slow_s = float(body.get("slow_s", core.slow_s))
                st, out = 200, {"faults": core.faults}
            else:
                st, out = core.handle(method, u.path, parse_qs(u.query), self.headers, body)
            data = json.dumps(out, ensure_ascii=False).encode()
            try:
                self.send_response(st)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            self._go("GET")

        def do_POST(self):
            self._go("POST")
    return H


def serve(port=0, host="127.0.0.1", token="", cfg=None):
    """在背景執行緒啟動，回傳 (server, core, base_url)。"""
    core = Core(cfg, token)
    srv = ThreadingHTTPServer((host, port), make_handler(core))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, core, f"http://{host}:{srv.server_address[1]}"
