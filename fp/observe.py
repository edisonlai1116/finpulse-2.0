"""接行內監控（審查 V12）：Prometheus 格式的 /metrics＋告警規則範本。

- /metrics 只有設了 FP_METRICS_TOKEN 才開，要帶 `Authorization: Bearer <token>`；沒設就是 404（不對外露任何數字）。
- 內容只有數字：不含客戶原話、回覆、客戶代號、員工代號、金鑰。
- 兩種數字：
  1. 對話類（finpulse_conversations_*、回覆時間直方圖）：來自資料庫的累計計數器（fp/rollup.py），多台共用同一個資料庫時每台回的值一樣，
     告警規則用 max() 彙總，不要 sum()。
  2. 這一台的（finpulse_http_*、限流、行內系統斷路、就緒）：每台各自計數，用 sum() 彙總。
- 告警規則（ALERTS）是唯一來源：交接包的 prometheus-alerts.yml 與畫面上的告警清單都由這裡產生；門檻取 settings/poc，不寫死。
"""
import hmac
import os
import threading
import time

from . import anchor, connectors, ratelimit, rollup

START = time.time()
_lock = threading.Lock()
_http = {}  # (介面, 狀態類別) -> 次數（這一台啟動以來）


MIN_TOKEN = 24


def token():
    """監控金鑰；少於 24 字當作沒設（/metrics 不開）。"""
    t = (os.environ.get("FP_METRICS_TOKEN") or "").strip()
    return t if len(t) >= MIN_TOKEN else ""


def token_too_short():
    t = (os.environ.get("FP_METRICS_TOKEN") or "").strip()
    return bool(t) and len(t) < MIN_TOKEN


def authorized(header):
    """Authorization 標頭是不是正確的 Bearer 金鑰（固定時間比對）。沒設金鑰一律 False。"""
    t = token()
    if not t:
        return False
    h = (header or "").strip()
    if not h.lower().startswith("bearer "):
        return False
    return hmac.compare_digest(h[7:].strip().encode("utf-8"), t.encode("utf-8"))


def _api(path):
    p = path or "/"
    if p.startswith("/v1/"):
        return "v1"
    if p.startswith("/api/"):
        return "api"
    if p.startswith("/embed"):
        return "embed"
    if p in ("/healthz", "/readyz", "/metrics"):
        return "probe"
    return "web"


