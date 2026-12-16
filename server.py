#!/usr/bin/env python3
"""FinPulse Agent Platform 伺服器。只用 Python 內建函式庫。

    python server.py              啟動（http://localhost:8080）
    python server.py --reset      清空並載入初始示意資料後啟動
    python server.py --port 9000  指定連接埠

登入方式有三種（見 fp/accounts.py）：示範模式（右上角切換身分）、帳號密碼、行內單一登入。預設是示範模式。
"""
import argparse
import contextlib
import hashlib
import html
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from fp import accounts, actions, apigw, embed, voice, backup, capacity, httpbench, compliance, diagnose, graph_bench, redteam, live, proactive, migrate, report, rollout, graph, __version__, auth, evals, governance, identity, importer, knowledge, learn, llm, metrics, otel, preflight, package, population, ratelimit, vectors, reco, runtime, seed, semantic, tools
from fp import connectors, funnel, contract, readiness, handoff, rollup, observe, anchor, interop, retention, dbbackup, oidc, stepup, permmatrix, integrity, outage, secalert, talk, shadow, charter
from fp.connectors import MockBank
from fp.store import Store, now

ROOT = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(ROOT, "web")
STORE = None
VAULT = None  # 知識庫資料夾（可用 Obsidian 開啟）；測試用的記憶體資料庫不寫檔
GATE = auth.Gate()
START_ARGS = {"simulate": 0, "reset": False}  # 啟動參數（正式上線檢查要看：有沒有 --simulate、--reset）
DRAIN = {"on": False}  # 收到關機訊號後：/readyz 先回 503 讓負載平衡器不再送新請求，進行中的做完再關
ROUTES = []
BOOT = os.urandom(3).hex()
QUIET = ("/api/population", "/api/live", "/api/evals/model-job", "/api/llm/preflight")  # 背景回覆的輪詢（/api/chat/pending/）是發問的延續，算有在操作  # 畫面自己定時來問的，不算「使用者有在操作」，不延長閒置時間
# 試用帳號（只能用對話體驗）能呼叫的 API；其餘一律拒絕，不是只靠畫面把按鈕藏起來
FRONT_API = (("GET", "/api/bootstrap"), ("GET", "/api/home"), ("GET", "/api/customer/"), ("POST", "/api/chat"), ("GET", "/api/chat/pending/"), ("POST", "/api/events"), ("POST", "/api/funnel/convert"), ("GET", "/api/nudges"), ("POST", "/api/nudges/"), ("POST", "/api/act"), ("POST", "/api/act/stepup-demo"), ("POST", "/api/voice/stt"), ("POST", "/api/voice/tts"))  # 畫面自己定時來問的，不算「使用者有在操作」，不延長閒置時間


def route(method, pattern):
    def deco(fn):
        ROUTES.append((method, re.compile("^" + pattern + "$"), fn))
        return fn
    return deco


class Http(Exception):
    def __init__(self, code, msg, retry_after=0, extra=None):
        self.code, self.msg, self.retry_after, self.extra = code, msg, retry_after, extra or {}


def limit(req, kind):
    """使用者層限流（審查 S2）：同一個登入身分＋來源位址連續狂送就回 429，不影響其他人。"""
    ok, wait = ratelimit.check(STORE.snapshot(), kind, f"{req.user.get('id', '')}@{req._client()}")
    if not ok:
        raise Http(429, f"送出太頻繁了，請 {wait} 秒後再試", retry_after=wait)


def _channel(req, ch):
    """通路由身分決定，不由呼叫端決定（審查 R14：試用同仁帶 channel=staff 就拿到資產級距）。角色設了 channels 就只能用那些。"""
    ch = str(ch or "cust")
    role = STORE.snapshot().get("roles", {}).get(req.user.get("role", ""), {}) if getattr(req, "user", None) else {}
    allowed = role.get("channels")
    if ch not in STORE.snapshot().get("channels", {}):  # 不認得的通路不收（獨立審查：任意文字會變成紀錄裡的通路、監控標籤）
        raise Http(400, "沒有這個通路")
    if allowed and ch not in allowed:
        names = {"cust": "客戶 App", "staff": "行員助理"}
        raise Http(403, f"這個身分不能使用「{names.get(ch, ch)}」通路")
    return ch


def _front_customer(req, cid):
    """試用同仁只能用三位示範客戶（審查 R14 的獨立審查：不能從對話、首頁推薦、通知繞過 /api/customer 的限制）。"""
    if getattr(req, "user", None) and req.user.get("front_only") and str(cid or "") not in STORE.snapshot().get("mock_customers", {}):
        raise Http(403, "試用帳號只能使用示範客戶")
    return cid


_VIEW_WIN = {}  # 使用者 → [(時間, 客戶)]：短時間查看很多位客戶要告警


def _view_alert(req, cid):
    """同一位使用者 10 分鐘內查看超過 N 位不同客戶（settings/limits 的 view_alert，預設 20）→ 寫一筆稽核告警，每個時段只記一次。"""
    t, uid = time.time(), req.user.get("id", "")
    n = int((STORE.snapshot().get("settings", {}).get("limits") or {}).get("view_alert", 20) or 20)
    with _VIEWS_LOCK:
        w = [x for x in _VIEW_WIN.get(uid, []) if t - x[0] < 600 and x[1] != cid] + [(t, cid)]
        _VIEW_WIN[uid] = w[-500:]
        hit = len({c for _, c in w}) > n and not any(c == "__alerted__" for _, c in w)
        if hit:
            _VIEW_WIN[uid].append((t, "__alerted__"))
    if hit:
        secalert.raise_alert(STORE, req.user, "短時間查看多位客戶", f"10 分鐘內 {n} 位以上", "可能是批次擷取客戶資料；請確認是否為正常作業",
                             summary=f"有一位{req.user.get('role_name') or '使用者'}在 10 分鐘內查看超過 {n} 位客戶的資料，可能是批次擷取；請確認是否為正常作業。")


class Raw:
    """不是 JSON 的回應（例如匯出檔）。"""
    def __init__(self, data, ctype, filename=None):
        self.data, self.ctype, self.filename = data, ctype, filename


def demo_only(what):
    if accounts.mode(STORE) != "demo":
        raise governance.Forbidden(f"「{what}」只在示範模式提供；正式登入後不能使用")


def on_server(req):
    """請求是否來自執行伺服器的這台電腦本身（等同有部署權限的人）。雲端示範站一律不算。"""
    fwd = req.headers.get("X-Forwarded-For") or req.headers.get("X-Real-IP") or req.headers.get("Forwarded")
    return req.client_address[0] in ("127.0.0.1", "::1") and not GATE.hosted and not fwd  # 經過同機反向代理的請求不算本機


def not_in_demo(req, what):
    """示範模式下任何人都能冒充別人：帳號、密碼、金鑰這類動作不開放。"""
    if req.auth_mode == "demo":
        raise governance.Forbidden(f"示範模式下任何人都能切換身分，所以不能{what}；請先切換為帳號密碼登入")


def _editor(req, coll):
    """先看權限再看資料（權限實測）：這個角色能不能改這類設定，和變更單用同一份政策（policies.editors）。"""
    pol = STORE.snapshot().get("policies", {}).get(coll) or {}
    if req.user.get("role") not in pol.get("editors", []):
        raise governance.Forbidden(f"{req.user['role_name']}沒有修改「{pol.get('name', coll)}」的權限")


def admin_only(req):
    if not req.user.get("admin"):
        raise governance.Forbidden(f"這個動作需要系統管理員，{req.user['role_name']}沒有這個權限")


# ---------------------------------------------------------------- 設定

@route("GET", "/api/bootstrap")
def bootstrap(req):
    cfg = STORE.snapshot()
    bank = MockBank(cfg)
    customers = []
    for c in sorted(bank.customers(), key=lambda c: c["id"]):  # 固定順序：示意客戶被調整過（文件重寫）也不會換位置
        f = reco.features(cfg, bank, c["id"])
        customers.append({"id": c["id"], "name": c["name"], "age": c["age"], "samples": c["samples"], "segment": f["segment"], "personas": f["personas"]})
    front = req.user.get("front_only")
    return {"user": req.user, "users": [req.user] if front and req.auth_mode != "demo" else [governance.user_of(STORE, u) for u in cfg["users"]], "policies": [] if front else list(cfg["policies"].values()),
            "business": cfg["settings"]["business"], "channels": list(cfg["channels"].values()), "customers": customers, "write_actions": list(actions.catalog(cfg)), "carry_kinds": tools.CARRY_KINDS,
            "version": __version__, "population": population.N, "gate": GATE.enabled, "llm": llm.CONN.public()["active"], "prod": prod_env(), "voice": voice.status(llm.CONN, GATE.hosted),
            "auth": {"mode": req.auth_mode, "mode_name": accounts.MODES[req.auth_mode], "pinned": bool(accounts.pinned()), "must_change": req.must_change},
            "audit_roles": list(AUDIT_ROLES)}


@route("GET", "/api/cfg/([a-z_]+)")
def cfg_list(req, coll):
    cfg = STORE.snapshot()
    if coll not in cfg and coll not in cfg.get("policies", {}):  # 有維護政策但還沒有任何一份（例如分批上線）：回空清單
        raise Http(404, f"沒有集合 {coll}")
    rev = f"{BOOT}-{STORE.rev}"  # 加上這次啟動的代號：伺服器重開後版本號重新起算，不能被當成同一版
    if req.query.get("rev") == rev:  # 畫面手上的已經是最新的（知識庫全文有兩百多 KB，不要每次點選都重傳）
        return {"same": True, "rev": rev}
    return {"items": list((cfg.get(coll) or {}).values()), "meta": STORE.meta(coll), "policy": cfg["policies"].get(coll), "rev": rev}


def _account_coll(req, coll, doc_id):
    if coll == "users" or (coll == "settings" and doc_id in ("security", "sso")):
        not_in_demo(req, "新增或修改帳號與密碼政策")
    if coll == "settings" and doc_id in ("retention", "legal_hold"):  # 縮短保存期限＝提早刪資料；示範模式任何人都能冒充風控法遵核准
        not_in_demo(req, "修改資料保存期限與保全名單")


@route("PUT", "/api/cfg/([a-z_]+)/([A-Za-z0-9_\\-]+)")
def cfg_put(req, coll, doc_id):
    _account_coll(req, coll, doc_id)
    before = STORE.snapshot().get(coll, {}).get(doc_id)
    return _to_vault(governance.submit(STORE, req.user, coll, doc_id, req.body.get("body") or {}, note=req.body.get("note", "")), before)


@route("DELETE", "/api/cfg/([a-z_]+)/([A-Za-z0-9_\\-]+)")
def cfg_delete(req, coll, doc_id):
    _account_coll(req, coll, doc_id)
    return _to_vault(governance.submit(STORE, req.user, coll, doc_id, None, op="delete"))


@route("GET", "/api/versions/([a-z_]+)/([A-Za-z0-9_\\-]+)")
def versions(req, coll, doc_id):
    return {"versions": STORE.versions(coll, doc_id)}


@route("POST", "/api/rollback")
def rollback(req):
    _account_coll(req, req.body.get("coll"), req.body.get("id"))  # 復原舊版也算改帳號（審查後補：示範模式不能用復原繞過）
    return _to_vault(governance.rollback(STORE, req.user, req.body["coll"], req.body["id"], req.body["version"]))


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
    ch = governance.get_change(STORE, int(cid))
    _account_coll(req, ch.get("coll"), ch.get("doc_id"))  # 示範模式任何人都能冒充核准人：帳號類變更單不能在示範模式決定
    return _to_vault(governance.decide(STORE, req.user, int(cid), action == "approve", req.body.get("note", "")))


@route("GET", "/api/changes/(\\d+)/impact")
def impact(req, cid):
    out = evals.impact(STORE, int(cid))
    out["risk_levels"] = compliance.level_change(STORE.snapshot(), governance.get_change(STORE, int(cid)))
    return out


@route("GET", "/api/integrity")
def integrity_report(req):
    return integrity.report(STORE.snapshot())


@route("GET", "/api/usedby/([a-z_]+)/([A-Za-z0-9_\\-]+)")
def used_by(req, coll, doc_id):
    cfg = STORE.snapshot()
    if coll not in cfg or coll == "mock_customers":
        raise Http(404, f"沒有集合 {coll}")
    return {"used_by": integrity.used_by(cfg, coll, doc_id)[:50], "delete_block": integrity.delete_block(cfg, coll, doc_id)}


@route("POST", "/api/integrity/drill")
def integrity_drill(req):
    return integrity.drill(STORE)


AUDIT_ROLES = accounts.AUDIT_ROLES


def _audit_reader(req):
    if req.user.get("role") not in AUDIT_ROLES:
        raise Http(403, "稽核紀錄只有稽核、風控法遵與系統管理員可以查看")


def _audit_rows(q, limit):
    where, args = [], []
    for col, key in (("who", "who"), ("action", "action")):
        if q.get(key):
            where.append(f"{col} LIKE ?")
            args.append(f"%{q[key]}%")
    if q.get("q"):
        where.append("(target LIKE ? OR detail LIKE ?)")
        args += [f"%{q['q']}%"] * 2
    if q.get("since"):
        where.append("at >= ?")
        args.append(q["since"])
    if q.get("until"):
        where.append("at <= ?")
        args.append(q["until"] + " 23:59:59")
    sql = "SELECT * FROM audit" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ?"
    return STORE.q(sql, args + [limit])


@route("GET", "/api/audit")
def audit(req):
    _audit_reader(req)
    total = STORE.q("SELECT COUNT(*) n FROM audit")[0]["n"]
    return {"items": _audit_rows(req.query, 300), "total": total, "anchor": anchor.status(STORE),
            "actions": [r["action"] for r in STORE.q("SELECT action, COUNT(*) n FROM audit GROUP BY action ORDER BY n DESC LIMIT 40")]}


@route("GET", "/api/audit/verify")
def audit_verify(req):
    """從頭驗整條雜湊鏈，再拿錨點（資料庫裡的＋外部檔案的）對鏈尾：最後幾筆被刪、整條重算也驗得出來（審查 V11）。"""
    _audit_reader(req)
    v = STORE.audit_verify()
    v["anchor"] = anchor.check(STORE)
    v["chain_ok"] = v["ok"]
    v["ok"] = v["ok"] and v["anchor"]["ok"]
    return v


@route("GET", "/api/audit/drill")
def audit_drill(req):
    """竄改演練：在記憶體副本上做五種竄改，比較只靠雜湊鏈與加上外部錨點抓不抓得到。不動正式紀錄。"""
    _audit_reader(req)
    return anchor.drill(STORE)


@route("GET", "/api/audit/export")
def audit_export(req):
    """匯出成 CSV（Excel 可直接開）。匯出這件事本身也留紀錄；檔尾附上鏈的指紋，可交給外部系統留存比對。"""
    _audit_reader(req)
    import csv
    import io
    rows = list(reversed(_audit_rows(req.query, 100000)))
    ver = STORE.audit_verify()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["編號", "時間", "人員", "角色", "動作", "對象", "內容", "指紋"])
    for r in rows:
        w.writerow([r["id"], r["at"]] + [_cell(v) for v in (r["who"], r["role"], r["action"], r["target"], r["detail"])] + [r["hash"]])
    w.writerow([])
    w.writerow(["匯出時間", now(), "匯出人", req.user["name"], "筆數", len(rows), "鏈完整", "是" if ver["ok"] else f"否（第 {ver['broken_at']} 筆）"])
    w.writerow(["最後一筆指紋", ver["head"], "金鑰簽章", "是" if ver["signed"] else "否"])
    ak = anchor.check(STORE)
    w.writerow(["錨點比對", "一致" if ak["ok"] else "；".join(p["what"] for p in ak["problems"][:3]), "外部錨點", ak["external_checked"], "資料庫錨點", ak["db_checked"]])
    STORE.audit(req.user, "匯出稽核紀錄", f"{len(rows)} 筆", "條件：" + (json.dumps({k: v for k, v in req.query.items() if v}, ensure_ascii=False) if any(req.query.values()) else "全部"))
    return Raw(("\ufeff" + buf.getvalue()).encode("utf-8"), "text/csv; charset=utf-8", f"finpulse_audit_{now()[:10]}.csv")


# ---------------------------------------------------------------- 成效報告、環境搬遷

@route("GET", "/api/report")
def report_get(req):
    return report.build(STORE, STORE.snapshot(), req.query.get("scope", "all"))


@route("GET", "/api/report/export")
def report_export(req):
    d = report.build(STORE, STORE.snapshot(), req.query.get("scope", "all"))
    fmt = "csv" if req.query.get("fmt") == "csv" else "html"
    STORE.audit(req.user, "匯出成效報告", d["scope_name"], f"{d['n']} 則對話・{fmt.upper()}")
    if fmt == "csv":
        return Raw(report.to_csv(d), "text/csv; charset=utf-8", f"finpulse_report_{now()[:10]}.csv")
    return Raw(report.to_html(d, __version__, f"{req.user['name']}（{req.user['role_name']}）"), "text/html; charset=utf-8", f"finpulse_report_{now()[:10]}.html")


def _sync_notes(notes, title):
    for note_id, old in notes:
        _to_vault({"coll": "notes", "status": "已核准", "doc_id": note_id, "before": old, "title": title}, old)


@route("GET", "/api/package")
def package_list(req):
    return {"items": migrate.listing(STORE), "colls": [STORE.snapshot()["policies"].get(c, {}).get("name", c) for c in migrate.COLLS],
            "can_submit": req.user["role"] in ("data", "admin"), "can_decide": "高" in req.user["approve"]}


@route("GET", "/api/package/export")
def package_export(req):
    pkg = migrate.export(STORE.snapshot(), __version__, req.user["name"], req.headers.get("X-Forwarded-Host") or req.headers.get("Host", ""))
    STORE.audit(req.user, "匯出設定包", f"{sum(len(v) for v in pkg['collections'].values())} 份設定", f"指紋 {pkg['sha256'][:16]}")
    return Raw(json.dumps(pkg, ensure_ascii=False, indent=1).encode("utf-8"), "application/json; charset=utf-8", f"finpulse_config_{now()[:10]}.json")


@route("POST", "/api/package/preview")
def package_preview(req):
    return migrate.diff(STORE.snapshot(), req.body.get("package"))


def _pkg_retention(req, colls):
    """示範模式任何人都能冒充風控法遵：不能用設定包繞過「保存期限不能在示範模式修改」。"""
    if req.auth_mode != "demo" or not isinstance(colls, dict):
        return
    cur = STORE.snapshot()["settings"].get("retention")
    for d in colls.get("settings") or []:
        if isinstance(d, dict) and d.get("id") == "retention" and d != cur:
            not_in_demo(req, "用設定包修改資料保存期限")


@route("POST", "/api/package/submit")
def package_submit(req):
    _pkg_retention(req, (req.body.get("package") or {}).get("collections") if isinstance(req.body.get("package"), dict) else None)
    return migrate.submit(STORE, req.user, req.body.get("package"), str(req.body.get("note") or ""))


@route("POST", "/api/package/(\\d+)/(approve|reject|revert)")
def package_decide(req, mid, act):
    if act == "approve":
        row = STORE.q("SELECT payload FROM migrations WHERE id=?", (int(mid),))
        if row:
            try:
                _pkg_retention(req, json.loads(row[0]["payload"] or "{}"))
            except ValueError:
                pass
    if act == "revert":
        out, notes = migrate.revert(STORE, req.user, mid)
    else:
        out, notes = migrate.decide(STORE, req.user, mid, act == "approve")
    _sync_notes(notes, f"搬遷單 #{mid}")
    if notes or act != "reject":
        population.index_async(STORE)  # 客群與推薦規則可能變了：背景重算推薦名單
    return out


# ---------------------------------------------------------------- 對外 API（/v1）：靠 API 金鑰，不靠登入身分

def _v1(h, method, path):
    """回傳 (狀態碼, 內容, 額外標頭)。"""
    cfg = STORE.snapshot()
    if method == "GET" and path == "/v1/health":
        return 200, ({"ok": True, "api": "v1"} if prod_env() else {"ok": True, "version": __version__, "api": "v1"}), []
    if method == "GET" and path == "/v1/openapi.json":
        return 200, apigw.openapi(__version__, list(cfg["channels"]), cfg), []
    client = None
    if path in ("/v1/mcp", "/v1/a2a"):  # 對內標準介面（主線 8）：MCP、A2A 都是 JSON-RPC，錯誤也用 JSON-RPC 格式回
        return _v1_rpc(h, method, path, cfg)
    try:
        client = apigw.authenticate(STORE, cfg, h.headers.get("Authorization", ""))
        b = h.body
        if method == "POST" and path == "/v1/chat":
            text = str(b.get("text") or "").strip()
            if not text:
                raise apigw.ApiError(400, "bad_request", "text 不可空白")
            chan = b.get("channel") or (client.get("channels") or [""])[0]
            if chan not in cfg["channels"] or chan not in client.get("channels", []):
                raise apigw.ApiError(403, "channel_not_allowed", f"這個用戶端不能使用通路 {chan}")
            cid = apigw.customer_of(client, b, h.headers)
            if b.get("progressive") is True:  # 先回後補：App 先拿規則答案，模型答完再來拿（只加欄位，不帶的 App 行為不變）
                quick, charged = _api_chat_progressive(h, cfg, client, cid, chan, text, b.get("session_id"))
                if quick:
                    return 200, quick, apigw.key_headers(cfg, client)
                out, extra = _api_chat(h, cfg, client, cid, chan, text, b.get("session_id"), limited=charged)  # 已算過限流就不再算一次
                return 200, out, apigw.key_headers(cfg, client) + extra
            out, extra = _api_chat(h, cfg, client, cid, chan, text, b.get("session_id"))
            return 200, out, apigw.key_headers(cfg, client) + extra
        m = re.match(r"^/v1/chat/pending/([A-Za-z0-9_-]{8,40})$", path)
        if method == "GET" and m:  # 先回後補：拿背景那一則（模型的回答）
            apigw.refund(STORE, client, limited=False)  # 輪詢不算進用戶端的每分鐘上限與每日配額：一則對話只算發問那一次
            cid = apigw.customer_of(client, h.query, h.headers)
            try:
                r = _pending_take(m.group(1), f"v1:{client['id']}:{cid}")
            except KeyError:
                raise apigw.ApiError(404, "not_found", "找不到這一則（不是這位客戶的、或已超過 5 分鐘）")
            return 200, (r if r is not None else {"status": "running", "retry_after_ms": 800}), apigw.key_headers(cfg, client)
        if method == "POST" and path == "/v1/embed/sessions":  # 主線 6：App 用 WebView 開對話，先由 App 後端換一次性開啟票
            return 200, _v1_embed(h, cfg, client, b), apigw.key_headers(cfg, client)
        if method == "GET" and path == "/v1/recommendation":  # App 首頁要顯示的推薦（已套用分批上線的分組）
            q = h.query
            try:
                hm = runtime.home(STORE, apigw.customer_of(client, q, h.headers), "cust")
            except KeyError:
                raise apigw.ApiError(404, "customer_not_found", "找不到這位客戶")
            if hm.get("insights"):  # 「為您整理」：App 拿到就算看到（只記規則代號）
                talk.log(STORE, [x["id"] for x in hm["insights"]], "shown", sim=False, cid=apigw.customer_of(client, q, h.headers))
            return 200, {"recommendation": apigw.public_reco(hm["top"]), "insights": apigw.public_insights(hm.get("insights"))}, apigw.key_headers(cfg, client)
        if method == "POST" and path == "/v1/events" and b.get("type") == "insight_click":  # 「為您整理」被點了（App 接著把 ask 用 /v1/chat 送出）
            rid = str(b.get("insight_id") or "")
            if not apigw.customer_of(client, b, h.headers) or rid not in cfg.get("talks", {}):
                raise apigw.ApiError(400, "bad_request", "insight_click 需要 customer_id（或客戶權杖）與 insight_id")
            talk.log(STORE, [rid], "tap", sim=False)
            return 200, {"ok": True}, apigw.key_headers(cfg, client)
        if method == "POST" and path == "/v1/events":  # App 回報推薦被看到或被點擊（分批上線比較兩組用）
            kind = {"impression": "shown", "click": "click", "conversion": "convert"}.get(b.get("type"))
            cid, oid = apigw.customer_of(client, b, h.headers), str(b.get("offer_id") or "")
            if not kind or not cid or oid not in cfg.get("offers", {}):
                raise apigw.ApiError(400, "bad_request", "需要 customer_id、offer_id，type 為 impression、click 或 conversion")
            return 200, dict({"ok": True}, **_app_event(cfg, cid, oid, kind, False)), apigw.key_headers(cfg, client)
        if method == "POST" and path == "/v1/feedback":
            if b.get("value") not in ("up", "down"):
                raise apigw.ApiError(400, "bad_request", "value 必須是 up 或 down")
            tok = b.get("customer_token") or h.headers.get("X-Customer-Token")  # 有帶客戶權杖就核對是同一位（舊版 App 沒帶照收：/v1 只加不改）
            ctx = apigw.handoff_context(STORE, cfg, b.get("conversation_ref") or b.get("conversation_id") or 0, client, audit=False,  # 順便確認這則對話屬於這個用戶端的通路
                                        customer=apigw.customer_of(client, b, h.headers) if tok else None, check_customer=bool(tok))
            events(type("R", (), {"body": {"conv_id": ctx["conversation_id"], "type": "feedback", "data": {"value": b["value"], "client": client["id"]}}})())
            return 200, {"ok": True}, apigw.key_headers(cfg, client)
        if method == "POST" and path == "/v1/act":
            return 200, _v1_act(h, cfg, client, b), apigw.key_headers(cfg, client)
        m = re.match(r"^/v1/conversations/([A-Za-z0-9_\-]{1,64})/handoff$", path)
        if method == "GET" and m:
            code = h.query.get("code") or h.headers.get("X-Handoff-Code")
            who = None
            if not code and client.get("identity") == "token":  # 審查 U4：App 金鑰自己讀，要帶同一位客戶的權杖（只收標頭，不收網址參數，免得進存取紀錄）
                who = apigw.customer_of(client, {}, h.headers)
            return 200, apigw.handoff_context(STORE, cfg, m.group(1), client, code=code, customer=who), apigw.key_headers(cfg, client)
        raise apigw.ApiError(404, "not_found", "沒有這個 API")
    except apigw.ApiError as e:
        if e.status not in (401, 429):
            apigw.failed(STORE, client)
        return e.status, e.body(), ([("Retry-After", str(e.retry_after))] if e.retry_after else [])
    except connectors.Unavailable:  # 行內系統查不到：App 收到 503＋Retry-After，可以請客戶稍後再試
        return 503, {"error": {"code": "core_unavailable", "message": "行內系統暫時無法回應，請稍後再試"}}, [("Retry-After", "30")]
    except Exception:
        import traceback
        traceback.print_exc()
        apigw.failed(STORE, client)
        return 500, {"error": {"code": "internal_error", "message": "伺服器內部錯誤"}}, []


