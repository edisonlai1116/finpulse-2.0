"""對內標準介面（主線 8）：讓行內其他 AI 平台用業界標準協定叫用 FinPulse，不用另寫轉接程式。

- MCP（Model Context Protocol，2026-07-28 無狀態版）：`POST /v1/mcp`。把 Agent 的「查詢類」工具開給別的平台的模型用
  （tools/list、tools/call、server/discover）。每個請求自帶版本與身分、不用 session，負載平衡隨便分（和平台本身一樣無狀態）。
- A2A（Agent2Agent，v1.0，相容 v0.3）：`GET /.well-known/agent-card.json`（Agent 名片）、`POST /v1/a2a`（SendMessage／GetTask）。
  別的 Agent 把客戶的一句話交給 FinPulse，走和 `/v1/chat` 完全相同的流程（護欄、工具閘道、審核、紀錄）。

範圍與安全（依 2026-12-01 雷達與使用者 2026-12-02 決定：先限行內，不把之後開放的路堵死）：
- 認證沿用 `/v1`：API 金鑰（用戶端＋通路＋流量上限）＋客戶身分權杖；`/v1` 不看 Cookie。
- MCP 只開「查詢類」工具：和模型規劃模式同一份清單與參數檢查（planner.HINTS／_apply），寫入類（代客戶辦理）與核准文案類一律不開；
  工具一樣經 tools.call() 的閘道（工具啟用、Agent 授權、通路）。
- 回應不帶執行軌跡、成本、規則代號；客戶資料讀取寫稽核（同用戶端、同客戶、同工具 10 分鐘一筆）。
"""
import base64
import json
import re
import threading
import time

from . import planner, semantic, tools

MCP_VERSION = "2026-07-28"
MCP_SUPPORTED = [MCP_VERSION]
META = "io.modelcontextprotocol/"
CUST_META = "com.sinopac.finpulse/customerId"  # 呼叫端負責驗證身分的用戶端（identity=trusted）用這個 _meta 帶客戶代號
A2A_VERSIONS = ("1.0", "0.3")
AUDIT_EVERY_S = 600

# JSON-RPC 錯誤碼（MCP 2026-07-28：-32020 起是規格保留的）
PARSE, INVALID_REQ, NO_METHOD, BAD_PARAMS, INTERNAL = -32700, -32600, -32601, -32602, -32603
HEADER_MISMATCH, UNSUPPORTED_VERSION = -32020, -32022
TASK_NOT_FOUND, VERSION_NOT_SUPPORTED = -32001, -32009

_lock = threading.Lock()
_calls = {}  # (協定, 方法) → 次數（這一台的，/metrics 用 sum() 彙總）
_noted = {}  # 稽核限頻


def count(proto, method):
    with _lock:
        k = (proto, method if method in KNOWN.get(proto, ()) else "other")  # 標籤只用固定的方法名，不把任意文字變成監控標籤
        _calls[k] = _calls.get(k, 0) + 1


def counts():
    with _lock:
        return dict(_calls)


def reset():
    with _lock:
        _calls.clear()
        _noted.clear()


KNOWN = {"mcp": ("server/discover", "tools/list", "tools/call"), "a2a": ("SendMessage", "message/send", "GetTask", "tasks/get")}


class RpcError(Exception):
    def __init__(self, status, code, message, data=None):
        super().__init__(message)
        self.status, self.code, self.message, self.data = status, code, message, data

    def body(self, rid=None):
        err = {"code": self.code, "message": self.message}
        if self.data is not None:
            err["data"] = self.data
        return {"jsonrpc": "2.0", "id": rid, "error": err}


def _ok(rid, result):
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _decode_header(v):
    """Mcp-Name 可能用 =?base64?…?= 包起來（非 ASCII 的名稱），比對前先解開。"""
    v = (v or "").strip()
    if v.startswith("=?base64?") and v.endswith("?="):
        try:
            return base64.b64decode(v[9:-2]).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            raise RpcError(400, HEADER_MISMATCH, "Mcp-Name 的 base64 編碼不正確")
    return v


def _envelope(body):
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or not isinstance(body.get("method"), str):
        raise RpcError(400, INVALID_REQ, "不是合法的 JSON-RPC 2.0 請求")
    params = body.get("params") if body.get("params") is not None else {}
    if not isinstance(params, dict):
        raise RpcError(400, BAD_PARAMS, "params 要是物件")
    return body.get("id"), body["method"], params


# ---------------------------------------------------------------- MCP

