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

from fp import graph, __version__, auth, evals, governance, importer, knowledge, learn, llm, metrics, package, population, vectors, reco, runtime, seed, semantic, tools
from fp.connectors import MockBank
from fp.store import Store, now

ROOT = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(ROOT, "web")
STORE = None
VAULT = None  # 知識庫資料夾（可用 Obsidian 開啟）；測試用的記憶體資料庫不寫檔
GATE = auth.Gate()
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
            "version": __version__, "population": population.N, "gate": GATE.enabled, "llm": llm.CONN.public()["active"]}


@route("GET", "/api/cfg/([a-z_]+)")
def cfg_list(req, coll):
    cfg = STORE.snapshot()
    if coll not in cfg:
        raise Http(404, f"沒有集合 {coll}")
    return {"items": list(cfg[coll].values()), "meta": STORE.meta(coll), "policy": cfg["policies"].get(coll)}


@route("PUT", "/api/cfg/([a-z_]+)/([A-Za-z0-9_\\-]+)")
def cfg_put(req, coll, doc_id):
    before = STORE.snapshot().get(coll, {}).get(doc_id)
    return _to_vault(governance.submit(STORE, req.user, coll, doc_id, req.body.get("body") or {}, note=req.body.get("note", "")), before)


@route("DELETE", "/api/cfg/([a-z_]+)/([A-Za-z0-9_\\-]+)")
def cfg_delete(req, coll, doc_id):
    return _to_vault(governance.submit(STORE, req.user, coll, doc_id, None, op="delete"))


@route("GET", "/api/versions/([a-z_]+)/([A-Za-z0-9_\\-]+)")
def versions(req, coll, doc_id):
    return {"versions": STORE.versions(coll, doc_id)}


@route("POST", "/api/rollback")
def rollback(req):
    return _to_vault(governance.rollback(STORE, req.user, req.body["coll"], req.body["id"], req.body["version"]))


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
    return _to_vault(governance.decide(STORE, req.user, int(cid), action == "approve", req.body.get("note", "")))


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
    res = runtime.turn(STORE, b["customer"], b["text"].strip()[:500], channel=b.get("channel", "cust"), session_id=b.get("session_id"), polish=True)
    if AUTOLEARN:
        learn.maybe_run_async(STORE)  # 每累積一定數量的新對話，背景學一輪
    return res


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

# ---------------------------------------------------------------- AI 學習（持續優化）

@route("GET", "/api/learn")
def learn_get(req):
    return learn.overview(STORE)


@route("POST", "/api/learn/run")
def learn_run(req):
    if req.user["role"] not in ("data", "pm", "manager"):
        raise governance.Forbidden(f"{req.user['role_name']}不能啟動 AI 學習")
    if learn.STATE["running"]:
        raise Http(409, "正在學習中，請稍候再看結果")
    out = learn.run(STORE, by=req.user, use_model=req.body.get("use_model", True))
    return dict(learn.overview(STORE), ran=out)


@route("POST", "/api/learn/(\\d+)/(accept|reject|revert)")
def learn_decide(req, sid, action):
    if action == "accept":
        s = learn.accept(STORE, req.user, sid, req.body.get("concept"))
        if s["kind"] == "note":
            _to_vault({"coll": "notes", "doc_id": s["payload"]["note_id"], "status": "已生效"})
    elif action == "reject":
        s = learn.reject(STORE, req.user, sid, req.body.get("note", ""))
    else:
        s = learn.revert(STORE, req.user, sid)
    return s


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


# ---------------------------------------------------------------- 知識庫