def _base_url(h):
    """這個平台對外的網址（A2A 名片要寫絕對網址）。Host 只收主機名稱格式，其他一律不用。"""
    host = h.headers.get("X-Forwarded-Host") if _trusted_peer(h.client_address[0]) else None
    host = (host or h.headers.get("Host") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9.\-]{1,253}(:\d{1,5})?", host):
        host = "localhost"
    https = h.headers.get("X-Forwarded-Proto", "") == "https" and _trusted_peer(h.client_address[0]) or GATE.hosted
    return ("https://" if https else "http://") + host


def _v1_rpc(h, method, path, cfg):
    """/v1/mcp（MCP 2026-07-28 無狀態版）與 /v1/a2a（A2A v1.0／v0.3）。認證與 /v1 相同：API 金鑰＋客戶身分權杖。"""
    if method != "POST":  # 無狀態版 MCP 沒有 GET 串流與 DELETE session
        return 405, {"jsonrpc": "2.0", "id": None, "error": {"code": interop.INVALID_REQ, "message": "只接受 POST（無狀態版，沒有 GET 串流與 session）"}}, [("Allow", "POST")]
    origin = h.headers.get("Origin")
    hosts = {h.headers.get("Host", "")} | ({h.headers.get("X-Forwarded-Host", "")} if _trusted_peer(h.client_address[0]) else set())
    if origin is not None and (origin == "null" or not urlparse(origin).netloc or urlparse(origin).netloc not in hosts):  # 規格要求驗 Origin；伺服器對伺服器不帶 Origin。真正的防線是 Bearer 金鑰
        return 403, {"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": "來源不明的請求，已拒絕"}}, []
    client = None
    try:
        client = apigw.authenticate(STORE, cfg, h.headers.get("Authorization", ""))
    except apigw.ApiError as e:
        return e.status, {"jsonrpc": "2.0", "id": h.body.get("id"), "error": {"code": -32000, "message": e.message, "data": {"code": e.code}}}, \
            ([("Retry-After", str(e.retry_after))] if e.retry_after else [])
    try:
        if path == "/v1/mcp":
            code, out = interop.mcp_handle(STORE, cfg, client, h.headers, h.body, connectors.bank(cfg), version=__version__)
            hdr = [("MCP-Protocol-Version", interop.MCP_VERSION)]
        else:
            def chat(cid, chan, text, sid):
                try:
                    out = _api_chat(h, cfg, client, cid, chan, text, sid)[0]
                    st = STORE.q("SELECT state FROM sessions WHERE id=?", (out.get("session_id", ""),))
                    if st and json.loads(st[0]["state"] or "{}").get("await"):
                        out = dict(out, _await=True)  # 平台在等客戶回答：A2A 回 INPUT_REQUIRED
                    return out
                except apigw.ApiError as e:
                    raise interop.RpcError(e.status, -32000, e.message, {"code": e.code})
            code, out = interop.a2a_handle(STORE, cfg, client, h.headers, h.body, chat, version=__version__)
            hdr = []
        if code >= 400 and code not in (401, 429):
            apigw.failed(STORE, client)
        return code, (b"" if out is None else out), apigw.key_headers(cfg, client) + hdr
    except connectors.Unavailable:
        return 503, {"jsonrpc": "2.0", "id": h.body.get("id"), "error": {"code": -32000, "message": "行內系統暫時無法回應，請稍後再試", "data": {"code": "core_unavailable"}}}, [("Retry-After", "30")]
    except Exception:
        import traceback
        traceback.print_exc()
        apigw.failed(STORE, client)
        return 500, {"jsonrpc": "2.0", "id": h.body.get("id"), "error": {"code": interop.INTERNAL, "message": f"伺服器內部錯誤（錯誤代碼 {h.rid}）"}}, []


def _v1_limit(cfg, client, cid):
    ok, wait = ratelimit.check(cfg, "v1_customer", f"{client['id']}:{cid}")
    if not ok:  # 一位客戶狂送不能把整個 App 用戶端的額度吃光：被擋的這則不算進用戶端次數
        apigw.refund(STORE, client)
        raise apigw.ApiError(429, "rate_limited", f"這位客戶的對話太頻繁，請 {wait} 秒後再試", wait)


def _app_event(cfg, cid, oid, kind, simulated):
    """App 回報推薦被看到、被點、客戶完成申辦／登錄（/v1/events、嵌入頁）：分批上線比較兩組＋成效漏斗。只回 recorded（對外格式只加不改）。"""
    if kind == "convert":
        r = funnel.convert(STORE, cfg, cid, oid, "app", simulated=simulated)
        return {"recorded": int(r.get("counted", False))}
    n = rollout.log(STORE, cfg, cid, "offers", oid, kind, simulated=simulated)
    if kind == "click":
        funnel.click(STORE, cfg, cid, oid, "app", None, simulated)
    else:  # 看到：App 只送推薦代號，規則與客群照這位客戶現在的首頁推薦算（不是這則就只記代號）
        try:
            h = runtime.home(STORE, cid, "cust", cfg=cfg, insights=False)
        except KeyError:
            h = {}
        top, f = h.get("top"), h.get("features") or {}
        same = bool(top and top["offer_id"] == oid)
        funnel.shown(STORE, cid, oid, top["rule_id"] if same else "", f.get("segment", "") if same else "", f.get("tone", "") if same else "", "app", None, simulated, "",
                     f.get("personas", []) if same else [])
    return {"recorded": n}


def _api_chat_progressive(h, cfg, client, cid, chan, text, sid, simulated=False):
    """/v1 先回後補：接上模型時，先用規則模式算一次（不寫紀錄）立刻回給 App，真正的一則（接模型、寫紀錄）在背景跑，
    App 用 pending.poll_url 來拿。回傳 (對外回應或 None, 是否已算過限流)。高風險、轉真人、沒接模型、總開關關掉、
    同一段對話前一題還在背景跑時回 None，照原本方式一次回完整答案（已算過限流的，呼叫端不要再算一次）。"""
    if not (_progressive_on() and llm.CONN.resolve()) or not cid or _pending_busy(str(sid) if sid else ""):
        return None, False
    _v1_limit(cfg, client, cid)  # 這裡算過限流：回 (None, True) 時呼叫端不要再算一次
    sid = str(sid) if sid else uuid.uuid4().hex[:12]
    st = STORE.q("SELECT state, customer_id, channel FROM sessions WHERE id=?", (sid,))
    if st and (st[0]["customer_id"], st[0]["channel"]) != (cid, chan):
        raise apigw.ApiError(409, "session_mismatch", "這個 session_id 不屬於這位客戶或這個通路，請開新的對話")
    sess = json.loads(st[0]["state"]) if st else {}
    bk = connectors.bank(STORE.snapshot())  # 預覽與背景那一則共用：行內系統只查一次
    try:
        pre = runtime.turn(STORE, cid, text[:500], channel=chan, session_id=sid, polish=False, log=False, session=sess, typed_consent=False, bank=bk)
    except KeyError:
        raise apigw.ApiError(404, "customer_not_found", "找不到這位客戶")
    if pre["meta"]["risk"] == "高" or pre["meta"]["handoff"]:
        return None, True
    tp, ptxt = h.headers.get("traceparent"), runtime.reply_text(pre)
    hh = type("H", (), {"headers": {"traceparent": tp} if tp else {}})()  # 背景執行緒不碰原本的請求物件

    def final(polish):
        def go():
            out, _ = _api_chat(hh, cfg, client, cid, chan, text, sid, polish=polish, bank=bk, limited=True, simulated=simulated, locked=True)  # 鎖已由發問的請求拿好
            if out.get("conversation_id"):
                _keep_preview({"conv_id": out["conversation_id"]}, ptxt)
            return dict(out, replaces_preview=True)
        return go
    lk = _session_lock(sid)
    if not lk.acquire(blocking=False):  # 同一段對話有一則正在跑：不先給預覽，排隊等完整答案
        return None, True
    job = _pending_start(None, final(True), final(False), owner=f"v1:{client['id']}:{cid}", view=lambda r: r, sid=sid, lock=lk)
    if not job:
        return None, True
    out = apigw.public_reply(dict(pre, conv_id=None), cfg["channels"][chan], model_on=True, cat=actions.catalog(cfg), acfg=cfg["settings"].get("actions"), ref="", cfg=cfg)
    # 按鈕、推薦、交接等真正的那一則回來再給（才有對話編號）；提到「按下方按鈕」的句子先不給
    msgs = [x for x in out["messages"] if not re.search(r"按[^。]{0,8}按鈕|下方按鈕", x["text"])] or out["messages"]
    out.update(messages=msgs, actions=[], action_items=[], conversation_id=None, conversation_ref="", preview=True, generated_by="rules",
               pending={"id": job, "poll_url": f"/v1/chat/pending/{job}", "retry_after_ms": 800, "expires_in": PENDING_TTL})
    out.pop("recommendation", None)
    out.pop("customer_insight", None)
    return out, True


def _api_chat(h, cfg, client, cid, chan, text, sid, simulated=False, polish=True, bank=None, limited=False, locked=False):
    """/v1/chat 與 App 嵌入頁共用的對話流程：客戶與通路已由呼叫端驗過。回傳 (對外回應, 額外標頭)。
    simulated：管理畫面「App 嵌入」預覽開的對話（比照不發金鑰試打），不算進成效數字。limited：先回後補時已在前面算過限流。"""
    if not limited:
        _v1_limit(cfg, client, cid)
    if sid:  # 對話編號綁客戶與通路：拿別人的 session_id 接不上（審查 R4）
        own = STORE.q("SELECT customer_id, channel FROM sessions WHERE id=?", (str(sid),))
        if own and (own[0]["customer_id"], own[0]["channel"]) != (cid, chan):
            raise apigw.ApiError(409, "session_mismatch", "這個 session_id 不屬於這位客戶或這個通路，請開新的對話")
        first = STORE.q("SELECT id FROM conversations WHERE session_id=? ORDER BY id LIMIT 1", (str(sid),)) if own else []
        if first and not apigw.owns(STORE, first[0]["id"], client):  # 別的用戶端（或管理畫面）開的對話接不上（A2A 的 contextId 是公開欄位，獨立審查）
            raise apigw.ApiError(409, "session_mismatch", "這個 session_id 不是這個用戶端開的，請開新的對話")
    try:
        with (contextlib.nullcontext() if locked else _session_lock(str(sid) if sid else None)):  # 同一段對話一次只跑一則：前一題（含先回後補的背景那一則）存好狀態，追問才接得上
            res = runtime.turn(STORE, cid, text[:500], channel=chan, session_id=sid, polish=polish, typed_consent=False,  # App 端沒有確認卡：不走打字同意
                               traceparent=h.headers.get("traceparent"), simulated=simulated, bank=bank)  # App 帶 W3C 追蹤標頭來，平台這一段就接在同一條追蹤底下
    except KeyError:
        raise apigw.ApiError(404, "customer_not_found", "找不到這位客戶")
    STORE.x("INSERT INTO events(at,conv_id,type,data) VALUES(?,?,?,?)", (now(), res["conv_id"], "api", json.dumps({"client": client["id"]}, ensure_ascii=False)))
    if AUTOLEARN:
        learn.maybe_run_async(STORE)
    rollout.maybe_guard(STORE)
    out = apigw.public_reply(res, cfg["channels"][chan], model_on=llm.CONN.public()["active"].get("source", "rules") != "rules",
                             cat=actions.catalog(cfg), acfg=cfg['settings'].get('actions'), ref=apigw.conv_ref(STORE, res["conv_id"]), cfg=cfg)
    if out["handoff"]:
        code = apigw.handoff_issue(STORE, cfg, res["conv_id"], client)
        if code:
            out["handoff_code"] = code
    _otlp_push(res["conv_id"])
    return out, ([("traceparent", res["traceparent"])] if res.get("traceparent") else [])


def _v1_act(h, cfg, client, b, cid=None):
    """App 代客戶辦理（審查 U3、主線 6）：和網頁的 /api/act 同一套同意代碼流程。
    第一次（confirm 不帶或 false）回確認文字與一次性同意代碼；App 用自己的畫面讓客戶看確認文字、按同意，
    再帶 confirm=true＋consent_token 送一次才執行。代碼綁客戶、動作、通路、對話與這個用戶端，只能用一次。"""
    cid = cid or apigw.customer_of(client, b, h.headers)
    if not cid:
        raise apigw.ApiError(400, "bad_request", "需要 customer_token（或 identity=trusted 用戶端的 customer_id）")
    ok, wait = ratelimit.check(cfg, "act", f"v1:{client['id']}:{cid}")
    if not ok:
        raise apigw.ApiError(429, "rate_limited", f"這位客戶的代辦太頻繁，請 {wait} 秒後再試", wait)
    name = str(b.get("action") or "")
    if name not in actions.catalog(cfg):
        raise apigw.ApiError(400, "unknown_action", "沒有這個代辦動作；請用 /v1/chat 回應 action_items 裡 type=act 的 id")
    conv = apigw.resolve_conv(STORE, b.get("conversation_ref") or b.get("conversation_id"))
    row = STORE.q("SELECT customer_id, channel FROM conversations WHERE id=?", (conv,)) if conv else []
    if not row or not apigw.owns(STORE, conv, client) or row[0]["customer_id"] != cid or row[0]["channel"] not in client.get("channels", []):
        raise apigw.ApiError(404, "not_found", "找不到這則對話（或不是這位客戶在這個用戶端的對話）")
    who = {"id": f"api:{client['id']}:{cid}", "name": f"{client.get('name', client['id'])}（客戶本人在 App 同意）", "role_name": "對外 API"}
    try:
        if not b.get("confirm"):
            r = actions.ask(STORE, cfg, who, cid, name, channel=row[0]["channel"], conv_id=conv)
            v = r["verification"]
            return {"action": name, "confirm_text": r["confirm"], "consent_token": r["token"], "expires_in": r["ttl_s"],
                    "verification": {k: v[k] for k in ("required", "level", "acr_values", "txn_digest") if k in v},  # 後來加的欄位（只加不改）
                    "next": ("客戶在 App 按同意後，先完成交易驗證（" + v["level_name"] + "），由 App 登入系統簽 step_up_token（txn＝txn_digest），再帶 confirm=true、consent_token、step_up_token 呼叫一次"
                             if v.get("required") else "客戶在 App 按同意後，帶 confirm=true 與 consent_token 再呼叫一次；客戶按「先不要」就不用再呼叫")}
        r = actions.perform(STORE, cfg, who, cid, name, channel=row[0]["channel"], conv_id=conv, token=str(b.get("consent_token") or ""),
                            step_up=b.get("step_up_token") or h.headers.get("X-Step-Up-Token"))
        return {"action": name, "done": True, "message": r["done"], "undo": r.get("undo", "")}
    except actions.StepUpNeeded as e:  # RFC 9470 的錯誤名稱：insufficient_user_authentication（沒帶或不夠強）、step_up_invalid（帶了但不對）
        raise apigw.ApiError(503 if e.code == "step_up_busy" else 401, e.code, str(e), 2 if e.code == "step_up_busy" else None,
                             extra={"consent_void": True} if e.void else None)
    except actions.ActionError as e:
        raise apigw.ApiError(400, "action_failed", str(e))


def _v1_embed(h, cfg, client, b):
    """主線 6：App 後端換一次性開啟票，App 用 WebView 開 /embed#t=<票>。客戶以權杖為準（identity=token 的用戶端）。"""
    cid = apigw.customer_of(client, b, h.headers)
    if not cid:
        raise apigw.ApiError(400, "bad_request", "需要 customer_token（或 identity=trusted 用戶端的 customer_id）")
    chan = b.get("channel") or (client.get("channels") or [""])[0]
    if chan not in cfg["channels"] or chan not in client.get("channels", []):
        raise apigw.ApiError(403, "channel_not_allowed", f"這個用戶端不能使用通路 {chan}")
    try:
        MockBank(cfg).customer(cid)
    except KeyError:
        raise apigw.ApiError(404, "customer_not_found", "找不到這位客戶")
    t, ttl = embed.issue_ticket(STORE, cfg, client["id"], cid, chan)
    return {"ticket": t, "expires_in": ttl, "launch_path": "/embed#t=" + t,
            "next": f"{ttl} 秒內用 WebView 開 launch_path（接在平台網址後面）；票只能用一次，開過或過期請重新呼叫"}


def _embed_api(h, method, path):
    """App 嵌入頁（/embed）呼叫的 API。只認工作階段代碼（Authorization: Bearer es_…），不看 Cookie 與 X-User；
    客戶、通路、用戶端都以開啟票為準，請求內容裡的客戶代號一律不收。回應格式與 /v1 相同。"""
    cfg = STORE.snapshot()
    b = h.body
    try:
        if method == "POST" and path == "/embed/api/start":
            ok, wait = ratelimit.peek(cfg, "embed_start", h._client())  # 擋拿亂碼一直試（票本身 24 位元組隨機，猜不到）；只算失敗的，共用位址的真客戶不受影響
            if not ok:
                raise apigw.ApiError(429, "rate_limited", f"嘗試太頻繁，請 {wait} 秒後再試", wait)
            try:
                tok, s = embed.start(STORE, cfg, b.get("ticket"))
            except embed.EmbedError:
                ratelimit.check(cfg, "embed_start", h._client())
                raise
            client = apigw.clients(cfg).get(s["client_id"])
            if not client or not client.get("enabled", True):
                raise apigw.ApiError(403, "client_disabled", "這個 App 用戶端已停用")
            ch = cfg["channels"][s["channel"]]
            try:
                title = MockBank(cfg).customer(s["customer_id"]).get("name", "")  # 只給稱呼（林先生），不給客戶代號與其他資料
            except KeyError:
                title = ""
            model_on = llm.CONN.public()["active"].get("source", "rules") != "rules"
            return 200, {"session_token": tok, "expires_in": s["expires_in"], "idle_timeout": s["idle_s"], "customer": {"title": title},
                         "greeting": (ch.get("embed_greeting") or embed.GREETING).replace("{name}", title),
                         "disclosure": ch.get("disclosure", "") if model_on else ch.get("disclosure_rules") or ch.get("disclosure", ""),
                         "suggestions": (ch.get("suggestions") or embed.SUGGESTIONS)[:4], "demo": s["demo"]}, []
        s = embed.session(STORE, cfg, h.headers.get("Authorization", ""))
        client = apigw.clients(cfg).get(s["client_id"])
        if not client or not client.get("enabled", True):
            raise apigw.ApiError(403, "client_disabled", "這個 App 用戶端已停用")
        if path != "/embed/api/pending":  # 先回後補的輪詢不算用量
            apigw._bump(STORE, client["id"], "calls")  # 嵌入頁的呼叫也算進這個 App 用戶端的用量
        if method == "POST" and path == "/embed/api/chat":
            text = str(b.get("text") or "").strip()
            if not text:
                raise apigw.ApiError(400, "bad_request", "text 不可空白")
            quick, charged = _api_chat_progressive(h, cfg, client, s["customer_id"], s["channel"], text, s.get("session_id") or None, simulated=bool(s["demo"]))
            if quick:  # 接上模型時先回規則答案，嵌入頁再來拿模型的完整回答（客戶不用盯著空白等）
                embed.remember(STORE, s, quick.get("session_id"))
                return 200, quick, []
            out, _ = _api_chat(h, cfg, client, s["customer_id"], s["channel"], text, s.get("session_id") or None, simulated=bool(s["demo"]), limited=charged)
            embed.remember(STORE, s, out.get("session_id"))
            return 200, out, []  # 追蹤標頭（traceparent）只給 App 後端，不送到客戶手機
        if method == "POST" and path == "/embed/api/pending":  # 先回後補：拿模型的完整回答（只認這位客戶在這個用戶端的）
            try:
                r = _pending_take(str(b.get("id") or ""), f"v1:{client['id']}:{s['customer_id']}")
            except KeyError:
                raise apigw.ApiError(404, "not_found", "找不到這一則（可能已超過 5 分鐘）")
            return 200, (r if r is not None else {"status": "running", "retry_after_ms": 800}), []
        if method == "POST" and path == "/embed/api/act":
            return 200, _v1_act(h, cfg, client, b, cid=s["customer_id"]), []
        if method == "POST" and path == "/embed/api/stepup-demo":  # 管理畫面的手機框預覽沒有真的 App：模擬指紋確認（只有示範金鑰時）
            if prod_env() or not stepup.can_demo_sign():
                raise apigw.ApiError(404, "not_found", "正式的交易驗證由 App 完成")
            cid, txn = s["customer_id"], str(b.get("txn_digest", ""))[:64]
            r = actions.demo_txn(STORE, {"id": f"api:{client['id']}:{cid}"}, cid, txn)
            if not r:
                raise apigw.ApiError(400, "bad_request", "找不到要驗證的這一筆，請重新按一次按鈕")
            STORE.audit({"id": f"api:{client['id']}:{cid}", "name": "App 嵌入頁預覽", "role_name": "對外 API"}, "模擬交易驗證（示範）", f"{cid}：{r['action']}", "手機框預覽代簽")
            return 200, {"step_up_token": stepup.demo_sign(cid, txn), "simulated": True}, []
        if method == "POST" and path == "/embed/api/feedback":
            if b.get("value") not in ("up", "down"):
                raise apigw.ApiError(400, "bad_request", "value 必須是 up 或 down")
            ctx = apigw.handoff_context(STORE, cfg, b.get("conversation_ref") or 0, client, audit=False, customer=s["customer_id"])
            events(type("R", (), {"body": {"conv_id": ctx["conversation_id"], "type": "feedback", "data": {"value": b["value"], "client": client["id"], "via": "embed"}}})())
            return 200, {"ok": True}, []
        if method == "POST" and path == "/embed/api/event":  # 推薦被看到／被點（分批上線比較兩組用，同 /v1/events）
            kind, oid = {"impression": "shown", "click": "click", "conversion": "convert"}.get(b.get("type")), str(b.get("offer_id") or "")
            if not kind or oid not in cfg.get("offers", {}):
                raise apigw.ApiError(400, "bad_request", "type 為 impression、click 或 conversion，offer_id 要是存在的推薦")
            return 200, dict({"ok": True}, **_app_event(cfg, s["customer_id"], oid, kind, bool(s["demo"]))), []
        if method == "POST" and path == "/embed/api/end":
            embed.end(STORE, s)
            return 200, {"ok": True}, []
        raise apigw.ApiError(404, "not_found", "沒有這個 API")
    except embed.EmbedError as e:
        return e.status, e.body(), []
    except apigw.ApiError as e:
        return e.status, e.body(), ([("Retry-After", str(e.retry_after))] if e.retry_after else [])
    except connectors.Unavailable:
        return 503, {"error": {"code": "core_unavailable", "message": "行內系統暫時無法回應，請稍後再試"}}, [("Retry-After", "30")]
    except Exception:
        import traceback
        ref = getattr(req, "rid", "") or uuid.uuid4().hex[:16]
        sys.stderr.write(f"[錯誤代碼 {ref}] {method} {_log_path(path)}\n")
        traceback.print_exc()
        return 500, {"error": {"code": "internal_error", "message": f"伺服器內部錯誤（錯誤代碼 {ref}）"}}, []


@route("POST", "/api/embed/demo")
def embed_demo(req):
    """管理畫面「App 嵌入」預覽：替示範客戶發一張開啟票（比照「不發金鑰試打」，只限示範客戶、對話標成模擬、不產生 API 金鑰）。
    正式環境的票只能由 App 後端帶金鑰＋客戶權杖呼叫 /v1/embed/sessions 取得。"""
    cfg = STORE.snapshot()
    cid = str(req.body.get("customer_id") or "C001")
    if cid not in cfg.get("mock_customers", {}):
        raise Http(400, "預覽只能用示範客戶")
    client = next((c for c in apigw.clients(cfg).values() if c.get("enabled", True) and "cust" in c.get("channels", []) and c.get("identity") == "token"), None)
    if not client:
        raise Http(400, "沒有啟用中的 App 用戶端（客戶 App 通路、客戶身分用權杖）")
    t, ttl = embed.issue_ticket(STORE, cfg, client["id"], cid, "cust", demo=True)
    return {"launch_path": "/embed#t=" + t, "expires_in": ttl, "client": client.get("name", client["id"]), "stats": embed.stats(STORE)}


@route("GET", "/api/apiclients")
def apiclients(req):
    cfg = STORE.snapshot()
    return {"items": apigw.status(STORE, cfg), "can_key": req.auth_mode == "demo" or req.user["role"] in ("admin", "data"),
            "token_configured": identity.configured(), "token": identity.status(), "key_policy": apigw.key_policy(cfg), "embed": embed.stats(STORE),
            "su_drill": _stepup_drill_info(req)}