PROTOCOLS = {"mcp": "MCP（拿工具）", "a2a": "A2A（交給 Agent）"}


def allowed(client, proto):
    """用戶端要明確開放才能用（用戶端設定 protocols），新的叫用路徑一律最小授權（獨立審查）。"""
    if proto not in (client.get("protocols") or []):
        raise RpcError(403, -32000, f"這個用戶端沒有開放 {PROTOCOLS[proto]}，請平台管理者在用戶端設定勾選（高風險變更，需覆核）", {"code": "protocol_not_enabled"})


def mcp_agent(cfg, client):
    """這個用戶端用哪個 Agent 的工具（用戶端設定 mcp_agent，預設信用卡 Agent）。要已上架。"""
    aid = client.get("mcp_agent") or "credit_card"
    a = cfg.get("agents", {}).get(aid)
    if not a or a.get("status") != "已上架":
        raise RpcError(403, -32000, f"這個用戶端指定的 Agent「{aid}」沒有上架，不能用 MCP 叫用")
    return a


def mcp_channel(cfg, client):
    ch = next((c for c in client.get("channels") or [] if c in cfg.get("channels", {})), None)
    if not ch:
        raise RpcError(403, -32000, "這個用戶端沒有可用的通路")
    return ch


def mcp_tools(cfg, client):
    """tools/list 的內容：和模型規劃模式同一份「可以交給模型」的查詢類工具（寫入、核准文案不開）。順序固定（規格建議，方便對方快取）。"""
    agent, ch = mcp_agent(cfg, client), mcp_channel(cfg, client)
    out = []
    for f in sorted(planner.specs(cfg, agent, ch), key=lambda f: f["function"]["name"]):
        fn = f["function"]
        meta = cfg["tools"][fn["name"]]
        out.append({"name": fn["name"], "title": meta.get("title", fn["name"]), "description": fn["description"],
                    "inputSchema": fn["parameters"], "annotations": {"readOnlyHint": True, "openWorldHint": False}})
    return out


def _server_info(version):
    return {META + "serverInfo": {"name": "finpulse-agent-platform", "title": "FinPulse Agent 平台（永豐 PoC）", "version": version}}


def mcp_handle(store, cfg, client, headers, body, bank, version="", audit=True):
    """一個 MCP 請求（Streamable HTTP，只回 application/json，不開 SSE）。回傳 (HTTP 狀態, 內容 或 None＝202 沒有內容)。"""
    rid = body.get("id") if isinstance(body, dict) else None
    try:
        rid, method, params = _envelope(body)
        if "id" not in body:  # 通知：本版核心協定在 HTTP 上沒有用戶端通知，收下即可
            return 202, None
        count("mcp", method)
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        want = meta.get(META + "protocolVersion")
        hv = (headers.get("MCP-Protocol-Version") or "").strip()
        if not hv:
            raise RpcError(400, HEADER_MISMATCH, "缺少 MCP-Protocol-Version 標頭")
        if (headers.get("Mcp-Method") or "").strip() != method:
            raise RpcError(400, HEADER_MISMATCH, "Mcp-Method 標頭和請求內容的 method 不同")
        if method == "initialize":  # 舊版（有握手）的用戶端：照規格在錯誤裡列出支援的版本
            raise RpcError(400, UNSUPPORTED_VERSION, "這個伺服器只支援無狀態版 MCP，不需要 initialize", {"supported": MCP_SUPPORTED, "requested": str(params.get("protocolVersion", ""))})
        if not want:
            raise RpcError(400, BAD_PARAMS, "params._meta 要帶 io.modelcontextprotocol/protocolVersion")
        if want not in MCP_SUPPORTED:
            raise RpcError(400, UNSUPPORTED_VERSION, "Unsupported protocol version", {"supported": MCP_SUPPORTED, "requested": str(want)})
        if hv != want:
            raise RpcError(400, HEADER_MISMATCH, "MCP-Protocol-Version 標頭和 _meta 的版本不同")
        allowed(client, "mcp")
        if method == "server/discover":
            res = {"supportedVersions": MCP_SUPPORTED, "capabilities": {"tools": {}},
                   "instructions": ("永豐 FinPulse 的信用卡查詢工具（PoC，資料全部是模擬的）。每個工具都要在 why 用一句白話說明為什麼要查（會給稽核人員看）。"
                                    "只提供查詢；代客戶辦理（暫停卡片、改電子帳單）要客戶在 App 畫面上同意，請改用 /v1/act。"),
                   "ttlMs": 3600000, "cacheScope": "public"}
        elif method == "tools/list":
            res = {"tools": mcp_tools(cfg, client), "ttlMs": 60000, "cacheScope": "private"}
        elif method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or not name:
                raise RpcError(400, BAD_PARAMS, "tools/call 要帶 name")
            if _decode_header(headers.get("Mcp-Name")) != name:
                raise RpcError(400, HEADER_MISMATCH, "Mcp-Name 標頭和請求內容的工具名稱不同")
            args = params.get("arguments") if params.get("arguments") is not None else {}
            if not isinstance(args, dict):
                raise RpcError(400, BAD_PARAMS, "arguments 要是物件")
            res = _call_tool(store, cfg, client, headers, meta, name, args, bank, audit)
        else:
            raise RpcError(404, NO_METHOD, f"沒有這個方法：{method[:40]}")
        res["resultType"] = "complete"
        res["_meta"] = _server_info(version)
        return 200, _ok(rid, res)
    except RpcError as e:
        return e.status, e.body(rid)