def count_http(path, code):
    """每個回應記一次（server.Handler.log_request 呼叫）。只記介面類別與狀態類別，數量固定、不會爆。"""
    try:
        cls = "%dxx" % (int(code) // 100)
    except (TypeError, ValueError):
        cls = "other"
    k = (_api(path), cls)
    with _lock:
        _http[k] = _http.get(k, 0) + 1


def reset():
    with _lock:
        _http.clear()


def _targets(cfg):
    return dict({"answer_rate": 80, "handoff_rate": 20, "p95_latency_ms": 5000}, **((cfg.get("settings", {}).get("poc") or {}).get("targets") or {}))


MIN_N = 50  # 30 分鐘內少於這麼多則就不判斷比例（半夜沒人用不該響）
RECENT = 500  # 畫面「試算」看最近幾則


def alerts(cfg):
    """告警規則。what＝白話、expr＝PromQL、check＝用最近 RECENT 則與這台目前的狀態試算（畫面「現在會不會響」；None＝只有監控平台看得到）。"""
    t = _targets(cfg)
    ar, hr, p95 = t["answer_rate"] / 100, t["handoff_rate"] / 100, t["p95_latency_ms"] / 1000
    enough = f"and on() max(increase(finpulse_conversations_total[30m])) > {MIN_N}"
    return [
        {"name": "FinPulseDown", "severity": "critical", "for": "2m", "what": "平台整台沒有回應（程序掛了、機器停了，監控平台抓不到數字）",
         "expr": 'up{job="finpulse"} == 0 or absent(up{job="finpulse"})', "check": lambda m: None},
        {"name": "FinPulseNotReady", "severity": "critical", "for": "2m", "what": "有一台連續兩分鐘不能接客（資料庫讀不到、設定沒載入或正在關機）",
         "expr": "min by (instance) (finpulse_ready) == 0", "check": lambda m: m["ready"] == 0},
        {"name": "FinPulseHigh5xx", "severity": "critical", "for": "5m", "what": "伺服器錯誤（5xx）超過全部請求的 2%",
         "expr": 'sum(rate(finpulse_http_requests_total{code="5xx"}[5m])) / sum(rate(finpulse_http_requests_total[5m])) > 0.02',
         "check": lambda m: m["http_total"] > 0 and m["http_5xx"] / m["http_total"] > 0.02},
        {"name": "FinPulseCoreSystemDown", "severity": "critical", "for": "1m", "what": "行內核心系統（發卡、帳務、權益…）斷路中：相關問題會照實說查不到並給專線",
         "expr": "max(finpulse_core_breaker_open) > 0", "check": lambda m: m["breaker_open"] > 0},
        {"name": "FinPulseSecurityAlert", "severity": "critical", "for": "0m", "what": "平台發出資安告警（例如短時間查看多位客戶，可能是批次擷取），請資安立即看稽核紀錄",
         "expr": "max(increase(finpulse_security_alerts_total[10m])) > 0", "check": lambda m: m["sec_recent"] > 0},
        {"name": "FinPulseAuditTampered", "severity": "critical", "for": "0m", "what": "稽核紀錄驗證失敗：鏈尾被刪、內容被改或整條重算（拿外部錨點比對發現），請資安與稽核立即處理",
         "expr": "min(finpulse_audit_chain_ok) == 0", "check": lambda m: m["audit_ok"] == 0},
        {"name": "FinPulseAuditAnchorStale", "severity": "warning", "for": "10m", "what": "稽核錨點超過 2 小時沒有送到外部（日誌平台或 SIEM 收不到，鏈尾被刪就驗不出來）",
         "expr": "(time() - max(finpulse_audit_anchor_last_sent_seconds)) > 7200 and on() max(finpulse_audit_anchor_last_sent_seconds) > 0 and on() max(finpulse_audit_anchor_external) == 1",
         "check": lambda m: m["anchor_ext"] == 1 and m["anchor_last"] > 0 and time.time() - m["anchor_last"] > 7200},
        {"name": "FinPulseAuditAnchorErrors", "severity": "warning", "for": "0m", "what": "稽核錨點有一個去處送不出去（例如 SIEM 連不上；另一個去處成功也要處理）",
         "expr": "sum(increase(finpulse_audit_anchor_errors_total[30m])) > 0", "check": lambda m: None},
        {"name": "FinPulseSlowReplies", "severity": "warning", "for": "10m", "what": f"回覆時間 P95 超過 {p95:g} 秒（驗收門檻；10 分鐘內至少 20 則才判斷）",
         "expr": f"histogram_quantile(0.95, max by (le) (rate(finpulse_reply_duration_seconds_bucket[10m]))) > {p95:g} and on() max(increase(finpulse_conversations_total[10m])) > 20",
         "check": lambda m: m["recent_n"] >= 20 and m["recent_p95_s"] > p95},
        {"name": "FinPulseAnswerRateLow", "severity": "warning", "for": "30m", "what": f"答得出來率低於 {ar:.0%}（驗收門檻；30 分鐘內至少 {MIN_N} 則才判斷）",
         "expr": f"max(rate(finpulse_conversations_answered_total[30m])) / max(rate(finpulse_conversations_total[30m])) < {ar:g} {enough}",
         "check": lambda m: m["recent_n"] >= MIN_N and m["recent_ok"] / m["recent_n"] < ar},
        {"name": "FinPulseHandoffHigh", "severity": "warning", "for": "30m", "what": f"轉真人比例高於 {hr:.0%}（客服中心人力要準備；30 分鐘內至少 {MIN_N} 則才判斷）",
         "expr": f"max(rate(finpulse_conversations_handoff_total[30m])) / max(rate(finpulse_conversations_total[30m])) > {hr:g} {enough}",
         "check": lambda m: m["recent_n"] >= MIN_N and m["recent_ho"] / m["recent_n"] > hr},
        {"name": "FinPulseRetentionStale", "severity": "warning", "for": "1h", "what": "個資保存期限的到期處理超過 2 天沒有成功執行（到期的客戶對話沒清掉，違反保存規範）",
         "expr": "(time() - max(finpulse_retention_last_success_seconds)) > 172800 and on() (time() - min(finpulse_process_start_time_seconds)) > 172800 and on() max(finpulse_retention_enabled) == 1",
         "check": lambda m: m["ret_on"] == 1 and time.time() - max(m["ret_ok"], START) > 172800},
        {"name": "FinPulseBackupStale", "severity": "warning", "for": "1h", "what": "資料庫超過 30 小時沒有成功備份（磁碟或機器壞了會救不回來）",
         "expr": "(time() - max(finpulse_db_backup_last_success_seconds)) > 108000 and on() (time() - min(finpulse_process_start_time_seconds)) > 108000 and on() max(finpulse_db_backup_configured) == 1",
         "check": lambda m: m["bk_on"] == 1 and time.time() - max(m["bk_ok"], START) > 108000},
        {"name": "FinPulseAlertPushFailed", "severity": "critical", "for": "0m", "what": "平台的資安告警推送不出去（Webhook／郵件總共試了 5 次都失敗）或卡住超過 10 分鐘：值班人員可能沒收到資安告警，請看「系統架構 → 接行內監控」的送出紀錄",
         "expr": "max(increase(finpulse_security_alert_push_failed_total[30m])) > 0 or max(finpulse_security_alert_push_pending_oldest_seconds) > 600",
         "check": lambda m: m["push_failed_recent"] > 0 or m["push_oldest"] > 600},
        {"name": "FinPulseRateLimited", "severity": "info", "for": "10m", "what": "每位使用者的上限持續擋人（可能是腳本狂送，或上限設太低）",
         "expr": "sum(rate(finpulse_rate_limited_total[5m])) > 1", "check": lambda m: None},
    ]


def _now(store, ready):
    r = rollup.read(store)
    with _lock:
        http = dict(_http)
    rl = ratelimit.status(store.snapshot())
    sec = store.q("SELECT COUNT(*) n FROM audit WHERE action >= '告警：' AND action < '告警；'")[0]["n"]
    sec_recent = store.q("SELECT COUNT(*) n FROM audit WHERE action >= '告警：' AND action < '告警；' AND at >= ?",
                         (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 600)),))[0]["n"]
    br = connectors.BREAKER.view()
    top = r.get("top", 0)
    rec = store.q("SELECT ok, handoff, latency_ms FROM conversations WHERE id > ? ORDER BY id", (max(0, top - RECENT),))  # 主鍵範圍，不掃整張表
    an = anchor.status(store)
    from . import dbbackup, retention, secalert
    rs = retention.status(store, store.snapshot())
    ps = secalert.metrics(store)
    lat = sorted(x["latency_ms"] or 0 for x in rec)
    return {"recent_n": len(rec), "recent_ok": sum(x["ok"] for x in rec), "recent_ho": sum(x["handoff"] for x in rec),
            "recent_p95_s": (lat[max(0, int(len(lat) * 0.95) - 1)] / 1000) if lat else 0,
            "r": r, "http": http, "rl": rl, "sec": sec, "sec_recent": sec_recent, "breaker": br, "ready": 1 if ready else 0,
            "n": rollup.get(r, "c.n"), "ok": rollup.get(r, "c.ok"), "ho": rollup.get(r, "c.ho"), "p95_s": rollup.quantile(r, 0.95) / 1000,
            "http_total": sum(http.values()), "http_5xx": sum(v for (a, c), v in http.items() if c == "5xx"), "breaker_open": len(br),
            "audit_ok": 1 if an["chain_ok"] else 0, "anchor_ext": 1 if an["external"] else 0, "anchor_last": an["last_ext_ok"], "anchor_err": an["errors"],
            "bk_on": 1 if dbbackup.config()["on"] else 0, "bk_ok": dbbackup.last_ok_ts(store),
            "ret_on": 1 if rs["enabled"] else 0, "ret_ok": rs["last_ok_ts"], "ret_total": rs["total"],
            "push_failed": ps["failed"], "push_failed_recent": ps["failed_recent"], "push_pending": ps["pending"], "push_oldest": ps["oldest_s"],
            "push_on": 1 if ps["configured"] else 0}