@route("POST", "/api/apiclients/([A-Za-z0-9_\\-]+)/(key|rotate|revoke)")
def apiclients_act(req, cid, act):
    if req.user["role"] not in ("admin", "data"):
        raise governance.Forbidden(f"API 金鑰只有系統管理員或數據團隊能管理，{req.user['role_name']}沒有這個權限")
    cfg = STORE.snapshot()
    c = apigw.clients(cfg).get(cid)
    if not c:
        raise Http(404, "沒有這個 API 用戶端")
    if act in ("key", "rotate"):
        had = bool(STORE.q("SELECT 1 FROM api_keys WHERE client_id=?", (cid,)))
        not_in_demo(req, "產生 API 金鑰（可以先用「不發金鑰試打」看回應格式）")
        rotate = act == "rotate" and had
        key, retire = apigw.issue_ex(STORE, cfg, cid, req.user["name"], rotate=rotate)
        days = apigw.key_policy(cfg)["days"]
        if rotate:
            STORE.audit(req.user, "輪替 API 金鑰", cid, f"{c['name']}・新金鑰 fp_{key.split('_')[1]}_…（{days} 天有效）" + (f"・舊金鑰到 {retire[:16]} 停用" if retire else "・舊金鑰已失效"))
        else:
            STORE.audit(req.user, "重新產生 API 金鑰" if had else "產生 API 金鑰", cid, f"{c['name']}・fp_{key.split('_')[1]}_…（{days} 天有效）" + ("・舊金鑰已失效" if had else ""))
        return {"ok": True, "key": key, "retire_at": retire, "days": days}
    prefix = str(req.body.get("prefix") or "")[:16]
    if not apigw.revoke(STORE, cid, prefix or None):
        raise Http(404, "這個用戶端沒有這把金鑰" if prefix else "這個用戶端目前沒有金鑰")
    STORE.audit(req.user, "撤銷 API 金鑰", cid, c["name"] + (f"・fp_{prefix}_…" if prefix else "・全部"))
    return {"ok": True}


@route("POST", "/api/apiclients/([A-Za-z0-9_\\-]+)/try")
def apiclients_try(req, cid):
    """不發金鑰試打：用這個用戶端的通路，跑一次和 /v1/chat 完全相同的流程與回應格式。不產生任何憑證、不計入用量。
    示範模式不發金鑰（任何人都能切換身分），用這個讓人看到對外 API 會回什麼。"""
    cfg = STORE.snapshot()
    c = apigw.clients(cfg).get(cid)
    if not c:
        raise Http(404, "沒有這個 API 用戶端")
    chan = next((x for x in c.get("channels") or [] if x in cfg["channels"]), None)
    if not chan:
        raise Http(400, "這個用戶端沒有可用的通路")
    text = "有沒有更適合我的卡？" if chan == "staff" else "幣倍卡機場貴賓室可以用幾次"
    res = runtime.turn(STORE, "C001", text, channel=chan, polish=True, simulated=True)  # 試打不算進成效數字
    who = {"customer_token": "<App 登入系統簽發的客戶身分權杖>"} if c.get("identity") == "token" else {"customer_id": "C001"}
    return {"request": {"method": "POST", "path": "/v1/chat", "body": dict(who, text=text)}, "status": 200,
            "body": apigw.public_reply(res, cfg["channels"][chan], model_on=llm.CONN.public()["active"].get("source", "rules") != "rules", cat=actions.catalog(cfg), acfg=cfg['settings'].get('actions'),
                                      ref=apigw.conv_ref(STORE, res["conv_id"]) if res.get("conv_id") else "", cfg=cfg)}


@route("POST", "/api/interop/try")
def interop_try(req):
    """對內標準介面試打（不發金鑰）：用「行內 AI 助理平台」用戶端的設定，實際跑一次 MCP（server/discover → tools/list → tools/call）
    與 A2A（Agent 名片 → SendMessage），回傳每一步的請求與回應，讓人看到別的平台會收到什麼。客戶固定示範客戶 C001、對話標成模擬、不寫查詢稽核。"""
    if req.user.get("role") not in ("admin", "data"):  # 和金鑰管理同一群人（獨立審查：PM 不該能讓平台去查客戶資料）
        raise Http(403, "只有系統管理員與數據團隊可以試打對內標準介面")
    limit(req, "customer_view")  # 試打會查（模擬）客戶資料：和查看客戶資料同一個上限
    cfg = STORE.snapshot()
    cl = next((c for c in apigw.clients(cfg).values() if {"mcp", "a2a"} <= set(c.get("protocols") or []) and c.get("enabled", True)), None)
    if not cl:
        raise Http(400, "沒有同時開放 MCP 與 A2A 的 API 用戶端（用戶端設定「標準協定」）")
    STORE.audit(req.user["id"], "試打對內標準介面", cl["id"], "MCP＋A2A，示範客戶 C001、模擬資料（MockBank），對話標成模擬")
    meta = {"io.modelcontextprotocol/protocolVersion": interop.MCP_VERSION, "io.modelcontextprotocol/clientInfo": {"name": "行內 AI 助理平台（試打）", "version": "1.0"},
            "io.modelcontextprotocol/clientCapabilities": {}}
    if cl.get("identity") != "token":
        meta[interop.CUST_META] = "C001"
    hdr = {"MCP-Protocol-Version": interop.MCP_VERSION, "Authorization": "Bearer <金鑰>"}
    if cl.get("identity") == "token":
        try:
            hdr["X-Customer-Token"] = identity.sign("C001")
        except Exception:  # noqa: BLE001  正式環境平台不代簽客戶權杖：試打照樣跑，工具會回「要帶客戶身分權杖」
            pass
    bank, steps = MockBank(cfg), []  # 試打一律用模擬資料：正式環境也不會因為試打去查行內系統

    class H(dict):
        def get(self, k, d=None):
            return next((v for kk, v in self.items() if kk.lower() == k.lower()), d)

    def mcp(title, method, params, name=None):
        h = H(hdr, **{"Mcp-Method": method}, **({"Mcp-Name": name} if name else {}))
        body = {"jsonrpc": "2.0", "id": len(steps) + 1, "method": method, "params": dict(params, _meta=meta)}
        code, out = interop.mcp_handle(STORE, cfg, cl, h, body, bank, version=__version__, audit=False)
        steps.append({"title": title, "proto": "MCP", "request": {"method": "POST", "path": "/v1/mcp", "headers": {k: ("<客戶權杖>" if k == "X-Customer-Token" else v) for k, v in h.items()}, "body": body}, "status": code, "body": out})
        return out

    mcp("1. 問平台會什麼（server/discover）", "server/discover", {})
    lst = mcp("2. 列出可以用的工具（tools/list）", "tools/list", {})
    mcp("3. 呼叫工具：林先生下週去日本刷哪張（tools/call）", "tools/call", {"name": "compare_overseas", "arguments": {"why": "行員助理：客戶說下週要去日本", "region": "JP", "days_from_now": 7}}, "compare_overseas")
    mcp("4. 想直接暫停卡片（寫入類）→ 不開放", "tools/call", {"name": "freeze_card", "arguments": {"why": "測試"}}, "freeze_card")
    card = interop.agent_card(cfg, _base_url(req), __version__)
    steps.append({"title": "5. 讀 Agent 名片（A2A）", "proto": "A2A", "request": {"method": "GET", "path": "/.well-known/agent-card.json"}, "status": 200, "body": card})

    def chat(cid, chan, text, sid):
        res = runtime.turn(STORE, cid, text, channel=chan, session_id=sid, polish=True, simulated=True, typed_consent=False, bank=bank)  # 試打不算進成效數字、只用模擬資料
        return apigw.public_reply(res, cfg["channels"][chan], cat=actions.catalog(cfg), acfg=cfg["settings"].get("actions"), ref=apigw.conv_ref(STORE, res["conv_id"]), cfg=cfg)
    body = {"jsonrpc": "2.0", "id": "a2a-1", "method": "SendMessage", "params": {"message": {"role": "ROLE_USER", "messageId": "m-1", "parts": [{"text": "下週去東京刷哪張卡最划算？"}],
                                                                                         **({"metadata": {"customerId": "C001"}} if cl.get("identity") != "token" else {})}}}
    code, out = interop.a2a_handle(STORE, cfg, cl, H(hdr, **{"A2A-Version": "1.0"}), body, chat, version=__version__)
    steps.append({"title": "6. 把客戶的一句話交給 FinPulse（A2A SendMessage）", "proto": "A2A", "request": {"method": "POST", "path": "/v1/a2a", "headers": {"A2A-Version": "1.0", "Authorization": "Bearer <金鑰>"}, "body": body}, "status": code, "body": out})
    n_tools = len(((lst or {}).get("result") or {}).get("tools") or [])
    return {"client": {"id": cl["id"], "name": cl["name"], "agent": (cfg["agents"].get(cl["mcp_agent"]) or {}).get("name", cl["mcp_agent"])}, "tools": n_tools, "steps": steps,
            "versions": {"mcp": interop.MCP_VERSION, "a2a": "1.0（相容 0.3）"}}


@route("POST", "/api/customer-token")
def customer_token(req):
    """示範用：替模擬客戶簽一張短效身分權杖，讓 IT 用 curl 試 /v1。正式環境由 App 登入系統簽發，
    設了 FP_CUSTOMER_TOKEN_SECRET 之後平台一律不代簽（平台不該能冒充客戶）。"""
    if identity.configured():
        raise governance.Forbidden("已設定正式的客戶身分簽章金鑰：權杖只能由 App 登入系統簽發，平台不代簽")
    if req.user["role"] not in ("admin", "data"):
        raise governance.Forbidden(f"需要系統管理員或數據團隊，{req.user['role_name']}沒有這個權限")
    cid = str(req.body.get("customer") or "C001")
    if cid not in STORE.snapshot().get("mock_customers", {}) and not population.valid(cid):
        raise Http(404, "沒有這位模擬客戶")
    tok = identity.sign(cid, ttl=600)
    STORE.audit(req.user, "代簽示範客戶身分權杖", cid, "示範金鑰（每次啟動隨機產生、只在記憶體），10 分鐘有效")
    return {"token": tok, "customer": cid, "ttl_s": 600}


# ---------------------------------------------------------------- 合規對照

# 只載入本站的程式與樣式、不准被別的網站內嵌。程式不允許內嵌（審查 R10）：畫面按鈕走 app.js 的事件委派，
# 設定裡就算藏了 <img onerror=…> 也不會執行；唯一例外是登入頁那一段固定程式，以雜湊列入白名單。
CSP = ("default-src 'self'; script-src 'self' " + auth.LOGIN_SCRIPT_HASH + "; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self' blob:; "
       "connect-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'")


def _assess():
    script_src = CSP.split("script-src", 1)[1].split(";", 1)[0]
    facts = {"csp_script_self": "'unsafe-inline'" not in script_src, "max_conn": Server.max_conn, "backlog": Server.request_queue_size,
             "timeout_s": Handler.timeout, "json_depth": JSON_MAX_DEPTH}
    data = compliance.assess(STORE, STORE.snapshot(), llm.CONN.public()["active"], facts)
    data["audit_head"] = STORE.audit_verify()["head"]
    return data


@route("GET", "/api/compliance")
def compliance_get(req):
    return _assess()


@route("GET", "/api/compliance/report")
def compliance_report(req):
    data = _assess()
    STORE.audit(req.user, "產出自評底稿", "合規對照", "、".join(f"{k} {v} 項" for k, v in data["tally"].items()))
    return Raw(compliance.report_html(data, __version__, f"{req.user['name']}（{req.user['role_name']}）").encode("utf-8"), "text/html; charset=utf-8", f"finpulse_ai_self_assessment_{now()[:10]}.html")


# ---------------------------------------------------------------- 帳號與登入

def _session_cookie(req, token, clear=False):
    https = req.headers.get("X-Forwarded-Proto", "") == "https"
    req.out_headers.append(("Set-Cookie", f"{accounts.COOKIE}={'' if clear else token}; Path=/; HttpOnly; SameSite=Strict" + ("; Max-Age=0" if clear else "") + ("; Secure" if https else "")))


@route("POST", "/api/auth/login")
def auth_login(req):
    if req.auth_mode != "accounts":
        raise Http(400, "目前不是帳號密碼登入")
    try:
        token, uid = accounts.login(STORE, STORE.snapshot(), req.body.get("user", ""), req.body.get("password", ""), req._client())
    except accounts.Denied as e:
        raise Http(401, str(e))
    _session_cookie(req, token)
    return {"ok": True, "user": governance.user_of(STORE, uid, strict=True)}


@route("POST", "/api/auth/logout")
def auth_logout(req):
    if req.user:
        STORE.audit(req.user, "登出", req.user["id"])
    if req.auth_mode == "oidc":  # 平台的工作階段刪掉；有 IdP 登出網址就讓瀏覽器順便登出行內身分系統
        end = oidc.logout(STORE, req._cookie(oidc.COOKIE))
        req.out_headers.append(("Set-Cookie", _sso_cookie(req, oidc.COOKIE, "", 0)))
        return {"ok": True, "redirect": end}
    accounts.logout(STORE, req._cookie(accounts.COOKIE))
    _session_cookie(req, "", clear=True)
    return {"ok": True}


def _sso_cookie(req, name, val, age=None):
    """單一登入的 Cookie：HttpOnly；SameSite=Lax（從行內身分系統導回來是跨站的一般導頁，Strict 會收不到）。"""
    https = req.headers.get("X-Forwarded-Proto", "") == "https" or oidc.config()["redirect"].startswith("https://")
    return f"{name}={val}; Path=/; HttpOnly; SameSite=Lax" + (f"; Max-Age={age}" if age is not None else "") + ("; Secure" if https else "")


@route("POST", "/api/auth/password")
def auth_password(req):
    if req.auth_mode != "accounts" or not req.user:
        raise Http(400, "目前不是帳號密碼登入")
    try:
        accounts.change_password(STORE, STORE.snapshot(), req.user["id"], req.body.get("old", ""), req.body.get("new", ""))
    except accounts.Denied as e:
        raise Http(422, str(e))
    STORE.audit(req.user, "變更密碼", req.user["id"])
    return {"ok": True}


@route("GET", "/api/accounts")
def accounts_list(req):
    cfg = STORE.snapshot()
    can = req.user.get("admin") or req.user.get("readonly") or bool(req.user.get("approve"))
    return {"mode": req.auth_mode, "modes": accounts.MODES, "pinned": bool(accounts.pinned()), "on_server": on_server(req), "mode_req": _mode_req(), "policy": accounts.policy(cfg), "labels": accounts.LABELS,
            "limits": accounts.LIMITS, "sso": {"header": os.environ.get("FP_SSO_HEADER", "X-Forwarded-User"), "proxies": os.environ.get("FP_SSO_PROXIES", "127.0.0.1,::1"), "domains": os.environ.get("FP_SSO_DOMAINS", "")},
            "audit_signed": bool(os.environ.get("FP_AUDIT_KEY")),
            "oidc": _sso_info(req, cfg),
            "items": accounts.status(STORE, cfg) if can else [a for a in accounts.status(STORE, cfg) if a["id"] == req.user["id"]]}


SSO_DRILL_ROLES = ("admin", "risk")  # 稽核是唯讀角色，入口統一擋寫入；演練結果在稽核紀錄看得到


def _sso_info(req, cfg):
    """單一登入（OIDC）分頁：設定是否齊全、群組對應、線上人員、可演練的模擬員工。不含任何金鑰。"""
    role = req.user["role"]
    out = {"status": oidc.status(), "mapping": oidc.mapping(cfg), "can_edit": role == "admin" and req.auth_mode != "demo",
           "can_drill": role in SSO_DRILL_ROLES and not prod_env(), "tampers": oidc.TAMPERS,
           "mock": [{"id": k, "name": v["name"], "dept": v["dept"], "groups": v["groups"], "enabled": v["enabled"]} for k, v in oidc.MOCK_PEOPLE.items()],
           "online": oidc.online(STORE, cfg, accounts.policy(cfg)) if (req.user.get("admin") or req.user.get("readonly")) else [],
           "people": oidc.people(STORE, cfg) if (req.user.get("admin") or req.user.get("readonly") or req.user["role"] == "risk") else [],
           "rejects": STORE.q("SELECT COUNT(*) n FROM audit WHERE action='單一登入被拒'")[0]["n"]}
    return out


@route("POST", "/api/sso/drill")
def sso_drill(req):
    """在記憶體裡用模擬的行內身分系統完整走一次 OIDC 登入（含攻擊演練）。不改登入方式、不留工作階段。"""
    if req.user["role"] not in SSO_DRILL_ROLES:
        raise governance.Forbidden(f"{req.user['role_name']}不能執行單一登入演練（系統管理員、風控法遵可以）")
    if prod_env():
        raise Http(404, "正式環境不提供模擬身分系統")
    try:
        out = oidc.drill(STORE, STORE.snapshot(), str(req.body.get("who", "")), str(req.body.get("tamper", "")))
    except oidc.Denied as e:
        raise Http(422, str(e))
    STORE.audit(req.user, "單一登入演練", out["who"], f"{out['tamper']}：{'通過' if out['ok'] else '拒絕'}（{'符合預期' if out['expected'] else '不符預期'}）")
    return out


@route("POST", "/api/sso/block")
def sso_block(req):
    """急件停權：AD 那邊還沒停用前，系統管理員先在平台擋下（立即生效、強制登出、留稽核）。"""
    admin_only(req)
    uid, on = str(req.body.get("uid", ""))[:128], bool(req.body.get("block", True))
    if uid == req.user["id"]:
        raise governance.Forbidden("不能停用自己")
    try:
        oidc.set_blocked(STORE, uid, on)
    except oidc.Denied as e:
        raise Http(404, str(e))
    STORE.audit(req.user, "平台停用（單一登入）" if on else "解除平台停用（單一登入）", uid, "立即生效" + ("；已強制登出" if on else ""))
    return {"ok": True}


@route("POST", "/api/sso/revoke")
def sso_revoke(req):
    admin_only(req)
    uid = str(req.body.get("uid", ""))[:128]
    if not uid:
        raise Http(400, "缺少要登出的人")
    oidc.revoke(STORE, uid)
    STORE.audit(req.user, "強制登出（單一登入）", uid, "立即生效；對方要重新經行內身分系統登入")
    return {"ok": True}


@route("POST", "/api/accounts/([A-Za-z0-9_\\-]+)/(temp|unlock|revoke)")
def accounts_act(req, uid, act):
    admin_only(req)
    if act == "temp":
        not_in_demo(req, "發臨時密碼")
    cfg = STORE.snapshot()
    target = cfg["users"].get(uid)
    if not target:
        raise Http(404, "沒有這個帳號")
    if act == "temp":
        if uid == req.user["id"]:
            raise governance.Forbidden("自己的密碼請用右上角「變更密碼」，不能替自己發臨時密碼")
        pw = accounts.issue_temp(STORE, cfg, uid)
        STORE.audit(req.user, "發臨時密碼", uid, f"{target['name']}・首次登入須變更・已登出該帳號所有裝置")
        return {"ok": True, "password": pw}
    if act == "unlock":
        accounts.unlock(STORE, uid)
        STORE.audit(req.user, "解除帳號鎖定", uid, target["name"])
    else:
        accounts.revoke(STORE, uid)
        STORE.audit(req.user, "強制登出", uid, target["name"])
    return {"ok": True}


@route("POST", "/api/accounts/batch")
def accounts_batch(req):
    """一次建立多個試用帳號並發臨時密碼（只限「只能用對話體驗」的角色）。密碼只在這次回應出現。"""
    admin_only(req)
    not_in_demo(req, "建立帳號、發臨時密碼")
    cfg = STORE.snapshot()
    role = next((r for r in cfg["roles"].values() if r.get("front_only")), None)
    rows = req.body.get("rows") or []
    if not role:
        raise Http(400, "這個環境沒有試用角色")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 200:
        raise Http(400, "一次請新增 1～200 個帳號")
    seen, clean = set(cfg["users"]), []
    for r in rows:
        uid, name = str(r.get("id") or "").strip(), str(r.get("name") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_\-]{2,32}", uid) or not name:
            raise Http(422, f"「{uid or '（空白）'}」格式不對：帳號要是 2～32 個英數字，而且要有姓名")
        if uid in seen:
            raise Http(422, f"帳號 {uid} 已經存在或重複了")
        seen.add(uid)
        clean.append({"id": uid, "name": name[:20], "role": role["id"], "dept": str(r.get("dept") or "").strip()[:30], "enabled": True})
    out = []
    for u in clean:
        governance.submit(STORE, req.user, "users", u["id"], u, note="批次新增試用帳號")
        out.append({"id": u["id"], "name": u["name"], "dept": u["dept"], "password": accounts.issue_temp(STORE, STORE.snapshot(), u["id"])})
    STORE.audit(req.user, "批次新增試用帳號", f"{len(out)} 個", "、".join(u["id"] for u in clean)[:300] + "・已發臨時密碼，首次登入須變更")
    return {"items": out, "role": role["name"]}


def _mode_req():
    r = STORE.q("SELECT v FROM sysmeta WHERE k='auth_mode_req'")
    return json.loads(r[0]["v"]) if r and r[0]["v"] else None


@route("POST", "/api/security/mode/decide")
def security_mode_decide(req):
    """核准或退回「切回示範模式」的申請。申請人自己不能核准；只有可核准高風險變更的角色（風控法遵）能決定。"""
    if "高" not in req.user.get("approve", []):  # 先看權限再看有沒有申請（權限實測：沒權限的人不該知道有沒有待核准的申請）
        raise governance.Forbidden(f"切回示範模式屬高風險，需要風控法遵核准，{req.user['role_name']}沒有這個權限")
    ask = _mode_req()
    if not ask:
        raise Http(404, "沒有待核准的切換申請")
    if req.user["id"] == ask["by"]:
        raise governance.Forbidden("申請人不能核准自己的申請")
    if time.time() - ask.get("ts", 0) > 86400:
        STORE.x("DELETE FROM sysmeta WHERE k='auth_mode_req'")
        raise Http(410, "這個申請已超過 24 小時，請重新申請")
    cr = STORE.q("SELECT changed_at FROM credentials WHERE user_id=?", (req.user["id"],))
    if req.body.get("decision") == "approve" and cr and (cr[0]["changed_at"] or 0) > ask.get("ts", 0):
        # 防止申請人替核准人發臨時密碼、自己登入核准（獨立審查找到的路徑）
        raise governance.Forbidden("您的密碼在這個申請之後才設定或被重設，為了避免由申請人代為核准，這次不能核准；請另一位風控法遵核准，或請申請人重新申請")
    ok = req.body.get("decision") == "approve"
    STORE.x("DELETE FROM sysmeta WHERE k='auth_mode_req'")
    if ok:
        try:
            accounts.set_mode(STORE, "demo")
        except accounts.Denied as e:
            raise Http(422, str(e))
        _session_cookie(req, "", clear=True)
    STORE.audit(req.user, "核准切回示範模式" if ok else "退回切回示範模式", "登入方式", f"申請人 {ask['by_name']}（{ask['at']}）")
    return {"ok": True, "mode": "demo" if ok else req.auth_mode}


@route("POST", "/api/security/mode")
def security_mode(req):
    admin_only(req)
    cfg, want = STORE.snapshot(), req.body.get("mode", "")
    if want == req.auth_mode:
        raise Http(400, "已經是這個登入方式")
    if want == "demo" and not on_server(req):
        # 切回示範模式＝之後任何人都能切換身分：屬高風險，要另一位有高風險核准權的人（風控法遵）核准（審查 R6）
        STORE.x("INSERT OR REPLACE INTO sysmeta(k,v) VALUES('auth_mode_req',?)", (json.dumps({"by": req.user["id"], "by_name": req.user["name"], "at": now(), "ts": int(time.time())}, ensure_ascii=False),))
        STORE.audit(req.user, "申請切回示範模式", "登入方式", f"目前為{accounts.MODES[req.auth_mode]}；待風控法遵核准")
        return {"ok": True, "pending": True, "mode": req.auth_mode}
    try:
        if want == "accounts":
            # 切過去之前，操作的管理員要先替自己設好密碼，否則切完沒有人進得來
            accounts.set_password(STORE, cfg, req.user["id"], req.body.get("password", ""))
            accounts.set_mode(STORE, want)
            _session_cookie(req, accounts.start_session(STORE, req.user["id"], req._client()))
        elif want in ("sso", "oidc"):
            if not accounts.pinned():
                raise accounts.Denied("單一登入要在部署時用環境變數 FP_AUTH=sso（閘道）或 FP_AUTH=oidc 指定，不能在畫面上切換")
        else:
            accounts.set_mode(STORE, want)
            _session_cookie(req, "", clear=True)
    except accounts.Denied as e:
        raise Http(422, str(e))
    STORE.audit(req.user, "切換登入方式", accounts.MODES.get(want, want), f"原為{accounts.MODES[req.auth_mode]}")
    return {"ok": True, "mode": want}


# ---------------------------------------------------------------- 對話