def _to_vault(change, before=None):
    """知識筆記的變更生效後，寫回 knowledge/ 資料夾，讓 Obsidian 看到的就是 Agent 正在用的版本。"""
    if change.get("coll") == "notes" and change.get("status") in ("已生效", "已核准"):
        vectors.sync_async(STORE)  # 筆記有變：背景重算有變動的小節
    if VAULT and change.get("coll") == "notes" and change.get("status") in ("已生效", "已核准"):
        note = STORE.snapshot().get("notes", {}).get(change["doc_id"])
        old = before or change.get("before")
        try:
            if note:
                knowledge.write_note(VAULT, note, old)
            elif old:  # 筆記被刪除：檔案不刪，改名留底，交給人決定
                p = os.path.join(VAULT, knowledge.rel_path(old))
                if os.path.isfile(p):
                    os.replace(p, p + ".已刪除")
        except OSError as e:
            STORE.audit("system", "寫回知識庫資料夾失敗", change.get("title", ""), str(e))
    return change


@route("GET", "/api/kb")
def kb_get(req):
    cfg = STORE.snapshot()
    notes = cfg.get("notes", {})
    back = {n["id"]: knowledge.backlinks(cfg, n) for n in notes.values()}
    names = knowledge.by_name(cfg)
    out_links = {n["id"]: [{"name": l, "id": names.get(l.lower())} for l in knowledge.links(n)] for n in notes.values()}
    cited = {}
    for r in STORE.q("SELECT spans FROM traces ORDER BY conv_id DESC LIMIT 400"):
        for a in json.loads(r["spans"])["trace"].get("accesses", []):
            if a["source"] == "知識庫" and a["what"] == "引用筆記":
                m = re.match(r"《(.+?)》", a["result"])
                if m:
                    cited[m.group(1)] = cited.get(m.group(1), 0) + 1
    vault = None
    if VAULT and os.path.isdir(VAULT):
        d = knowledge.diff_vault(cfg, VAULT)
        vault = {"path": VAULT, "new": [n["title"] for n in d["new"]], "changed": [n["title"] for n in d["changed"]], "same": d["same"], "missing": d["missing"]}
    today = cfg["settings"]["business"]["today"]
    return {"vectors": vectors.status(STORE), "health": knowledge.health(cfg), "backlinks": back, "links": out_links, "cited": cited, "vault": vault,
            "gaps": STORE.q("SELECT * FROM kb_gaps WHERE status='待處理' ORDER BY count DESC, at DESC LIMIT 50"),
            "types": knowledge.TYPES, "levels": knowledge.LEVELS,
            "stats": {"total": len(notes), "usable": sum(1 for n in notes.values() if knowledge.usable(n, today, "staff")),
                      "official": sum(1 for n in notes.values() if n.get("source_level") == "官網")}}


@route("POST", "/api/kb/sync")
def kb_sync(req):
    if not VAULT or not os.path.isdir(VAULT):
        raise Http(400, "這個環境沒有知識庫資料夾可以同步")
    d = knowledge.diff_vault(STORE.snapshot(), VAULT)
    out = []
    for n in d["new"] + d["changed"]:
        try:
            ch = governance.submit(STORE, req.user, "notes", n["id"], n, note="從知識庫資料夾（Obsidian）同步")
            out.append({"title": n["title"], "status": ch["status"], "id": ch["id"]})
        except governance.Invalid as e:
            out.append({"title": n["title"], "status": "內容不合規定", "error": str(e)})
    STORE.audit(req.user, "同步知識庫資料夾", VAULT, f"{len(out)} 篇有差異；{d['same']} 篇相同")
    return {"items": out, "same": d["same"], "missing": d["missing"]}


@route("POST", "/api/kb/search")
def kb_search(req):
    cfg = STORE.snapshot()
    text = (req.body.get("text") or "").strip()[:300]
    channel = req.body.get("channel", "cust")
    vec = vectors.lookup(STORE, cfg, text, channel)
    r = knowledge.search(cfg, text, semantic.understand(cfg, text), channel=channel, vec=vec)
    r.pop("passages", None)
    if vec:  # 讓維護者看到語意檢索最接近哪幾段、分數多少，方便調門檻
        r["vector"] = {"min": vec["min"], "hits": [dict(h, title=cfg["notes"][h["note_id"]]["title"]) for h in vec["hits"][:3]]}
    return r