def render(store, ready=True, version=""):
    """/metrics 的內容（Prometheus 文字格式 0.0.4）。"""
    m = _now(store, ready)
    out = [rollup.prometheus(m["r"], version=version, channels=set(store.snapshot().get("channels", {})),
                                 agents=set(store.snapshot().get("agents", {}))).rstrip("\n")]

    def metric(name, kind, help_, rows):
        out.append(f"# HELP {name} {help_}")
        out.append(f"# TYPE {name} {kind}")
        for labels, v in rows:
            lab = ",".join(f'{k}="{v2}"' for k, v2 in labels.items())
            out.append(f"{name}{{{lab}}} {v}" if lab else f"{name} {v}")

    metric("finpulse_security_alerts_total", "counter", "Security alerts raised by the platform (see audit log)", [({}, m["sec"])])
    metric("finpulse_security_alert_push_configured", "gauge", "1 if security alerts are pushed directly (FP_ALERT_WEBHOOK or FP_ALERT_SMTP+FP_ALERT_MAIL_TO)", [({}, m["push_on"])])
    metric("finpulse_security_alert_push_failed_total", "counter", "Security alert pushes given up after retries (shared database, use max())", [({}, m["push_failed"])])
    metric("finpulse_security_alert_push_pending", "gauge", "Security alert pushes waiting to be sent (shared database, use max())", [({}, m["push_pending"])])
    metric("finpulse_security_alert_push_pending_oldest_seconds", "gauge", "Age of the oldest unsent security alert push (0 = none)", [({}, round(m["push_oldest"]))])
    metric("finpulse_monitor_backlog_conversations", "gauge", "Conversations not yet folded into the monitoring counters when more than one batch behind (after an upgrade or restore; filled in the background; shared database, use max())",
           [({}, (m["r"].get("catching_up") or {}).get("left", 0))])
    metric("finpulse_http_requests_total", "counter", "HTTP responses of this instance by interface and status class",
           [({"api": a, "code": c}, v) for (a, c), v in sorted(m["http"].items())] or [({"api": "web", "code": "2xx"}, 0)])
    from . import interop
    ic = interop.counts()
    metric("finpulse_interop_requests_total", "counter", "MCP / A2A requests received by this instance (method names are a fixed set)",
           [({"protocol": p, "method": m}, v) for (p, m), v in sorted(ic.items())] or [({"protocol": "mcp", "method": "tools/call"}, 0)])
    metric("finpulse_rate_limited_total", "counter", "Requests rejected by per-user rate limits on this instance",
           [({"kind": x["kind"]}, x["limited"]) for x in m["rl"]["items"]])
    metric("finpulse_core_breaker_open", "gauge", "1 if the circuit breaker to a core banking system is open on this instance",
           [({"system": s}, 1) for s in sorted(m["breaker"])] or [({"system": "none"}, 0)])
    metric("finpulse_audit_chain_ok", "gauge", "1 if the audit hash chain and its anchors verified on the last background check", [({}, m["audit_ok"])])
    metric("finpulse_audit_anchor_external", "gauge", "1 if audit anchors are sent outside the platform (FP_AUDIT_ANCHOR)", [({}, m["anchor_ext"])])
    metric("finpulse_audit_anchor_last_sent_seconds", "gauge", "Last time an audit anchor reached an external sink from this instance (unix seconds, 0 = never)",
           [({}, round(m["anchor_last"], 3))])
    metric("finpulse_audit_anchor_errors_total", "counter", "Audit anchors that failed to reach an external sink on this instance", [({}, m["anchor_err"])])
    metric("finpulse_retention_enabled", "gauge", "1 if expired personal data is cleaned up daily (settings/retention)", [({}, m["ret_on"])])
    metric("finpulse_retention_last_success_seconds", "gauge", "Last successful retention run (unix seconds, 0 = never; shared database, use max())", [({}, round(m["ret_ok"], 3))])
    metric("finpulse_retention_rows_total", "counter", "Rows handled by retention since the database was created (shared database, use max())",
           [({"action": "deidentify"}, m["ret_total"]["deid"]), ({"action": "delete"}, m["ret_total"]["deleted"])])
    metric("finpulse_db_backup_configured", "gauge", "1 if the database is backed up daily (FP_DB_BACKUP_DIR)", [({}, m["bk_on"])])
    metric("finpulse_db_backup_last_success_seconds", "gauge", "Last successful database backup (unix seconds, 0 = never; shared database, use max())", [({}, round(m["bk_ok"], 3))])
    metric("finpulse_ready", "gauge", "1 if this instance is ready to serve (same as /readyz)", [({}, m["ready"])])
    metric("finpulse_process_start_time_seconds", "gauge", "Start time of this instance (unix seconds)", [({}, round(START, 3))])
    return "\n".join(out) + "\n"