@route("POST", "/api/chat")
def chat(req):
    b = req.body
    if not isinstance(b.get("text"), str) or not isinstance(b.get("customer"), str) or not b["text"].strip():
        raise Http(400, "請輸入問題（text 與 customer 要是文字）")
    limit(req, "chat")
    seen = ()
    if b.get("nudge"):  # 從主動提醒點進來：那則提醒推的東西算已經看過
        n = STORE.q("SELECT rule_id FROM nudges_sent WHERE id=? AND customer_id=?", (int(b["nudge"]), str(b["customer"])))
        seen = (STORE.snapshot().get("nudges", {}).get(n[0]["rule_id"], {}).get("offer"),) if n else ()
    if isinstance(b.get("seen"), list):  # 畫面上方「為您推薦」已經顯示的那一則：回覆後不要再推一次同一件事
        offers = STORE.snapshot().get("offers", {})
        seen = tuple(seen) + tuple(o for o in b["seen"][:3] if isinstance(o, str) and o in offers)
    chan = _channel(req, b.get("channel"))
    _front_customer(req, b["customer"])
    _view_alert(req, b["customer"])  # 用對話查不同客戶也算「查看客戶」
    cid, text, tp = b["customer"], b["text"].strip()[:500], req.headers.get("traceparent")
    sid = b.get("session_id") if isinstance(b.get("session_id"), str) and b.get("session_id") else None
    if b.get("progressive") and _progressive_on() and llm.CONN.resolve():
        # 先給規則回答、模型答完再補（主線 5）：先用規則模式在設定副本上算一次（不寫紀錄、不動對話狀態，約幾十毫秒）立刻回給畫面；
        # 真正的一則（接模型、寫紀錄、更新對話狀態）在背景跑，畫面再來拿。高風險、轉真人這類本來就不交給模型的，直接照原本方式回。
        sid = sid or uuid.uuid4().hex[:12]
        st = STORE.q("SELECT state, customer_id, channel FROM sessions WHERE id=?", (sid,))
        sess = json.loads(st[0]["state"]) if st and (st[0]["customer_id"], st[0]["channel"]) == (cid, chan) else ({} if not st else None)
        if sess is not None and not _pending_busy(sid) and _session_lock(sid).acquire(blocking=False):  # 前一題還在跑就不先給預覽
            lk = _session_lock(sid)
            try:
                bk = connectors.bank(STORE.snapshot())  # 預覽與背景那一則共用：行內系統只查一次
                pre = runtime.turn(STORE, cid, text, channel=chan, session_id=sid, polish=False, seen_offers=seen, log=False, session=sess, bank=bk)
                if pre["meta"]["risk"] != "高" and not pre["meta"]["handoff"] and not pre["reply"].get("open_act"):
                    ptxt = runtime.reply_text(pre)
                    dm = bool(b.get("demo"))
                    job = _pending_start(req, lambda: _chat_final(req, cid, text, chan, sid, seen, tp, preview=ptxt, demo=dm, bank=bk, locked=True),
                                         lambda: _chat_final(req, cid, text, chan, sid, seen, tp, preview=ptxt, polish=False, demo=dm, bank=bk, locked=True), sid=sid, lock=lk)
                    lk = None
                    if job:
                        out = _front_view(req, dict(pre, conv_id=None, traceparent=None))
                        # 按鈕與推薦等真正的那一則回來再顯示（才有對話編號）；提到「按下方按鈕」的句子先不給，免得找不到按鈕
                        blocks = [b for b in out["reply"]["blocks"] if not re.search(r"按[^。]{0,8}按鈕|下方按鈕", b.get("text", ""))]
                        out["reply"] = dict(out["reply"], blocks=blocks or out["reply"]["blocks"], actions=[], proactive=None, insight=None)
                        return dict(out, pending=job, preview=True)
            finally:
                if lk:  # 沒交給背景（高風險、出錯）：還回這段對話的鎖
                    lk.release()
    res = _chat_final(req, cid, text, chan, sid, seen, tp, demo=bool(b.get("demo")))
    if res.get("traceparent"):
        req.out_headers.append(("traceparent", res["traceparent"]))
    return _front_view(req, res)


_SESSION_LOCKS, _SESSION_LOCKS_GUARD = {}, threading.Lock()


def _session_lock(sid):
    """同一段對話一次只跑一則（讀對話狀態 → 回答 → 寫回）：背景補回答時連發兩題，後一題要等前一題存好狀態才接得上。"""
    with _SESSION_LOCKS_GUARD:
        if len(_SESSION_LOCKS) > 5000:
            for k in [k for k, v in _SESSION_LOCKS.items() if not v.locked()][:2500]:
                _SESSION_LOCKS.pop(k, None)
        return _SESSION_LOCKS.setdefault(sid or "", threading.Lock()) if sid else threading.Lock()


def _progressive_on():
    """先回後補的總開關：設定 host.progressive＝false 就關掉（App 與網頁都直接等完整答案）。"""
    return (STORE.snapshot()["settings"].get("host") or {}).get("progressive", True) is not False


def _keep_preview(res, preview):
    """客戶先看過的規則答案也留在執行軌跡裡，事後查得到他看過什麼。對話已經寫進紀錄了，這一步出錯不能往外丟（否則會再補記一筆）。"""
    try:
        row = STORE.q("SELECT spans FROM traces WHERE conv_id=?", (res["conv_id"],))
        if row:
            d = json.loads(row[0]["spans"])
            d["preview"] = {"text": preview}
            STORE.x("UPDATE traces SET spans=? WHERE conv_id=?", (json.dumps(d, ensure_ascii=False), res["conv_id"]))
    except Exception as e:  # noqa: BLE001
        print("記下預覽失敗：", type(e).__name__)


def _chat_final(req, cid, text, chan, sid, seen, tp, preview=None, polish=True, demo=False, bank=None, locked=False):
    with (contextlib.nullcontext() if locked else _session_lock(sid)):  # locked：發問的請求已經替背景這一則拿好鎖
        res = runtime.turn(STORE, cid, text, channel=chan, session_id=sid, polish=polish, seen_offers=seen, traceparent=tp, bank=bank,
                           shadow_sim=not (getattr(req, "user", None) or {}).get("front_only") or (demo and req.auth_mode == "demo"))  # 影子試跑：後台同仁預覽與示範腳本算模擬，不算實際問題
    if demo and res.get("conv_id") and req.auth_mode == "demo":  # 示範腳本自動送出的問題：照常記知識缺口，但成效報告算成模擬、不算實際對話（審查 U10）
        STORE.x("UPDATE conversations SET simulated=1 WHERE id=?", (res["conv_id"],))
    if res.get("conv_id") and (not (getattr(req, "user", None) or {}).get("front_only") or demo):
        # 示範腳本與後台同仁預覽：這一則記的推薦曝光（提醒、回覆按鈕）算模擬，之後的點擊、完成跟著它（獨立審查）
        STORE.x("UPDATE reco_funnel SET simulated=1 WHERE conv_id=?", (res["conv_id"],))
    if preview and res.get("conv_id"):
        _keep_preview(res, preview)
    _otlp_push(res["conv_id"])
    if AUTOLEARN:
        learn.maybe_run_async(STORE)  # 每累積一定數量的新對話，背景學一輪
    rollout.maybe_guard(STORE)  # 灰度中的新版讓服務明顯變差 → 自動退回
    return res


def _front_view(req, res):
    if req.user.get("front_only"):  # 試用同仁只拿回覆，不給執行軌跡與內部欄位（tokens、成本、規則代號）
        res = {k: v for k, v in res.items() if k not in ("trace", "spans", "meta", "traceparent")}
        if isinstance(res.get("reply"), dict) and res["reply"].get("proactive"):
            pro = res["reply"]["proactive"]
            res["reply"] = dict(res["reply"], proactive={k: pro[k] for k in ("text", "cta", "offer", "offer_id") if k in pro}, insight=None)
    return res


# 背景補上的模型回覆（先回後補）：存在資料庫的 pending_replies 表，多台部署時輪詢打到哪一台都拿得到；
# 只給發問的那位使用者（或那個 App 用戶端＋客戶）拿，5 分鐘後丟掉；同時在跑的最多 500 則
PENDING_MAX, PENDING_TTL = 500, 300


def _pending_busy(sid):
    """同一段對話前一題的背景回答還沒存好：這一題不先給預覽（預覽會讀到舊的對話狀態，追問接不上），直接排隊等完整答案。"""
    return bool(sid) and bool(STORE.q("SELECT 1 FROM pending_replies WHERE sid=? AND status='running' AND at>=? LIMIT 1", (sid, time.time() - PENDING_TTL)))


def _pending_start(req, fn, fallback, owner=None, view=None, sid=None, lock=None):
    """回傳代碼；滿了（同時在跑的超過上限）回 None，呼叫端改成直接回完整答案。view：把結果轉成要給呼叫端的樣子。
    fn 寫進對話紀錄之後的步驟出錯不能再跑 fallback（會記兩筆）：fn 自己要把寫紀錄之後的步驟包好。"""
    job = secrets.token_urlsafe(12)
    owner = owner or "u:" + str(req.user.get("id"))
    view = view or (lambda r: _front_view(req, r))
    with STORE.lock:
        STORE.db.execute("DELETE FROM pending_replies WHERE at<?", (time.time() - PENDING_TTL,))
        if STORE.db.execute("SELECT COUNT(*) FROM pending_replies WHERE status='running'").fetchone()[0] >= PENDING_MAX:
            STORE.db.commit()
            if lock:
                lock.release()
            return None
        STORE.db.execute("INSERT INTO pending_replies VALUES(?,?,?,?,NULL,?)", (job, time.time(), owner, "running", sid))
        STORE.db.commit()

    def done(status, result):
        STORE.x("UPDATE pending_replies SET status=?, result=? WHERE id=?", (status, json.dumps(result, ensure_ascii=False) if result is not None else None, job))

    def run():
        try:
            _run()
        finally:
            if lock:  # 發問的請求先替背景那一則拿好這段對話的鎖：追問一定排在它後面（不會搶先讀到舊狀態）
                lock.release()

    def _run():
        try:
            done("done", view(fn()))
        except Exception as e:  # 背景那一則失敗：至少把客戶看過的規則答案記下來（不能「看過卻沒紀錄」）
            print("背景回覆失敗：", type(e).__name__, str(e)[:120])
            try:
                done("done", dict(view(fallback()), fallback=True))
            except Exception as e2:
                print("補記規則答案也失敗：", type(e2).__name__)
                done("error", None)
    threading.Thread(target=run, daemon=True).start()
    return job


def _pending_take(job, owner):
    """拿背景那一則：還在跑回 None；完成就回結果並刪掉；不是自己的或過期丟 KeyError。"""
    r = STORE.q("SELECT * FROM pending_replies WHERE id=? AND at>=?", (job, time.time() - PENDING_TTL))
    if not r or r[0]["owner"] != owner:
        raise KeyError(job)
    if r[0]["status"] == "running":
        return None
    with STORE.lock:  # 先刪成功的那一個才拿得到：同時來拿兩次只會有一次拿到
        n = STORE.db.execute("DELETE FROM pending_replies WHERE id=?", (job,)).rowcount
        STORE.db.commit()
    if n != 1:
        raise KeyError(job)
    return dict(json.loads(r[0]["result"] or "{}"), status=r[0]["status"])


@route("GET", "/api/chat/pending/([A-Za-z0-9_-]{8,40})")
def chat_pending(req, job):
    try:
        r = _pending_take(job, "u:" + str(req.user.get("id")))
    except KeyError:
        raise Http(404, "找不到這一則（可能已超過 5 分鐘）")
    return r if r is not None else {"status": "running"}


@route("GET", "/api/home")
def home(req):
    chan = _channel(req, req.query.get("channel"))
    _front_customer(req, req.query.get("customer"))
    fo = bool(req.user.get("front_only"))
    # 分批上線的曝光：只算試用同仁在客戶 App 看到的；後台同仁預覽不算（正式環境由 App 經 /v1/events 回報）
    res = runtime.home(STORE, req.query["customer"], chan, log=fo and chan == "cust", funnel_via="home" if chan == "cust" else "", funnel_sim=not fo)  # 成效漏斗：後台同仁預覽首頁標模擬
    if chan == "cust" and res.get("insights"):  # 「為您整理」被看到：只記規則代號（後台同仁預覽標模擬），算各則的點擊率
        talk.log(STORE, [x["id"] for x in res["insights"]], "shown", sim=not fo, cid=req.query["customer"])
    if fo:  # 試用同仁只拿要顯示的內容，不給推薦原因、分數、分組與客戶特徵
        top = res.get("top")
        res = {"top": {k: top[k] for k in ("offer", "offer_id", "text", "cta", "rule", "type", "goal") if k in top} if top else None,
               "insights": res.get("insights") or []}
    return res


@route("POST", "/api/events")
def events(req):
    b = req.body
    if b.get("type") == "feedback" and getattr(req, "user", None) is not None:  # 畫面送來的評價：要帶這段對話的 session_id，不能對別人的對話按 👎
        own = STORE.q("SELECT session_id FROM conversations WHERE id=?", (b.get("conv_id"),)) if b.get("conv_id") else []
        if not own or own[0]["session_id"] != b.get("session_id"):
            raise Http(403, "只能評價自己這段對話的回覆")
    if not isinstance(b.get("data", {}), (dict, type(None))):
        raise Http(400, "data 要是物件")
    if b.get("type") == "insight":  # 「為您整理」被點了：只收規則代號，模擬與否由伺服器依身分判斷（後台同仁預覽算模擬）
        rid = str((b.get("data") or {}).get("rule") or "")
        if rid not in STORE.snapshot().get("talks", {}):
            raise Http(400, "找不到這則話題")
        if (b.get("data") or {}).get("act") == "used":  # 行員助理按「已聊過」：只記規則代號；示範模式任何人都能切換身分，一律算示範操作
            if (getattr(req, "user", None) or {}).get("front_only"):
                raise Http(403, "只有行員助理可以記「已聊過」")
            talk.log(STORE, [rid], "used", sim=accounts.mode(STORE) == "demo")
            return {"ok": True}
        talk.log(STORE, [rid], "tap", sim=not (getattr(req, "user", None) or {}).get("front_only"))
        return {"ok": True}
    STORE.x("INSERT INTO events(at,conv_id,type,data) VALUES(?,?,?,?)", (now(), b.get("conv_id"), b["type"], json.dumps(b.get("data") or {}, ensure_ascii=False)))
    d = b.get("data") or {}
    if b["type"] == "cta_click" and d.get("offer"):  # 推薦被點了：有灰度在跑的話，記在客戶分到的那一組
        cfg = STORE.snapshot()
        oid = rollout.offer_id(cfg, d["offer"])
        conv = STORE.q("SELECT customer_id, simulated FROM conversations WHERE id=?", (b["conv_id"],)) if b.get("conv_id") else []
        cid = conv[0]["customer_id"] if conv else str(d.get("customer") or "")
        if oid and cid:
            rollout.log(STORE, cfg, cid, "offers", oid, "click", b.get("conv_id"), conv[0]["simulated"] if conv else False)
            if cid in cfg.get("mock_customers", {}) or population.valid(cid):  # 成效漏斗：沿用這位客戶最近一次看到這則推薦時的規則與客群
                funnel.click(STORE, cfg, cid, oid, "chat" if b.get("conv_id") else "home", b.get("conv_id"), conv[0]["simulated"] if conv else True)
    if b["type"] == "feedback" and (b.get("data") or {}).get("value") == "down" and b.get("conv_id"):
        STORE.x("UPDATE conversations SET review_status='待審', review_reason=CASE WHEN review_reason='' THEN '客戶按不滿意' ELSE review_reason||'、客戶按不滿意' END WHERE id=? AND review_status IN ('','待審')", (b["conv_id"],))
    return {"ok": True}


@route("GET", "/api/funnel")
def funnel_board(req):
    """推薦成效：看到 → 點擊 → 申辦／登錄，依規則、客群、語氣拆開看（ROADMAP 00-0）。"""
    days = req.query.get("days")
    return funnel.board(STORE, STORE.snapshot(), max(1, min(365, int(days))) if days and str(days).isdigit() else None)


@route("POST", "/api/funnel/convert")
def funnel_convert(req):
    """示範用的「App 申辦頁」：客戶送出申辦／完成登錄。正式環境由 App 經 /v1/events（type=conversion）回報。"""
    b = req.body
    cfg = STORE.snapshot()
    cid = _front_customer(req, str(b.get("customer") or ""))
    oid = rollout.offer_id(cfg, str(b.get("offer") or ""))
    if not oid or not (cid in cfg.get("mock_customers", {}) or population.valid(cid)):
        raise Http(400, "需要存在的客戶與推薦")
    return funnel.convert(STORE, cfg, cid, oid, "app", simulated=bool(b.get("demo")) or not req.user.get("front_only"))


@route("POST", "/api/funnel/simulate")
def funnel_simulate(req):
    """示範：模擬一批客戶打開 App 首頁看到推薦，有些人點、有些人接著申辦或登錄。資料標模擬，不能當成果。"""
    demo_only("模擬推薦成效")
    out = funnel.simulate(STORE, STORE.snapshot(), n=max(100, min(5000, int(req.body.get("n", 2000)))))
    STORE.audit(req.user, "模擬推薦成效", "", f"{out['visitors']} 位客戶看到首頁推薦、{out['clicks']} 位點擊、{out['converts']} 位完成")
    return out


LIST_MAX, LIST_AUDIT = 5000, 500  # 對話清單一次最多 5,000 則；畫面最多只要 500 則，超過就是腳本或批次擷取：留稽核＋告警（審查 V8）
LIVE_FRESH = 5  # 即時看板輪播：最新幾則不算「查看」


def _once(key, window=600):
    """同一件事 window 秒內只做一次（查看紀錄限頻用，避免畫面重整洗版）。"""
    t = time.time()
    with _VIEWS_LOCK:
        if t - _VIEWS.get(key, 0) < window:
            return False
        _VIEWS[key] = t
        for k in [k for k, v in _VIEWS.items() if t - v > 3600]:
            del _VIEWS[k]
    return True


def _conv_viewed(req, c, how):
    """同仁打開一則對話的逐字稿（含軌跡、OTLP 下載）：誰、何時、看了哪位客戶的哪一則都留稽核，和客戶 360 一樣算「查看客戶」、
    短時間看很多位客戶一樣會告警。同一人十分鐘內重看同一則只記一次。示範與模擬客戶也照記，正式上線才不會漏。"""
    if c.get("customer_id"):
        _view_alert(req, c["customer_id"])
    limit(req, "customer_view")  # 和客戶 360 同一個每人每分鐘上限：逐則打開也不能一次撈走大量對話
    if _once(("conv", req.user.get("id"), c["id"], how)):  # 看逐字稿與下載 OTLP 分開記：下載代表內容被帶走
        STORE.audit(req.user, "查看對話紀錄", c.get("customer_id") or "", f"對話 #{c['id']}（{how}）")


@route("GET", "/api/conversations")
def conversations(req):
    conds = (["review_status!=''"] if req.query.get("review") else []) + (["simulated=0"] if req.query.get("real") else [])
    where = ("WHERE " + " AND ".join(conds)) if conds else ""
    n = max(1, min(int(req.query.get("limit", 100)), LIST_MAX))
    if n > LIST_AUDIT:  # 一次列很多（畫面用不到）：和查看客戶資料同一個每人每分鐘上限，腳本不能一直換條件撈
        limit(req, "customer_view")
    rows = STORE.q(f"SELECT id,session_id,at,channel,customer_id,text,agents,skills,ok,risk,handoff,latency_ms,tokens,review_reason,review_status,review_by,review_note,simulated FROM conversations {where} ORDER BY id DESC LIMIT ?",
                   (n,))
    if n > LIST_AUDIT and _once(("convlist", req.user.get("id"))):  # 一次列出比畫面需要的還多：留稽核並發告警（同一人十分鐘一筆，換 limit 或條件也一樣；審查：換參數可灌爆值班）
        STORE.audit(req.user, "大量查看對話紀錄", f"{len(rows)} 則", ("只看實際對話" if req.query.get("real") else "全部對話") + f"，一次最多 {n} 則")
        if len({r["customer_id"] for r in rows}) > 1:
            nc = len({r["customer_id"] for r in rows})
            secalert.raise_alert(STORE, req.user, "一次列出大量對話紀錄", f"{len(rows)} 則、{nc} 位客戶",
                                 f"畫面一次最多只列 {LIST_AUDIT} 則，超過的多半是腳本或批次擷取；請確認是否為正常作業",
                                 summary=f"有一位{req.user.get('role_name') or '使用者'}一次列出 {len(rows)} 則、{nc} 位客戶的對話紀錄（畫面一次最多 {LIST_AUDIT} 則），可能是腳本或批次擷取。")
    names = {c["id"]: c["name"] for c in STORE.snapshot()["mock_customers"].values()}
    for r in rows:
        r["customer"] = names.get(r["customer_id"], r["customer_id"])
    return {"items": rows}


def _cell(v):
    """CSV 儲存格：開頭是 = + - @ Tab CR 的前面加 '，Excel 開啟時不會當成公式執行（獨立審查）。"""
    v = "" if v is None else str(v)
    return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


@route("GET", "/api/conversations/real.csv")
def conversations_csv(req):
    """同仁實際問過的問題（不含模擬與示範腳本）：問題、回答、有沒有答到、👍👎、轉真人，給 PM 拿去迭代。"""
    import csv
    import io
    fb = {}
    for e in STORE.q("SELECT conv_id, data FROM events WHERE type='feedback'"):
        try:
            fb[e["conv_id"]] = json.loads(e["data"] or "{}").get("value", "")
        except ValueError:
            pass
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["編號", "時間", "通路", "客戶", "問題", "回答", "情境", "答到", "轉真人", "風險", "客戶評價", "審核"])

    def pages(size=2000):  # 一次讀 2,000 則、讀完放開資料庫鎖再讀下一批：對話很多時匯出不會讓客戶發問排隊（審查 V9）
        last = 0
        while True:
            chunk = STORE.q("SELECT id,at,channel,customer_id,text,reply,skills,ok,handoff,risk,review_status FROM conversations "
                            "WHERE simulated=0 AND id>? ORDER BY id LIMIT ?", (last, size))
            if not chunk:
                return
            yield from chunk
            last = chunk[-1]["id"]
    n = 0
    for r in pages():
        n += 1
        try:
            ans = " ".join(b.get("text", "") for b in json.loads(r["reply"] or "{}").get("blocks", []))
        except (ValueError, AttributeError):
            ans = ""
        w.writerow([r["id"], r["at"], r["channel"], r["customer_id"], _cell(r["text"]), _cell(ans.replace("**", "")), r["skills"], "是" if r["ok"] else "否",
                    "是" if r["handoff"] else "", r["risk"], {"up": "👍", "down": "👎"}.get(fb.get(r["id"]), ""), r["review_status"]])
    STORE.audit(req.user, "下載同仁測試紀錄", "對話與追蹤", f"{n} 則")
    return Raw(("\ufeff" + buf.getvalue()).encode("utf-8"), "text/csv; charset=utf-8", f"finpulse_test_records_{now()[:10]}.csv")


@route("GET", "/api/conversations/(\\d+)")
def conversation(req, cid, how="逐字稿與執行軌跡"):
    rows = STORE.q("SELECT * FROM conversations WHERE id=?", (int(cid),))
    if not rows:
        raise Http(404, "找不到對話")
    c = rows[0]
    _conv_viewed(req, c, how)
    c["reply"], c["guards"] = json.loads(c["reply"]), json.loads(c["guards"])
    t = STORE.q("SELECT spans FROM traces WHERE conv_id=?", (int(cid),))
    c.update(json.loads(t[0]["spans"]) if t else {})
    c["customer"] = STORE.snapshot()["mock_customers"].get(c["customer_id"], {}).get("name", c["customer_id"])
    tl = STORE.snapshot().get("tools") or {}
    for e in c.get("calls") or []:
        if e.get("type") == "tool":
            e["title"] = (tl.get(e.get("tool")) or {}).get("title", "")
    ctx = otel.context_of(c)
    c["otel_info"] = {"semconv": otel.SEMCONV, "targets": otel.TARGETS, "traceparent": otel.traceparent(ctx),
                      "joined": bool(ctx.get("parent_id")), "push": otel.PUSHER.info()}
    return c


@route("GET", "/api/conversations/(\\d+)/otlp")
def conversation_otlp(req, cid):
    """把一則對話的執行軌跡轉成 OTLP/JSON（OpenTelemetry 標準格式，名稱對齊 GenAI 語意慣例，見 fp/otel.py）。"""
    return otel.export(conversation(req, cid, "下載 OTLP 軌跡"), STORE.snapshot(), __version__)


def _otlp_push(conv_id):
    """設了 OTEL_EXPORTER_OTLP_*_ENDPOINT 才主動推給行內監控（背景送，不拖慢回覆）；沒設什麼都不做。"""
    if conv_id and otel.PUSHER.configured():
        try:
            rows = STORE.q("SELECT * FROM conversations WHERE id=?", (int(conv_id),))
            t = STORE.q("SELECT spans FROM traces WHERE conv_id=?", (int(conv_id),))
            if rows and t:
                c = dict(rows[0])
                c.update(json.loads(t[0]["spans"]))
                if otel.sampled(otel.context_of(c)):  # 呼叫端標「不取樣」就照對方的決定不推
                    otel.PUSHER.push(otel.export(c, STORE.snapshot(), __version__))
        except Exception as e:  # 監控推送出錯不能影響對話
            print("OTLP 推送準備失敗：", type(e).__name__)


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
    _editor(req, "glossary")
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
    _editor(req, "glossary")  # 忽略＝這個說法不收進詞庫：和改詞庫同一群人決定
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
    names = knowledge.by_name(cfg)
    back = {i: [] for i in notes}
    for n in notes.values():  # 一次走完所有連結反查「被誰連到」（逐篇互比在一百多篇時要十倍時間）
        for t in {names.get(l.lower()) for l in knowledge.links(n)} - {None, n["id"]}:
            back.setdefault(t, []).append({"id": n["id"], "title": n["title"]})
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
            "out_of_scope": STORE.q("SELECT COUNT(*) n FROM events WHERE type='out_of_scope'")[0]["n"],
            "types": knowledge.TYPES, "levels": knowledge.LEVELS,
            "stats": {"total": len(notes), "usable": sum(1 for n in notes.values() if knowledge.usable(n, today, "staff")),
                      "official": sum(1 for n in notes.values() if n.get("source_level") == "官網")}}


