"""執行軌跡 → OpenTelemetry（OTLP/JSON），名稱對齊 OpenTelemetry GenAI 語意慣例。

為什麼要對齊：Azure Monitor／Microsoft Foundry、Google Cloud Trace、Datadog LLM Observability 這類監控只認
GenAI 慣例的名稱（`invoke_agent`、`execute_tool`、`chat`、`gen_ai.*` 屬性）。照慣例輸出，行內監控不用另寫轉換。

- 慣例版本：`SEMCONV`。GenAI 慣例目前仍是「開發中」（名稱改過：`gen_ai.system`→`gen_ai.provider.name`、
  prompt／completion tokens→input／output tokens），所以所有名稱集中在這個檔案，改名只改這裡。
- 節點：
    invoke_agent {Agent}（INTERNAL，一則對話一個根節點）
      ├ guardrail.input／semantic.understand／host.route／…（平台步驟，INTERNAL，屬性 fp.*）
      │   ├ execute_tool {工具}（INTERNAL，真的經工具閘道呼叫的才有）
      │   └ chat {模型}（CLIENT，真的呼叫模型才有；沒接模型就不會出現）
- 不輸出對話內容（客戶原話、回覆、提示詞）：慣例裡這些是選用（Opt-In），而且會帶個資。
- 呼叫端帶 W3C `traceparent` 來時，沿用對方的 trace id，App 那一段與平台這一段會串在同一條追蹤。
- 主動推送：設了 `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`（或 `OTEL_EXPORTER_OTLP_ENDPOINT`，自動加 /v1/traces）才推，
  預設關閉；背景佇列送，不拖慢回覆；佇列滿就丟並計數。標頭（例如金鑰）讀 `OTEL_EXPORTER_OTLP_HEADERS`，只放記憶體。
"""
import hashlib
import gzip
import json
import os
import queue
import re
import secrets
import threading
import time
import urllib.parse
import urllib.request

SEMCONV = "1.45.0"
SCHEMA_URL = "https://opentelemetry.io/schemas/" + SEMCONV
SCOPE = "finpulse.runtime"

# 慣例名稱（集中一處）
OP = "gen_ai.operation.name"
AGENT_ID, AGENT_NAME, AGENT_DESC, AGENT_VER = "gen_ai.agent.id", "gen_ai.agent.name", "gen_ai.agent.description", "gen_ai.agent.version"
CONV_ID = "gen_ai.conversation.id"
PROVIDER = "gen_ai.provider.name"
REQ_MODEL, RESP_MODEL, TEMP = "gen_ai.request.model", "gen_ai.response.model", "gen_ai.request.temperature"
IN_TOK, OUT_TOK = "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens"
TOOL_NAME, TOOL_TYPE, TOOL_DESC, TOOL_CALL_ID = "gen_ai.tool.name", "gen_ai.tool.type", "gen_ai.tool.description", "gen_ai.tool.call.id"
ERROR_TYPE = "error.type"
INVOKE_AGENT, EXECUTE_TOOL, CHAT = "invoke_agent", "execute_tool", "chat"
KIND_INTERNAL, KIND_SERVER, KIND_CLIENT = 1, 2, 3
STATUS_ERROR = 2

TARGETS = "Azure Monitor（Application Insights）／Microsoft Foundry、Google Cloud Trace、AWS X-Ray（ADOT）、Datadog、Grafana Tempo、Jaeger"

# ---------------------------------------------------------------- 一則對話內的事件紀錄（工具呼叫、模型呼叫）

_local = threading.local()


class Recording:
    """包住一則對話：期間經過工具閘道與模型的呼叫都記下來（時間從這則開始算，毫秒）。
    可巢狀：離開時還原外層，並把這一層記到的事件也交給外層（例如「上場前檢查」包住好幾則對話，統計全部的模型呼叫）。"""

    def __init__(self, limit=200, ctx=None):
        self.limit, self.ctx = limit, ctx

    def __enter__(self):
        self.prev = getattr(_local, "rec", None)
        self.t0 = time.perf_counter()
        self.events = []
        _local.rec = self
        return self

    def __exit__(self, *exc):
        _local.rec = self.prev
        if self.prev is not None:
            room = self.prev.limit - len(self.prev.events)
            self.prev.events.extend(self.events[:max(0, room)])
        return False

    def offset(self, t):
        return round((t - self.t0) * 1000, 2)