def view(store, cfg, ready=True):
    """畫面「接行內監控」：設定狀態、幾個關鍵數字、告警規則與用目前累計數字試算會不會響。"""
    m = _now(store, ready)
    n = m["n"]
    keys = [("對話（累計）", f"{n:,} 則", "finpulse_conversations_total"),
            ("答得出來率", f"{m['ok'] / n:.1%}" if n else "—", "finpulse_conversations_answered_total ÷ total"),
            ("轉真人比例", f"{m['ho'] / n:.1%}" if n else "—", "finpulse_conversations_handoff_total ÷ total"),
            ("Agent 接力（累計）", f"{rollup.get(m['r'], 'c.ah'):,} 次（沿用客戶講過的 {rollup.get(m['r'], 'c.carry'):,} 次）", "finpulse_agent_handoffs_total"),
            ("回覆時間 P95", f"約 {m['p95_s'] * 1000:,.0f} 毫秒" if n else "—", "finpulse_reply_duration_seconds（分桶估算）"),
            ("這台的請求數", f"{m['http_total']:,}（5xx {m['http_5xx']:,}）", "finpulse_http_requests_total"),
            ("行內系統斷路", "、".join(sorted(m["breaker"])) or "沒有", "finpulse_core_breaker_open"),
            ("資安告警（累計）", f"{m['sec']:,} 次", "finpulse_security_alerts_total"),
            ("資安告警直接推送", ("已設定" if m["push_on"] else "未設定") + f"・待送 {m['push_pending']}・送不出去 {m['push_failed']}", "finpulse_security_alert_push_*"),
            ("稽核紀錄完整", "是" if m["audit_ok"] else "否（看稽核紀錄頁）", "finpulse_audit_chain_ok"),
            ("個資保存期限", ("每天執行；上次成功 " + time.strftime("%m/%d %H:%M", time.localtime(m["ret_ok"]))) if m["ret_on"] and m["ret_ok"] else "已啟用、還沒跑過" if m["ret_on"] else "未啟用",
             "finpulse_retention_last_success_seconds")]
    return {"configured": bool(token()), "path": "/metrics",
            "key": [{"what": w, "now": v, "metric": k} for w, v, k in keys],
            "alerts": [{"name": a["name"], "severity": a["severity"], "for": a["for"], "what": a["what"], "expr": a["expr"], "firing": _try(a["check"], m)}
                       for a in alerts(cfg)],
            "recent": m["recent_n"], "too_short": token_too_short(),
            "simulated": m["r"].get("sim", 0), "push": secalert_status(store)}