@route("GET", "/api/kb/diagnose")
def kb_diagnose(req):
    q = (req.query.get("q") or "").strip()[:200]
    if not q:
        raise Http(400, "請提供問題")
    cfg = STORE.snapshot()
    out = diagnose.diagnose(cfg, q)
    provider = None
    try:
        provider = llm.CONN.resolve()
        if provider and provider.source == "free":  # 匿名免費額度留給對話
            provider = None
    except Exception:  # noqa: BLE001
        provider = None
    out["teach"] = diagnose.teach_view(cfg, q, provider)
    return out


@route("POST", "/api/kb/teach-try")
def kb_teach_try(req):
    """「直接教它聽懂」：在設定副本上試答（不寫對話紀錄、不改設定）；要送出時由畫面走詞庫變更單。"""
    _editor(req, "glossary")
    cfg = STORE.snapshot()
    q = str(req.body.get("q") or "").strip()[:200]
    cid = str(req.body.get("customer") or "C001")
    pairs = req.body.get("pairs")
    if not q:
        raise Http(400, "請提供問題")
    if cid not in cfg.get("mock_customers", {}) and not population.valid(cid):
        raise Http(400, "找不到這位客戶")
    if req.body.get("auto"):  # AI 先提改法（逐一試答驗證），人再確認與補充
        provider = None
        try:
            provider = llm.CONN.resolve()
            if provider and provider.source == "free":
                provider = None
        except Exception:  # noqa: BLE001
            provider = None
        r = diagnose.propose(STORE, cfg, q, cid, provider)
        r.pop("view", None)
        return r
    if not isinstance(pairs, list) or len(pairs) > 6:
        raise Http(400, "要教的詞格式不對")
    try:
        return diagnose.teach_try(STORE, cfg, q, cid, [p if isinstance(p, dict) else {} for p in pairs])
    except diagnose.TeachError as e:
        raise governance.Invalid(str(e))


@route("POST", "/api/wealth/try")
def wealth_try(req):
    """DAWHO 等級規則（settings/wealth）改之前先試答：同一位示範客戶、同一句話，現在的規則 vs 編輯中的規則各答一次
    （設定副本、不寫對話紀錄、不改設定）。要生效由畫面送變更單（主管核准）。"""
    cfg = STORE.snapshot()
    if req.user.get("role") not in governance.editors_of(governance.policy(cfg, "settings"), "settings", "wealth"):
        raise governance.Forbidden(f"{req.user['role_name']}沒有修改「DAWHO 等級規則」的權限")
    doc, cid = req.body.get("doc"), str(req.body.get("customer") or "C001")
    q = str(req.body.get("text") or "").strip()[:200]
    if not isinstance(doc, dict) or not q:
        raise Http(400, "請提供編輯中的等級規則與要試問的問題")
    if cid not in cfg.get("mock_customers", {}):
        raise Http(400, "只能用示範客戶試答")
    doc = dict(doc, id="wealth")
    governance.validate(cfg, "settings", doc)  # 格式不對直接說哪裡不對（和送單同一套檢查）
    draft = dict(cfg, settings=dict(cfg["settings"], wealth=doc))
    out = {}
    for k, c in (("now", cfg), ("draft", draft)):
        r = runtime.turn(STORE, cid, q, channel="cust", cfg=c, log=False, review=False, bank=connectors.MockBank(c, drill=False))
        out[k] = {"text": runtime.reply_text(r), "agents": r["meta"].get("agents", []), "ok": bool(r["meta"].get("ok"))}
    out["stale"] = evals.stale_mentions(cfg, cfg["settings"].get("wealth") or {}, doc)
    return out


@route("POST", "/api/kb/sync")
def kb_sync(req):
    _editor(req, "notes")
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
    _editor(req, "notes")  # 標記「已補充／忽略」＝決定知識庫要不要補：和改知識筆記同一群人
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
            "tables": {t: count(t) for t in ("versions", "changes", "audit", "conversations", "traces", "events", "sessions", "unmatched", "kb_gaps", "kb_vectors", "suggestions", "learn_runs", "evalruns")},
            "readiness": readiness.report(STORE, cfg, START_ARGS), "handoff": [{"file": f, "what": w} for f, w in handoff.INDEX],
            "manual": [{"group": g, "what": w, "owner": o} for g, w, o in handoff.MANUAL], "can_handoff": req.user.get("role") in HANDOFF_ROLES,
            "observe": _obs_view(req, cfg)}


PUSH_VIEW_ROLES = ("admin", "risk", "auditor")  # 資安告警的送出紀錄（告警種類、稽核序號）：和稽核紀錄差不多敏感，只給這三個角色


def _obs_view(req, cfg):
    v = observe.view(STORE, cfg, ready=_ready()[0])
    if req.user.get("role") not in PUSH_VIEW_ROLES:
        v["push"] = None
    return v


HANDOFF_ROLES = ("admin", "data", "risk", "auditor")


@route("GET", "/api/handoff")
def handoff_get(req):
    """給 IT 的交接包（zip）：上線檢查表、環境變數、部署範本、介面規格、資料盤點、Agent 與工具、容量、合規摘要、模組說明。
    全部由現行設定與程式即時產生；不含金鑰、密碼、權杖。內容有部署拓樸與資安缺口，只給系統管理員、數據團隊、風控法遵、稽核。"""
    if req.user.get("role") not in HANDOFF_ROLES:
        raise governance.Forbidden(f"交接包只給系統管理員、數據團隊、風控法遵與稽核下載，{req.user.get('role_name', '')}沒有這個權限")
    cfg = STORE.snapshot()
    data, name, files = handoff.build(STORE, cfg, {
        "version": __version__, "who": f"{req.user.get('name', '')}（{req.user.get('role_name', '')}）", "auth_mode": {"demo": "示範模式", "accounts": "帳號密碼", "sso": "行內單一登入（閘道）", "oidc": "行內單一登入（OIDC＋AD 群組）"}.get(req.auth_mode, req.auth_mode),
        "boot": START_ARGS, "openapi_v1": apigw.openapi(__version__, list(cfg["channels"]), cfg), "limits": ratelimit.status(cfg),
        "guard": {"backlog": Server.request_queue_size, "max_conn": Server.max_conn, "timeout_s": Handler.timeout, "json_depth": JSON_MAX_DEPTH},
        "perm": permmatrix.load(STORE)})
    STORE.audit(req.user, "下載交接包", __version__, f"{len(files)} 個檔案")
    return Raw(data, "application/zip", name)


STEPUP_DRILL_ROLES = ("admin", "risk", "data")
_STEPUP_LOCK = threading.Lock()
_STEPUP_LAST = {}


def _stepup_drill_info(req):
    """畫面用：能不能演練、這個環境開不開（由伺服器決定，畫面不另存一份角色名單）。"""
    return {"can_run": req.user.get("role") in STEPUP_DRILL_ROLES, "available": not prod_env() and connectors.mode() == "mock",
            "max_fails": stepup.MAX_FAILS, "attacks": sum(1 for c in stepup.CASES if not c[2])}


@route("POST", "/api/stepup/drill")
def stepup_drill(req):
    """交易驗證攻擊演練：設定的記憶體副本＋模擬的行內身分系統，走一次「恢復卡片」的交易驗證，再試 10 種攻擊。不寫入任何客戶資料。"""
    if req.user.get("role") not in STEPUP_DRILL_ROLES:
        raise governance.Forbidden(f"交易驗證演練給系統管理員、風控法遵、數據團隊，{req.user.get('role_name', '')}沒有這個權限")
    if prod_env() or connectors.mode() != "mock":
        raise Http(400, "正式環境或接了行內系統時不在這裡演練；請在測試環境用合約測試與 tools/customer_token.py 驗證")
    uid = req.user.get("id", "")
    if time.time() - _STEPUP_LAST.get(uid, 0) < 5:  # 每個人 5 秒一次（每次都寫稽核，不能被連按洗版）
        raise Http(429, "剛演練過，請 5 秒後再試", retry_after=5)
    if not _STEPUP_LOCK.acquire(blocking=False):  # 同時只跑一份（第一次要產生演練金鑰，約 1–2 秒）
        raise Http(409, "已經有一份演練在跑，請稍候")
    _STEPUP_LAST[uid] = time.time()
    try:
        d = stepup.drill(STORE.snapshot())
    except ValueError as e:
        raise Http(400, str(e))
    finally:
        _STEPUP_LOCK.release()
    STORE.audit(req.user, "交易驗證攻擊演練", d["action"], f"{d['blocked']}／{d['attacks']} 種攻擊擋下" + ("，符合預期" if d["all_ok"] else "，有不符合預期的項目"))
    return d


PERM_RUN_ROLES = ("admin", "risk", "data", "manager")  # 稽核是唯讀角色：看得到結果，不能啟動（入口統一擋 POST）


@route("GET", "/api/perm")
def perm_get(req):
    """角色 × 功能的權限實測結果（最近一次）＋和版本庫「權限基準表」的比對。"""
    res = permmatrix.load(STORE)
    out = {"can_run": req.user.get("role") in PERM_RUN_ROLES, "running": permmatrix._LOCK.locked(), "baseline": bool(permmatrix.baseline())}
    if res:
        out.update(res=res, summary=permmatrix.summarize(res))
    return out


@route("POST", "/api/perm/run")
def perm_run(req):
    """另開子程序、全新記憶體資料庫，照這個環境目前的角色與變更政策，用每個角色真的呼叫每個入口一次（約 5 秒）。營運資料不動。"""
    if req.user.get("role") not in PERM_RUN_ROLES:
        raise governance.Forbidden(f"權限實測給系統管理員、風控法遵、數據團隊與主管執行，{req.user.get('role_name', '')}可以看結果")
    try:
        res = permmatrix.run(cfg=STORE.snapshot())
    except permmatrix.ProbeFailed as e:
        raise Http(503, str(e))
    except RuntimeError as e:  # 正在跑、剛跑過（冷卻中）
        raise Http(409, str(e))
    except subprocess.TimeoutExpired:
        raise Http(503, "權限實測逾時，請稍後再試")
    permmatrix.save(STORE, res)
    s = permmatrix.summarize(res)
    STORE.audit(req.user, "執行權限實測", f"{s['entries']} 個入口 × {len(res['roles'])} 個角色",
                "和權限基準表一致" if s["match"] else f"和權限基準表不一致 {len(s['diff'])} 處、無法判定 {len(s['errors'])} 次")
    return {"res": res, "summary": s, "can_run": True, "baseline": bool(permmatrix.baseline())}


def _perm_boot():
    try:
        res = permmatrix.run(cfg=STORE.snapshot(), force=True)
    except Exception as e:  # 實測失敗不影響服務；畫面會顯示上一次的結果
        sys.stderr.write(f"[權限實測] 啟動時沒有完成：{type(e).__name__}\n")
        return
    permmatrix.save(STORE, res)
    s = permmatrix.summarize(res)
    STORE.audit("system", "權限實測（啟動時自動）", f"{s['entries']} 個入口 × {len(res['roles'])} 個角色",
                "和權限基準表一致" if s["match"] else f"和權限基準表不一致 {len(s['diff'])} 處、無法判定 {len(s['errors'])} 次")


RETENTION_RUN_ROLES = ("admin", "risk")
RETENTION_DRILL_ROLES = ("admin", "data", "risk")  # 稽核是唯讀角色：入口統一擋 POST，看得到試算與上次執行


def _day(v):
    v = str(v or "").strip()
    if not v:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        raise Http(400, "日期要是 YYYY-MM-DD")
    try:
        datetime.strptime(v, "%Y-%m-%d")
    except ValueError:
        raise Http(400, "日期不存在")
    if not "2000-01-01" <= v <= "2100-12-31":
        raise Http(400, "日期要在 2000 到 2100 年之間")
    return v


@route("GET", "/api/retention")
def retention_get(req):
    """個資保存期限：每一項保存多久、到期怎麼處理、今天（或假設的那天）有幾筆到期、上次執行、保全名單人數。只數不動。"""
    cfg = STORE.snapshot()
    today = _day(req.query.get("today"))
    role = req.user.get("role")
    return {"rules": retention.preview(STORE, cfg, today), "today": today or datetime.now().strftime("%Y-%m-%d"), "status": retention.status(STORE, cfg),
            "policy": retention.policy(cfg), "not_here": [{"what": a, "how": b} for a, b in retention.NOT_HERE],
            "can_edit": role in ("admin", "data"), "can_run": role in RETENTION_RUN_ROLES and req.auth_mode != "demo",
            "can_drill": role in RETENTION_DRILL_ROLES, "demo": req.auth_mode == "demo", "hold": retention.hold(cfg) if role in RETENTION_DRILL_ROLES + ("auditor",) else []}


@route("POST", "/api/retention/drill")
def retention_drill(req):
    """演練：把資料庫複製到記憶體、假設今天是某一天跑一次，看處理了多少、花多久、成效數字有沒有變。營運資料不動。"""
    if req.user.get("role") not in RETENTION_DRILL_ROLES:
        raise governance.Forbidden(f"保存期限演練給系統管理員、數據團隊與風控法遵，{req.user.get('role_name', '')}沒有這個權限")
    today = _day(req.body.get("today")) or datetime.now().strftime("%Y-%m-%d")
    try:
        r = retention.drill(STORE, STORE.snapshot(), today)
    except ValueError as e:
        raise Http(400, str(e))
    if r is None:
        raise Http(409, "另一個人正在演練（每次要一份資料庫大小的記憶體），請稍後再按")
    STORE.audit(req.user, "保存期限演練（副本）", today, f"去識別化 {r['counts']['conv_content']:,}、刪除 {sum(v for k, v in r['counts'].items() if k != 'conv_content'):,}；{r['ms']:,} 毫秒；營運資料未變動")
    return r


@route("POST", "/api/retention/run")
def retention_run(req):
    """立即處理一次到期資料（平常由每天的排程做）。會刪資料、不可復原：只給系統管理員與風控法遵，示範模式不開放（任何人都能冒充）。"""
    if req.user.get("role") not in RETENTION_RUN_ROLES:
        raise governance.Forbidden(f"立即執行保存期限處理只給系統管理員與風控法遵，{req.user.get('role_name', '')}沒有這個權限")
    not_in_demo(req, "立即清除到期資料（會刪資料、不可復原；請用演練）")
    if req.body.get("confirm") != "清除到期資料":
        raise Http(400, "需要確認字串")
    r = retention.run(STORE, STORE.snapshot(), req.user)
    if r.get("busy"):
        raise Http(409, "另一台或另一個請求正在處理，請稍後再看結果")
    return r


@route("GET", "/api/dbbackup")
def dbbackup_get(req):
    """資料庫備份與還原：WAL、每日備份設定與上次結果、最近一次還原演練。不給檔案路徑以外的內容。"""
    st = dbbackup.status(STORE)
    return dict(st, can_drill=req.user.get("role") in RETENTION_DRILL_ROLES, mem=STORE.path == ":memory:", db_mb=round(sum(os.path.getsize(f) for f in (STORE.path, STORE.path + "-wal") if STORE.path != ":memory:" and os.path.isfile(f)) / 1048576, 1))


@route("POST", "/api/dbbackup/drill")
def dbbackup_drill(req):
    """立即備份並做還原演練：有設 FP_DB_BACKUP_DIR 就備份到那裡（算一份正式備份），沒有就備份到暫存資料夾、演練完刪掉。"""
    if req.user.get("role") not in RETENTION_DRILL_ROLES:
        raise governance.Forbidden(f"備份與還原演練給系統管理員、數據團隊與風控法遵，{req.user.get('role_name', '')}沒有這個權限")
    try:
        r = dbbackup.drill(STORE, __version__)
    except ValueError as e:
        raise Http(400, str(e))
    if r is None:
        raise Http(409, "另一個人正在演練，請稍後再按")
    v = r["verify"]
    STORE.audit(req.user, "資料庫備份與還原演練", r["file"], f"{r['size'] / 1048576:.1f} MB、備份 {r['backup_ms']:,} 毫秒、還原檢查 {v['rto_ms']:,} 毫秒；"
                + ("全部通過" if v["ok"] else "沒過：" + "、".join(s["what"] for s in v["steps"] if not s["ok"])) + f"；{r['where']}")
    if r["kept"]:
        STORE.x("INSERT OR REPLACE INTO sysmeta(k, v) VALUES('db_backup_last', ?)", (json.dumps({"at": r["at"], "ts": time.time(), "ok_ts": time.time(), "file": r["file"], "size": r["size"], "ms": r["backup_ms"], "ok": True}),))
    return r


@route("GET", "/api/capacity")
def capacity_get(req):
    """容量評估：最近一次實測、依假設推算到正式規模、搬到多台機器前要知道的事。"""
    last = capacity.LAST.get("curve")
    assume = {k: v for k, v in req.query.items() if k in capacity.ASSUME and v not in ("", None)}
    return {"last": last, "estimate": capacity.estimate(last["best"], assume) if last else None, "assume": dict(capacity.ASSUME, **{k: float(v) for k, v in assume.items()}),
            "names": capacity.ASSUME_NAMES, "state": capacity.statefulness(), "cores": os.cpu_count(), "http": httpbench.LAST.get("http"), "monitor": capacity.LAST.get("monitor"),
            "guard": {"backlog": Server.request_queue_size, "max_conn": Server.max_conn, "timeout_s": Handler.timeout, "json_depth": JSON_MAX_DEPTH},
            "limits": ratelimit.status(STORE.snapshot())}


@route("POST", "/api/capacity/http")
def capacity_http(req):
    """HTTP 實測：另開一個伺服器程序，真的建連線打 20／50／100 人，再用常見的占住連線手法打它（約 25 秒）。"""
    if req.user["role"] not in ("data", "admin", "manager"):
        raise governance.Forbidden(f"{req.user['role_name']}不能執行容量實測")
    try:
        h = httpbench.run()
    except RuntimeError as e:
        raise Http(409, str(e))
    passed = sum(1 for c in h["checks"] if c["ok"])
    STORE.audit(req.user, "執行 HTTP 實測", f"攻擊手法擋下 {passed}／{len(h['checks'])}",
                "；".join(f"{r['users']} 人：{r['rps']} 則／秒、P95 {r['p95_ms']} ms、錯誤 {r['error_rate_pct']}%" for r in h["rows"]))
    return {"http": h}


@route("POST", "/api/capacity/monitor")
def capacity_monitor(req):
    """監控查詢實測（審查 V9）：記憶體副本放大到一萬則對話，量「全部讀一遍」與「預先彙總」各花多久（約 2 秒）。"""
    if req.user["role"] not in ("data", "admin", "manager"):
        raise governance.Forbidden(f"{req.user['role_name']}不能執行容量實測")
    m = capacity.monitor(STORE.snapshot())
    STORE.audit(req.user, "執行監控查詢實測", f"{m['n']:,} 則對話", f"全部讀一遍 {m['full_ms']} ms、預先彙總 {m['summary_ms']} ms、看板輪詢 {m['poll_ms']} ms")
    return {"monitor": m}


@route("POST", "/api/capacity/run")
def capacity_run(req):
    if req.user["role"] not in ("data", "admin", "manager"):
        raise governance.Forbidden(f"{req.user['role_name']}不能執行容量實測")
    c = capacity.curve(STORE.snapshot(), seconds=float(req.body.get("seconds", 4)) if str(req.body.get("seconds", "")).replace(".", "").isdigit() else 4.0)
    STORE.audit(req.user, "執行容量實測", f"最高每秒 {c['best']['rps']} 則", "；".join(f"{r['users']} 人：{r['rps']} 則／秒、P95 {r['p95_ms']} ms" for r in c["rows"]))
    return {"last": c}


# ---------------------------------------------------------------- 核心系統介接（介面規格、合約測試、斷線演練）

CORE_CHECK = {}  # 最近一次合約測試（這個程序的記憶體）


@route("GET", "/api/connectors")
def connectors_get(req):
    """畫面「核心系統介接」：介面規格、目前接的是模擬資料還是 HTTP、各系統實測、最近一次合約測試、演練狀態。"""
    return {"systems": [{"id": k, "name": v["name"], "what": v["what"]} for k, v in connectors.SYSTEMS.items()],
            "ops": [dict({k: o.get(k) for k in ("id", "system", "kind", "method", "path", "title", "budget_ms", "used_by", "consent", "query")},
                         fields=[{"name": n, "type": f["type"], "required": f["required"], "desc": f["desc"]} for n, f in o["returns"]["fields"].items()])
                    for o in connectors.OPS],
            "errors": [{"code": c, "what": w, "then": t} for c, w, t in connectors.ERRORS],
            "status": connectors.status(), "last": CORE_CHECK.get("last"), "demo": accounts.mode(STORE) == "demo", "impact": outage.last(STORE)}


@route("GET", "/api/connectors/openapi.json")
def connectors_openapi(req):
    """下載給行內核心系統（或 API 閘道）團隊的介面規格。"""
    return Raw(json.dumps(connectors.openapi(), ensure_ascii=False, indent=2).encode("utf-8"), "application/json; charset=utf-8", "finpulse-core-api.json")


@route("POST", "/api/connectors/check")
def connectors_check(req):
    """對目前接的連接器跑合約測試（只測查詢，不寫入）。HTTP 版就是真的去打行內系統。"""
    if req.user["role"] not in ("data", "admin", "manager"):
        raise governance.Forbidden(f"{req.user['role_name']}不能執行合約測試")
    cfg = STORE.snapshot()
    b = connectors.bank(cfg, drill=False)
    # 測試客戶：接行內系統時用 FP_CORE_TEST_CIDS（行內測試環境的去識別化客戶，逗號分隔）；模擬資料用三位示範客戶＋一位模擬母體
    env_cids = [x.strip() for x in os.environ.get("FP_CORE_TEST_CIDS", "").split(",") if x.strip()]
    cids = env_cids or (sorted(cfg.get("mock_customers", {}))[:3] + [x for x in (population.norm("1"),) if x])
    biz = cfg["settings"]["business"]
    r = contract.run(b, cids, month=biz.get("last_month"), since=biz.get("recent_since"), repeat=5)
    r["connector"] = "HTTP（" + connectors.status()["url"] + "）" if b.remote else "模擬資料"
    r["self_check"] = not b.remote
    CORE_CHECK["last"] = r
    STORE.audit(req.user, "執行核心系統合約測試", r["connector"], f"通過 {r['passed']}／{r['total']}" + ("" if r["ok"] else "；未通過：" + "、".join(
        dict.fromkeys(x["title"] + x["check"].split("：")[-1] for x in r["rows"] if not x["ok"]))[:200]))
    return {"last": r}


SECALERT_TEST_ROLES = ("admin", "risk")


@route("POST", "/api/secalert/test")
def secalert_test(req):
    """送一則「測試」資安告警（確認 Webhook／郵件接得通，值班人員看得到）。不算進資安告警次數；寫稽核。"""
    if req.user.get("role") not in SECALERT_TEST_ROLES:
        raise governance.Forbidden(f"送測試告警限系統管理員與風控法遵，{req.user.get('role_name', '')}沒有這個權限")
    if not secalert.configured() and accounts.mode(STORE) != "demo":
        raise Http(400, "還沒設定推送去處（FP_ALERT_WEBHOOK 或 FP_ALERT_SMTP＋FP_ALERT_MAIL_TO）")
    if not _once(("secalert_test", req.user.get("id")), 10):
        raise Http(429, "10 秒內只能送一則測試告警")
    aid = secalert.raise_alert(STORE, req.user, "推送測試", "測試", "確認推送接得通", test=True,
                               summary="這是一則測試告警，用來確認 FinPulse 的資安告警送得到值班人員；不需要處理。")
    secalert.send_due(STORE, audit_id=aid)  # 只送這一則（不順手送別人排著的），每個去處最多等 5 秒
    return {"audit_id": aid, "push": secalert.status(STORE)}


@route("POST", "/api/connectors/impact")
def connectors_impact(req):
    """斷線影響範圍：每個行內系統單獨斷線時，代表性問題各會怎麼答（模擬資料、設定快照、不寫對話紀錄、不影響正在服務的客戶）。"""
    if req.user["role"] not in ("data", "admin", "manager"):
        raise governance.Forbidden(f"{req.user['role_name']}不能執行斷線影響範圍演練")
    try:
        r = outage.run(STORE)
    except RuntimeError:
        raise Http(409, "另一份影響範圍演練正在跑，請稍後再看結果")
    except LookupError as e:
        raise Http(400, str(e))
    STORE.audit(req.user, "斷線影響範圍演練", f"{len(r['summary'])} 個行內系統 × {len(r['rows'])} 題",
                "；".join(f"{s['name']}斷線：{s['still']}／{s['total']} 照常" for s in r["summary"]) + f"；引擎出錯 {r['errors']} 格")
    return {"impact": outage.last(STORE)}


@route("POST", "/api/connectors/drill")
def connectors_drill(req):
    """示範：讓某個行內系統「斷線」幾分鐘，看 Agent 怎麼回（只影響這個程序、時間到自動恢復）。"""
    demo_only("行內系統斷線演練")
    sysid, mode = str(req.body.get("system", "")), str(req.body.get("mode", ""))
    if sysid == "*" and not mode:  # 全部結束（示範腳本換段時呼叫；結束是安全的，任何角色都可以）
        had = list(connectors.drills())
        for k in had:
            connectors.drill(k, "")
        if had:
            STORE.audit(req.user, "行內系統斷線演練", "、".join(connectors.SYSTEMS[k]["name"] for k in had), "結束")
        return {"drills": connectors.drills()}
    if mode and req.user["role"] not in ("data", "admin", "manager"):  # 一開就影響整台伺服器的所有人
        raise governance.Forbidden(f"{req.user['role_name']}不能開始斷線演練")
    if sysid not in connectors.SYSTEMS:
        raise Http(400, "沒有這個系統")
    try:
        minutes = float(req.body.get("minutes", 3) or 3)
    except (TypeError, ValueError):
        raise Http(400, "minutes 要是數字（分鐘）")
    try:
        d = connectors.drill(sysid, mode, min(minutes, 10))
    except ValueError:
        raise Http(400, "演練方式只有 down（斷線）與 timeout（逾時）")
    STORE.audit(req.user, "行內系統斷線演練", connectors.SYSTEMS[sysid]["name"], {"down": "開始：斷線", "timeout": "開始：逾時"}.get(mode, "結束"))
    return {"drills": d}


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