def recording(limit=200, ctx=None):
    return Recording(limit, ctx)


def current():
    return getattr(_local, "rec", None)


def offset(t):
    rec = current()
    return rec.offset(t) if rec else 0.0


def note(kind, t_start, **attrs):
    """記一筆事件（kind：tool／chat）；不在對話裡（例如模型頁的測試）就什麼都不做。"""
    rec = current()
    if rec is not None and len(rec.events) < rec.limit:
        rec.events.append(dict(attrs, type=kind, t=rec.offset(t_start), ms=round((time.perf_counter() - t_start) * 1000, 2)))


def provider_name(source, kind, base_url=""):
    """平台的模型來源 → 慣例的 gen_ai.provider.name（已知值）。OpenAI 相容閘道（LiteLLM、vLLM）照 API 格式算 openai。"""
    host = (urllib.parse.urlparse(base_url or "").hostname or "").lower()
    if kind == "azure_openai" or host.endswith(".openai.azure.com"):
        return "azure.ai.openai"
    if host.endswith("ollama.com") or ":11434" in (base_url or ""):  # Ollama 的預設埠；其他地端服務（vLLM、LM Studio）是 OpenAI 相容格式
        return "ollama"
    for suffix, name in ((".services.ai.azure.com", "azure.ai.inference"), ("generativelanguage.googleapis.com", "gcp.gemini"),
                         ("aiplatform.googleapis.com", "gcp.vertex_ai"), ("amazonaws.com", "aws.bedrock"), ("anthropic.com", "anthropic"),
                         ("deepseek.com", "deepseek"), ("mistral.ai", "mistral"), ("groq.com", "groq")):
        if host.endswith(suffix):
            return name
    return "openai"


# ---------------------------------------------------------------- W3C traceparent

_TP = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")


def parse_traceparent(value):
    """照 W3C Trace Context 解析：只收小寫十六進位；版本 ff 無效；版本 00 必須剛好 55 字；
    更新的版本只讀前 55 字（後面要接「-」）。不合法或全零回 None（照規定忽略，自己開新的追蹤）。"""
    v = (value or "").strip()
    if len(v) > 512:
        return None
    if len(v) > 55 and not v.startswith("00-") and v[55] == "-":
        v = v[:55]
    m = _TP.match(v)
    if not m or m.group(1) == "ff" or set(m.group(2)) == {"0"} or set(m.group(3)) == {"0"}:
        return None
    return {"trace_id": m.group(2), "parent_id": m.group(3), "flags": m.group(4)}


def new_context(parent=None):
    """這一則對話的追蹤身分：trace id 隨機產生（不同環境、重置資料庫後也不會撞號），呼叫端有帶就沿用對方的；
    起點在回合一開始就記下（奈秒），對得上 App 那一段的時間。"""
    return {"trace_id": parent["trace_id"] if parent else secrets.token_hex(16), "root_id": secrets.token_hex(8),
            "parent_id": parent["parent_id"] if parent else None, "flags": parent["flags"] if parent else "01",
            "start_ns": time.time_ns()}


def context_of(c):
    """從存下來的對話取追蹤身分；舊紀錄（0.26.14 以前）沒有就用對話編號推算，起點用紀錄時間。"""
    ctx = c.get("otel")
    if ctx:
        return ctx
    from datetime import datetime
    parent = c.get("traceparent") or None
    trace_id = parent["trace_id"] if parent else hashlib.md5(f"fp-conv-{c['id']}".encode()).hexdigest()
    try:
        t0 = int(datetime.fromisoformat(c["at"]).timestamp() * 1e9)
    except (ValueError, TypeError, KeyError):
        t0 = 0
    return {"trace_id": trace_id, "root_id": hashlib.md5(f"{trace_id}-{c['id']}-root".encode()).hexdigest()[:16],
            "parent_id": parent["parent_id"] if parent else None, "flags": (parent or {}).get("flags", "01"), "start_ns": t0}


