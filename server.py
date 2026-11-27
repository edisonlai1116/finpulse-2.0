#!/usr/bin/env python3
"""FinPulse Agent Platform 伺服器。只用 Python 內建函式庫。

    python server.py              啟動（http://localhost:8080）
    python server.py --reset      清空並載入初始示意資料後啟動
    python server.py --port 9000  指定連接埠

登入是示範用的：前端以 X-User 標頭帶使用者代號，沒有密碼。正式環境要換成行內單一登入。
"""
import argparse
import hashlib
import json
import mimetypes
import os
import re
import sys
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from fp import __version__, evals, governance, metrics, reco, runtime, seed, semantic, tools
from fp.connectors import MockBank
from fp.store import Store, now

ROOT = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(ROOT, "web")
STORE = None
ROUTES = []


def route(method, pattern):
    def deco(fn):
        ROUTES.append((method, re.compile("^" + pattern + "$"), fn))
        return fn
    return deco


class Http(Exception):
    def __init__(self, code, msg):
        self.code, self.msg = code, msg


# ---------------------------------------------------------------- 設定

@route("GET", "/api/bootstrap")
def bootstrap(req):
    cfg = STORE.snapshot()
    bank = MockBank(cfg)
    customers = []
    for c in bank.customers():
        f = reco.features(cfg, bank, c["id"])
        customers.append({"id": c["id"], "name": c["name"], "age": c["age"], "samples": c["samples"], "segment": f["segment"], "personas": f["personas"]})
    return {"user": req.user, "users": [governance.user_of(STORE, u) for u in cfg["users"]], "policies": list(cfg["policies"].values()),
            "business": cfg["settings"]["business"], "channels": list(cfg["channels"].values()), "customers": customers,
            "version": __import__("fp").__version__}


@route("GET", "/api/cfg/([a-z_]+)")
def cfg_list(req, coll):
    cfg = STORE.snapshot()
    if coll not in cfg:
        raise Http(404, f"沒有集合 {coll}")
    return {"items": list(cfg[coll].values()), "meta": STORE.meta(coll), "policy": cfg["policies"].get(coll)}


@route("PUT", "/api/cfg/([a-z_]+)/([A-Za-z0-9_\\-]+)")
def cfg_put(req, coll, doc_id):
    return governance.submit(STORE, req.user, coll, doc_id, req.body.get("body") or {}, note=req.body.get("note", ""))


@route("DELETE", "/api/cfg/([a-z_]+)/([A-Za-z0-9_\\-]+)")
def cfg_delete(req, coll, doc_id):
    return governance.submit(STORE, req.user, coll, doc_id, None, op="delete")


@route("GET", "/api/versions/([a-z_]+)/([A-Za-z0-9_\\-]+)")
def versions(req, coll, doc_id):
    return {"versions": STORE.versions(coll, doc_id)}


@route("POST", "/api/rollback")
def rollback(req):
    return governance.rollback(STORE, req.user, req.body["coll"], req.body["id"], req.body["version"])


@route("GET", "/api/export")
def export(req):
    cfg = STORE.snapshot()
    return {k: list(v.values()) for k, v in cfg.items() if k != "mock_customers"}


@route("GET", "/api/tools")
def tool_list(req):
    cfg = STORE.snapshot()
    out = []
    for t in cfg["tools"].values():
        used = [s["name"] for s in cfg["skills"].values() if any(st["tool"] == t["id"] for st in s.get("steps", []))]
        granted = [a["name"] for a in cfg["agents"].values() if t["id"] in a.get("tools", [])]
        out.append(dict(t, implemented=t["id"] in tools.REGISTRY, used_by=used, granted_to=granted,
                        doc=(tools.REGISTRY[t["id"]].__doc__ or "").strip() if t["id"] in tools.REGISTRY else ""))
    return {"items": out}


# ---------------------------------------------------------------- 變更與覆核

@route("GET", "/api/changes")
def changes(req):
    return {"items": governance.list_changes(STORE)}


@route("POST", "/api/changes/(\\d+)/(approve|reject)")
def decide(req, cid, action):
    return governance.decide(STORE, req.user, int(cid), action == "approve", req.body.get("note", ""))


@route("GET", "/api/changes/(\\d+)/impact")
def impact(req, cid):
    return evals.impact(STORE, int(cid))


@route("GET", "/api/audit")
def audit(req):
    return {"items": STORE.q("SELECT * FROM audit ORDER BY id DESC LIMIT 300")}


# ---------------------------------------------------------------- 對話

