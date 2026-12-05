"""正式上線檢查（主線 7，依 2026-12-01 審查 T3、2026-12-02 審查 V15）。

照「現在的設定」逐項檢查：如果這台以正式環境（FP_ENV=prod）啟動，會不會過。
- 「必要」沒過：FP_ENV=prod 時伺服器拒絕啟動（結束代碼 2），把沒過的項目印出來；
- 「建議」沒過：照常啟動，但畫面與啟動訊息列出來。
IT 可在部署流程裡先跑 `python server.py --check-prod`（只檢查、不啟動；結束代碼 0＝必要項全過、1＝有沒過）。

每一項只看「有沒有設、設成什麼種類」，不輸出金鑰、網址帳密等內容。
"""
import ipaddress
import json
import os
import re
import urllib.parse

from . import accounts, anchor, backup, connectors, identity, llm, ratelimit

MUST, SHOULD = "必要", "建議"


def prod_env(env=None):
    env = os.environ if env is None else env
    return (env.get("FP_ENV") or "").strip().lower() in ("prod", "production")


# 示範／測試環境本來就不會過的項目（畫面分開列，免得讓人以為是缺失）
DEMO_OK = {"auth_mode", "auth_pinned", "core_http", "no_simulate", "no_reset", "prod_flag", "no_demo_site", "no_backup_repo", "core_token", "voice_browser"}


def _item(group, iid, what, level, ok, now, need, fix):
    return {"group": group, "id": iid, "what": what, "level": level, "ok": bool(ok), "now": now, "need": need, "fix": fix, "demo_ok": iid in DEMO_OK}


def placeholder(v):
    """範本裡的佔位字（<請填入>、<行內…>）原封不動放進來，不算有設（獨立審查 M2）。"""
    v = str(v or "")
    return "<" in v or ">" in v or "請填入" in v