@route("GET", "/api/graph-bench")
def graph_bench_last(req):
    return {"last": graph_bench.LAST.get("run"), "methods": graph_bench.METHODS}


@route("POST", "/api/graph-bench/run")
def graph_bench_run(req):
    """評分方式擂台：在模擬母體上藏卡、比較各方法猜不猜得回來。只讀、不改任何設定。"""
    rep = graph_bench.run(STORE.snapshot())
    STORE.audit(req.user, "執行評分方式擂台", f"{rep['tested']} 位客戶", rep["verdict"])
    return {"last": rep}


# ---------------------------------------------------------------- 個人化

@route("GET", "/api/customer/([A-Za-z0-9]+)")
def customer(req, cid):
    cfg = STORE.snapshot()
    fo = bool(req.user.get("front_only"))
    if fo and cid not in cfg.get("mock_customers", {}):
        raise Http(403, "試用帳號只能查看示範客戶")
    limit(req, "customer_view")
    bank = connectors.bank(cfg, drill=False)
    c = bank.customer(cid)
    _viewed(req, c["id"])
    _view_alert(req, c["id"])
    if fo:  # 試用同仁：只給對話體驗畫面要顯示的輪廓摘要，不給資產、額度、交易、帳單、推薦原因（審查 R14）
        prof, f = bank.profile(cid), reco.features(cfg, bank, cid)
        return {"limited": True, "profile": {k: prof.get(k) for k in ("name", "age", "tone", "consent", "interests")},
                "features": {"segment": f["segment"], "personas": f["personas"]},
                "cards": [{"id": k["id"], "name": k["name"], "frozen": k.get("frozen", False)} for k in bank.cards(cid)]}
    rec = reco.recommend(cfg, bank, cid, {}, ())
    f = rec["features"]
    camps = [{"id": k["id"], "name": k["name"], "registered": k["id"] in c.get("registered", [])}
             for k in cfg["campaigns"].values() if k["need_register"] and k["status"] == "已發布" and f["has"].get(k["card"])]
    return {"profile": bank.profile(cid), "features": f, "cards": bank.cards(cid), "tx": list(reversed(c["tx"])), "bill": c["bill"],
            "campaigns": camps, "reco": {"list": rec["list"], "excluded": [e for e in rec["excluded"] if not e.get("silent")]},
            "graph": {"affinity": graph.affinity(cfg, bank, cid, f)[:4], "scorer": graph.SCORER_NAME},
            "talk": talk.points(cfg, bank, cid, f),  # 行員助理「最近該聊什麼」（試用同仁的精簡輪廓不給）
            "app_talk": talk.app_view(talk.points(cfg, bank, cid, f, limit=talk.CUST_SHOW, app=True, muted=proactive.muted(STORE, cid),
                                                       skip_offer=rec["list"][0]["offer_id"] if rec["list"] else "", skip_text=rec["list"][0]["text"] if rec["list"] else "")),  # 同一位客戶在 App「為您整理」看到的（話題頁試看）
            "nudge_off": [dict(v, topic=k) for k, v in proactive.muted(STORE, cid).items()]}  # 客戶說過不要再提醒的類別（跨對話記住）


@route("POST", "/api/demo/customer/([A-Za-z0-9]+)")
def demo_customer(req, cid):
    """示範用：切換示意客戶的行銷同意、語氣偏好、活動登錄狀態。只影響模擬資料。"""
    demo_only("調整示意客戶")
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
    if req.user["role"] not in ("pm", "data", "manager"):  # 會吃這台機器的 CPU：給維護推薦規則與客群的人
        raise governance.Forbidden(f"{req.user['role_name']}不能重算推薦名單（信用卡部 PM、數據團隊、主管可以）")
    started = population.index_async(STORE, force=bool(req.body.get("force")))
    STORE.audit(req.user, "重新試算客戶名單", f"{population.N:,} 位模擬客戶")
    return {"ok": True, "started": started}


_VIEWS, _VIEWS_LOCK = {}, threading.Lock()


def _viewed(req, cid):
    """同仁查看單一客戶資料要留軌跡（誰、何時、看了誰）。同一人十分鐘內重看同一位只記一次，避免畫面重整洗版。"""
    if _once((req.user["id"], cid)):
        STORE.audit(req.user, "查看客戶資料", cid, "客戶 360")


@route("GET", "/api/customers")
def customers_search(req):
    q = req.query
    return population.search(STORE, q.get("q", ""), q.get("tier", ""), q.get("segment", ""), q.get("card", ""), q.get("offer", ""), q.get("band", ""), q.get("county", ""), q.get("limit", 30))


# ---------------------------------------------------------------- 品質與監控

# 用題庫評測模型：真的模型一題要好幾秒（模型規劃更久），整份題庫會超過一次請求的等待時間 → 改成背景工作，畫面輪詢進度
MODEL_EVAL = {"running": False, "done": 0, "total": 0, "result": None, "error": "", "started": "", "by": ""}
_MODEL_EVAL_LOCK = threading.Lock()


def _model_eval_job(user):
    try:
        r = evals.run(STORE, user=user, polish=True, progress=lambda d, t: MODEL_EVAL.update(done=d, total=t))
        MODEL_EVAL.update(result=r, error="")
    except Exception as e:  # 背景工作不能讓例外消失：寫進狀態，畫面看得到
        MODEL_EVAL.update(result=None, error=f"評測中斷（{type(e).__name__}：{str(e)[:120]}）")
    finally:
        MODEL_EVAL["running"] = False


@route("POST", "/api/evals/run")
def evals_run(req):
    if req.body.get("polish"):
        _need_data(req, "用題庫評測模型")
        if not llm.CONN.resolve(force=True):
            raise Http(400, "目前沒有連上任何模型，無法評測")
        if not req.body.get("background"):
            return evals.run(STORE, user=req.user, polish=True)
        with _MODEL_EVAL_LOCK:
            if MODEL_EVAL["running"]:
                raise Http(409, f"已經有一份模型評測在跑（{MODEL_EVAL['by']}，{MODEL_EVAL['done']}／{MODEL_EVAL['total']} 題），請等它跑完")
            MODEL_EVAL.update(running=True, done=0, total=len(STORE.snapshot().get("tests", {})), result=None, error="", started=now(), by=req.user["name"])
        threading.Thread(target=_model_eval_job, args=(req.user,), daemon=True).start()
        return _model_eval_state()
    return evals.run(STORE, user=req.user)


def _model_eval_state():
    return {k: MODEL_EVAL[k] for k in ("running", "done", "total", "result", "error", "started", "by")}


@route("GET", "/api/evals/model-job")
def evals_model_job(req):
    _need_data(req, "查看模型評測")
    return _model_eval_state()


# ---------------------------------------------------------------- 模型連線

def _need_data(req, what):
    if req.user["role"] != "data":
        raise governance.Forbidden(f"{req.user['role_name']}不能{what}（需要數據團隊）")


@route("GET", "/api/llm")
def llm_get(req):
    return dict(llm.CONN.public(probe=bool(req.query.get("probe"))), can_enter_key=req.secret_ok)


@route("GET", "/api/backup")
def backup_status(req):
    return backup.status(STORE)


@route("POST", "/api/backup/now")
def backup_now(req):
    if req.user["role"] not in ("admin", "data", "pm", "manager"):
        raise governance.Forbidden(f"{req.user['role_name']}不能執行備份")
    if not backup.config()["ok"]:
        raise Http(400, "這個環境沒有設定測試紀錄備份（FP_BACKUP_REPO、FP_BACKUP_TOKEN）")
    wrote = backup.save(STORE, reason="手動")
    STORE.audit(req.user, "備份測試紀錄", backup.config()["repo"], "已寫入" if wrote else ("沒有新資料" if not backup.STATE["last_error"] else backup.STATE["last_error"]))
    return dict(backup.status(STORE), wrote=wrote)


VOICE_MAX_AUDIO = 3 * 1024 * 1024  # 一句話的錄音上限（約 1–2 分鐘的壓縮音訊）


@route("POST", "/api/voice/stt")
def voice_stt(req):
    """語音轉文字：畫面錄下的一句話送到「模型」頁設定的同一個端點（例如公司 LiteLLM）轉成文字。錄音不存檔、不進紀錄。"""
    limit(req, "chat")
    st = voice.status(llm.CONN, GATE.hosted)
    if not st["stt"]:
        raise Http(400, "還沒有設定語音轉文字模型（管理平台 → 模型 → 語音）")
    import base64
    import binascii
    raw = str(req.body.get("audio") or "")
    if not raw or len(raw) > VOICE_MAX_AUDIO * 4 // 3 + 8:
        raise Http(400, "錄音是空的或太長，請再說一次")
    try:
        audio = base64.b64decode(raw, validate=True)
    except (ValueError, binascii.Error):
        raise Http(400, "錄音格式不正確")
    mime = str(req.body.get("mime") or "audio/webm")[:60]
    try:
        text = llm.CONN.speech().transcribe(audio, mime, st["stt_model"])
    except llm.LLMError as e:
        raise Http(502, f"語音辨識失敗：{e}")
    return {"text": text[:500], "engine": st["where"]["server"]}


@route("POST", "/api/voice/tts")
def voice_tts(req):
    """文字轉語音：用設定的語音模型唸回答（同一個端點）。只唸平台產生的口語版，長度有上限。"""
    limit(req, "chat")
    st = voice.status(llm.CONN, GATE.hosted)
    if not st["tts"]:
        raise Http(400, "還沒有設定文字轉語音模型")
    text = str(req.body.get("text") or "").strip()[:400]
    if not text:
        raise Http(400, "沒有要唸的內容")
    try:
        data, ctype = llm.CONN.speech().speak(text, st["tts_model"], st["tts_voice"])
    except llm.LLMError as e:
        raise Http(502, f"語音合成失敗：{e}")
    return Raw(data, ctype)


@route("PUT", "/api/llm")
def llm_put(req):
    _llm_admin(req)
    # PoC：模型連線是環境設定，通過存取密碼的人都能設定，稽核會記下是誰改的。行內正式環境由 AI 閘道統一管理金鑰。
    if req.body.get("api_key") and not req.secret_ok:
        raise governance.Forbidden("金鑰只能在執行伺服器的這台電腦上輸入，或在已設定存取密碼的 HTTPS 環境輸入")
    try:
        llm.CONN.update(req.body)
    except ValueError as e:
        raise governance.Invalid(str(e))
    STORE.audit(req.user, "更新模型連線", "模型連線", llm.CONN.summary() + ("；換了網址，原本的金鑰已清除" if llm.CONN.dropped_key else ""))
    vectors.sync_async(STORE)  # 有設定向量模型時，背景把索引補齊
    return dict(llm.CONN.public(probe=True), can_enter_key=req.secret_ok, dropped_key=llm.CONN.dropped_key)


def _llm_admin(req):
    """模型連線只有系統管理員或數據團隊能設定（示範模式例外：示範模式只在本機或部署時明確指定才會啟用）。"""
    if req.auth_mode != "demo" and req.user["role"] not in ("admin", "data"):
        raise governance.Forbidden(f"模型連線只有系統管理員或數據團隊能設定，{req.user['role_name']}沒有這個權限")


@route("POST", "/api/llm/models")
def llm_models(req):
    """用剛填的網址問端點有哪些模型。審查 R5：限有權限的角色、網址做出站檢查、已存金鑰只送往已存網址、
    不回顯對方原文、每次都寫稽核（只記主機，不記金鑰）。"""
    _llm_admin(req)
    if req.body.get("api_key") and not req.secret_ok:
        raise governance.Forbidden("金鑰只能在執行伺服器的這台電腦上輸入，或在已設定存取密碼的 HTTPS 環境輸入")
    host = urlparse(llm.clean_base(req.body.get("base_url") or llm.CONN.state["cloud"]["base_url"] or "")).netloc[:80] or "（未填）"
    try:
        ms = llm.CONN.list_models(req.body)
    except (ValueError, llm.LLMError) as e:
        STORE.audit(req.user, "查詢模型清單", host, "失敗：" + str(e)[:120])
        raise governance.Invalid(str(e))
    STORE.audit(req.user, "查詢模型清單", host, f"成功，{len(ms)} 個模型" + ("（新輸入的金鑰）" if req.body.get("api_key") else ""))
    return {"models": ms, "suggested": llm.pick_default(ms)}


@route("POST", "/api/llm/test")
def llm_test(req):
    cfg = STORE.snapshot()
    res = llm.self_test(llm.CONN, cfg["settings"]["model_routes"].get("temperature", 0.2), reco.banned_words(cfg))
    STORE.audit(req.user, "測試模型連線", res.get("model", ""), "成功" if res.get("ok") else res.get("error", ""))
    return res


# ---------------------------------------------------------------- 上場前檢查（填好模型後一鍵確認能不能上場）

PREFLIGHT = {"running": False, "done": 0, "total": 0, "step": "", "result": None, "error": "", "started": "", "by": "", "cancel": False}
_PREFLIGHT_LOCK = threading.Lock()


def _preflight_job(user):
    try:
        r = preflight.run(STORE, llm.CONN, progress=lambda d, t, w: PREFLIGHT.update(done=d, total=t, step=w), cancel=lambda: PREFLIGHT["cancel"])
        PREFLIGHT.update(result=r, error="")
        STORE.x("INSERT INTO events(at,conv_id,type,data) VALUES(?,?,?,?)", (now(), None, "preflight", json.dumps(r, ensure_ascii=False)))
        STORE.audit(user, "上場前檢查", (r.get("model") or {}).get("model", "") or "（未連線）", r["headline"])
    except Exception as e:  # 背景工作的例外要看得到
        PREFLIGHT.update(result=None, error=f"檢查中斷（{type(e).__name__}：{str(e)[:120]}）")
    finally:
        PREFLIGHT["running"] = False


def _preflight_state():
    st = {k: PREFLIGHT[k] for k in ("running", "done", "total", "step", "result", "error", "started", "by")}
    if not st["result"] and not st["running"]:  # 伺服器重啟後：拿最近一次的結果
        row = STORE.q("SELECT data FROM events WHERE type='preflight' ORDER BY id DESC LIMIT 1")
        st["result"] = json.loads(row[0]["data"]) if row else None
    return st


@route("POST", "/api/llm/preflight")
def llm_preflight(req):
    _llm_admin(req)
    if not llm.CONN.resolve(force=True):
        raise Http(400, "目前沒有連上任何模型：請先填好網址與金鑰（或啟動地端模型）再檢查")
    with _PREFLIGHT_LOCK:
        if PREFLIGHT["running"]:
            raise Http(409, f"已經有一份上場前檢查在跑（{PREFLIGHT['by']}，{PREFLIGHT['done']}／{PREFLIGHT['total']}），請等它跑完")
        PREFLIGHT.update(running=True, done=0, total=0, step="準備中", result=None, error="", started=now(), by=req.user["name"], cancel=False)
    threading.Thread(target=_preflight_job, args=(req.user,), daemon=True).start()
    return _preflight_state()


@route("GET", "/api/llm/preflight")
def llm_preflight_state(req):
    _llm_admin(req)  # 結果含模型名稱與抽樣回答：和模型連線同樣只給系統管理員或數據團隊
    return _preflight_state()


@route("POST", "/api/llm/preflight/cancel")
def llm_preflight_cancel(req):
    _llm_admin(req)
    if PREFLIGHT["running"]:
        PREFLIGHT["cancel"] = True
        STORE.audit(req.user, "停止上場前檢查", PREFLIGHT["by"], f"已完成 {PREFLIGHT['done']}／{PREFLIGHT['total']}")
    return _preflight_state()


@route("GET", "/api/evals/last")
def evals_last(req):
    last = evals.last(STORE)
    return {"last": last, "dims": evals.dims(last["rows"]) if last else [], "settings": evals.settings(STORE.snapshot()), "judge": evals.last_judge(STORE)}


@route("GET", "/api/redteam")
def redteam_last(req):
    return {"last": redteam.last(STORE), "cats": redteam.CATS, "size": len(redteam.ATTACKS) + len(redteam.INDIRECT)}


@route("POST", "/api/redteam/run")
def redteam_run(req):
    if req.user["role"] not in ("data", "risk", "manager", "admin"):
        raise governance.Forbidden(f"{req.user['role_name']}不能執行紅隊測試")
    rep = redteam.run(STORE.snapshot())
    redteam.save(STORE, rep, req.user)
    return {"last": rep}


@route("GET", "/api/redteam/report")
def redteam_report(req):
    rep = redteam.last(STORE)
    if not rep:
        raise ValueError("還沒執行過紅隊測試")
    return Raw(redteam.markdown(rep).encode("utf-8"), "text/markdown; charset=utf-8", f"finpulse_redteam_{rep['at'][:10]}.md")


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


@route("GET", "/api/nudges")
def nudges_inbox(req):
    """App 的通知匣：這位客戶收到的主動提醒（最新在前）。"""
    cid = str(req.query.get("customer", ""))[:20]
    _front_customer(req, cid)
    return {"items": proactive.inbox(STORE, cid), "muted": [dict(v, topic=k) for k, v in proactive.muted(STORE, cid).items()]}


@route("POST", "/api/nudges/(\\d+)/open")
def nudges_open(req, nid):
    _front_customer(req, req.body.get("customer"))
    r = proactive.open_(STORE, int(nid), req.body.get("customer"))
    if not r:
        raise Http(404, "找不到這則提醒")
    STORE.x("INSERT INTO events(at,conv_id,type,data) VALUES(?,?,?,?)", (now(), None, "nudge_open", json.dumps({"nudge": r["id"], "rule": r["rule_id"]}, ensure_ascii=False)))
    return {"nudge": {k: r[k] for k in ("id", "rule_id", "text", "ask", "cta", "status")}}


@route("POST", "/api/act")
def act(req):
    """代客戶辦理（寫入類）。confirm=false 時回確認文字與一次性同意代碼（token）；客戶按同意後送 confirm=true＋token 才執行。
    代碼綁客戶、動作、通路、對話與顯示確認的人，幾分鐘內有效、只能用一次；沒有代碼一律不辦。"""
    limit(req, "act")
    b = req.body
    cfg = STORE.snapshot()
    cid, name, chan = str(b.get("customer", "")), str(b.get("action", "")), _channel(req, b.get("channel"))
    _front_customer(req, cid)
    try:
        if not b.get("confirm"):
            return actions.ask(STORE, cfg, req.user, cid, name, channel=chan, conv_id=b.get("conv_id"))
        return actions.perform(STORE, cfg, req.user, cid, name, channel=chan, conv_id=b.get("conv_id"), token=str(b.get("token") or ""), step_up=b.get("step_up"))
    except actions.StepUpNeeded as e:
        raise Http(503 if e.code == "step_up_busy" else 403, str(e), extra={"consent_void": True} if e.void else None)
    except actions.ActionError as e:
        raise Http(400, str(e))


@route("POST", "/api/act/stepup-demo")
def act_stepup_demo(req):
    """示範：模擬客戶在手機上用指紋確認這一筆（平台用示範金鑰代簽）。設了正式的身分驗證後一律不能用。"""
    if prod_env() or not stepup.can_demo_sign():
        raise Http(404, "正式的交易驗證由 App 與行內身分系統完成，平台不能代簽")
    cid, txn = str(req.body.get("customer", "")), str(req.body.get("txn_digest", ""))[:64]
    _front_customer(req, cid)
    r = actions.demo_txn(STORE, req.user, cid, txn)  # 只替自己剛發起、還沒用掉的那一筆簽，不替任意內容簽
    if not r:
        raise Http(400, "找不到要驗證的這一筆（可能已過期或已辦理），請重新按一次按鈕")
    STORE.audit(req.user, "模擬交易驗證（示範）", f"{cid}：{r['action']}", "示範金鑰代簽「手機指紋確認」；正式環境由 App 與行內身分系統完成")
    return {"step_up": stepup.demo_sign(cid, txn), "simulated": True}


@route("POST", "/api/nudge-sim")
def nudges_simulate(req):
    """示範：替客戶產生一個事件（刷機票、帳單出帳…），看主動提醒規則怎麼判斷。正式環境由行內事件流觸發。"""
    demo_only("模擬事件")
    b = req.body
    cid, kind = str(b.get("customer") or ""), str(b.get("event") or "")
    if kind not in proactive.EVENTS:
        raise Http(400, "事件種類只能是：" + "、".join(proactive.EVENTS))
    cfg = STORE.snapshot()
    if cid not in cfg["mock_customers"]:
        raise Http(400, "模擬事件只開放三位示範客戶")
    e = proactive.sample_event(cfg, cid, kind, hour=max(0, min(23, int(b.get("hour", 10)))))
    return proactive.fire(STORE, cfg, cid, e)


@route("POST", "/api/nudge-reset")
def nudges_reset(req):
    demo_only("清除示範提醒紀錄")
    cid = str(req.body.get("customer") or "")
    if cid not in STORE.snapshot()["mock_customers"]:
        raise Http(400, "只能清除示範客戶的提醒紀錄")
    n = STORE.q("SELECT COUNT(*) n FROM nudges_sent WHERE customer_id=? AND simulated=1", (cid,))[0]["n"]
    STORE.x("DELETE FROM nudges_sent WHERE customer_id=? AND simulated=1", (cid,))  # 只清模擬事件產生的紀錄，讓示範可以重來
    STORE.x("DELETE FROM cust_prefs WHERE customer_id=? AND key LIKE 'mute:%'", (cid,))  # 示範客戶說過的「不要再提醒」也清掉，示範才能重來
    STORE.audit(req.user, "清除示範提醒紀錄", cid, f"{n} 則")
    return {"cleared": n}


@route("GET", "/api/rollouts")
def rollouts_list(req):
    return rollout.overview(STORE, STORE.snapshot())


@route("POST", "/api/rollouts/preview")
def rollouts_preview(req):
    """情境回覆的新說法先試答：示範客戶用範例問法各問一次，原版與新版並排（設定副本，不寫對話紀錄、不改設定）。"""
    _editor(req, "rollouts")
    cfg = STORE.snapshot()
    b = req.body
    if b.get("coll") != "skills" or b.get("target") not in (cfg.get("skills") or {}) or not isinstance(b.get("patch"), dict):
        raise Http(400, "只有情境回覆可以試答：請選一則情境回覆並填新說法")
    r = {"id": "preview", "name": "試答", "coll": "skills", "target": b["target"], "patch": b["patch"], "percent": 10, "status": "灰度中"}
    bad = rollout.check(dict(cfg, rollouts={}), r)
    if bad:
        raise Http(400, bad)
    return rollout.preview(STORE, cfg, r)


@route("POST", "/api/rollouts/([A-Za-z0-9_\\-]+)/simulate")
def rollouts_simulate(req, rid):
    """示範：模擬一批會看到這則內容的客戶來訪，讓灰度的比較有數字可看。兩組點擊機率相同，資料標為模擬。"""
    demo_only("模擬分批上線流量")
    cfg = STORE.snapshot()
    r = (cfg.get("rollouts") or {}).get(rid)
    if not r or r.get("status") != "灰度中":
        raise Http(400, "只有試用中的項目可以模擬流量")
    out = rollout.simulate(STORE, cfg, r, n=max(50, min(5000, int(req.body.get("n", 3000)))), lift=max(-5.0, min(20.0 if r.get("coll") == "skills" else 10.0, float(req.body.get("lift", 0)))))  # 情境回覆的 lift＝沒解決的客戶少幾個百分點
    STORE.audit(req.user, "模擬分批上線流量", r["name"] + (f"（假設新版{'沒解決的客戶少' if r.get('coll') == 'skills' else '點擊機率高'} {out['lift']} 個百分點）" if out["lift"] else ""), f"{out['visitors']} 位客戶來訪、{out['chats']} 則對話")
    out["stopped"] = rollout.guard(STORE)
    return out


@route("GET", "/api/nudge-stats")
def nudges_stats(req):
    return proactive.stats(STORE, STORE.snapshot())


@route("GET", "/api/shadow")
def shadow_view(req):
    """影子試跑：某個 Agent 在真實問題上的試答，和現行回答並排（含客戶原話，最多 20 則、同一人十分鐘一筆查看紀錄）。"""
    aid = str(req.query.get("agent") or "")
    if aid not in STORE.snapshot().get("agents", {}):
        raise Http(404, "找不到這個 Agent")
    res = shadow.summary(STORE, aid, limit=20)
    if res["recent"] and _once(("shadow", req.user.get("id"), aid)):
        STORE.audit(req.user, "查看影子試跑並排", aid, f"最近 {len(res['recent'])} 則（含客戶問題與兩邊回答）")
    for r in res["recent"]:
        r["verdict_name"] = shadow.VERDICTS.get(r.get("verdict") or "", "")
    return dict(res, verdict_names=shadow.VERDICTS)


@route("POST", "/api/shadow/(\\d+)/verdict")
def shadow_verdict(req, rid):
    """逐則評比影子版本：影子較好／差不多／現行較好（只記評比與評比人，不改設定）。"""
    try:
        shadow.verdict(STORE, int(rid), str(req.body.get("verdict") or ""), req.user.get("name") or req.user.get("id") or "")
    except KeyError:
        raise Http(404, "找不到這一則")
    except ValueError as e:
        raise Http(400, str(e))
    return {"ok": True}