class _Headers:
    """標頭（不分大小寫）＋從請求內容補上的值。"""

    def __init__(self, headers, extra):
        self.h, self.extra = headers, {k.lower(): v for k, v in extra.items()}

    def get(self, k, default=None):
        return self.extra.get(k.lower()) or self.h.get(k, default)


def _customer(client, headers, given):
    from . import apigw
    try:
        return apigw.customer_of(client, {"customer_id": given or ""}, headers)
    except apigw.ApiError as e:
        raise RpcError(e.status, -32000, e.message, {"code": e.code})


def _note(store, client, cid, what, detail, key=""):
    """讀客戶資料寫稽核：同一個用戶端、同一位客戶、同一個工具 10 分鐘一筆（不同工具各自一筆）。"""
    k = (client["id"], cid, what, key)
    t = time.time()
    with _lock:
        if t - _noted.get(k, 0) < AUDIT_EVERY_S:
            return
        _noted[k] = t
    store.audit("api:" + client["id"], what, cid, detail)


def _call_tool(store, cfg, client, headers, meta, name, args, bank, audit):
    agent, ch = mcp_agent(cfg, client), mcp_channel(cfg, client)
    avail = {t["name"] for t in mcp_tools(cfg, client)}
    if name not in avail:  # 寫入類、沒授權、停用、這個通路不能用：一律當成沒有這個工具（不透露內部原因）
        raise RpcError(200, BAD_PARAMS, f"沒有這個工具：{name[:40]}")
    cid = _customer(client, headers, meta.get(CUST_META))
    if not cid:
        raise RpcError(400, BAD_PARAMS, f"要帶客戶：客戶身分權杖（X-Customer-Token 標頭）或 _meta 的 {CUST_META}")
    from . import ratelimit
    ok, wait = ratelimit.check(cfg, "v1_customer", f"{client['id']}:{cid}")
    if not ok:
        from . import apigw
        apigw.refund(store, client)  # 一位客戶查太多不能把整個用戶端的額度吃光（同 /v1）
        raise RpcError(429, -32000, f"這位客戶的查詢太頻繁，請 {wait} 秒後再試", {"retryAfter": wait})
    from . import connectors
    try:
        bank.customer(cid)
    except KeyError:
        raise RpcError(404, -32000, "找不到這位客戶", {"code": "customer_not_found"})
    except connectors.Unavailable:  # 行內系統查不到：和工具查不到同一種回法（工具結果 isError），照實說查不到
        return {"content": [{"type": "text", "text": "不能使用：這項資料目前查不到（行內系統暫時無法回應），請稍後再試"}], "isError": True}
    q = str(args.get("query") or "")[:60]
    ctx = tools.Ctx(cfg, bank, cid, semantic.understand(cfg, q), {"shown": []}, q, ch)
    steps, evidence, cites, writes = [], [], [], []
    try:
        text, _ = planner._exec(ctx, cfg, agent, {"id": "mcp", "name": name, "args": args}, avail, {}, steps, evidence, cites, writes, lambda t: t, False)  # 和模型規劃同一套檢查與閘道
    except (TypeError, ValueError, OverflowError, AttributeError):  # 參數型別怪異：白話錯誤，不是 500
        raise RpcError(200, BAD_PARAMS, "參數格式不對，請照 tools/list 的 inputSchema")
    st = steps[-1] if steps else {"status": "error", "note": "沒有執行"}
    if audit:
        _note(store, client, cid, "MCP 工具查詢客戶資料", f"{name}（{st.get('title', name)}）・原因：{str(args.get('why') or '')[:60] or '未說明'}", key=name)
    if st.get("status") != "ok":
        return {"content": [{"type": "text", "text": "不能使用：" + str(st.get("note") or "這項資料目前查不到")}], "isError": True}
    try:
        data = json.loads(text)
    except ValueError:
        data = {"查到": st.get("found", [])}
    return {"content": [{"type": "text", "text": "\n".join(st.get("found") or []) or text}],
            "structuredContent": {"found": st.get("found") or [], "sources": st.get("sources") or [], "args": st.get("args") or {}, "data": data.get("資料")},
            "isError": False}