def url_ok(v, https=True):
    """合法的網址；正式環境要 https（只有同一台的 127.0.0.1／localhost，例如 sidecar，可以 http）。"""
    if not v or placeholder(v):
        return False
    u = urllib.parse.urlsplit(v.strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    return u.scheme == "https" or not https or u.hostname in ("127.0.0.1", "localhost", "::1")


def jwks_ok(v):
    v = (v or "").strip()
    if not v or placeholder(v):
        return False
    if v.startswith(("http://", "https://")):
        return url_ok(v)
    if v.startswith("{"):
        try:
            return bool(json.loads(v).get("keys"))
        except (ValueError, AttributeError):
            return False
    return os.path.isfile(v)


def cidrs(v):
    """FP_TRUSTED_PROXY_CIDRS：逗號分隔的位址或網段；格式不對的整份不算。"""
    out = []
    for part in (v or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            return []
    return out


HOST_RE = re.compile(r"^\.?[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*(:\d+)?$")


def checks(store, cfg, boot=None, env=None):
    """回傳每一項檢查。boot：啟動參數（simulate、reset）；env：環境變數（測試用，預設 os.environ）。"""
    env = os.environ if env is None else env
    boot = boot or {}
    out = []
    add = out.append

    # ---- 身分與登入
    m = accounts.mode(store)
    mname = {"demo": "示範模式（右上角可以切換成任何人）", "accounts": "帳號密碼", "sso": "行內單一登入（閘道）", "oidc": "行內單一登入（OIDC＋AD 群組）"}.get(m, m)
    add(_item("身分與登入", "auth_mode", "管理平台不是示範模式", MUST, m != "demo", mname,
              "帳號密碼或行內單一登入；示範模式任何人都能冒充主管核准變更", "設環境變數 FP_AUTH=oidc（行內單一登入）或 FP_AUTH=accounts"))
    if m == "oidc":
        from . import oidc as _oidc
        oc = _oidc.config()
        if env is not os.environ:
            oc = dict(oc, issuer=(env.get("FP_OIDC_ISSUER") or "").strip().rstrip("/"), client_id=(env.get("FP_OIDC_CLIENT_ID") or "").strip(),
                      secret=env.get("FP_OIDC_CLIENT_SECRET") or "", redirect=(env.get("FP_OIDC_REDIRECT") or "").strip(),
                      ca=(env.get("FP_OIDC_CA_FILE") or "").strip())
        bad = _oidc.problems(oc) + (["應用程式密鑰太短或是佔位字"] if oc["secret"] and (placeholder(oc["secret"]) or len(oc["secret"]) < 16) else [])
        add(_item("身分與登入", "oidc_config", "行內單一登入（OIDC）設定齊全", MUST, not bad, "；".join(bad) if bad else f"身分系統已設定、回呼網址 {'已固定' if oc['redirect'] else '由網址推算'}",
                  "issuer、應用程式代號與密鑰、https 回呼網址都設好", "設 FP_OIDC_ISSUER、FP_OIDC_CLIENT_ID、FP_OIDC_CLIENT_SECRET、FP_OIDC_REDIRECT"))
        grp = _oidc.mapping(cfg)
        add(_item("身分與登入", "oidc_groups", "AD 群組對應已換成行內實際群組", SHOULD, bool(grp) and not all(r["group"].startswith("SG-FinPulse-") for r in grp),
                  f"{len(grp)} 條對應" + ("（還是範例群組名稱）" if grp and all(r["group"].startswith("SG-FinPulse-") for r in grp) else ""),
                  "群組名稱用行內 AD 實際的群組，沒對到的一律不給權限", "帳號與權限 → 單一登入與 AD 群組，送高風險變更單"))
    pin = accounts.pinned()
    add(_item("身分與登入", "auth_pinned", "登入方式由部署設定固定", SHOULD, bool(pin), f"FP_AUTH={pin}" if pin else "沒有固定（畫面上可以切換）",
              "部署時指定，畫面上不能切回示範模式", "設 FP_AUTH"))
    jraw = (env.get(identity.JWKS_ENV) or "").strip()
    jwks = jwks_ok(jraw)
    sraw = env.get("FP_CUSTOMER_TOKEN_SECRET") or ""
    sec = bool(sraw) and not placeholder(sraw) and len(sraw) >= 32
    add(_item("身分與登入", "customer_token", "客戶身分權杖不是示範金鑰", MUST, jwks or sec,
              "公鑰驗章（RS256）" if jwks else "設了但不是可用的公鑰（佔位字、不是 https、找不到檔案或沒有金鑰）" if jraw else
              "共用金鑰（HS256）" if sec else "共用金鑰太短或是佔位字" if sraw else "示範金鑰：平台可以替任何客戶簽權杖",
              "App 登入系統簽發、平台只驗章", "設 FP_CUSTOMER_TOKEN_JWKS＝行內 IdP 的 jwks_uri"))
    add(_item("身分與登入", "customer_token_rs256", "客戶權杖用公鑰驗章，平台不能代簽", SHOULD, jwks and not sec,
              "公鑰驗章（RS256）" if jwks and not sec else "公鑰＋共用金鑰並存（過渡期）" if jwks else "沒有用公鑰",
              "平台只拿 IdP 公鑰，拿不到能簽權杖的金鑰", "只設 FP_CUSTOMER_TOKEN_JWKS，拿掉 FP_CUSTOMER_TOKEN_SECRET"))
    trusted = [c for c in (cfg.get("api_clients") or {}).values()
               if c.get("enabled", True) and c.get("identity", "trusted") != "token" and "cust" in (c.get("channels") or [])]
    add(_item("身分與登入", "api_identity", "客戶通路的 API 用戶端只認客戶權杖", MUST, not trusted,
              "、".join(c.get("name", c.get("id", "")) for c in trusted) + " 相信呼叫端帶來的客戶代號" if trusted else "客戶通路都要權杖（客服等行員通路由呼叫端驗證行員身分）",
              "客戶是誰由權杖決定，不收請求裡的客戶代號", "對外 API 頁把該用戶端的「客戶身分」改成權杖（走高風險變更單）"))

    # ---- 金鑰與稽核
    ak = env.get("FP_AUDIT_KEY") or ""
    ak_ok = len(ak) >= 32 and not placeholder(ak)
    add(_item("金鑰與稽核", "audit_key", "稽核紀錄用金鑰簽章", MUST, ak_ok,
              "已設定" if ak_ok else "是範本的佔位字" if placeholder(ak) else f"太短（{len(ak)} 字，至少 32）" if ak else "沒有金鑰（只拿到資料庫的人就能重算整條鏈）",
              "雜湊鏈用金鑰簽（至少 32 字的隨機值），改一筆就驗得出來", "設 FP_AUDIT_KEY（放金鑰管理系統，由環境變數注入）"))
    sk, sk_bad = anchor.sinks(env)
    add(_item("金鑰與稽核", "audit_anchor", "稽核鏈尾定期送到平台以外（外部錨點）", SHOULD, bool(sk) and not sk_bad,
              ("看不懂的設定：" + "、".join(sk_bad)) if sk_bad else ("送到 " + "、".join(anchor.describe(env))) if sk else "只存在同一個資料庫（最後幾筆被刪、整條重算抓不到）",
              f"每 {anchor.every(env) // 60} 分鐘與有新紀錄後 {anchor.MIN_GAP} 秒內，把鏈尾序號＋指紋送到日誌平台或 SIEM；刪尾、重算都比對得出來",
              "設 FP_AUDIT_ANCHOR=log（送進行內日誌平台；可再加 SIEM 的 https 網址或 file:/WORM 路徑）"))
    pub = llm.CONN.public()
    remember = bool(pub["cloud"].get("remember"))
    add(_item("金鑰與稽核", "llm_key_file", "模型金鑰不寫在本機檔案", MUST, not remember, "畫面上勾了「記在這台電腦」，金鑰寫在本機檔案" if remember else "只在記憶體或環境變數",
              "金鑰只從環境變數（金鑰管理系統）注入", "模型頁取消「記住金鑰」，改設 FP_LLM_API_KEY"))
    add(_item("金鑰與稽核", "core_token", "行內系統用服務帳號金鑰呼叫", SHOULD, connectors.mode() == "mock" or bool(env.get("FP_CORE_TOKEN")),
              "已設定" if env.get("FP_CORE_TOKEN") else ("還沒接行內系統" if connectors.mode() == "mock" else "沒有設定"),
              "呼叫行內閘道帶服務帳號憑證（或改用 mTLS）", "設 FP_CORE_TOKEN"))

    # ---- 對外連線
    allow = [a.strip().lower() for a in (env.get("FP_LLM_ALLOW") or "").split(",") if a.strip()]
    bad_allow = [a for a in allow if placeholder(a) or not HOST_RE.match(a)]
    add(_item("對外連線", "llm_allow", "模型只能連到核准的主機", MUST, bool(allow) and not bad_allow,
              "清單裡有佔位字或不是主機名稱" if bad_allow else f"允許 {len(allow)} 個主機（正式環境每次呼叫模型都比對）" if allow else "沒有允許清單（畫面上填的網址都會去連）",
              "只連行內 AI 閘道，不能被拿來探測內網", "設 FP_LLM_ALLOW＝行內 AI 閘道主機（逗號分隔）"))
    free = bool(((pub.get("free") or {}).get("enabled")))
    hosted = bool(env.get("RENDER") or env.get("FP_HOSTED"))
    add(_item("對外連線", "no_demo_site", "沒有用雲端示範站的設定", MUST, not hosted and not free,
              "雲端示範站設定（FP_HOSTED）" if hosted else "免費線上模型開著（內容會送到公司外面）" if free else "沒有",
              "內容不送到公司外的免費服務", "拿掉 FP_HOSTED；模型頁關掉免費線上模型"))
    bk = backup.config(env)
    add(_item("對外連線", "no_backup_repo", "測試紀錄不備份到 GitHub", MUST, not bk["ok"], "會備份到外部 repo" if bk["ok"] else "沒有",
              "正式資料用行內資料庫的備份機制", "拿掉 FP_BACKUP_REPO／FP_BACKUP_TOKEN"))
    voice = bool(((pub.get("voice") or {}).get("browser")))
    add(_item("對外連線", "voice_browser", "語音不送到瀏覽器廠商辨識", MUST, not voice, "瀏覽器雲端語音辨識開著（聲音會送到瀏覽器廠商）" if voice else "沒有",
              "語音只走行內語音模型", "拿掉 FP_VOICE_BROWSER=1；模型頁關掉瀏覽器語音辨識"))
    hdr = bool(env.get("FP_CLIENT_IP_HEADER") or env.get("FP_TRUSTED_PROXIES"))
    nets = cidrs(env.get("FP_TRUSTED_PROXY_CIDRS"))
    add(_item("對外連線", "client_ip", "在行內閘道後面也認得客戶的來源位址（只信任閘道）", SHOULD, hdr and bool(nets),
              ("讀代理標頭，只信任 " + "、".join(str(n) for n in nets[:3]) + ("…" if len(nets) > 3 else "") + " 來的連線") if hdr and nets else
              "設了代理標頭但沒設信任的閘道位址：標頭一律不採用" if hdr else "用連線位址（閘道後面大家會共用同一個上限）",
              "限流、登入鎖定依真正的來源；只有閘道帶來的標頭才採用（否則誰都能偽造）", "設 FP_CLIENT_IP_HEADER（閘道覆寫的標頭）＋FP_TRUSTED_PROXY_CIDRS（閘道的位址或網段）"))

    # ---- 資料
    cm = connectors.mode()
    curl = env.get("FP_CORE_URL") or ""
    add(_item("資料", "core_http", "客戶資料來自行內系統，不是模擬資料", MUST, cm == "http" and url_ok(curl),
              "接行內系統（HTTPS）" if cm == "http" and url_ok(curl) else "FP_CORE_URL 是佔位字、不是網址或不是 https" if cm == "http" else "模擬資料",
              "照介面規格以 https 呼叫行內閘道（這裡只檢查有沒有設好；合約測試要在該環境另外跑）", "設 FP_CORE_URL＝行內閘道網址，上線前跑 tools/connector_check.py 全過"))
    sim = int(boot.get("simulate") or 0)
    add(_item("資料", "no_simulate", "啟動時不產生模擬對話", MUST, not sim, f"啟動參數 --simulate {sim}" if sim else "沒有",
              "營運數字只有真的對話", "啟動指令拿掉 --simulate"))
    add(_item("資料", "no_reset", "啟動時不清空資料庫", MUST, not boot.get("reset"), "啟動參數 --reset（會清掉所有設定與紀錄）" if boot.get("reset") else "沒有",
              "正式資料庫只能由行內流程備份還原", "啟動指令拿掉 --reset"))
    add(_item("資料", "rate_limit", "每位使用者的上限有開", MUST, ratelimit.enabled(), "開" if ratelimit.enabled() else "FP_RATE_LIMIT=0 關掉了",
              "一個人狂送不會吃光伺服器與模型額度", "拿掉 FP_RATE_LIMIT"))
    from . import dbbackup, retention
    bc = dbbackup.config(env)
    same_disk = False
    if bc["on"] and store.path != ":memory:" and os.path.isdir(bc["dir"]):
        try:
            same_disk = os.stat(bc["dir"]).st_dev == os.stat(os.path.dirname(os.path.abspath(store.path))).st_dev
        except OSError:
            pass
    add(_item("資料", "db_backup", "資料庫每天備份到另一個位置", SHOULD, bc["on"] and not same_disk,
              ("備份目錄和資料庫在同一顆磁碟（磁碟壞了一起不見）" if same_disk else f"每天 {bc['hour']} 點備份到 FP_DB_BACKUP_DIR、留 {bc['keep']} 份")
              if bc["on"] else "沒有設（機器或磁碟壞了就救不回來）",
              "備份目錄在另一顆加密磁碟或網路儲存；正式換行內資料庫時改用其連續備份", "設 FP_DB_BACKUP_DIR；上線前在「系統架構 → 備份與還原」做一次還原演練"))
    wal = (store.q("PRAGMA journal_mode") or [{}])[0].get("journal_mode", "")
    add(_item("資料", "db_wal", "資料庫用 WAL 模式（當機不會寫一半、備份不擋發問）", SHOULD, wal == "wal" or store.path == ":memory:",
              "WAL" if wal == "wal" else "記憶體（測試）" if store.path == ":memory:" else f"{wal or '未知'}（FP_DB_WAL=0 關掉了？）", "WAL", "拿掉 FP_DB_WAL=0"))
    rp = retention.policy(cfg)
    add(_item("資料", "retention", "個資保存期限有開（到期的客戶對話自動去識別化、其他紀錄刪除）", SHOULD, bool(rp.get("enabled")),
              f"開：對話內容 {rp['days']['conv_content']} 天後去識別化、每天 {rp.get('run_hour', 3)} 點執行" if rp.get("enabled") else "關閉（到期的個資不會被清）",
              "天數經法遵核定；每天執行，超過 2 天沒跑會告警", "系統架構 →「個資保存期限」送出變更單（風控法遵核准）"))

    from . import integrity
    ir = integrity.report(cfg)
    add(_item("資料", "cfg_integrity", "設定沒有斷掉的參照（情境用到的詞、工具、通路都還在）", SHOULD, ir["ok"],
              f"{ir['refs']:,} 個參照全部對得上" if ir["ok"] else f"{ir['count']} 處找不到：" + "；".join(p["text"] for p in ir["problems"][:2]),
              "設定被刪或改壞時執行期不會報錯，而是悄悄答錯；變更單與搬遷單已經會擋新的斷點", "到「覆核與版本 → 設定體檢」看清單，用變更單補回或改掉"))

    # ---- 維運
    add(_item("維運", "prod_flag", "標明這是正式環境", MUST, prod_env(env), "FP_ENV=prod" if prod_env(env) else "沒有標明（下載原始碼等開發入口還開著）",
              "關掉下載原始碼；不合格就不啟動", "設 FP_ENV=prod"))
    alog = (env.get("FP_ACCESS_LOG") or "").strip().lower()
    add(_item("維運", "access_log", "存取紀錄（一行一筆 JSON、帶請求代號）", SHOULD, alog not in ("", "0", "off"),
              "開" if alog not in ("", "0", "off") else "關",
              "送進行內日誌平台，用請求代號對得上錯誤", "設 FP_ACCESS_LOG=json"))
    add(_item("維運", "otlp", "執行軌跡送行內監控", SHOULD, bool(env.get("OTEL_EXPORTER_OTLP_ENDPOINT") or env.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")),
              "已設定" if env.get("OTEL_EXPORTER_OTLP_ENDPOINT") or env.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") else "沒有（只在平台畫面看得到）",
              "OpenTelemetry 格式推送到行內 Collector", "設 OTEL_EXPORTER_OTLP_ENDPOINT"))
    mt = (env.get("FP_METRICS_TOKEN") or "").strip()
    mt_ok = len(mt) >= 24 and not placeholder(mt)
    add(_item("維運", "metrics", "營運數字給行內監控平台抓、設告警（/metrics）", SHOULD, mt_ok,
              "已開（要帶金鑰）" if mt_ok else "金鑰是佔位字或少於 24 字" if mt else "沒開（只在平台畫面看得到）",
              "Prometheus 每 30 秒抓一次；答得出來率、轉真人、P95、5xx、行內系統斷路有告警", "設 FP_METRICS_TOKEN（至少 24 字，少於 24 字 /metrics 不開；放金鑰管理系統），照交接包 03_部署範本/prometheus-*.yml 設定抓取與告警"))
    hooks = [u.strip() for u in (env.get("FP_ALERT_WEBHOOK") or "").split(",") if u.strip()]
    hooks_ok = bool(hooks) and all(u.lower().startswith("https://") and not placeholder(u) for u in hooks)
    mail_ok = bool((env.get("FP_ALERT_SMTP") or "").strip() and (env.get("FP_ALERT_MAIL_TO") or "").strip())
    add(_item("維運", "secalert_push", "資安告警直接推送給值班（Webhook／郵件）", SHOULD, hooks_ok or mail_ok,
              "已設定" if hooks_ok or mail_ok else "Webhook 不是 https 或是佔位字" if hooks else "沒有（只寫稽核紀錄，靠監控平台抓 /metrics 才會叫人）",
              "短時間查看多位客戶、稽核紀錄被動手腳、同一位客戶多次交易驗證作廢…平台自己送給資安值班，送不出去會重試並告警",
              "設 FP_ALERT_WEBHOOK（https，行內 SOC／Teams 的 incoming webhook）或 FP_ALERT_SMTP＋FP_ALERT_MAIL_TO；Webhook 要權杖就設 FP_ALERT_WEBHOOK_TOKEN"))
    return out


def report(store, cfg, boot=None, env=None):
    items = checks(store, cfg, boot, env)
    must_bad = [i for i in items if i["level"] == MUST and not i["ok"]]
    should_bad = [i for i in items if i["level"] == SHOULD and not i["ok"]]
    return {"prod": prod_env(env), "ok": not must_bad, "must_failed": len(must_bad), "should_failed": len(should_bad),
            "must_total": sum(1 for i in items if i["level"] == MUST), "should_total": sum(1 for i in items if i["level"] == SHOULD),
            "items": items}


def text(rep):
    """啟動時印在主控台的清單（白話）。"""
    lines = [f"正式上線檢查：必要 {rep['must_total'] - rep['must_failed']}／{rep['must_total']} 項通過、建議 {rep['should_total'] - rep['should_failed']}／{rep['should_total']} 項通過"]
    for i in rep["items"]:
        if not i["ok"]:
            lines.append(f"  {'✗' if i['level'] == MUST else '△'} [{i['level']}] {i['what']}：目前 {i['now']} → {i['fix']}")
    return "\n".join(lines)