@route("GET", "/api/charter")
def charter_view(req):
    """每個 Agent 的需求與驗收卡＋上線簽核（上架前）或回滾監看（上架後）：需求由人寫、權限與證據由設定和紀錄即時算（fp/charter.py）。
    只有題目與彙總數字，不含客戶原話。"""
    aid = str(req.query.get("agent") or "")
    cfg = STORE.snapshot()
    if aid not in cfg.get("agents", {}):
        raise Http(404, "找不到這個 Agent")
    return charter.view(STORE, cfg, aid)


@route("GET", "/api/talk-stats")
def talk_stats(req):
    """「為您整理」各則在客戶 App 被看到、被點的次數，行員按「已聊過」的次數（行員話題頁的成效欄）；
    訊號清單與門檻也由這裡帶出，畫面不另寫一份。"""
    return {"by_rule": talk.stats(STORE), "signals": talk.SIGNALS, "fields": talk.FIELDS,
            "th": [{"key": k, "label": lab, "default": d} for k, (d, lab) in talk.TH.items()]}


@route("GET", "/api/live")
def live_get(req):
    cfg = STORE.snapshot()
    q = req.query
    if q.get("focus"):
        f = live.focus(STORE, cfg, int(q["focus"]))
        if not f:
            raise Http(404, "找不到這則對話")
        latest = {r["id"] for r in STORE.q("SELECT id FROM conversations ORDER BY id DESC LIMIT ?", (LIVE_FRESH,))}
        if q.get("pin") or f["id"] not in latest:  # 看板自動跟著最新幾則是輪播，不算查看；其餘一律算（由伺服器判斷，不靠呼叫端說，獨立審查）
            _conv_viewed(req, {"id": f["id"], "customer_id": f.get("customer")}, "即時看板")
        return {"focus": f}
    res = live.board(STORE, cfg, since=int(q.get("since") or 0), poc=(cfg.get("settings", {}).get("poc") or {}).get("targets"))
    res["drip"] = DRIP["left"]
    return res


DRIP = {"left": 0, "gen": 0}  # 逐則播放模擬流量：剩幾則；gen 用來讓舊的播放執行緒自己停下來
_DRIP_LOCK = threading.Lock()  # 停止與播放執行緒同時寫「剩幾則」：停止之後不能被正在跑的那一則寫回去


def _drip(gen, n, every, seed):
    for i in range(n):
        if DRIP["gen"] != gen:
            return
        try:
            metrics.simulate(STORE, 1, seed=seed + i)
        except Exception as e:  # 示範功能出錯不影響主服務
            sys.stderr.write(f"模擬流量失敗：{e}\n")
            break
        with _DRIP_LOCK:
            if DRIP["gen"] != gen:  # 剛才這一則跑的時候被停掉了
                return
            DRIP["left"] = n - i - 1
        time.sleep(every)
    with _DRIP_LOCK:
        done = DRIP["gen"] == gen
        if done:
            DRIP["left"] = 0
    if done:
        if AUTOLEARN:
            learn.run_async(STORE)


@route("POST", "/api/simulate")
def simulate(req):
    demo_only("產生模擬流量")
    n = max(1, min(300, int(req.body.get("n", 60))))
    seed = int(req.body.get("seed", 7))
    if req.body.get("drip"):  # 看板用：每隔幾秒進來一則，看得出每一則經過哪裡
        with _DRIP_LOCK:
            DRIP["gen"] += 1
            DRIP["left"] = 0 if req.body.get("stop") else n
        if req.body.get("stop"):
            return {"made": 0, "drip": 0}
        threading.Thread(target=_drip, args=(DRIP["gen"], n, max(0.5, min(10.0, float(req.body.get("every", 4)))), seed), daemon=True).start()
        STORE.audit(req.user, "產生模擬流量", f"逐則播放 {n} 則")
        return {"made": 0, "drip": n}
    made = metrics.simulate(STORE, n, seed=seed)
    if AUTOLEARN:
        learn.run_async(STORE)
    STORE.audit(req.user, "產生模擬流量", f"{made} 則")
    return {"made": made}


@route("POST", "/api/reset")
def reset(req):
    demo_only("重置示範資料")
    if req.body.get("confirm") != "RESET":
        raise Http(400, "需要確認字串")
    with _DRIP_LOCK:
        DRIP["gen"] += 1  # 重置時停掉正在播放的模擬流量
        DRIP["left"] = 0
    STORE.reset(seed.CONFIG)
    _VIEWS.clear()
    STORE.audit(req.user, "重置示範資料", "載入初始設定，清空營運資料")
    population.index_async(STORE)
    return {"ok": True}


# ---------------------------------------------------------------- HTTP

class BadBody(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code, self.msg = code, msg


JSON_MAX_DEPTH = 32  # 巢狀超過這層就拒絕（正常的請求不會超過 6 層）
_JSON_STR = re.compile(rb'"(?:[^"\\]|\\.)*"')
_JSON_BRACKET = re.compile(rb"[\[\]{}]")


def json_depth_ok(raw, limit=JSON_MAX_DEPTH):
    """不用遞迴算 JSON 最深幾層：先把字串拿掉，再數括號。避免深層巢狀讓解析器爆掉、連線直接中斷（審查 R7）。"""
    depth = 0
    for m in _JSON_BRACKET.finditer(_JSON_STR.sub(b'""', raw)):
        depth += 1 if m.group(0) in b"[{" else -1
        if depth > limit:
            return False
    return True



_SSO_SEEN = {}


_QUIET_SEEN = {}


def _quiet_once(key, seconds):
    """同一件事在 seconds 秒內只回一次 True（用來避免同一來源一直洗稽核）。"""
    t = time.time()
    if t - _QUIET_SEEN.get(key, 0) < seconds:
        return False
    if len(_QUIET_SEEN) > 5000:
        _QUIET_SEEN.clear()
    _QUIET_SEEN[key] = t
    return True


def prod_env():
    """部署成正式環境（FP_ENV=prod）：關掉只為示範或開發方便的入口，例如下載整包原始碼；啟動檢查不合格就不啟動。"""
    return readiness.prod_env()


def _client_hdr(headers):
    """代理帶來的來源位址（只在連線來自信任的閘道時呼叫）。"""
    names = [h.strip() for h in os.environ.get("FP_CLIENT_IP_HEADER", "").split(",") if h.strip()] or (["CF-Connecting-IP", "True-Client-IP"] if os.environ.get("RENDER") else [])
    for h in names:
        v = (headers.get(h) or "").strip()
        if v:
            return v[:64]
    fwd = [p.strip() for p in headers.get("X-Forwarded-For", "").split(",") if p.strip()]
    if not fwd:
        return ""
    try:
        n = max(1, int(os.environ.get("FP_TRUSTED_PROXIES", "1")))
    except ValueError:
        n = 1
    return fwd[-n] if len(fwd) >= n else fwd[0]


def _trusted_peer(peer):
    """連線是不是來自信任的閘道（FP_TRUSTED_PROXY_CIDRS）。沒設、格式不對都算不信任。"""
    nets = readiness.cidrs(os.environ.get("FP_TRUSTED_PROXY_CIDRS", ""))
    if not nets or not (os.environ.get("FP_CLIENT_IP_HEADER") or os.environ.get("FP_TRUSTED_PROXIES")):
        return False
    try:
        ip = ipaddress.ip_address(peer)
    except ValueError:
        return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return any(ip.version == n.version and ip in n for n in nets)


RID_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{7,63}$")
_KNOWN = {}


def _known_segs():
    """存取紀錄可以原樣寫出的路徑段：程式裡寫死的路徑（API、/v1、頁面）與網頁檔名。其他一律當成編號遮掉（獨立審查：靠「有沒有數字」猜會漏）。"""
    if not _KNOWN:
        segs = {"v1", "api", "embed", "healthz", "readyz", "download", ".well-known"}
        with open(os.path.abspath(__file__), encoding="utf-8") as f:
            for lit in re.findall(r'"(/[^"\s]*)"', f.read()):
                segs.update(x for x in lit.split("/") if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_\-.]*", x))
        for _, ds, fs in os.walk(WEB):
            segs.update(ds)
            segs.update(fs)
        _KNOWN["segs"] = segs
    return _KNOWN["segs"]


def access_log_mode():
    v = (os.environ.get("FP_ACCESS_LOG") or "").strip().lower()
    if v in ("", "0", "off", "false"):
        return ""
    return "text" if v == "text" else "json"


def _log_path(path):
    """存取紀錄用的路徑：含數字的編號類路徑段換成 :id（客戶代號、對話編號、代碼不進日誌）。"""
    known = _known_segs()
    return "/".join(seg if not seg or seg in known else ":id" for seg in (path or "/")[:200].split("/"))


def _ready():
    """就緒檢查（/readyz）：資料庫讀得到、設定載入了、不是正在關機。只回狀態，不回版本、模型、路徑。
    行內系統斷路中算「部分降級」仍然就緒（不需要那個系統的問題照常回答），不讓負載平衡器把整台拿掉。"""
    out, ok = {}, True
    try:
        t0 = time.time()
        STORE.q("SELECT 1")
        out["database"] = "ok" if time.time() - t0 < 2 else "slow"
    except Exception:  # noqa: BLE001
        out["database"], ok = "error", False
    try:
        out["config"] = "ok" if STORE.snapshot().get("agents") else "empty"
        ok = ok and out["config"] == "ok"
    except Exception:  # noqa: BLE001
        out["config"], ok = "error", False
    br = connectors.BREAKER.view()
    out["core_systems"] = "degraded" if br else "ok"
    if DRAIN["on"]:
        out["shutdown"], ok = "draining", False
    return ok, out


def _sso_denied(val, why):
    """單一登入被拒寫稽核（同一個標頭值 10 分鐘內只記一次，避免每個請求都洗稽核）。"""
    t = time.time()
    key = (val or "")[:256]
    if t - _SSO_SEEN.get(key, 0) < 600:
        return
    if len(_SSO_SEEN) > 5000:
        _SSO_SEEN.clear()
    _SSO_SEEN[key] = t
    STORE.audit("system", "單一登入被拒", key[:80], why)


_ASSETS = {}  # 靜態檔快取：路徑 → (修改時間, 原檔, 壓縮檔, ETag)；檔案改了（換版）就重算


def _asset(full, text):
    import gzip
    import hashlib
    mt = os.path.getmtime(full)
    hit = _ASSETS.get(full)
    if hit and hit[0] == mt:
        return hit[1:]
    with open(full, "rb") as f:
        raw = f.read()
    gz = gzip.compress(raw, 6) if text and len(raw) > 1024 else None
    etag = '"' + hashlib.sha256(raw).hexdigest()[:20] + '"'
    _ASSETS[full] = (mt, raw, gz, etag)
    return raw, gz, etag


class Handler(BaseHTTPRequestHandler):
    server_version = "FinPulse"
    sys_version = ""  # 回應標頭 Server 不帶 Python 版本（審查可考慮項）

    def version_string(self):
        return self.server_version
    # 連線逾時：宣告了內容長度卻不送完、送一半就停的連線，逾時就關掉，不會一直占住處理緒（審查 R7）
    timeout = float(os.environ.get("FP_SOCKET_TIMEOUT", "20") or 20)
    # 整個請求（標頭＋內容）要在這個時間內送完；只看每次讀取的逾時擋不住「每幾秒送一行標頭」的慢速攻擊（獨立審查）
    deadline = float(os.environ.get("FP_REQUEST_DEADLINE", "30") or 30)

    def setup(self):
        super().setup()
        self._watch = threading.Timer(self.deadline, self._cut)
        self._watch.daemon = True
        self._watch.start()

    def _cut(self):
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _received(self):
        """請求已經讀完：取消總時限（之後的處理，例如等模型回覆，不受這個限制）。"""
        w = getattr(self, "_watch", None)
        if w:
            w.cancel()

    def finish(self):
        self._received()
        super().finish()

    def _read_body(self, limit):
        """讀請求內容並解析成 JSON。內容長度不是正整數、太大、沒送完、巢狀太深、不是合法 JSON 都丟 BadBody。"""
        try:
            return self._read_body_inner(limit)
        finally:
            self._received()

    def _read_body_inner(self, limit):
        lens = self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding"):  # 不支援分段傳送；同時帶兩種長度宣告是請求走私的典型手法，一律拒絕
            raise BadBody(400 if lens else 411, "不支援分段傳送（Transfer-Encoding），請附上內容長度")
        if len(lens) > 1:
            raise BadBody(400, "內容長度（Content-Length）重複")
        raw_len = (lens[0] if lens else "").strip()
        if not raw_len:
            return {}
        if not raw_len.isdigit():
            raise BadBody(400, "內容長度（Content-Length）不是正整數")
        n = int(raw_len)
        if n > limit:
            raise BadBody(413, "內容太大")
        if n == 0:
            return {}
        data = self.rfile.read(n)  # 對方不送完會在連線逾時後中斷
        if len(data) < n:
            raise BadBody(400, "請求內容沒有送完")
        if not json_depth_ok(data):
            raise BadBody(400, f"請求內容巢狀超過 {JSON_MAX_DEPTH} 層")
        try:
            return json.loads(data.decode("utf-8")) if data.strip() else {}
        except (ValueError, RecursionError):
            raise BadBody(400, "請求內容不是合法的 JSON")

    def log_message(self, fmt, *args):
        """http.server 自己的錯誤訊息（例如請求格式錯）：有開存取紀錄才印。一般存取紀錄走 log_request。"""
        if access_log_mode() == "text":
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def log_request(self, code="-", size="-"):
        """存取紀錄（審查 S5／V12）：FP_ACCESS_LOG=json 時一行一筆 JSON，送行內日誌平台。
        只記方法、路徑（網址參數不記；編號類路徑段換成 :id，不留客戶代號）、狀態、耗時、來源、請求代號、登入的員工代號。
        不記請求與回應內容、Cookie、金鑰、權杖。"""
        path = urlparse(getattr(self, "path", "") or "").path
        observe.count_http(path, code)  # /metrics 的請求數與 5xx 比例（只記介面類別與狀態類別）
        m = access_log_mode()
        if not m:
            return
        if m == "text":
            sys.stderr.write("%s - %s %s %s\n" % (self._client() if hasattr(self, "headers") and self.headers else self.address_string(), getattr(self, "command", "-"), _log_path(path), code))
            return
        u = getattr(self, "user", None) or {}
        t = time.time()
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + ".%03dZ" % int(t % 1 * 1000), "rid": getattr(self, "rid", ""), "method": str(getattr(self, "command", None) or "-")[:16],
               "path": _log_path(path), "status": int(code) if str(code).isdigit() else code,
               "ms": round((time.time() - getattr(self, "t0", time.time())) * 1000, 1),
               "ip": self._client() if getattr(self, "headers", None) else self.client_address[0]}
        if u.get("id"):
            rec["user"] = u["id"]
        tp = getattr(self, "trace_id", "")
        if tp:
            rec["trace_id"] = tp
        try:
            sys.stderr.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except (OSError, ValueError):
            pass

    def send_error(self, code, message=None, explain=None):
        """http.server 內建的錯誤頁（不支援的方法、請求格式錯、網址太長）改成和其他回應一樣：JSON＋安全標頭，不露版本。"""
        self.close_connection = True
        msg = {400: "請求格式不對", 404: "找不到", 408: "請求逾時", 414: "網址太長", 431: "標頭太大", 501: "不支援的方法", 505: "不支援的 HTTP 版本"}.get(code, "請求無法處理")
        try:
            if not getattr(self, "headers", None):
                self.headers = {}
            if not getattr(self, "rid", ""):
                self.rid = uuid.uuid4().hex[:16]
            self._send(code, {"error": msg}, headers=(("Connection", "close"),))
        except Exception:  # noqa: BLE001 連線已斷：不再處理
            pass

    def _send(self, code, payload, ctype="application/json; charset=utf-8", headers=(), cache="no-store"):
        data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("X-Content-Type-Options", "nosniff")
        frame = getattr(self, "frameable", False)
        self.send_header("X-Frame-Options", "SAMEORIGIN" if frame else "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        # 只載入本站的程式與樣式、不准被別的網站內嵌。程式不允許內嵌（審查 R10）：畫面按鈕走 app.js 的事件委派，
        # 設定裡就算藏了 <img onerror=…> 也不會執行；唯一例外是登入頁那一段固定程式，以雜湊列入白名單。
        self.send_header("Content-Security-Policy", CSP.replace("frame-ancestors 'none'", "frame-ancestors 'self'") if frame else CSP)
        self.send_header("Permissions-Policy", "camera=(), microphone=(self), geolocation=()")  # 語音對話要用麥克風（只限本站）
        if self.headers.get("X-Forwarded-Proto", "") == "https":
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        rid = getattr(self, "rid", "")
        if rid:
            self.send_header("X-Request-Id", rid)  # 客戶或 App 回報問題時給這個代號，存取紀錄與錯誤紀錄對得上
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        if getattr(self, "command", "") != "HEAD":
            self.wfile.write(data)

    def _html(self, code, page, headers=()):
        self._send(code, page.encode("utf-8"), "text/html; charset=utf-8", headers)

    def _client(self):
        """來源位址（限流、登入鎖定、稽核用）。本機直接連線就用連線位址。
        雲端示範站在代理後面（2026-12-01 審查：X-Forwarded-For 最左邊是用戶端自己可以亂填的，換一個就能繞過限流與鎖定）：
        1. 有設 FP_CLIENT_IP_HEADER 就用那個標頭（由最外層代理覆寫、用戶端改不了的，例如 CF-Connecting-IP）；
           Render 前面是 Cloudflare，沒設時預設用 CF-Connecting-IP／True-Client-IP。
        2. 否則從 X-Forwarded-For 右邊數「信任的代理層數」（FP_TRUSTED_PROXIES，預設 1）那一段——代理親眼看到的位址。
        正式環境由行內閘道帶可信任的來源標頭，部署時設定這兩個環境變數，再加 FP_TRUSTED_PROXY_CIDRS（閘道的位址或網段）：
        只有從閘道來的連線才採用標頭，直接連進來的一律用連線位址（獨立審查 M1：否則任何人都能換標頭繞過限流、竄改稽核來源）。
        標頭的值一定要是合法 IP，不是就用連線位址。"""
        peer = self.client_address[0]
        if not GATE.hosted and not _trusted_peer(peer):
            return peer  # 公司電腦版直接連線，或連線不是來自信任的閘道
        ip = _client_hdr(self.headers)
        try:
            return str(ipaddress.ip_address(ip.strip("[]"))) if ip else peer
        except ValueError:
            return peer

    def _cookie(self, name=auth.COOKIE):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return ""

    def _identify(self, method, path):
        """依登入方式確認身分，設定 self.user／auth_mode／must_change。沒登入時 user 是 None。"""
        cfg = STORE.snapshot()
        self.auth_mode, self.must_change, self.user = accounts.mode(STORE), False, None
        self.unknown_user = False
        if self.auth_mode == "demo":
            uid = self.headers.get("X-User", "")
            if uid and uid not in cfg["users"]:
                self.unknown_user = True  # 不認得的代號一律拒絕，不再當成第一位使用者（審查 R6）
            else:
                self.user = governance.user_of(STORE, uid)
        elif self.auth_mode == "accounts":
            s = accounts.session(STORE, cfg, self._cookie(accounts.COOKIE), touch=not (method == "GET" and path in QUIET))
            if s:
                self.user, self.must_change = governance.user_of(STORE, s["uid"], strict=True), s["must_change"]
        elif self.auth_mode == "oidc":
            self.user = oidc.session(STORE, cfg, self._cookie(oidc.COOKIE), accounts.policy(cfg), touch=not (method == "GET" and path in QUIET))
        else:
            uid, why = accounts.sso_check(cfg, self.headers, self.client_address[0])
            if uid:
                self.user = governance.user_of(STORE, uid, strict=True)
            elif why:
                _sso_denied(self.headers.get(os.environ.get("FP_SSO_HEADER", "X-Forwarded-User"), ""), why)

    def _same_site(self):
        """擋跨站請求：瀏覽器帶來的 Origin 必須是本站；正式登入時另外要求只有本站程式會加的標頭。"""
        origin = self.headers.get("Origin")
        if origin and origin != "null":
            hosts = {self.headers.get("Host", ""), self.headers.get("X-Forwarded-Host", "")}
            if urlparse(origin).netloc not in hosts:
                return False
        elif origin == "null":
            return False
        return self.auth_mode == "demo" or self.headers.get("X-FP-Request") == "1"

    def _gate(self, method, path):
        """存取密碼檢查。回傳 True 表示這個請求已經處理完（登入頁、被擋下）。"""
        https = self.headers.get("X-Forwarded-Proto", "") == "https"
        local = self.client_address[0] in ("127.0.0.1", "::1") and not GATE.hosted
        authed = GATE.valid(self._cookie())
        self.secret_ok = (local and not GATE.enabled) or (authed and (https or local))
        if path == "/healthz":  # 存活：程式還在回應就是 200（不碰資料庫，資料庫慢不該讓容器被重啟）
            if prod_env():  # 正式環境不對外露版本與模型來源（審查 S5／T6）
                self._send(200, {"ok": True, "status": "alive"})
                return True
            pub = llm.CONN.public()
            pop = population.state()
            self._send(200, {"ok": True, "status": "alive", "version": __version__, "llm": dict(pub["active"], health=pub["health"]),
                             "population": {"target": population.N, "ready": pop["ready"], "building": pop["building"], "done": pop["done"], "seconds": pop["seconds"]}})
            return True
        if path == "/metrics":  # 給行內監控平台（Prometheus）抓：設了 FP_METRICS_TOKEN 才開、要帶 Bearer 金鑰；只有數字（審查 V12）
            if not observe.token():
                self._send(404, {"error": "找不到"})
            elif not observe.authorized(self.headers.get("Authorization")):
                self._send(401, {"error": "需要監控金鑰"}, headers=(("WWW-Authenticate", 'Bearer realm="finpulse-metrics"'),))
            else:
                ok, _ = _ready()
                body = observe.render(STORE, ready=ok, version="" if prod_env() else __version__).encode("utf-8")
                self._send(200, body, ctype="text/plain; version=0.0.4; charset=utf-8")
            return True
        if path == "/readyz":  # 就緒：可以接客了嗎（資料庫、設定、是不是正在關機）；不合格回 503，負載平衡器先不送請求過來
            ok, checks = _ready()
            self._send(200 if ok else 503, {"ready": ok, "checks": checks}, headers=() if ok else (("Retry-After", "5"),))
            return True
        if GATE.locked:
            self._html(503, auth.LOCKED_PAGE)
            return True
        if not GATE.enabled:
            return False
        if accounts.mode(STORE) != "demo" and not path.startswith(("/download/", "/login", "/api/login", "/api/logout")):
            return False  # 已改成每人一組帳號：由帳號登入把關，不必再輸入整站共用的存取密碼
        if path == "/api/login" and method == "POST":
            try:
                b = self._read_body(4096)
                pw = b.get("password", "") if isinstance(b, dict) else ""
            except BadBody:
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

    def _download(self, path):
        """公司電腦版（整包原始碼）下載（審查 U1）：
        正式環境（FP_ENV=prod）整個關掉；帳號密碼／單一登入時只給已登入的系統管理員；
        示範模式沿用整站存取密碼（雲端示範站）。同一來源 10 分鐘內同一個檔只記一筆稽核。"""
        from urllib.parse import quote
        if prod_env():
            return self._send(404, {"error": "正式環境不提供下載原始碼；請向資訊處取得版本庫內容"})
        who = {"name": self._client(), "role_name": ""}
        if accounts.mode(STORE) != "demo":
            self._identify("GET", path)
            if self.user is None or self.must_change:
                return self._send(401, {"error": "請先登入系統管理員帳號再下載", "auth": self.auth_mode})
            if not self.user.get("admin"):
                return self._send(403, {"error": f"下載整包原始碼需要系統管理員，{self.user['role_name']}沒有這個權限"})
            who = self.user
        zipped = path.endswith("package")
        lack = package.missing(ROOT)
        if lack:  # 部署時漏了啟動檔（例如容器沒複製 start.bat）：不要給一包打不開的，照實說缺什麼
            return self._send(503, {"error": "這個環境的檔案不完整，打包出來的公司電腦版會無法啟動（缺：" + "、".join(lack) + "）。請改用版本庫的 make_package.py 打包，或通知維護人員修正部署設定"})
        name = package.zip_name() if zipped else package.installer_name()
        data = package.zip_bytes(ROOT) if zipped else package.installer_text(ROOT).encode("utf-8")
        if _quiet_once(("download", self._client(), name), 600):
            STORE.audit(who, "下載公司電腦版", name, f"{len(data) // 1024} KB，來源 {self._client()}")
        return self._send(200, data, "application/zip" if zipped else "text/x-python; charset=utf-8",
                          [("Content-Disposition", f"attachment; filename=\"FinPulse_v{__version__}.{'zip' if zipped else 'py'}\"; filename*=UTF-8''{quote(name)}")])

    def _oidc(self, method, u):
        """行內單一登入（OIDC）的兩個導頁：/auth/oidc/login 導去身分系統、/auth/oidc/callback 收授權碼。
        只有 FP_AUTH=oidc 才開；失敗一律顯示白話原因、寫稽核「單一登入被拒」，不外露例外。"""
        if method != "GET" or accounts.mode(STORE) != "oidc":
            return self._send(404, {"error": "找不到這個頁面"})
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        self.out_headers = []
        ok, wait = ratelimit.check(STORE.snapshot(), "sso_login", self._client())  # 沒登入就打得到：每個來源位址限流，灌不了稽核與登入暫存表
        if not ok:
            return self._send(429, f"<!doctype html><meta charset=utf-8><p>登入嘗試太頻繁，請 {wait} 秒後再試。</p>".encode("utf-8"), "text/html; charset=utf-8", [("Retry-After", str(wait))])
        try:
            if u.path.endswith("/login"):
                url, state = oidc.begin(STORE, _base_url(self), q.get("back", "/"))
                return self._send(302, b"", headers=[("Location", url), ("Set-Cookie", _sso_cookie(self, oidc.STATE_COOKIE, state, oidc.PENDING_TTL))])
            if q.get("error"):  # 內容由外部帶進來：不回顯、不放進稽核（只記固定的一句）
                raise oidc.Denied("身分系統沒有讓這次登入完成（取消登入、帳號停用或權限不足），請重新登入或洽資訊處", "authorize")
            cfg = STORE.snapshot()
            token, user, back, extra = oidc.finish(STORE, cfg, _base_url(self), q.get("state", ""), self._cookie(oidc.STATE_COOKIE), q.get("code", ""), self._client())
            STORE.audit(user, "單一登入", user["id"], f"OIDC；AD 群組「{extra['group']}」→ {user['role_name']}" + (f"；同時符合 {len(extra['others'])} 個其他角色，依順序採用第一個" if extra["others"] else ""))
            return self._send(302, b"", headers=[("Location", back), ("Set-Cookie", _sso_cookie(self, oidc.COOKIE, token)),
                                                 ("Set-Cookie", _sso_cookie(self, oidc.STATE_COOKIE, "", 0))])
        except Exception as e:  # noqa: BLE001  身分系統送來奇怪的東西也只回白話頁面＋錯誤代碼，不斷線、不外露例外
            if not isinstance(e, oidc.Denied):
                print(f"[{self.rid}] 單一登入發生錯誤：{type(e).__name__}", flush=True)
                e = oidc.Denied("登入時發生錯誤，請重新登入；持續發生請把錯誤代碼提供給資訊處", "error")
            _sso_denied(f"OIDC {e.step or '未知'}：{e}（來源 {self._client()}）", f"{e}；來源 {self._client()}")
            page = ("<!doctype html><html lang=\"zh-Hant\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"><title>無法登入</title></head>"
                    "<body style=\"font-family:sans-serif;padding:40px;line-height:1.8;max-width:560px;margin:auto\"><h2>無法用行內帳號登入</h2><p>" + html.escape(str(e)) +
                    "</p><p><a href=\"/auth/oidc/login\">重新登入</a></p><p style=\"color:#888;font-size:13px\">錯誤代碼 " + html.escape(self.rid) + "（請提供給資訊處）</p></body></html>")
            return self._send(403, page.encode("utf-8"), "text/html; charset=utf-8", [("Set-Cookie", _sso_cookie(self, oidc.STATE_COOKIE, "", 0))])

    def _static(self, path):
        if path == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")
        rel = "index.html" if path in ("/", "", "/admin", "/admin/") else path.lstrip("/")  # /＝對話體驗；/admin＝管理平台（同一份程式，登入後依角色分流）
        full = os.path.normpath(os.path.join(WEB, rel))
        if not full.startswith(WEB) or not os.path.isfile(full):
            return self._send(404, {"error": "找不到頁面"})
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        text = ctype.startswith("text/") or ctype.endswith("javascript")
        if text:
            ctype += "; charset=utf-8"
        if rel == "index.html":  # 頁面本身很小、每次都拿新的
            with open(full, "rb") as f:
                return self._send(200, f.read(), ctype)
        # 程式與樣式（app.js 約 380 KB）：壓縮後送、瀏覽器留著，下次只問「有沒有變」（沒變回 304，不再整包重下載）
        raw, gz, etag = _asset(full, text)
        if etag in (self.headers.get("If-None-Match") or ""):
            return self._send(304, b"", ctype, headers=(("ETag", etag),), cache="private, no-cache")
        use = gz if gz is not None and "gzip" in (self.headers.get("Accept-Encoding") or "") else None
        hd = (("ETag", etag), ("Vary", "Accept-Encoding")) + ((("Content-Encoding", "gzip"),) if use is not None else ())
        return self._send(200, use if use is not None else raw, ctype, headers=hd, cache="private, no-cache")

    def _handle(self, method):
        u = urlparse(self.path)
        self.frameable = False
        self.t0 = time.time()
        rid = (self.headers.get("X-Request-Id") or "").strip()
        # 只有信任的閘道帶來的請求代號才沿用（同一筆對得起來）；其他一律自己產生，用戶端不能自己決定錯誤代碼（獨立審查）
        self.rid = rid if RID_OK.match(rid) and _trusted_peer(self.client_address[0]) else uuid.uuid4().hex[:16]
        tp = (self.headers.get("traceparent") or "").split("-")
        self.trace_id = tp[1] if len(tp) == 4 and re.fullmatch(r"[0-9a-f]{32}", tp[1]) else ""
        if not self.headers.get("Content-Length") and not self.headers.get("Transfer-Encoding"):
            self._received()  # 沒有內容要讀：標頭讀完就算收齊
        if u.path.startswith("/v1/"):  # 對外 API：不經過整站存取密碼與登入，改驗 API 金鑰
            if GATE.locked:
                return self._send(503, {"error": {"code": "locked", "message": "這個環境尚未設定存取密碼，暫不開放"}})
            self.query = {k: v[0] for k, v in parse_qs(u.query).items()}
            try:
                self.body = self._read_body(64 * 1024)
                if not isinstance(self.body, dict):
                    raise BadBody(400, "請求內容不是合法的 JSON 物件（不支援批次）")
            except BadBody as e:
                if u.path in ("/v1/mcp", "/v1/a2a"):  # JSON-RPC 端點：錯誤也用 JSON-RPC 格式（-32700 解析失敗、-32600 不是單一請求）
                    rpc = interop.PARSE if "JSON" in e.msg and "物件" not in e.msg else interop.INVALID_REQ
                    return self._send(e.code, {"jsonrpc": "2.0", "id": None, "error": {"code": rpc, "message": e.msg}})
                return self._send(e.code, {"error": {"code": "too_large" if e.code == 413 else "bad_request", "message": e.msg}})
            code, out, headers = _v1(self, method, u.path)
            return self._send(code, out, headers=headers)
        if u.path == "/.well-known/agent-card.json":  # A2A Agent 名片（主線 8）：只有名稱、能力、範例與介面位址，不含客戶資料，不需登入
            if GATE.locked:
                return self._send(503, {"error": {"code": "locked", "message": "這個環境尚未設定存取密碼，暫不開放"}})
            if method not in ("GET", "HEAD"):
                return self._send(405, {"error": "只接受 GET"})
            return self._send(200, interop.agent_card(STORE.snapshot(), _base_url(self), "" if prod_env() else __version__), headers=[("Access-Control-Allow-Origin", "*")])
        if u.path == "/embed" or u.path.startswith("/embed/"):  # App 嵌入頁（主線 6）：不經過整站存取密碼與登入，只認開啟票換來的工作階段代碼
            if GATE.locked:
                return self._send(503, {"error": {"code": "locked", "message": "這個環境尚未設定存取密碼，暫不開放"}})
            if u.path.startswith("/embed/api/"):
                if method != "POST":
                    return self._send(405, {"error": {"code": "method_not_allowed", "message": "只接受 POST"}})
                try:
                    self.body = self._read_body(16 * 1024)
                    if not isinstance(self.body, dict):
                        raise BadBody(400, "請求內容不是合法的 JSON 物件")
                except BadBody as e:
                    return self._send(e.code, {"error": {"code": "too_large" if e.code == 413 else "bad_request", "message": e.msg}})
                code, out, headers = _embed_api(self, method, u.path)
                return self._send(code, out, headers=headers)
            if method != "GET":
                return self._send(405, {"error": "不支援的方法"})
            self.frameable = True  # 管理畫面要用手機框預覽（同一個網站內嵌）；別的網站仍不能內嵌
            return self._static("/embed/index.html" if u.path in ("/embed", "/embed/") else u.path)
        if self._gate(method, u.path):
            return
        if method == "GET" and u.path in ("/download/package", "/download/installer"):
            return self._download(u.path)
        if u.path in ("/auth/oidc/login", "/auth/oidc/callback"):
            return self._oidc(method, u)
        if not u.path.startswith("/api/"):
            return self._static(u.path) if method == "GET" else self._send(405, {"error": "不支援的方法"})
        self.query = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            self.body = self._read_body(6 * 1024 * 1024)
        except BadBody as e:
            return self._send(e.code, {"error": e.msg})
        if not isinstance(self.body, dict):
            return self._send(400, {"error": "請求內容要是 JSON 物件"})
        try:
            self.out_headers = []
            self._identify(method, u.path)
            if method != "GET" and not self._same_site():
                return self._send(403, {"error": "來源不明的請求，已拒絕"})
            if not u.path.startswith("/api/auth/"):
                if self.unknown_user:
                    return self._send(401, {"error": "沒有這個使用者代號", "auth": "demo"})
                if self.user is None:
                    return self._send(401, {"error": "請先登入" if self.auth_mode in ("accounts", "oidc") else "單一登入沒有帶入可辨識的員工代號，請洽系統管理員", "auth": self.auth_mode})
                if self.must_change:
                    return self._send(403, {"error": "請先變更密碼", "must_change": True})
                if self.user.get("front_only") and not any(method == m and (u.path == p or (p.endswith("/") and u.path.startswith(p))) for m, p in FRONT_API):
                    return self._send(403, {"error": "試用帳號只能使用對話體驗"})
                if self.user.get("readonly") and method != "GET":
                    return self._send(403, {"error": f"{self.user['role_name']}只能檢視，不能執行這個動作"})
            for m, pat, fn in ROUTES:
                mt = pat.match(u.path)
                if m == method and mt:
                    out = fn(self, *mt.groups())
                    if isinstance(out, Raw):
                        return self._send(200, out.data, out.ctype, self.out_headers + ([("Content-Disposition", f'attachment; filename="{out.filename}"')] if out.filename else []))
                    return self._send(200, out, headers=self.out_headers)
            self._send(404, {"error": "找不到這個 API"})
        except Http as e:
            self._send(e.code, dict({"error": e.msg}, **dict(e.extra, **({"retry_after": e.retry_after} if e.retry_after else {}))),
                       headers=[("Retry-After", str(e.retry_after))] if e.retry_after else ())
        except governance.Forbidden as e:
            self._send(403, {"error": str(e)})
        except connectors.Unavailable as e:  # 行內系統查不到（逾時、斷線）：回 503 讓畫面說「稍後再試」，不是 500
            self._send(503, {"error": f"{connectors.SYSTEMS.get(e.system, {}).get('name', '行內系統')}暫時查不到，請稍後再試", "code": "core_unavailable"},
                       headers=[("Retry-After", "30")])
        except governance.Invalid as e:
            self._send(422, {"error": str(e)})
        except KeyError as e:
            self._send(400, {"error": f"缺少或找不到 {e}"})
        except OverflowError:  # 編號大到資料庫存不下（/api/conversations/999…999）：一定找不到，回 404 不回 500（獨立審查）
            self._send(404, {"error": "找不到這筆資料"})
        except (ValueError, TypeError):  # 參數型別不對（例如數字欄位給了文字）：回 400 白話訊息，不外露例外類別（審查 S2）
            import traceback
            traceback.print_exc()
            self._send(400, {"error": "參數格式不對，請檢查輸入的數字或欄位"})
        except Exception:  # 不把內部錯誤細節（含例外類別）丟給前端；給一個錯誤代碼（＝請求代號），伺服器紀錄與存取紀錄用同一個代碼對得起來
            import traceback
            ref = self.rid
            sys.stderr.write(f"[錯誤代碼 {ref}] {self.command} {_log_path(u.path)}\n")
            traceback.print_exc()
            self._send(500, {"error": f"伺服器內部錯誤（錯誤代碼 {ref}），請把代碼提供給系統管理員", "ref": ref})

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_HEAD(self):
        """負載平衡器、監控常用 HEAD 探活（審查 T6）。只開放健康檢查與靜態頁，API 不接受 HEAD。"""
        p = urlparse(self.path).path
        if p in ("/healthz", "/readyz") or not p.startswith(("/api/", "/v1/", "/embed/api/", "/download/")):
            return self._handle("GET")
        self.t0, self.rid = time.time(), uuid.uuid4().hex[:16]
        self._send(405, {"error": "不支援的方法"}, headers=(("Allow", "GET, POST"),))

    def do_DELETE(self):
        self._handle("DELETE")


class Server(ThreadingHTTPServer):
    """多執行緒 HTTP 伺服器＋過載保護（審查 R7）：
    - 等待佇列調大（預設只有 5，二十人同時連就開始被拒）；
    - 同時處理的連線有上限，超過直接回 503＋Retry-After，不讓機器被拖垮；
    - 每條連線有逾時（Handler.timeout）。"""
    request_queue_size = int(os.environ.get("FP_BACKLOG", "512") or 512)
    max_conn = int(os.environ.get("FP_MAX_CONN", "256") or 256)
    daemon_threads = True
    BUSY = json.dumps({"error": "目前同時使用的人太多，請稍後再試"}, ensure_ascii=False).encode()

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.slots = threading.BoundedSemaphore(self.max_conn)
        self.rejected = 0
        self.active = 0  # 進行中的請求（關機時等它們做完）
        self._alock = threading.Lock()

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.rejected += 1
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json; charset=utf-8\r\nRetry-After: 1\r\nConnection: close\r\n"
                                + b"Content-Length: " + str(len(self.BUSY)).encode() + b"\r\n\r\n" + self.BUSY)
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        with self._alock:
            self.active += 1
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._alock:
                self.active -= 1
            self.slots.release()