def traceparent(ctx):
    return f"00-{ctx['trace_id']}-{ctx['root_id']}-{ctx.get('flags') or '01'}"


def sampled(ctx):
    """呼叫端標了「不取樣」（flags 最低位元是 0）就不主動推送，照對方的取樣決定。"""
    try:
        return bool(int(ctx.get("flags") or "01", 16) & 1)
    except ValueError:
        return True


# 平台自己的屬性裡，可能帶客戶原話的只輸出筆數（例如語意層對不到的詞）
_TEXTY = {"unknown"}


# ---------------------------------------------------------------- 匯出

def _attrs(d):
    out = []
    for k, v in d.items():
        if v is None or v == "":
            continue
        if isinstance(v, bool):
            val = {"boolValue": v}
        elif isinstance(v, int):
            val = {"intValue": str(v)}
        elif isinstance(v, float):
            val = {"doubleValue": v}
        elif isinstance(v, (list, tuple)) and all(isinstance(x, str) for x in v):
            val = {"arrayValue": {"values": [{"stringValue": x} for x in v]}}
        else:
            val = {"stringValue": v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}
        out.append({"key": k, "value": val})
    return out


def _agent_of(cfg, names):
    """對話裡第一個上場的 Agent；沒有 Agent 上場（被護欄擋下、寒暄）就是平台的 Host。"""
    agents = (cfg or {}).get("agents") or {}
    for nm in names:
        for aid, a in agents.items():
            if a.get("name") == nm:
                return aid, a
    return "host", {"name": "Host", "desc": "平台主控：護欄、路由、組回覆"}