# ---------------------------------------------------------------- A2A

def agent_card(cfg, base, version=""):
    """A2A Agent 名片（/.well-known/agent-card.json）。只有名稱、能做什麼、範例問法與介面位址，不含客戶資料與金鑰。
    v1.0 的 supportedInterfaces 與 v0.3 的 url／protocolVersion 都列，新舊用戶端都讀得懂。"""
    pub = [a for a in cfg.get("agents", {}).values() if a.get("status") == "已上架"]
    sk = cfg.get("skills", {})
    skills = []
    for a in sorted(pub, key=lambda a: a["id"]):
        mine = [sk[s] for s in a.get("skills", []) if s in sk and sk[s].get("enabled", True) and sk[s].get("risk") != "高" and "範圍外" not in sk[s].get("name", "")]  # 名片公開：不放客訴、範圍外的範例
        skills.append({"id": a["id"], "name": a["name"], "description": a.get("desc", ""),
                       "tags": [s["name"] for s in mine][:12], "examples": [e for s in mine for e in (s.get("examples") or [])[:1]][:4],
                       "inputModes": ["text/plain"], "outputModes": ["text/markdown", "text/plain"]})
    url = base.rstrip("/") + "/v1/a2a"
    return {"name": "永豐 FinPulse 信用卡助理", "description": "永豐銀行 FinPulse Agent 平台（PoC，資料全部是模擬的）：信用卡帳單、額度、回饋、活動與權益；同一段對話裡多個 Agent 接力。限行內平台叫用。",
            "version": version, "provider": {"organization": "永豐銀行 數位客群部（PoC）", "url": base.rstrip("/")},
            "supportedInterfaces": [{"url": url, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
            "url": url, "protocolVersion": "0.3.0", "preferredTransport": "JSONRPC",
            "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
            "securitySchemes": {"apiKey": {"type": "http", "scheme": "bearer", "description": "FinPulse /v1 API 金鑰（每個行內系統一把）；客戶身分另以 X-Customer-Token 標頭帶 App 登入系統簽發的權杖"}},
            "security": [{"apiKey": []}],
            "defaultInputModes": ["text/plain"], "defaultOutputModes": ["text/markdown", "text/plain"], "skills": skills}


def _a2a_text(msg):
    parts = msg.get("parts") if isinstance(msg, dict) else None
    if not isinstance(parts, list):
        raise RpcError(200, BAD_PARAMS, "message.parts 要是陣列")
    texts = []
    for p in parts:
        if isinstance(p, dict) and isinstance(p.get("text"), str) and p.get("kind", "text") == "text":  # v1.0 用欄位判斷種類、v0.3 用 kind
            texts.append(p["text"])
    t = " ".join(texts).strip()
    if not t:
        raise RpcError(200, BAD_PARAMS, "目前只收文字訊息（parts 裡要有 text）")
    return t[:500]


def _not_found(tid, v1):
    return [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "TASK_NOT_FOUND", "domain": "a2a-protocol.org", "metadata": {"taskId": str(tid or "")[:64]}}] if v1 else None


STATE = {"completed": ("TASK_STATE_COMPLETED", "completed"), "input": ("TASK_STATE_INPUT_REQUIRED", "input-required")}


def _rfc3339(at=""):
    """A2A 的時間要 RFC 3339（2026-12-04T09:30:46+08:00）；資料庫存的是本地時間「YYYY-MM-DD HH:MM:SS」。"""
    t = time.localtime(time.mktime(time.strptime(at[:19], "%Y-%m-%d %H:%M:%S"))) if at else time.localtime()
    z = time.strftime("%z", t) or "+0000"
    return time.strftime("%Y-%m-%dT%H:%M:%S", t) + z[:3] + ":" + z[3:]


def _task(out, v1, created=""):
    """把 /v1 的對外回應包成 A2A Task。轉真人、需要客戶同意的代辦都放在 metadata，交給對方系統處理。
    平台在等客戶回答（「是哪一張不見了？」）時狀態是 INPUT_REQUIRED，對方 Agent 才知道要再問客戶。"""
    md = "\n\n".join(m["text"] for m in out.get("messages", []) if m.get("text"))
    state = STATE["input" if out.get("_await") else "completed"][0 if v1 else 1]
    part = {"text": md, "mediaType": "text/markdown"} if v1 else {"kind": "text", "text": md}
    task = {"id": out.get("conversation_ref") or str(out.get("conversation_id", "")), "contextId": out.get("session_id", ""),
            "status": {"state": state, "timestamp": _rfc3339(created)},
            "artifacts": [{"artifactId": "reply", "name": "回覆", "parts": [part]}],
            "metadata": {k: out.get(k) for k in ("answered", "handoff", "risk", "agents", "actions", "action_items", "sources", "generated_by", "disclosure", "handoff_code") if k in out}}
    if not v1:
        task["kind"] = "task"
    return {"task": task} if v1 else task


def a2a_handle(store, cfg, client, headers, body, chat, version=""):
    """一個 A2A JSON-RPC 請求。chat(cid, channel, text, session_id) → /v1/chat 的對外回應（由 server 提供，同一套流程）。
    A2A-Version: 1.0 → v1.0 格式（SendMessage、TASK_STATE_*、parts 不帶 kind）；沒帶 → v0.3（message/send、kind）。"""
    rid = body.get("id") if isinstance(body, dict) else None
    try:
        rid, method, params = _envelope(body)
        count("a2a", method)
        hv = (headers.get("A2A-Version") or "").strip()
        if hv and hv not in A2A_VERSIONS:
            raise RpcError(400, VERSION_NOT_SUPPORTED, "不支援這個 A2A 版本", {"supported": list(A2A_VERSIONS), "requested": hv[:16]})
        v1 = hv == "1.0" or method in ("SendMessage", "GetTask")
        allowed(client, "a2a")
        ch = mcp_channel(cfg, client)
        if method in ("SendMessage", "message/send"):
            msg = params.get("message") or {}
            text = _a2a_text(msg)
            md = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
            hd = _Headers(headers, {"X-Customer-Token": md["customerToken"]} if isinstance(md.get("customerToken"), str) else {})
            cid = _customer(client, hd, md.get("customerId"))
            if not cid:
                raise RpcError(400, BAD_PARAMS, "要帶客戶：X-Customer-Token 標頭，或（呼叫端負責驗證的用戶端）message.metadata.customerId")
            sid = msg.get("contextId") if isinstance(msg.get("contextId"), str) and re.fullmatch(r"[0-9a-f]{12}", msg.get("contextId") or "") else None
            return 200, _ok(rid, _task(chat(cid, ch, text, sid), v1))
        if method in ("GetTask", "tasks/get"):
            from . import apigw
            conv = apigw.resolve_conv(store, params.get("id"))
            if not conv or not apigw.owns(store, conv, client):  # 不是這個用戶端開的對話：一律當成找不到
                raise RpcError(200, TASK_NOT_FOUND, "Task not found", _not_found(params.get("id"), v1))
            row = store.q("SELECT id, session_id, customer_id, reply, ok, handoff, risk, agents, at FROM conversations WHERE id=?", (conv,))[0]
            if client.get("identity") == "token" and _customer(client, headers, "") != row["customer_id"]:
                raise RpcError(200, TASK_NOT_FOUND, "Task not found", _not_found(params.get("id"), v1))
            rp = json.loads(row["reply"] or "{}")
            out = {"conversation_ref": apigw.conv_ref(store, conv), "session_id": row["session_id"], "answered": bool(row["ok"]), "handoff": bool(row["handoff"]),
                   "risk": row["risk"], "agents": [a for a in (row["agents"] or "").split("、") if a],
                   "messages": [{"text": b.get("text", "")} for b in rp.get("blocks", []) if b.get("text")], "sources": rp.get("sources", [])}
            return 200, _ok(rid, _task(out, v1, row["at"]))
        raise RpcError(404, NO_METHOD, f"沒有這個方法：{method[:40]}（支援 SendMessage、GetTask；v0.3 的 message/send、tasks/get）")
    except RpcError as e:
        return e.status, e.body(rid)