@route("POST", "/api/chat")
def chat(req):
    b = req.body
    if not (b.get("text") or "").strip():
        raise Http(400, "請輸入問題")
    return runtime.turn(STORE, b["customer"], b["text"].strip()[:500], channel=b.get("channel", "cust"), session_id=b.get("session_id"))


@route("GET", "/api/home")
def home(req):
    return runtime.home(STORE, req.query["customer"], req.query.get("channel", "cust"))


@route("POST", "/api/events")
def events(req):
    b = req.body
    STORE.x("INSERT INTO events(at,conv_id,type,data) VALUES(?,?,?,?)", (now(), b.get("conv_id"), b["type"], json.dumps(b.get("data") or {}, ensure_ascii=False)))
    if b["type"] == "feedback" and (b.get("data") or {}).get("value") == "down" and b.get("conv_id"):
        STORE.x("UPDATE conversations SET review_status='待審', review_reason=CASE WHEN review_reason='' THEN '客戶按不滿意' ELSE review_reason||'、客戶按不滿意' END WHERE id=? AND review_status IN ('','待審')", (b["conv_id"],))
    return {"ok": True}


@route("GET", "/api/conversations")
def conversations(req):
    where = "WHERE review_status!=''" if req.query.get("review") else ""
    rows = STORE.q(f"SELECT id,session_id,at,channel,customer_id,text,agents,skills,ok,risk,handoff,latency_ms,tokens,review_reason,review_status,review_by,review_note,simulated FROM conversations {where} ORDER BY id DESC LIMIT ?",
                   (int(req.query.get("limit", 100)),))
    names = {c["id"]: c["name"] for c in STORE.snapshot()["mock_customers"].values()}
    for r in rows:
        r["customer"] = names.get(r["customer_id"], r["customer_id"])
    return {"items": rows}


@route("GET", "/api/conversations/(\\d+)")
def conversation(req, cid):
    rows = STORE.q("SELECT * FROM conversations WHERE id=?", (int(cid),))
    if not rows:
        raise Http(404, "找不到對話")
    c = rows[0]
    c["reply"], c["guards"] = json.loads(c["reply"]), json.loads(c["guards"])
    t = STORE.q("SELECT spans FROM traces WHERE conv_id=?", (int(cid),))
    c.update(json.loads(t[0]["spans"]) if t else {})
    c["customer"] = STORE.snapshot()["mock_customers"].get(c["customer_id"], {}).get("name", c["customer_id"])
    return c


@route("GET", "/api/conversations/(\\d+)/otlp")
def conversation_otlp(req, cid):
    """把一則對話的執行軌跡轉成 OTLP/JSON（OpenTelemetry 標準格式），可直接送進任何支援 OTLP 的監控後端。"""
    c = conversation(req, cid)
    try:
        t0 = int(datetime.fromisoformat(c["at"]).timestamp() * 1e9)
    except ValueError:
        t0 = 0
    trace_id = hashlib.md5(f"fp-conv-{cid}".encode()).hexdigest()
    sid = lambda n: hashlib.md5(f"{trace_id}-{n}".encode()).hexdigest()[:16]

    def attrs(d):
        out = []
        for k, v in d.items():
            if isinstance(v, bool):
                val = {"boolValue": v}
            elif isinstance(v, int):
                val = {"intValue": str(v)}
            elif isinstance(v, float):
                val = {"doubleValue": v}
            else:
                val = {"stringValue": v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}
            out.append({"key": k, "value": val})
        return out

    root = {"traceId": trace_id, "spanId": sid("root"), "name": "agent.turn", "kind": 2,
            "startTimeUnixNano": str(t0), "endTimeUnixNano": str(t0 + int(c.get("wall_ms", 0) * 1e6)),
            "attributes": attrs({"fp.conversation_id": c["id"], "fp.channel": c["channel"], "fp.agents": c["agents"], "fp.skills": c["skills"],
                                 "fp.risk": c["risk"], "fp.answered": bool(c["ok"]), "fp.handoff": bool(c["handoff"]),
                                 "gen_ai.usage.total_tokens": c["tokens"], "fp.simulated": bool(c["simulated"])})}
    spans, cur = [root], t0
    for i, sp in enumerate(c.get("spans", [])):
        dur = int(sp["ms"] * 1e6)
        spans.append({"traceId": trace_id, "spanId": sid(i), "parentSpanId": root["spanId"], "name": sp["name"], "kind": 1,
                      "startTimeUnixNano": str(cur), "endTimeUnixNano": str(cur + dur),
                      "attributes": attrs(dict({"fp.kind": sp["kind"]}, **{f"fp.{k}": v for k, v in sp["attrs"].items()}))})
        cur += dur
    return {"resourceSpans": [{"resource": {"attributes": attrs({"service.name": "finpulse-agent-platform", "service.version": __version__})},
                               "scopeSpans": [{"scope": {"name": "finpulse.runtime", "version": __version__}, "spans": spans}]}]}