def secalert_status(store):
    from . import secalert
    return secalert.status(store)


def _try(fn, m):
    v = fn(m)
    return None if v is None else bool(v)


def rules_yaml(cfg, version=""):
    """Prometheus 告警規則檔（Alertmanager 依 severity 決定通知誰）。Azure Monitor managed Prometheus、Grafana 也吃同一份。"""
    L = [f"# FinPulse 告警規則（v{version}，由交接包自動產生；門檻取平台設定 settings/poc）",
         "# 對話類數字是資料庫的累計計數器，每台一樣 → 用 max()；這一台的數字（http、限流、斷路）→ 用 sum()／by instance。",
         "groups:", "  - name: finpulse", "    rules:"]
    for a in alerts(cfg):
        L += [f"      - alert: {a['name']}", f"        expr: {_q(a['expr'])}", f"        for: {a['for']}",
              f"        labels: {{severity: {a['severity']}, service: finpulse}}",
              f"        annotations: {{summary: {_q(a['what'])}}}"]
    return "\n".join(L) + "\n"


SCRAPE = """# Prometheus 抓取設定（片段）：放進 prometheus.yml 的 scrape_configs
# 平台設 FP_METRICS_TOKEN（放金鑰管理系統），這裡讀同一把金鑰的檔案。/metrics 不經員工單一登入。
- job_name: finpulse
  metrics_path: /metrics
  scheme: http            # 行內服務之間走 mTLS 時改 https
  authorization:
    type: Bearer
    credentials_file: /etc/prometheus/secrets/finpulse-metrics-token
  kubernetes_sd_configs:
    - role: pod
  relabel_configs:
    - source_labels: [__meta_kubernetes_pod_label_app]
      regex: finpulse
      action: keep
    - source_labels: [__meta_kubernetes_pod_container_port_number]
      regex: "8080"            # 直接抓平台本身（不經 sso-proxy）
      action: keep
"""


def _q(s):
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'