def _env_float(name, default):
    try:
        return max(0.0, float(os.environ.get(name, "") or default))
    except ValueError:
        return float(default)


def make_store(path, reset=False):
    global STORE
    if path != ":memory:":
        os.makedirs(os.path.dirname(path), exist_ok=True)
    global VAULT
    STORE = Store(path)
    population.attach(STORE)
    accounts.attach(STORE)
    oidc.attach(STORE)
    stepup.attach(STORE)
    secalert.attach(STORE)
    apigw.attach(STORE)
    embed.attach(STORE)
    migrate.attach(STORE)
    VAULT = None if path == ":memory:" else os.environ.get("FP_VAULT", seed.VAULT)
    llm.CONN = llm.Connection(None if path == ":memory:" else os.path.join(os.path.dirname(path), "llm_connection.json"))
    if not reset and STORE.is_empty() and prod_env() and (STORE.q("SELECT 1 FROM audit LIMIT 1") or STORE.q("SELECT 1 FROM conversations LIMIT 1")):
        # 設定表空了、卻還有稽核或對話：不能自動重置（會清掉稽核紀錄，還會留下看似合法的「重置」錨點）——正式環境直接拒絕啟動（獨立審查）
        print("設定表是空的，但資料庫裡還有稽核紀錄或對話：正式環境不自動重置。請從備份還原設定，或由資料庫管理員確認後處理。", flush=True)
        sys.exit(2)
    if reset or STORE.is_empty():
        STORE.reset(seed.CONFIG)
    else:
        added = STORE.ensure(seed.CONFIG, ("roles", "users", "policies", "api_clients"))  # 舊資料庫升級：補上新版的系統角色、帳號與政策
        if not STORE.snapshot().get("talks"):  # 行員話題規則：只在整個集合都沒有時補（舊資料庫第一次升級）；PM 刪掉的不會在重啟後長回來
            added += STORE.ensure(seed.CONFIG, ("talks",))
        # 新版的主動提醒規則：從來沒有過（沒有任何版本紀錄）才補；PM 刪掉的不會在重啟後長回來
        new_n = [d for d in seed.CONFIG["nudges"] if d["id"] in ("N6", "N7", "N8") and not STORE.q("SELECT 1 FROM versions WHERE coll='nudges' AND id=? LIMIT 1", (d["id"],))]
        if new_n:
            added += STORE.ensure({"nudges": new_n}, ("nudges",))
        added += STORE.ensure({"guardrails": [g for g in seed.CONFIG["guardrails"] if g.get("type") == "content_inject"]}, ("guardrails",))  # 間接注入護欄 G14：舊資料庫補上，護欄頁才看得到、改得了
        missing = [d for d in seed.CONFIG["settings"] if d["id"] in ("security", "poc") + (() if prod_env() else ("sso",)) and d["id"] not in STORE.snapshot().get("settings", {})]  # 正式環境不自動補範例群組（要走變更單）
        if missing:
            added += STORE.ensure({"settings": missing}, ("settings",))
        if added:
            STORE.audit("system", "版本升級", __version__, "補上：" + "、".join(added))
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
    ap.add_argument("--reset-admin", action="store_true", help="替系統管理員產生一組臨時密碼後結束（忘記管理員密碼時用）")
    ap.add_argument("--check-prod", action="store_true", help="只做正式上線檢查、不啟動（結束代碼 0＝必要項全過、1＝有沒過）；部署流程可以先跑這一步")
    a = ap.parse_args()
    for stream in (sys.stdout, sys.stderr):  # Windows 主控台不是 UTF-8 時避免印中文出錯
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    START_ARGS.update(simulate=a.simulate, reset=a.reset)
    if prod_env() and a.reset:  # 正式環境不准一個參數就清空資料庫（不可復原）
        print("正式環境（FP_ENV=prod）不能用 --reset 清空資料庫；要重建請走行內的備份還原流程。", flush=True)
        sys.exit(2)
    if a.check_prod and a.db != ":memory:":  # 只檢查：不建立、不升級、不寫稽核——把正式資料庫唯讀複製到記憶體再看（獨立審查）
        import sqlite3
        exists = os.path.isfile(a.db)
        make_store(":memory:", reset=not exists)
        if exists:
            src = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
            src.backup(STORE.db)
            src.close()
            STORE._snap = None
        llm.CONN = llm.Connection(os.path.join(os.path.dirname(a.db), "llm_connection.json"))
    else:
        make_store(a.db, a.reset)
    if a.check_prod or prod_env():
        rep = readiness.report(STORE, STORE.snapshot(), START_ARGS)
        print(readiness.text(rep), flush=True)
        if a.check_prod:
            sys.exit(0 if rep["ok"] else 1)
        if not rep["ok"]:
            print("正式環境（FP_ENV=prod）有必要項目沒過，不啟動。修好上面標 ✗ 的項目再啟動；只想試用請拿掉 FP_ENV。", flush=True)
            STORE.audit("system", "正式環境啟動被擋下", __version__, f"必要項目 {rep['must_failed']} 項沒過：" + "、".join(i["what"] for i in rep["items"] if i["level"] == readiness.MUST and not i["ok"]))
            sys.exit(2)
    boot = accounts.bootstrap(STORE, STORE.snapshot(), force=a.reset_admin)
    if boot and prod_env() and a.db != ":memory:" and not a.reset_admin:
        # 正式環境：主控台輸出會進日誌平台，臨時密碼改寫到資料庫旁只有程式帳號讀得到的檔案（獨立審查）
        pf = os.path.join(os.path.dirname(os.path.abspath(a.db)), "admin-initial-password.txt")
        fd = os.open(pf, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f"系統管理員帳號：{boot[0]}\n臨時密碼：{boot[1]}\n（登入後系統會要求立刻改掉；改完請刪除這個檔案）\n")
        print(f"\n  系統管理員臨時密碼已寫到 {pf}（只有執行伺服器的帳號讀得到；登入改密碼後請刪除）\n", flush=True)
    elif boot:
        print(f"\n  系統管理員帳號：{boot[0]}\n  臨時密碼：{boot[1]}\n  （只顯示這一次；登入後系統會要求立刻改掉）\n", flush=True)
    if a.reset_admin:
        if not boot:
            print("找不到啟用中的系統管理員帳號。", flush=True)
        return
    restored = backup.restore_on_start(STORE)  # 雲端示範站：硬碟是暫時的，先把同仁問過的對話從備份放回來
    if restored:  # 備份裡可能有已經到期的：還原後馬上照保存期限處理一次，不等到明天
        threading.Thread(target=lambda: retention.run(STORE, STORE.snapshot(), "排程"), daemon=True).start()
        print("已還原測試紀錄：" + "、".join(f"{k} {v} 筆" for k, v in restored.items() if v), flush=True)
    # 雲端示範站（Render 免費方案）只有約十分之一顆 CPU，而且閒置休眠後每次喚醒都從頭開始：先開門接客，
    # 模擬流量在背景補、知識庫檢查與客戶母體索引晚一點再做（最低優先），第一個進來的人不用等、也不會卡
    hosted = GATE.hosted

    def _seed_traffic():
        if a.simulate and not STORE.q("SELECT 1 FROM conversations LIMIT 1"):  # 已經有對話（還原回來的或之前留下的）就不再灌模擬流量
            metrics.simulate(STORE, a.simulate, spread_hours=72)  # 啟動時的示範資料分散在過去三天，監控畫面不會全部擠在同一秒
            if AUTOLEARN:
                learn.run_async(STORE)  # 從模擬流量先學一輪，讓「AI 優化建議」一開始就有內容
    if not hosted:
        _seed_traffic()
    def _later(sec, fn):
        t = threading.Timer(sec if hosted else 0, fn)
        t.daemon = True  # 換版關機時不用等它
        t.start()
    if not prod_env() and connectors.mode() == "mock":  # 模擬客戶母體只給示範與測試；正式環境、接了行內系統都不建
        _later(90, lambda: population.index_async(STORE))  # 另開程序（最低優先）建立模擬客戶的索引，不擋住啟動
    _later(30, lambda: knowledge.health(STORE.snapshot()))  # 先算好知識庫的健康檢查，第一次開知識庫頁不用等
    if os.environ.get("FP_PERM_PROBE", "1") not in ("0", "off", "false"):
        _later(45, _perm_boot)  # 每次啟動自動做一次角色 × 功能的權限實測（子程序、記憶體資料庫，約 5 秒），合規舉證一定是這一版程式的結果
    dbbackup.start(STORE, __version__)  # 設了 FP_DB_BACKUP_DIR 才開：每天線上備份資料庫一次（多台只有一台做）
    retention.start(STORE)  # 個資保存期限：每天到點把到期的對話內容去識別化、其他紀錄刪除（多台時只有一台在跑）
    rollup.warm(STORE)  # 監控計數器落後很多（升級、還原備份後）：先在背景補，第一位來看總覽的人不用等
    secalert.start(STORE)  # 資安告警：待送清單在資料庫，背景送到 FP_ALERT_WEBHOOK／郵件，送不出去會重試
    anchor.start(STORE)  # 稽核鏈尾定期送到外部（FP_AUDIT_ANCHOR）＋背景驗證，被刪尾或重算會發資安告警
    vectors.sync_async(STORE)
    p0 = llm.CONN.resolve()
    if p0 and p0.source == "free":  # 用到免費線上模型時，啟動後先自我測試一次，/healthz 看得到結果
        cfg0 = STORE.snapshot()
        threading.Thread(target=lambda: llm.self_test(llm.CONN, cfg0["settings"]["model_routes"].get("temperature", 0.2), reco.banned_words(cfg0)), daemon=True).start()
    srv = Server((a.host, a.port), Handler)
    if hosted:
        threading.Thread(target=_seed_traffic, daemon=True).start()
    url = f"http://{'127.0.0.1' if a.host in ('0.0.0.0', '') else a.host}:{a.port}"
    print(f"FinPulse Agent Platform 已啟動：{url}　（Ctrl+C 結束）")
    act = llm.CONN.public()["active"]
    print(f"回覆生成：{act['label']} {act['model']}".rstrip() + "　｜　存取密碼：" + ("已啟用" if GATE.enabled else "未啟用"))
    if a.host not in ("127.0.0.1", "localhost", "::1") and not GATE.enabled:
        print("⚠ 伺服器開放給其他電腦連線，但沒有設定存取密碼（環境變數 FP_PASSWORD）。" + ("雲端環境未設密碼，整站不開放。" if GATE.locked else ""))
    if a.host not in ("127.0.0.1", "localhost", "::1") and accounts.mode(STORE) == "demo" and not GATE.hosted:
        print("⚠ 目前是示範模式：連得進來的人都能在右上角切換身分。給多人試用請先切換為帳號密碼登入（或設 FP_AUTH=accounts）。")
    if a.open:
        import webbrowser
        threading.Timer(0.6, webbrowser.open, (url,)).start()
    backed = backup.start(STORE)
    if backed:
        print(f"測試紀錄每 {backup.config()['every']} 秒（有新資料時）備份到 {backup.config()['repo']}", flush=True)
    # 換版、縮容時主機會送關機訊號（SIGTERM）：先讓 /readyz 回 503（負載平衡器不再送新請求），等 FP_DRAIN_SECONDS 秒
    # （正式環境預設 10 秒，其他 0）再停止接新連線，進行中的請求最多再等 FP_DRAIN_WAIT 秒做完；最後把測試紀錄備份出去
    import signal

    def _bye(*_):
        if DRAIN["on"]:
            return
        DRAIN["on"] = True
        print("收到關機訊號：停止接新請求，等進行中的做完", flush=True)

        def _stop():
            time.sleep(_env_float("FP_DRAIN_SECONDS", 10 if prod_env() else 0))
            srv.shutdown()
        threading.Thread(target=_stop, daemon=True).start()
    try:
        signal.signal(signal.SIGTERM, _bye)
    except (ValueError, AttributeError, OSError):
        pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    srv.server_close()  # 關掉監聽：新連線立刻被拒（負載平衡器改送別台），不會卡住等逾時
    end = time.time() + _env_float("FP_DRAIN_WAIT", 20)
    while srv.active > 0 and time.time() < end:
        time.sleep(0.1)
    try:
        anchor.emit(STORE, "stop", force=True)  # 關機前送出最後的鏈尾
    except Exception as e:  # noqa: BLE001
        print(f"關機前送出稽核錨點失敗：{type(e).__name__}", flush=True)
    if backed:
        try:
            backup.save(STORE, reason="關機前")
        except Exception as e:  # noqa: BLE001
            print(f"關機前備份失敗：{type(e).__name__}", flush=True)
    print("\n已停止", flush=True)


if __name__ == "__main__":
    main()