@route("POST", "/api/conversations/(\\d+)/review")
def review(req, cid):
    if not req.user["review"]:
        raise governance.Forbidden(f"{req.user['role_name']}沒有審核回覆的權限（需要主管或風控法遵）")
    b = req.body
    if b.get("status") not in ("合格", "不合格"):
        raise Http(400, "審核結果必須是 合格 或 不合格")
    rows = STORE.q("SELECT * FROM conversations WHERE id=?", (int(cid),))
    if not rows:
        raise Http(404, "找不到對話")
    STORE.x("UPDATE conversations SET review_status=?, review_by=?, review_note=? WHERE id=?", (b["status"], req.user["name"], b.get("note", ""), int(cid)))
    STORE.audit(req.user, "審核回覆", f"對話 #{cid}：{b['status']}", b.get("note", ""))
    out = {"ok": True}
    if b.get("add_test"):
        expect = [e.strip() for e in re.split(r"[、,，]", b.get("expect", "")) if e.strip()]
        tid = "t_r" + str(cid)
        out["test"] = governance.submit(STORE, req.user, "tests", tid, {"customer": rows[0]["customer_id"], "channel": rows[0]["channel"], "turns": [rows[0]["text"]],
                                                                         "expect_skills": [], "expect_contains": expect, "source": f"回覆審核 #{cid}"})
    return out


# ---------------------------------------------------------------- 語意層回流

@route("GET", "/api/unmatched")
def unmatched(req):
    cfg = STORE.snapshot()
    rows = STORE.q("SELECT * FROM unmatched ORDER BY count DESC, at DESC")
    for r in rows:
        r["suggest"] = semantic.suggest_concept(cfg, r["term"])
    return {"items": rows}


@route("POST", "/api/unmatched/map")
def unmatched_map(req):
    cfg = STORE.snapshot()
    term, concept = req.body["term"].strip(), req.body["concept"]
    g = cfg["glossary"].get(concept)
    if not g:
        raise Http(400, "概念不存在")
    if term in g["synonyms"]:
        raise Http(400, "這個說法已經在詞庫裡")
    ch = governance.submit(STORE, req.user, "glossary", concept, dict(g, synonyms=g["synonyms"] + [term]), note=f"歸入新說法「{term}」")
    STORE.x("DELETE FROM unmatched WHERE term=?", (term,))
    return ch


@route("POST", "/api/unmatched/ignore")
def unmatched_ignore(req):
    STORE.x("DELETE FROM unmatched WHERE term=?", (req.body["term"],))
    STORE.audit(req.user, "忽略新說法", req.body["term"])
    return {"ok": True}


# ---------------------------------------------------------------- 個人化

@route("GET", "/api/customer/([A-Za-z0-9]+)")
def customer(req, cid):
    cfg = STORE.snapshot()
    bank = MockBank(cfg)
    c = bank.customer(cid)
    rec = reco.recommend(cfg, bank, cid, {}, ())
    f = rec["features"]
    camps = [{"id": k["id"], "name": k["name"], "registered": k["id"] in c.get("registered", [])}
             for k in cfg["campaigns"].values() if k["need_register"] and k["status"] == "已發布" and f["has"].get(k["card"])]
    return {"profile": bank.profile(cid), "features": f, "cards": bank.cards(cid), "tx": list(reversed(c["tx"])), "bill": c["bill"],
            "campaigns": camps, "reco": {"list": rec["list"], "excluded": [e for e in rec["excluded"] if not e.get("silent")]}}


@route("POST", "/api/demo/customer/([A-Za-z0-9]+)")
def demo_customer(req, cid):
    """示範用：切換示意客戶的行銷同意、語氣偏好、活動登錄狀態。只影響模擬資料。"""
    cfg = STORE.snapshot()
    c = dict(cfg["mock_customers"][cid])
    b = req.body
    if "consent" in b:
        c["consent"] = bool(b["consent"])
    if b.get("tone") in ("簡潔", "親切"):
        c["tone"] = b["tone"]
    if b.get("toggle_register"):
        reg = list(c.get("registered", []))
        reg.remove(b["toggle_register"]) if b["toggle_register"] in reg else reg.append(b["toggle_register"])
        c["registered"] = reg
    STORE.put("mock_customers", cid, c, req.user["name"], "示範操作")
    STORE.audit(req.user, "示範操作：調整示意客戶", c["name"], json.dumps(b, ensure_ascii=False))
    return {"ok": True}