def export(c, cfg, version=""):
    """c：/api/conversations/{id} 的內容（含 spans、calls、wall_ms、traceparent）。回 OTLP/JSON（ExportTraceServiceRequest）。"""
    ctx = context_of(c)
    t0, trace_id, root_id = int(ctx.get("start_ns") or 0), ctx["trace_id"], ctx["root_id"]
    sid = lambda n: hashlib.md5(f"{trace_id}-{c['id']}-{n}".encode()).hexdigest()[:16]
    ns = lambda ms: str(t0 + int(ms * 1e6))
    names = [x for x in str(c.get("agents") or "").split("、") if x]
    aid, agent = _agent_of(cfg, names)
    calls = c.get("calls") or []
    chats = [e for e in calls if e.get("type") == "chat"]
    tok_in = [e.get("in") for e in chats if e.get("ok", True)]
    tok_out = [e.get("out") for e in chats if e.get("ok", True)]
    usage = c.get("trace", {}).get("usage") or {}
    root_attrs = {
        OP: INVOKE_AGENT, AGENT_ID: aid, AGENT_NAME: agent.get("name"), AGENT_DESC: agent.get("desc") or agent.get("description"),
        AGENT_VER: usage.get("prompt_version") or None, CONV_ID: c.get("session_id"),
    }
    ok_chats = [e for e in chats if e.get("ok", True)]
    if ok_chats:  # 真的用了模型才寫模型相關屬性；沒接模型就沒有 gen_ai.provider.name／request.model
        root_attrs.update({PROVIDER: ok_chats[0]["provider"], REQ_MODEL: ok_chats[0]["model"]})
        if all(isinstance(x, int) for x in tok_in) and tok_in:
            root_attrs[IN_TOK] = sum(tok_in)
        if all(isinstance(x, int) for x in tok_out) and tok_out:
            root_attrs[OUT_TOK] = sum(tok_out)
    root_attrs.update({"fp.conversation_id": c["id"], "fp.channel": c.get("channel"), "fp.agents": names, "fp.skills": [x for x in str(c.get("skills") or "").split("、") if x],
                       "fp.risk": c.get("risk"), "fp.answered": bool(c.get("ok")), "fp.handoff": bool(c.get("handoff")),
                       "fp.mode": "planner" if (c.get("trace") or {}).get("planner", {}).get("used") else "rules",
                       "fp.model_used": bool(ok_chats), "fp.simulated": bool(c.get("simulated"))})
    wall = float(c.get("wall_ms") or 0)
    root = {"traceId": trace_id, "spanId": root_id, "name": f"{INVOKE_AGENT} {agent.get('name')}", "kind": KIND_INTERNAL,
            "startTimeUnixNano": ns(0), "endTimeUnixNano": ns(wall), "attributes": _attrs(root_attrs), "status": {}}
    if ctx.get("parent_id"):
        root["parentSpanId"] = ctx["parent_id"]
    spans, stages, cur = [root], [], 0.0
    for i, sp in enumerate(c.get("spans", [])):
        start = sp["t"] if isinstance(sp.get("t"), (int, float)) else cur  # 舊紀錄沒有起點：依序排
        cur = start + sp["ms"]
        node = {"traceId": trace_id, "spanId": sid(i), "parentSpanId": root_id, "name": sp["name"], "kind": KIND_INTERNAL,
                "startTimeUnixNano": ns(start), "endTimeUnixNano": ns(start + sp["ms"]),
                "attributes": _attrs(dict({"fp.kind": sp["kind"]}, **{(f"fp.{k}_count" if k in _TEXTY else f"fp.{k}"): (len(v) if k in _TEXTY and isinstance(v, (list, tuple)) else v)
                                                                      for k, v in (sp.get("attrs") or {}).items()})), "status": {}}
        spans.append(node)
        stages.append((start, start + sp["ms"], node["spanId"]))

    def parent_of(e):
        """事件落在哪個平台步驟的時間範圍裡，就掛在那個步驟下面（取最短的）；都不在就掛根節點。"""
        a, b = e["t"], e["t"] + e["ms"]
        inside = [(hi - lo, s) for lo, hi, s in stages if lo - 0.5 <= a and b <= hi + 0.5]
        return min(inside)[1] if inside else root_id

    tools = (cfg or {}).get("tools") or {}
    for j, e in enumerate(calls):
        if e.get("type") == "tool":
            meta = tools.get(e["tool"]) or {}
            at = {OP: EXECUTE_TOOL, TOOL_NAME: e["tool"], TOOL_TYPE: "function", TOOL_DESC: meta.get("title"),
                  "fp.tool.source": meta.get("source"), "fp.tool.data_sources": e.get("sources") or None, "fp.agent": e.get("agent"), "fp.tool.status": e.get("status", "ok")}
            name, kind = f"{EXECUTE_TOOL} {e['tool']}", KIND_INTERNAL
        else:
            at = {OP: CHAT, PROVIDER: e.get("provider"), REQ_MODEL: e.get("model"), RESP_MODEL: e.get("resp_model"), CONV_ID: c.get("session_id"),
                  TEMP: e.get("temperature"), IN_TOK: e.get("in"), OUT_TOK: e.get("out"), "fp.purpose": e.get("purpose"), "fp.source": e.get("source")}
            name, kind = f"{CHAT} {e.get('model')}", KIND_CLIENT
        node = {"traceId": trace_id, "spanId": sid(f"e{j}"), "parentSpanId": parent_of(e), "name": name, "kind": kind,
                "startTimeUnixNano": ns(e["t"]), "endTimeUnixNano": ns(e["t"] + e["ms"]), "attributes": _attrs(at), "status": {}}
        if not e.get("ok", True):
            node["attributes"] += _attrs({ERROR_TYPE: e.get("error") or "error"})
            node["status"] = {"code": STATUS_ERROR, "message": e.get("error") or ""}
        spans.append(node)
    return {"resourceSpans": [{"resource": {"attributes": _attrs({"service.name": "finpulse-agent-platform", "service.version": version,
                                                                 "service.namespace": "sinopac.digital"})},
                               "schemaUrl": SCHEMA_URL,
                               "scopeSpans": [{"scope": {"name": SCOPE, "version": version}, "schemaUrl": SCHEMA_URL, "spans": spans}]}]}