@route("POST", "/api/kb/index")
def kb_index(req):
    if req.user["role"] not in ("data", "pm", "manager"):
        raise governance.Forbidden(f"{req.user['role_name']}不能重建索引")
    st = vectors.status(STORE)
    if not st["enabled"]:
        raise governance.Invalid("語意檢索還沒啟用：" + st["why_off"] + "。到右上角「模型」填向量模型名稱")
    try:
        out = vectors.sync(STORE)
    except llm.LLMError as e:
        raise governance.Invalid(f"建立索引失敗：{e}")
    STORE.audit(req.user, "重建語意索引", st["model"], f"共 {out['total']} 段，重算 {out['updated']} 段，移除 {out['removed']} 段")
    return dict(vectors.status(STORE), ran=out)


@route("POST", "/api/kb/import")
def kb_import(req):
    """把 Word／Markdown／文字檔轉成筆記內容，交給前端的編輯器；這裡不儲存。"""
    import base64
    try:
        data = base64.b64decode(req.body.get("data") or "", validate=True)
    except ValueError:
        raise governance.Invalid("檔案內容讀不出來")
    try:
        return importer.convert(str(req.body.get("name") or "文件")[:120], data)
    except importer.Unsupported as e:
        raise governance.Invalid(str(e))


@route("POST", "/api/kb/gaps")
def kb_gap_update(req):
    if req.body.get("status") not in ("已補充", "忽略"):
        raise Http(400, "狀態必須是 已補充 或 忽略")
    STORE.x("UPDATE kb_gaps SET status=? WHERE question=?", (req.body["status"], req.body["question"]))
    STORE.audit(req.user, "處理知識缺口", req.body["question"], req.body["status"])
    return {"ok": True}


# ---------------------------------------------------------------- 系統架構（現況）

@route("GET", "/api/arch")
def arch(req):
    cfg = STORE.snapshot()
    count = lambda t: STORE.q(f"SELECT COUNT(*) AS n FROM {t}")[0]["n"]
    mem = STORE.path == ":memory:"
    db_size = 0 if mem or not os.path.isfile(STORE.path) else os.path.getsize(STORE.path)
    files = sum(1 for d, _, fs in os.walk(VAULT) for f in fs if f.endswith(".md") and f != "README.md") if VAULT and os.path.isdir(VAULT) else 0
    conn = llm.CONN.public()
    return {"version": __version__, "hosted": GATE.hosted, "gate": GATE.enabled, "python": sys.version.split()[0],
            "db": {"path": "記憶體（不落地）" if mem else STORE.path, "size_kb": round(db_size / 1024)},
            "vault": {"path": VAULT or "（未啟用）", "files": files},
            "llm": {"active": conn["active"], "cloud_url": conn["cloud"]["base_url"], "local_url": conn["local"]["base_url"], "local_ok": conn["local"]["reachable"],
                    "key": "已輸入" if conn["cloud"]["has_key"] else "未輸入", "key_file": bool(conn["cloud"]["remember"])},
            "config": {k: len(v) for k, v in cfg.items()},
            "population": population.stats()["total"],
            "tables": {t: count(t) for t in ("versions", "changes", "audit", "conversations", "traces", "events", "sessions", "unmatched", "kb_gaps", "kb_vectors", "suggestions", "learn_runs", "evalruns")}}


# ---------------------------------------------------------------- 關聯圖

@route("GET", "/api/graph")
def graph_view(req):
    """知識圖譜：節點、關係與（選了客戶時）圖上最接近的商品與活動。全部由現有設定導出。"""
    cfg = STORE.snapshot()
    cid = req.query.get("customer", "")
    bank = MockBank(cfg)
    try:
        return graph.view(cfg, bank, cid) if cid else graph.view(cfg)
    except (KeyError, TypeError):
        return graph.view(cfg)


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
            "campaigns": camps, "reco": {"list": rec["list"], "excluded": [e for e in rec["excluded"] if not e.get("silent")]},
            "graph": {"affinity": graph.affinity(cfg, bank, cid, f)[:4], "scorer": graph.SCORER_NAME}}