# ---------------------------------------------------------------- 品質與監控

@route("POST", "/api/evals/run")
def evals_run(req):
    return evals.run(STORE, user=req.user)


@route("GET", "/api/evals/last")
def evals_last(req):
    return {"last": evals.last(STORE)}


@route("GET", "/api/metrics")
def metrics_get(req):
    return metrics.summary(STORE)


@route("POST", "/api/simulate")
def simulate(req):
    n = max(1, min(300, int(req.body.get("n", 60))))
    made = metrics.simulate(STORE, n, seed=int(req.body.get("seed", 7)))
    STORE.audit(req.user, "產生模擬流量", f"{made} 則")
    return {"made": made}


@route("POST", "/api/reset")
def reset(req):
    if req.body.get("confirm") != "RESET":
        raise Http(400, "需要確認字串")
    STORE.reset(seed.CONFIG)
    STORE.audit(req.user, "重置示範資料", "載入初始設定，清空營運資料")
    return {"ok": True}


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "FinPulse/0.1"

    def log_message(self, fmt, *args):
        if os.environ.get("FP_ACCESS_LOG"):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, code, payload, ctype="application/json; charset=utf-8"):
        data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _static(self, path):
        if path == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        full = os.path.normpath(os.path.join(WEB, rel))
        if not full.startswith(WEB) or not os.path.isfile(full):
            return self._send(404, {"error": "找不到頁面"})
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype.endswith("javascript"):
            ctype += "; charset=utf-8"
        with open(full, "rb") as f:
            self._send(200, f.read(), ctype)

    def _handle(self, method):
        u = urlparse(self.path)
        if not u.path.startswith("/api/"):
            return self._static(u.path) if method == "GET" else self._send(405, {"error": "不支援的方法"})
        self.query = {k: v[0] for k, v in parse_qs(u.query).items()}
        self.body = {}
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            try:
                self.body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self._send(400, {"error": "請求內容不是合法的 JSON"})
        try:
            self.user = governance.user_of(STORE, self.headers.get("X-User", ""))
            for m, pat, fn in ROUTES:
                mt = pat.match(u.path)
                if m == method and mt:
                    return self._send(200, fn(self, *mt.groups()))
            self._send(404, {"error": "找不到這個 API"})
        except Http as e:
            self._send(e.code, {"error": e.msg})
        except governance.Forbidden as e:
            self._send(403, {"error": str(e)})
        except governance.Invalid as e:
            self._send(422, {"error": str(e)})
        except KeyError as e:
            self._send(400, {"error": f"缺少或找不到 {e}"})
        except Exception as e:  # 不把內部錯誤細節丟給前端，但印在伺服器端方便除錯
            import traceback
            traceback.print_exc()
            self._send(500, {"error": f"伺服器內部錯誤：{type(e).__name__}"})

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_DELETE(self):
        self._handle("DELETE")


def make_store(path, reset=False):
    global STORE
    if path != ":memory:":
        os.makedirs(os.path.dirname(path), exist_ok=True)
    STORE = Store(path)
    if reset or STORE.is_empty():
        STORE.reset(seed.CONFIG)
    return STORE


def main():
    ap = argparse.ArgumentParser(description="FinPulse Agent Platform")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--db", default=os.path.join(ROOT, "var", "finpulse.db"))
    ap.add_argument("--reset", action="store_true", help="清空並載入初始示意資料")
    ap.add_argument("--simulate", type=int, default=0, help="啟動時產生 N 則模擬流量")
    ap.add_argument("--open", action="store_true", help="啟動後自動開啟瀏覽器")
    a = ap.parse_args()
    for stream in (sys.stdout, sys.stderr):  # Windows 主控台不是 UTF-8 時避免印中文出錯
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    make_store(a.db, a.reset)
    if a.simulate:
        metrics.simulate(STORE, a.simulate)
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    url = f"http://{'127.0.0.1' if a.host in ('0.0.0.0', '') else a.host}:{a.port}"
    print(f"FinPulse Agent Platform 已啟動：{url}　（Ctrl+C 結束）")
    if a.open:
        import webbrowser
        threading.Timer(0.6, webbrowser.open, (url,)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