# ---------------------------------------------------------------- 主動推送（OTLP/HTTP JSON）

def _endpoint():
    ep = os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "").strip()
    if ep:
        return ep
    base = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    return base.rstrip("/") + "/v1/traces" if base else ""


def _headers():
    out = {}
    for part in os.environ.get("OTEL_EXPORTER_OTLP_HEADERS", "").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            out[urllib.parse.unquote(k.strip())] = urllib.parse.unquote(v.strip())
    return out


def _split_userinfo(url):
    """網址裡帶帳號密碼（http://帳號:密碼@主機）時，拿出來改成 Basic 認證標頭；網址本身不再帶密碼。"""
    import base64
    u = urllib.parse.urlparse(url)
    if not u.username:
        return url, {}
    netloc = u.hostname + (f":{u.port}" if u.port else "")
    cred = base64.b64encode(f"{urllib.parse.unquote(u.username)}:{urllib.parse.unquote(u.password or '')}".encode()).decode()
    return urllib.parse.urlunparse(u._replace(netloc=netloc)), {"Authorization": "Basic " + cred}


class Pusher:
    """背景批次送出（比照 OpenTelemetry SDK 的 BatchSpanProcessor）：回覆不等監控；最多每秒送一批、一批最多 BATCH 則，
    gzip 壓縮；送不出去重試一次，失敗計數，不影響服務。佇列滿了就丟並計數（監控不能拖垮對客服務）。"""
    BATCH, WAIT_S, TIMEOUT_S = 64, 1.0, 5

    def __init__(self):
        self.q = queue.Queue(maxsize=2000)
        self.stats = {"sent": 0, "batches": 0, "failed": 0, "dropped": 0, "last_error": "", "last_at": ""}
        self.thread = None
        self.lock = threading.Lock()

    def configured(self):
        return bool(_endpoint())

    def info(self):
        ep = _endpoint()
        u = urllib.parse.urlparse(ep) if ep else None
        host = (u.hostname or "") + (f":{u.port}" if u and u.port else "") if u else ""  # 只給主機與埠：網址裡的帳號密碼、路徑都不顯示
        return dict(self.stats, enabled=bool(ep), target=host, semconv=SEMCONV, headers=len(_headers()))

    def push(self, payload):
        if not self.configured():
            return False
        with self.lock:
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._run, name="otlp-push", daemon=True)
                self.thread.start()
        try:
            self.q.put_nowait(payload)
            return True
        except queue.Full:
            self.stats["dropped"] += 1
            return False

    def _send(self, payloads):
        merged = {"resourceSpans": [rs for p in payloads for rs in p.get("resourceSpans", [])]}
        body = gzip.compress(json.dumps(merged, ensure_ascii=False).encode("utf-8"))
        url, auth = _split_userinfo(_endpoint())
        hdr = dict({"Content-Type": "application/json", "Content-Encoding": "gzip"}, **auth)
        hdr.update(_headers())
        req = urllib.request.Request(url, data=body, method="POST", headers=hdr)
        with urllib.request.urlopen(req, timeout=self.TIMEOUT_S) as r:
            r.read()

    def _run(self):
        from .store import now
        while True:
            batch = [self.q.get()]
            end = time.time() + self.WAIT_S
            while len(batch) < self.BATCH:  # 湊一批：最多等 1 秒或湊滿
                left = end - time.time()
                if left <= 0:
                    break
                try:
                    batch.append(self.q.get(timeout=left))
                except queue.Empty:
                    break
            for attempt in (0, 1):
                try:
                    self._send(batch)
                    self.stats["sent"] += len(batch)
                    self.stats["batches"] += 1
                    self.stats["last_at"] = now()
                    break
                except Exception as e:  # 監控端掛掉不能拖垮服務：記下原因（不含標頭與網址）就好
                    if attempt:
                        self.stats["failed"] += len(batch)
                        self.stats["last_error"] = type(e).__name__ + (f"（HTTP {e.code}）" if hasattr(e, "code") else "")
                    else:
                        time.sleep(0.5)


PUSHER = Pusher()