@route("POST", "/api/demo/customer/([A-Za-z0-9]+)")
def demo_customer(req, cid):
    """示範用：切換示意客戶的行銷同意、語氣偏好、活動登錄狀態。只影響模擬資料。"""
    cfg = STORE.snapshot()
    if population.norm(cid):
        raise Http(400, "模擬母體的客戶是由編號產生的，不能修改；請用三位示範客戶操作")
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


# ---------------------------------------------------------------- 模擬客戶母體

@route("GET", "/api/population")
def population_get(req):
    return population.stats(STORE)


@route("POST", "/api/population/rebuild")
def population_rebuild(req):
    """推薦規則或 Persona 改了以後重算名單。主檔沒變時只重算抽樣的部分；客群定義變了才整個重算。"""
    started = population.index_async(STORE, force=bool(req.body.get("force")))
    STORE.audit(req.user, "重新試算客戶名單", f"{population.N:,} 位模擬客戶")
    return {"ok": True, "started": started}


@route("GET", "/api/customers")
def customers_search(req):
    q = req.query
    return population.search(STORE, q.get("q", ""), q.get("tier", ""), q.get("segment", ""), q.get("card", ""), q.get("offer", ""), q.get("band", ""), q.get("county", ""), q.get("limit", 30))


# ---------------------------------------------------------------- 品質與監控

@route("POST", "/api/evals/run")
def evals_run(req):
    if req.body.get("polish"):
        _need_data(req, "用題庫評測模型")
        if not llm.CONN.resolve(force=True):
            raise Http(400, "目前沒有連上任何模型，無法評測")
        return evals.run(STORE, user=req.user, polish=True)
    return evals.run(STORE, user=req.user)


# ---------------------------------------------------------------- 模型連線

def _need_data(req, what):
    if req.user["role"] != "data":
        raise governance.Forbidden(f"{req.user['role_name']}不能{what}（需要數據團隊）")


@route("GET", "/api/llm")
def llm_get(req):
    return dict(llm.CONN.public(probe=bool(req.query.get("probe"))), can_enter_key=req.secret_ok)


@route("PUT", "/api/llm")
def llm_put(req):
    # PoC：模型連線是環境設定，通過存取密碼的人都能設定，稽核會記下是誰改的。行內正式環境由 AI 閘道統一管理金鑰。
    if req.body.get("api_key") and not req.secret_ok:
        raise governance.Forbidden("金鑰只能在執行伺服器的這台電腦上輸入，或在已設定存取密碼的 HTTPS 環境輸入")
    try:
        llm.CONN.update(req.body)
    except ValueError as e:
        raise governance.Invalid(str(e))
    STORE.audit(req.user, "更新模型連線", "模型連線", llm.CONN.summary())
    vectors.sync_async(STORE)  # 有設定向量模型時，背景把索引補齊
    return dict(llm.CONN.public(probe=True), can_enter_key=req.secret_ok)


@route("POST", "/api/llm/models")
def llm_models(req):
    if req.body.get("api_key") and not req.secret_ok:
        raise governance.Forbidden("金鑰只能在執行伺服器的這台電腦上輸入，或在已設定存取密碼的 HTTPS 環境輸入")
    try:
        return {"models": llm.CONN.list_models(req.body)}
    except (ValueError, llm.LLMError) as e:
        raise governance.Invalid(str(e))


@route("POST", "/api/llm/test")
def llm_test(req):
    cfg = STORE.snapshot()
    res = llm.self_test(llm.CONN, cfg["settings"]["model_routes"].get("temperature", 0.2), reco.banned_words(cfg))
    STORE.audit(req.user, "測試模型連線", res.get("model", ""), "成功" if res.get("ok") else res.get("error", ""))
    return res


@route("GET", "/api/evals/last")
def evals_last(req):
    last = evals.last(STORE)
    return {"last": last, "dims": evals.dims(last["rows"]) if last else [], "settings": evals.settings(STORE.snapshot()), "judge": evals.last_judge(STORE)}


@route("POST", "/api/evals/judge")
def evals_judge(req):
    if req.user["role"] not in ("data", "manager", "risk"):
        raise governance.Forbidden(f"{req.user['role_name']}不能啟動模型裁判")
    try:
        return {"judge": evals.judge_run(STORE, req.user)}
    except ValueError as e:
        raise governance.Invalid(str(e))


@route("GET", "/api/metrics")
def metrics_get(req):
    return dict(metrics.summary(STORE), learn_pending=learn.pending_count(STORE))


@route("POST", "/api/simulate")
def simulate(req):
    n = max(1, min(300, int(req.body.get("n", 60))))
    made = metrics.simulate(STORE, n, seed=int(req.body.get("seed", 7)))
    if AUTOLEARN:
        learn.run_async(STORE)
    STORE.audit(req.user, "產生模擬流量", f"{made} 則")
    return {"made": made}


@route("POST", "/api/reset")
def reset(req):
    if req.body.get("confirm") != "RESET":
        raise Http(400, "需要確認字串")
    STORE.reset(seed.CONFIG)
    STORE.audit(req.user, "重置示範資料", "載入初始設定，清空營運資料")
    population.index_async(STORE)
    return {"ok": True}


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "FinPulse/0.1"

    def log_message(self, fmt, *args):
        if os.environ.get("FP_ACCESS_LOG"):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, code, payload, ctype="application/json; charset=utf-8", headers=()):
        data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _html(self, code, page, headers=()):
        self._send(code, page.encode("utf-8"), "text/html; charset=utf-8", headers)

    def _client(self):
        fwd = self.headers.get("X-Forwarded-For", "")
        return fwd.split(",")[0].strip() if GATE.hosted and fwd else self.client_address[0]

    def _cookie(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == auth.COOKIE:
                return v
        return ""

    def _gate(self, method, path):
        """存取密碼檢查。回傳 True 表示這個請求已經處理完（登入頁、被擋下）。"""
        https = self.headers.get("X-Forwarded-Proto", "") == "https"
        local = self.client_address[0] in ("127.0.0.1", "::1") and not GATE.hosted
        authed = GATE.valid(self._cookie())
        self.secret_ok = (local and not GATE.enabled) or (authed and (https or local))
        if path == "/healthz":
            pub = llm.CONN.public()
            pop = population.state()
            self._send(200, {"ok": True, "version": __version__, "llm": dict(pub["active"], health=pub["health"]),
                             "population": {"target": population.N, "ready": pop["ready"], "building": pop["building"], "done": pop["done"], "seconds": pop["seconds"]}})
            return True
        if GATE.locked:
            self._html(503, auth.LOCKED_PAGE)
            return True
        if not GATE.enabled:
            return False
        if path == "/api/login" and method == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            try:
                pw = json.loads(self.rfile.read(n) or b"{}").get("password", "") if n and n < 4096 else ""
            except (ValueError, AttributeError):
                pw = ""
            ok, msg = GATE.login(self._client(), pw)
            if not ok:
                self._send(401, {"error": msg})
            else:
                self._send(200, {"ok": True}, headers=[("Set-Cookie", f"{auth.COOKIE}={GATE.token()}; Path=/; HttpOnly; SameSite=Lax; Max-Age={auth.TTL}" + ("; Secure" if https else ""))])
            return True
        if path == "/api/logout":
            self._send(200, {"ok": True}, headers=[("Set-Cookie", f"{auth.COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")])
            return True
        if path == "/login":
            if authed:
                self._send(302, b"", headers=[("Location", "/")])
            else:
                self._html(200, auth.LOGIN_PAGE.replace("__VERSION__", __version__))
            return True
        if authed:
            return False
        if path.startswith("/api/"):
            self._send(401, {"error": "請先輸入存取密碼", "login": True})
        else:
            self._send(302, b"", headers=[("Location", "/login")])
        return True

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
        if self._gate(method, u.path):
            return
        if method == "GET" and u.path in ("/download/package", "/download/installer"):  # 公司電腦版：通過存取密碼後才能下載
            from urllib.parse import quote
            zipped = u.path.endswith("package")
            name = package.zip_name() if zipped else package.installer_name()
            data = package.zip_bytes(ROOT) if zipped else package.installer_text(ROOT).encode("utf-8")
            STORE.audit({"name": self._client(), "role_name": ""}, "下載公司電腦版", name, f"{len(data) // 1024} KB")
            return self._send(200, data, "application/zip" if zipped else "text/x-python; charset=utf-8",
                              [("Content-Disposition", f"attachment; filename=\"FinPulse_v{__version__}.{'zip' if zipped else 'py'}\"; filename*=UTF-8''{quote(name)}")])
        if not u.path.startswith("/api/"):
            return self._static(u.path) if method == "GET" else self._send(405, {"error": "不支援的方法"})
        self.query = {k: v[0] for k, v in parse_qs(u.query).items()}
        self.body = {}
        n = int(self.headers.get("Content-Length") or 0)
        if n > 6 * 1024 * 1024:
            return self._send(413, {"error": "內容太大"})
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
    global VAULT
    STORE = Store(path)
    population.attach(STORE)
    VAULT = None if path == ":memory:" else os.environ.get("FP_VAULT", seed.VAULT)
    llm.CONN = llm.Connection(None if path == ":memory:" else os.path.join(os.path.dirname(path), "llm_connection.json"))
    if reset or STORE.is_empty():
        STORE.reset(seed.CONFIG)
    return STORE


AUTOLEARN = os.environ.get("FP_AUTOLEARN", "1") != "0"  # 設 0 可關掉背景自動學習（自動化測試用）；手動「立即學習」不受影響


def main():
    ap = argparse.ArgumentParser(description="FinPulse Agent Platform")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8080)))
    ap.add_argument("--host", default="0.0.0.0" if GATE.hosted else "127.0.0.1")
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
        if AUTOLEARN:
            learn.run_async(STORE)  # 從模擬流量先學一輪，讓「AI 優化建議」一開始就有內容
    population.index_async(STORE)  # 另開程序建立一百萬位模擬客戶的索引（第一次約半分鐘，之後主檔沿用），不擋住啟動
    vectors.sync_async(STORE)
    p0 = llm.CONN.resolve()
    if p0 and p0.source == "free":  # 用到免費線上模型時，啟動後先自我測試一次，/healthz 看得到結果
        cfg0 = STORE.snapshot()
        threading.Thread(target=lambda: llm.self_test(llm.CONN, cfg0["settings"]["model_routes"].get("temperature", 0.2), reco.banned_words(cfg0)), daemon=True).start()
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    url = f"http://{'127.0.0.1' if a.host in ('0.0.0.0', '') else a.host}:{a.port}"
    print(f"FinPulse Agent Platform 已啟動：{url}　（Ctrl+C 結束）")
    act = llm.CONN.public()["active"]
    print(f"回覆生成：{act['label']} {act['model']}".rstrip() + "　｜　存取密碼：" + ("已啟用" if GATE.enabled else "未啟用"))
    if a.host not in ("127.0.0.1", "localhost", "::1") and not GATE.enabled:
        print("⚠ 伺服器開放給其他電腦連線，但沒有設定存取密碼（環境變數 FP_PASSWORD）。" + ("雲端環境未設密碼，整站不開放。" if GATE.locked else ""))
    if a.open:
        import webbrowser
        threading.Timer(0.6, webbrowser.open, (url,)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
