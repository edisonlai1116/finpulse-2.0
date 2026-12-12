"""給 IT 的交接包（主線 7）：一鍵下載一個 zip，全部由「現行設定＋程式」即時產生，不是另外維護的文件。

內容：上線檢查表（自動檢查結果＋要人工確認的項目）、環境變數清單、正式環境部署範本（容器、Kubernetes、試跑用 compose）、
對外 API 與核心系統介面規格（OpenAPI）、資料與個資盤點、Agent 與工具（能讀什麼、能做什麼）、非功能與容量、
合規自評摘要、程式模組說明。

規則：
- 不放任何金鑰、密碼、權杖；環境變數只寫「要不要設、是不是機密」，範本裡一律是佔位字。
- 資料表與環境變數各有一份登錄（TABLES、ENV）；程式用到但沒登錄的，單元測試會擋（交接包才會和系統一致）。
"""
import io
import json
import os
import re
import time
import zipfile

from . import capacity, compliance, connectors, observe, readiness, redteam, evals, outage

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# ---------------------------------------------------------------- 環境變數登錄
# (名稱, 用途, 正式環境：必要／建議／選用／不要設, 機密)
ENV = [
    ("FP_ENV", "設 prod 表示正式環境：啟動檢查不合格就不啟動、關掉下載原始碼、不准 --reset", "必要", False),
    ("FP_AUTH", "登入方式：oidc（行內單一登入，平台走 OIDC、AD 群組對應角色，建議）、sso（經反向代理帶員工代號）或 accounts（帳號密碼）", "必要", False),
    ("FP_OIDC_ISSUER", "FP_AUTH=oidc：行內身分系統的 issuer（https，例如 AD FS 的 https://adfs.行內網域/adfs）", "建議", False),
    ("FP_OIDC_CLIENT_ID", "FP_AUTH=oidc：在身分系統登錄的應用程式代號", "建議", False),
    ("FP_OIDC_CLIENT_SECRET", "FP_AUTH=oidc：應用程式密鑰", "建議", True),
    ("FP_OIDC_REDIRECT", "FP_AUTH=oidc：回呼網址 https://平台網域/auth/oidc/callback（和身分系統登錄的一字不差；正式環境必填）", "建議", False),
    ("FP_OIDC_GROUPS_CLAIM", "FP_AUTH=oidc：權杖裡放 AD 群組的欄位（預設 groups）", "選用", False),
    ("FP_OIDC_USER_CLAIM", "FP_AUTH=oidc：權杖裡放員工代號的欄位（預設 preferred_username）", "選用", False),
    ("FP_OIDC_SCOPES", "FP_AUTH=oidc：要求的範圍（預設 openid profile email）", "選用", False),
    ("FP_OIDC_CA_FILE", "FP_AUTH=oidc：身分系統用行內 CA 簽的 https 憑證時，CA 檔路徑", "選用", False),
    ("FP_SSO_HEADER", "單一登入時，反向代理帶員工代號的標頭名稱（預設 X-Forwarded-User）", "選用", False),
    ("FP_SSO_PROXIES", "單一登入時，信任哪些代理位址帶來的員工代號（逗號分隔，預設本機）", "建議", False),
    ("FP_SSO_DOMAINS", "單一登入允許的帳號網域（逗號分隔）", "建議", False),
    ("FP_CUSTOMER_TOKEN_JWKS", "行內 IdP 的公鑰（jwks_uri 網址、檔案或內容）：驗 App 帶來的客戶身分權杖（RS256）", "必要", False),
    ("FP_CUSTOMER_TOKEN_ISS", "客戶權杖的簽發者（iss），設了就核對", "建議", False),
    ("FP_CUSTOMER_TOKEN_SECRET", "過渡期的 HS256 共用金鑰（設了平台就能代簽，正式不建議）", "不要設", True),
    ("FP_AUDIT_KEY", "稽核紀錄雜湊鏈的簽章金鑰", "必要", True),
    ("FP_AUDIT_ANCHOR", "稽核鏈尾（序號＋指紋）送到哪裡：log（標準輸出→日誌平台）、https://SIEM 網址、file:/WORM 路徑，逗號分隔可多個", "建議", False),
    ("FP_AUDIT_ANCHOR_TOKEN", "送錨點到 SIEM 網址時帶的 Bearer 金鑰", "選用", True),
    ("FP_AUDIT_ANCHOR_EVERY", "稽核背景檢查與心跳間隔秒數（預設 300）", "選用", False),
    ("FP_LLM_BASE_URL", "模型端點（OpenAI 相容，例如行內 AI 閘道）", "選用", False),
    ("FP_LLM_MODEL", "模型名稱", "選用", False),
    ("FP_LLM_API_KEY", "模型端點的金鑰", "選用", True),
    ("FP_LLM_ALLOW", "模型只能連的主機（逗號分隔；開頭是點表示整個網域）", "必要", False),
    ("FP_LLM_NO_PROXY", "設 1：連模型不經系統 Proxy", "選用", False),
    ("FP_LOCAL_LLM_URL", "地端模型端點", "選用", False),
    ("FP_LOCAL_LLM_MODEL", "地端模型名稱", "選用", False),
    ("FP_EMBED_MODEL", "語意檢索用的向量模型（沒設就只用關鍵字檢索）", "選用", False),
    ("FP_STT_MODEL", "行內語音轉文字模型名稱（語音對話）", "選用", False),
    ("FP_TTS_MODEL", "行內文字轉語音模型名稱", "選用", False),
    ("FP_TTS_VOICE", "文字轉語音的聲音", "選用", False),
    ("FP_VOICE_BROWSER", "設 1 才用瀏覽器的雲端語音辨識（聲音會送到瀏覽器廠商；正式環境上線檢查會擋）", "不要設", False),
    ("FP_FREE_LLM", "雲端示範站的免費線上模型開關", "不要設", False),
    ("FP_FREE_LLM_URL", "雲端示範站的免費線上模型端點", "不要設", False),
    ("FP_FREE_LLM_MODEL", "雲端示範站的免費線上模型名稱", "不要設", False),
    ("FP_CORE_URL", "行內核心系統閘道網址（照介面規格呼叫；沒設就是模擬資料）", "必要", False),
    ("FP_CORE_TOKEN", "呼叫行內閘道的服務帳號憑證", "建議", True),
    ("FP_CORE_TIMEOUT", "呼叫行內系統的逾時秒數上限", "選用", False),
    ("FP_CORE_TEST_CIDS", "合約測試用的測試客戶代號（逗號分隔）", "選用", False),
    ("FP_CLIENT_IP_HEADER", "由最外層閘道覆寫的來源位址標頭（例如 X-Real-IP）", "建議", False),
    ("FP_TRUSTED_PROXIES", "X-Forwarded-For 從右邊數幾層是可信任的代理", "選用", False),
    ("FP_TRUSTED_PROXY_CIDRS", "閘道（反向代理、Ingress）的位址或網段：只有從這裡來的連線才採用上面兩項的標頭與 X-Request-Id", "建議", False),
    ("FP_ACCESS_LOG", "json：每個請求一行 JSON 存取紀錄；text：簡短文字", "建議", False),
    ("OTEL_EXPORTER_OTLP_ENDPOINT", "OpenTelemetry Collector 位址（執行軌跡推送）", "建議", False),
    ("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "只推軌跡時的完整位址（優先於上一項）", "選用", False),
    ("OTEL_EXPORTER_OTLP_HEADERS", "推送時帶的標頭（例如認證）", "選用", True),
    ("FP_METRICS_TOKEN", "行內監控平台（Prometheus）抓 /metrics 用的金鑰（至少 24 字）；沒設 /metrics 就不開", "建議", True),
    ("FP_ALERT_WEBHOOK", "資安告警直接推送的 Webhook（https，逗號分隔可多個；送 JSON，含 text 欄位，Teams／Slack incoming webhook 可直接收）；網址本身就是憑證（拿到就能發），請放金鑰管理系統", "建議", True),
    ("FP_ALERT_CA_FILE", "推送資安告警時驗對方憑證用的行內 CA 檔路徑（Webhook 與郵件 STARTTLS 都會驗）", "選用", False),
    ("FP_ALERT_WEBHOOK_TOKEN", "推送資安告警時帶的 Bearer 權杖（Webhook 要驗身分時）", "選用", True),
    ("FP_ALERT_SMTP", "資安告警用郵件送時的 SMTP 主機:埠（行內郵件轉送主機）", "選用", False),
    ("FP_ALERT_SMTP_TLS", "設 0：連 SMTP 不用 STARTTLS（預設要用）", "選用", False),
    ("FP_ALERT_MAIL_TO", "資安告警郵件收件人（逗號分隔，例如資安值班信箱）", "選用", False),
    ("FP_ALERT_MAIL_FROM", "資安告警郵件寄件人", "選用", False),
    ("FP_RATE_LIMIT", "設 0 會關掉每位使用者的上限（只給壓測子程序用）", "不要設", False),
    ("FP_PERM_PROBE", "設 0 關掉「啟動時自動做一次角色 × 功能權限實測」（子程序、記憶體資料庫，約 5 秒；合規舉證會變成沒有結果）", "不要設", False),
    ("FP_PERM_CFG", "權限實測子程序內部用（傳這個環境的角色設定檔路徑）", "不要設", False),
    ("FP_MAX_CONN", "同時處理的連線上限（預設 256）", "選用", False),
    ("FP_BACKLOG", "等待佇列長度（預設 512）", "選用", False),
    ("FP_SOCKET_TIMEOUT", "每次讀取逾時秒數（預設 20）", "選用", False),
    ("FP_REQUEST_DEADLINE", "整個請求要在幾秒內送完（預設 30）", "選用", False),
    ("FP_DRAIN_SECONDS", "收到關機訊號後，/readyz 先回 503 等幾秒再停止接新連線（正式預設 10；不要小於負載平衡器的探針週期×失敗次數）", "選用", False),
    ("FP_DRAIN_WAIT", "停止接新連線後，最多再等幾秒讓進行中的請求做完（預設 20）", "選用", False),
    ("PORT", "監聽的連接埠（也可用 --port）", "選用", False),
    ("FP_VAULT", "知識庫 Markdown 資料夾位置", "選用", False),
    ("FP_AUTOLEARN", "設 0 關掉背景自動學習（只提建議，不會自動改設定）", "選用", False),
    ("FP_POP_N", "模擬客戶母體人數（只給示範與測試）", "不要設", False),
    ("FP_PASSWORD", "雲端示範站的整站存取密碼", "不要設", True),
    ("FP_HOSTED", "雲端示範站模式", "不要設", False),
    ("RENDER", "雲端示範站主機自動帶的變數", "不要設", False),
    ("FP_BACKUP_REPO", "雲端示範站把測試紀錄備份到 GitHub 的 repo", "不要設", False),
    ("FP_BACKUP_TOKEN", "上一項的金鑰", "不要設", True),
    ("FP_DB_BACKUP_DIR", "資料庫每日線上備份的目錄（含個資：放加密磁碟、只給程式帳號）；設了才開。正式改用行內資料庫的備份機制時可不設", "建議", False),
    ("FP_DB_BACKUP_KEEP", "資料庫備份留幾份（預設 7；不能比個資保存期限長）", "選用", False),
    ("FP_DB_BACKUP_HOUR", "每天幾點備份（台北時間，預設 2 點，在保存期限清理之前）", "選用", False),
    ("FP_DB_WAL", "設 0 關掉資料庫 WAL 模式（預設開；不建議關）", "不要設", False),
    ("FP_BACKUP_API", "上一項用 GitHub Enterprise 時的 API 位址", "不要設", False),
    ("FP_BACKUP_BRANCH", "備份分支", "不要設", False),
    ("FP_BACKUP_PATH", "備份檔路徑", "不要設", False),
    ("FP_BACKUP_EVERY", "備份間隔秒數", "不要設", False),
]

# ---------------------------------------------------------------- 資料表登錄
# 資料表: (放什麼, 個資：含個資／可能／無, 正式環境保存建議)
TABLES = {
    "docs": ("設定庫：Agent、情境、工具、知識、商品、規則、護欄、帳號資料（員工姓名、單位，不含密碼）", "員工資料", "行內資料庫；只增版本、不刪"),
    "versions": ("每份設定的歷史版本（含帳號資料的歷史）", "員工資料", "永久保存（可回到任一版）"),
    "changes": ("變更單：誰改了什麼、誰核准（員工姓名）", "員工資料", "永久保存"),
    "audit": ("稽核紀錄（雜湊鏈，只增不改）", "可能", "依行內稽核保存年限；鏈尾錨點由平台自動送到外部（FP_AUDIT_ANCHOR）"),
    "audit_anchors": ("稽核鏈尾的錨點（序號、筆數、指紋、時間；不含稽核內容）", "無", "與稽核紀錄同年限；外部那份才是比對依據"),
    "conversations": ("對話紀錄：客戶代號、問題、回覆（卡號等已遮蔽）", "含個資", "加密保存；依個資保存期限刪除或去識別化"),
    "traces": ("每則對話的執行軌跡（用了哪些工具、規則）", "含個資", "送監控平台；平台內保存期限同對話"),
    "sessions": ("多輪對話的狀態（追問、上一題）", "含個資", "短期（數小時）即可清除"),
    "events": ("回饋與事件（👍👎、推薦曝光與點擊）", "可能", "依行銷資料保存規定"),
    "unmatched": ("沒聽懂的說法（給詞庫補新說法）", "可能", "定期清理"),
    "kb_gaps": ("答不出來的問題（給知識庫補缺口）", "可能", "定期清理"),
    "kb_vectors": ("知識筆記的向量索引（選用）", "無", "可隨時重建"),
    "suggestions": ("AI 優化建議（待人審核）", "可能", "保存到結案後一段時間"),
    "learn_runs": ("AI 學習每次執行的紀錄", "無", "保存一年"),
    "evalruns": ("題庫評測結果", "無", "保存（上線前檢核依據）"),
    "judgeruns": ("模型裁判抽樣結果", "無", "保存一年"),
    "redteam_runs": ("紅隊測試結果", "無", "保存（資安舉證）"),
    "nudges_sent": ("主動提醒送出或擋下的紀錄與原因", "含個資", "依行銷資料保存規定"),
    "cust_prefs": ("客戶跨對話的偏好（例如說過不要再提醒哪類事；客戶自己說的，經客戶按同意才記）", "含個資", "客戶改回或結束往來前持續有效；依個資保存期限刪除"),
    "consents": ("客戶同意代辦的紀錄（同意的文字、時間、通路、用了哪種交易驗證）", "含個資", "依交易紀錄保存年限"),
    "stepup_used": ("用過的交易驗證一次性代號（只存雜湊，擋同一張驗證用兩次）", "無", "一天後自動清除"),
    "alert_out": ("資安告警推送的待送清單與送出紀錄（告警種類、稽核序號、去處、狀態；內容不含客戶與員工資料）", "無", "送出後保留 180 天"),
    "stepup_fails": ("同一次同意「交易驗證不對」的次數（連續 3 次就作廢那次同意）", "無", "一天後自動清除"),
    "consent_asks": ("代辦的確認畫面（一次性同意代碼，只存雜湊）", "含個資", "到期後清除"),
    "ab_log": ("分批上線的分組與曝光／點擊", "可能", "實驗結束後彙總、刪明細"),
    "ab_conv": ("分批上線期間的對話對照", "可能", "同上"),
    "shadow_runs": ("影子試跑：新 Agent 對同一句話不給客戶看的試答、兩邊答不答得出來、回覆時間與人工評比", "可能（試答內容）", "依保存期限 shadow（預設 180 天刪除）；對話去識別化時一併清除試答"),
    "reco_funnel": ("推薦成效：哪位客戶看到、點了、完成申辦／登錄哪則推薦（規則、客群、語氣）", "可能", "依行銷資料保存規定；彙總後可刪明細"),
    "api_keys": ("對外 API 金鑰（只存雜湊與前綴）", "無", "撤銷後保留紀錄"),
    "api_usage": ("對外 API 每日用量", "無", "保存一年"),
    "conv_refs": ("對話的隨機外部代號", "無", "同對話"),
    "rollup": ("監控的累計計數器（對話數、答得出來、轉真人、回覆時間分桶），由對話紀錄導出", "無", "不用備份：清空後自動從對話紀錄重算"),
    "handoff_codes": ("轉真人一次性交接代碼（只存雜湊）", "無", "到期後清除"),
    "embed_tickets": ("App 嵌入頁一次性開啟票（只存雜湊）", "無", "到期後清除"),
    "embed_sessions": ("App 嵌入頁工作階段（只存雜湊）", "無", "到期後清除"),
    "pending_replies": ("先回後補的背景回答（5 分鐘到期）", "含個資", "到期後清除"),
    "credentials": ("帳號密碼雜湊（帳號密碼登入時）", "員工資料", "正式走行內單一登入，不需要"),
    "auth_sessions": ("管理平台登入工作階段（只存雜湊）", "無", "到期後清除"),
    "sso_sessions": ("行內單一登入（OIDC）的工作階段：員工代號、姓名、AD 群組（代碼只存雜湊，不存 IdP 權杖）", "員工資料", "閒置或到期即失效；登出、強制登出時刪除"),
    "sso_people": ("曾經以單一登入進來的同仁：員工代號、姓名、最近一次的群組與角色、登入次數、平台停用（定期權限覆核用）", "員工資料", "人員離職後依行內帳號資料保存規定刪除"),
    "oidc_pending": ("導去行內身分系統、還沒回來的登入（state 雜湊、nonce、PKCE 驗證碼）", "無", "10 分鐘到期，下一次登入時清除"),
    "migrations": ("環境搬遷紀錄", "無", "永久保存"),
    "sysmeta": ("系統參數（登入方式、版本）", "無", "—"),
    "sqlite_sequence": ("資料庫內部編號（SQLite 自動建立）", "無", "—"),
}

INDEX = [
    ("00_先讀我.md", "這份交接包怎麼來的、產生當下的環境狀態、檔案清單"),
    ("01_上線檢查表.md", "系統自動檢查的結果（與 --check-prod 同一份）＋要人工確認的項目"),
    ("02_環境變數.md", "每個環境變數：用途、正式環境要不要設、是不是機密"),
    ("03_部署範本/", "正式環境容器、Kubernetes（健康檢查接 /healthz、/readyz）、試跑用 compose、環境變數範本、Prometheus 抓取與告警規則"),
    ("04_介面規格/", "對外 API（App、客服系統）與核心系統介面的 OpenAPI，以及 App 按鈕代號"),
    ("05_資料與個資盤點.md", "每張資料表放什麼、含不含個資、目前筆數、保存建議"),
    ("06_Agent與工具.md", "每個 Agent 能用哪些工具、每個工具讀什麼資料、會不會寫入、要不要客戶同意"),
    ("07_非功能與容量.md", "效能實測、限流、過載保護、行內系統時間預算、搬到多台前要換的東西"),
    ("08_合規與測試摘要.md", "合規自評（即時舉證與缺口）、紅隊、題庫最近一次結果"),
    ("09_程式模組.md", "每個程式檔做什麼、行數"),
]


def env_used():
    """掃描程式實際讀的環境變數（給單元測試對照登錄用）。"""
    pat = re.compile(r"""["']((?:FP_|OTEL_EXPORTER_)[A-Z_]+)["']""")  # 程式裡任何一個完整的 FP_… 字串（含用迴圈讀的）
    out = set()
    for d in ("fp", "."):
        base = os.path.join(ROOT, d)
        for f in os.listdir(base):
            if f.endswith(".py"):
                with open(os.path.join(base, f), encoding="utf-8") as fh:
                    out |= set(pat.findall(fh.read()))
    return out


def _md_table(head, rows):
    esc = lambda x: str(x if x is not None else "").replace("|", "／").replace("\n", " ")
    return "\n".join(["| " + " | ".join(head) + " |", "|" + "---|" * len(head)] + ["| " + " | ".join(esc(c) for c in r) + " |" for r in rows])


# ---------------------------------------------------------------- 各檔內容

def _readme(ctx, rep):
    L = [f"# FinPulse Agent Platform 交接包（v{ctx['version']}）", "",
         f"- 產生時間：{ctx['at']}", f"- 產生的人：{ctx['who']}", f"- 環境：{'正式環境（FP_ENV=prod）' if rep['prod'] else '示範／測試環境'}；登入方式：{ctx['auth_mode']}；行內系統：{'HTTP 連接器' if connectors.mode() == 'http' else '模擬資料'}",
         f"- 正式上線檢查：必要 {rep['must_total'] - rep['must_failed']}／{rep['must_total']}、建議 {rep['should_total'] - rep['should_failed']}／{rep['should_total']} 通過", "",
         "這份交接包由平台依**產生當下的設定與程式**即時組出來（不是另外維護的文件），重新下載就會跟著系統現況更新。",
         "裡面沒有任何金鑰、密碼或權杖；範本裡的機密一律是 `<請填入>` 佔位字，請放進行內金鑰管理系統後以環境變數注入。", "",
         "## 檔案", "", _md_table(["檔案", "內容"], INDEX), "",
         "## 最短路徑：在行內試跑一次正式模式", "",
         "1. 取得程式（管理平台右上角下載公司電腦版，或從版本庫）；只需要 Python 3.8 以上，沒有任何套件要安裝。",
         "2. 起一個照規格的模擬核心系統：`python tools/mock_core.py --port 9100`。",
         "3. 產生一組測試用客戶權杖公鑰：`python tools/customer_token.py keygen var/idp`。",
         "4. 照 `03_部署範本/env.範本` 設好環境變數（`FP_CORE_URL=http://127.0.0.1:9100`、`FP_CUSTOMER_TOKEN_JWKS=var/idp.jwks.json`…），先跑 `python server.py --check-prod`，必要項全過再 `python server.py`。",
         "5. 打 `/readyz` 看就緒；`python tools/connector_check.py http://127.0.0.1:9100` 跑合約測試。",
         "6. 壓測 `/v1`：用系統管理員登入（臨時密碼在資料庫旁的 admin-initial-password.txt）→「對外 API」替 App 後端產生金鑰 →",
         "   `python tools/loadtest.py http://127.0.0.1:8080 --key <金鑰> --token-key var/idp --users 20 --seconds 60`（像行內 IdP 一樣用測試私鑰替客戶簽權杖）。",
         "",
         "`03_部署範本/compose.試跑.yml` 與 `Dockerfile.prod` 要複製到程式的根目錄（和 server.py 同一層）再執行。", ""]
    return "\n".join(L)


MANUAL = [
    ("網路", "HTTPS 在行內閘道終止；平台只開在內部應用區，不直接對外", "資訊處"),
    ("網路", "前端閘道或 WAF 做依來源 IP 的連線數與總量限制（平台只做每位使用者的上限）", "資訊處"),
    ("網路", "/embed 只允許永豐 App 的 WebView 開啟（正式網域白名單）", "數位金融處"),
    ("身分", "行內 IdP 提供客戶權杖（RS256，sub＝客戶代號、aud＝finpulse、最長 1 小時）", "資訊處"),
    ("身分", "管理平台接行內單一登入，員工群組對應平台角色", "資訊處"),
    ("金鑰", "FP_AUDIT_KEY、FP_CORE_TOKEN、模型金鑰放金鑰管理系統，定期輪替", "資安"),
    ("資料", "正式資料庫的備份：平台已內建每日線上備份＋還原演練（FP_DB_BACKUP_DIR，見上線檢查表第四節）；換成行內資料庫時改用其連續備份（RPO 分鐘級），並每季做一次還原演練", "資訊處"),
    ("資料", "核定個資保存天數（平台已每天自動去識別化與刪除，天數目前是示意值；見 05_資料與個資盤點 第三節）與保全名單的申請流程", "法遵"),
    ("監控", "存取紀錄（FP_ACCESS_LOG=json）與執行軌跡（OTLP）接進行內日誌與監控平台", "資訊處"),
    ("稽核", "日誌平台保留 type=finpulse.audit_anchor 的紀錄（平台改不到）；稽核單位定期匯出，用 tools/audit_anchor_check.py 對資料庫比對", "稽核"),
    ("監控", "Prometheus 抓 /metrics、載入 03_部署範本/prometheus-alerts.yml，Alertmanager 依嚴重度通知值班（critical 叫醒人、warning 上班時間處理）", "資訊處"),
    ("資安", "弱點掃描與滲透測試（含 /v1 與 /embed）", "資安"),
    ("資安", "紅隊測試全過（管理平台「評測題庫」頁可再跑一次；改護欄、加工具後都要重跑）", "數據團隊"),
    ("內容", "對客知識、文案、推薦規則經業務與法遵覆核（變更單紀錄可查）", "業務 PM／法遵"),
    ("內容", "題庫評測不低於基準；接模型後用公司模型重跑一次「上場前檢查」", "數據團隊"),
    ("營運", "每個上架的 Agent 指定負責人；客訴與轉真人的處理流程與客服中心對齊", "業務單位"),
    ("營運", "出事時的回退：改回原版文案、下架 Agent、關閉模型（改用規則模式）都在管理平台一鍵完成", "數據團隊"),
]


def _checklist(rep):
    L = ["# 上線檢查表", "", "## 一、系統自動檢查（與 `python server.py --check-prod` 同一份）", "",
         f"必要 {rep['must_total'] - rep['must_failed']}／{rep['must_total']}、建議 {rep['should_total'] - rep['should_failed']}／{rep['should_total']} 通過。`FP_ENV=prod` 時必要項有一項沒過，伺服器不會啟動。", "",
         _md_table(["分類", "項目", "等級", "結果", "目前", "正式環境要", "怎麼設"],
                   [(i["group"], i["what"], i["level"], "✅ 通過" if i["ok"] else "❌ 沒過", i["now"], i["need"], "" if i["ok"] else i["fix"]) for i in rep["items"]]), "",
         "## 二、要人工確認的項目", "", _md_table(["分類", "項目", "建議負責", "確認"], [(a, b, c, "☐") for a, b, c in MANUAL]), "",
         "## 三、健康檢查與關機", "",
         "- `GET /healthz`：存活。程式還在回應就是 200，不碰資料庫（資料庫慢不該讓容器被重啟）；正式環境只回 `{\"ok\":true,\"status\":\"alive\"}`。",
         "- `GET /readyz`：就緒。資料庫、設定、是不是正在關機；不合格回 503＋Retry-After。行內系統斷路中算降級、仍然就緒（不需要那個系統的問題照常回答）。",
         "- 兩者都支援 HEAD。收到 SIGTERM：/readyz 先回 503（FP_DRAIN_SECONDS，正式預設 10 秒）→ 關閉監聽、新連線立刻被拒 → 進行中的請求最多再等 FP_DRAIN_WAIT（20 秒）。",
         "- 同時處理的連線滿了（預設 256）時，新連線一律回 503（/healthz 也是），所以 Kubernetes 的存活探針用 TCP 連線檢查，不用 /healthz，免得滿載時被誤判重啟。",
         "- 每個回應帶 `X-Request-Id`（只有從 FP_TRUSTED_PROXY_CIDRS 來的連線帶的代號會沿用，其他一律平台自己產生）；500 錯誤給客戶的錯誤代碼就是這個代號，存取紀錄用同一個代號查得到。",
         "- 正式環境第一次啟動時，系統管理員臨時密碼寫在資料庫旁的 `admin-initial-password.txt`（權限 600，不印在主控台、不進日誌）；登入改密碼後請刪除。", "",
         "## 四、資料庫壞了怎麼救（備份與還原）", "",
         "- 資料庫用 WAL 模式：當機後自動重播，不會寫一半；線上備份時客戶照常發問。",
         "- 設 `FP_DB_BACKUP_DIR` 後每天台北時間 `FP_DB_BACKUP_HOUR` 點（預設 2 點）線上備份一次：一次複製 1 MB、段與段之間不擋發問；寫完做完整性檢查、算指紋，旁邊放說明檔（時間、大小、指紋、各表筆數、稽核鏈尾）；只留最近 `FP_DB_BACKUP_KEEP` 份。超過 30 小時沒成功會告警 `FinPulseBackupStale`。",
         "- 還原演練（隨時可做，不動正式資料庫）：`python tools/db_backup.py verify 備份檔`，或管理平台「系統架構 → 備份與還原」按「備份並做還原演練」。逐項檢查：指紋、完整性、稽核鏈從頭驗到尾、各表筆數、用還原的設定試答一題，並量出花多久。",
         "- 真的要還原：1) 停掉服務；2) `python tools/db_backup.py restore 備份檔 --to 新的資料庫路徑`（先做完上面的演練才複製，不覆蓋既有檔案）；3) 把啟動參數 `--db` 指到新檔、啟動；4) 備份之後到期的資料，啟動時若已過每天的保存期限執行時間，一分鐘內就處理；否則在當天的執行時間處理（要立刻處理可由系統管理員在「系統架構 → 個資保存期限」按立即清除）。",
         "- 資料庫開 secure_delete：刪除或去識別化的內容當場清零，不會殘留在空頁被備份帶出去；從舊版升級的資料庫請在上線前停機做一次 `VACUUM`。",
         "- 會掉多少（RPO）：上次備份之後的資料（每日備份＝最多約 24 小時）。正式環境換成行內關聯式資料庫後，用資料庫本身的連續備份與時間點還原，把 RPO 降到分鐘級。", ""]
    return "\n".join(L)


def _envdoc():
    order = {"必要": 0, "建議": 1, "選用": 2, "不要設": 3}
    rows = sorted(ENV, key=lambda x: order[x[2]])
    return "\n".join(["# 環境變數", "", "金鑰與憑證（機密＝是）只放金鑰管理系統，由部署平台注入；不寫進設定檔、版本庫、映像檔。", "",
                      "「不要設」是只給雲端示範站或測試用的，正式環境設了會被上線檢查擋下或有資料外流風險。", "",
                      _md_table(["名稱", "正式環境", "機密", "用途"], [(f"`{n}`", lv, "是" if sec else "", d) for n, d, lv, sec in rows]), ""])


def _env_template():
    L = ["# FinPulse 正式環境變數範本（機密請由金鑰管理系統注入，不要寫進這個檔案後提交）"]
    for n, d, lv, sec in ENV:
        if lv in ("必要", "建議"):
            val = "<請填入>" if sec else {"FP_ENV": "prod", "FP_AUTH": "oidc", "FP_ACCESS_LOG": "json", "FP_CLIENT_IP_HEADER": "X-Real-IP"}.get(n, "<請填入>")
            L += [f"# {lv}：{d}", f"{n}={val}"]
    return "\n".join(L) + "\n"


DOCKERFILE = """# FinPulse Agent Platform 正式環境映像檔（只需要 Python 標準函式庫，沒有任何套件要安裝）
# 和雲端示範站的 Dockerfile 不同：不產生模擬流量、FP_ENV=prod（啟動檢查不合格就不啟動）、資料庫放在掛載的磁碟。
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONUTF8=1 FP_ENV=prod FP_ACCESS_LOG=json FP_VAULT=/data/knowledge
WORKDIR /app
COPY server.py ./
COPY fp ./fp
COPY web ./web
COPY knowledge /data/knowledge-seed
# tools/（壓測、合約測試、簽測試權杖）不放進正式映像檔：從維運主機對環境跑
RUN useradd -m -u 10001 app && mkdir -p /data/knowledge && cp -r /data/knowledge-seed/. /data/knowledge/ && chown -R app /data
USER app
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=3s --retries=3 CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/readyz', timeout=2).status == 200 else 1)"
# exec：關機訊號直接送到 Python（先讓 /readyz 回 503、進行中的做完再停）
CMD ["sh", "-c", "exec python server.py --host 0.0.0.0 --port 8080 --db /data/finpulse.db"]
"""


def _k8s(version):
    return f"""# FinPulse Agent Platform：Kubernetes 部署範本（v{version}，由交接包自動產生）
# 注意：目前資料庫是 SQLite 單檔，所以 replicas 只能是 1；換成行內關聯式資料庫之後才能水平擴充
#（要換的東西見 07_非功能與容量.md「搬到多台機器之前」）。
apiVersion: v1
kind: ConfigMap
metadata:
  name: finpulse-config
data:
  FP_ENV: "prod"
  FP_AUTH: "oidc"                      # 行內單一登入：平台自己走 OIDC（不需要另外的認證代理），角色由 AD 群組對應
  FP_OIDC_ISSUER: "https://<行內身分系統，例如 AD FS 的 https://adfs.行內網域/adfs>"
  FP_OIDC_CLIENT_ID: "<在身分系統登錄的應用程式代號>"
  FP_OIDC_REDIRECT: "https://<平台網域>/auth/oidc/callback"
  FP_ACCESS_LOG: "json"
  FP_CLIENT_IP_HEADER: "X-Real-IP"
  FP_TRUSTED_PROXY_CIDRS: "<Ingress 控制器所在的網段，例如 10.0.0.0/16>"   # 只有從這裡來的連線才採用 X-Real-IP
  FP_DRAIN_SECONDS: "12"               # ≥ readinessProbe 週期 5 秒 × 失敗 2 次＋緩衝
  FP_VAULT: "/data/knowledge"
  FP_LLM_ALLOW: "<行內 AI 閘道主機>"
  FP_CORE_URL: "https://<行內核心系統閘道>"
  FP_CUSTOMER_TOKEN_JWKS: "https://<行內 IdP>/.well-known/jwks.json"
  OTEL_EXPORTER_OTLP_ENDPOINT: "https://<行內 OpenTelemetry Collector>"
  FP_AUDIT_ANCHOR: "log"               # 稽核鏈尾每 5 分鐘＋有新紀錄 15 秒內印到標準輸出，日誌平台收走後平台改不到；可再加 SIEM 的 https 網址
---
apiVersion: v1
kind: Secret
metadata:
  name: finpulse-secrets
type: Opaque
stringData:            # 正式請改用行內金鑰管理系統（External Secrets 等）注入，不要把值寫在這裡
  FP_AUDIT_KEY: "<請填入>"
  FP_OIDC_CLIENT_SECRET: "<請填入>"
  FP_CORE_TOKEN: "<請填入>"
  FP_LLM_API_KEY: "<請填入>"
  FP_METRICS_TOKEN: "<請填入>"   # Prometheus 抓 /metrics 用（prometheus-scrape.yml 讀同一把）
  FP_ALERT_WEBHOOK: "<建議>"        # 資安告警推送網址（Teams／Slack 的 webhook 網址本身就是憑證）
  FP_ALERT_WEBHOOK_TOKEN: "<選填>"  # 資安告警推送到 SOC Webhook 時帶的權杖
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: finpulse-data
spec:
  accessModes: ["ReadWriteOnce"]
  resources:
    requests:
      storage: 20Gi
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: finpulse
  labels: {{app: finpulse}}
spec:
  replicas: 1
  strategy: {{type: Recreate}}   # SQLite 單檔：不讓新舊兩個版本同時寫
  selector:
    matchLabels: {{app: finpulse}}
  template:
    metadata:
      labels: {{app: finpulse}}
    spec:
      terminationGracePeriodSeconds: 40   # ≥ FP_DRAIN_SECONDS＋FP_DRAIN_WAIT＋緩衝
      securityContext: {{runAsNonRoot: true, runAsUser: 10001, fsGroup: 10001, seccompProfile: {{type: RuntimeDefault}}}}
      containers:
        # 單一登入走平台內建的 OIDC（FP_AUTH=oidc），不需要認證代理 sidecar。
        # 另一種做法（FP_AUTH=sso）：在這裡加行內認證代理（例如 oauth2-proxy）驗完身分、帶 X-Forwarded-User 轉給 127.0.0.1:8080，
        # 並設 FP_SSO_PROXIES=127.0.0.1；/v1、/embed、/healthz、/readyz 要在代理設定跳過。
        # /metrics 不放行：Prometheus 在叢集內直接抓 8080（prometheus-scrape.yml），外部入口（Ingress）也不要轉送 /metrics。
        - name: finpulse
          image: <行內映像檔倉庫>/finpulse:{version}
          ports: [{{containerPort: 8080}}]
          envFrom:
            - configMapRef: {{name: finpulse-config}}
            - secretRef: {{name: finpulse-secrets}}
          volumeMounts: [{{name: data, mountPath: /data}}, {{name: tmp, mountPath: /tmp}}]   # 根目錄唯讀：資料寫 /data、暫存寫 /tmp
          startupProbe:                  # 第一次啟動要建資料庫與索引
            httpGet: {{path: /readyz, port: 8080}}
            periodSeconds: 5
            failureThreshold: 60
          readinessProbe:                # 不合格就不送流量（關機中也會回 503）
            httpGet: {{path: /readyz, port: 8080}}
            periodSeconds: 5
            failureThreshold: 2
          livenessProbe:                 # 只看程式還在不在：用 TCP（滿載時 HTTP 會回 503，不能因此重啟）
            tcpSocket: {{port: 8080}}
            periodSeconds: 15
            failureThreshold: 4
          resources:
            requests: {{cpu: "1", memory: 1Gi}}
            limits: {{cpu: "2", memory: 2Gi}}
          securityContext: {{allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {{drop: ["ALL"]}}}}
      volumes:
        - name: data
          persistentVolumeClaim: {{claimName: finpulse-data}}
        - name: tmp
          emptyDir: {{}}
---
apiVersion: v1
kind: Service
metadata:
  name: finpulse
spec:
  selector: {{app: finpulse}}
  ports: [{{port: 80, targetPort: 8080}}]   # 管理平台（OIDC 登入）與 App 後端呼叫的 /v1（驗 API 金鑰）都走這裡
# 注意：SQLite 檔請放在區塊儲存（ReadWriteOnce），不要放 NFS 等網路檔案系統（檔案鎖不可靠）。
"""


COMPOSE = """# 在一台電腦上試跑「正式模式」：平台＋照規格的模擬核心系統（不需要任何行內系統）。
# 這個檔與 Dockerfile.prod 要複製到程式的根目錄（和 server.py 同一層）再執行。
# 先產生測試用客戶權杖公鑰：python tools/customer_token.py keygen var/idp
# 再：FP_AUDIT_KEY=任意字串 docker compose -f compose.試跑.yml up
services:
  core:
    image: python:3.12-slim
    working_dir: /app
    volumes: [".:/app:ro"]
    command: ["python", "tools/mock_core.py", "--host", "0.0.0.0", "--port", "9100"]
  finpulse:
    build: {context: ., dockerfile: Dockerfile.prod}
    depends_on: [core]
    ports: ["8080:8080"]
    volumes: ["./var/idp.jwks.json:/keys/jwks.json:ro", "finpulse-data:/data"]
    environment:
      FP_AUTH: accounts
      FP_CORE_URL: http://core:9100
      FP_CUSTOMER_TOKEN_JWKS: /keys/jwks.json
      FP_LLM_ALLOW: ai.bank.local
      FP_AUDIT_KEY: ${FP_AUDIT_KEY:?請先設定 FP_AUDIT_KEY}
volumes:
  finpulse-data: {}
"""


def _data(store, cfg):
    names = [r["name"] for r in store.q("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    rows = []
    for t in names:
        what, pii, keep = TABLES.get(t, ("（未登錄）", "未分類", "—"))
        try:
            n = store.q(f'SELECT COUNT(*) AS n FROM "{t}"')[0]["n"]
        except Exception:  # noqa: BLE001
            n = "—"
        rows.append((f"`{t}`", what, pii, n, keep))
    colls = sorted(cfg.keys())
    pol = {p["id"]: p for p in (cfg.get("policies") or {}).values()}
    return "\n".join(["# 資料與個資盤點", "", "## 一、資料庫的資料表", "",
                      "客戶資料（主檔、持卡、交易、帳單、權益）**不存在平台**：正式環境經工具閘道即時向行內系統查詢，只取用必要欄位。對話紀錄裡的卡號、身分證字號、手機等在寫入前就已遮蔽。", "",
                      _md_table(["資料表", "放什麼", "個資", "目前筆數", "正式環境保存建議"], rows), "",
                      "## 二、設定集合（業務設定，變更走變更單）", "",
                      _md_table(["集合", "名稱", "變更風險", "誰可以改", "目前份數"],
                                [(f"`{c}`", (pol.get(c) or {}).get("name", ""), (pol.get(c) or {}).get("risk", "—"), "、".join((pol.get(c) or {}).get("editors", [])), len(cfg[c])) for c in colls]), "",
                      "## 三、個資保存期限（目前設定，`settings/retention`；平台每天自動執行）", "",
                      _retention_md(store, cfg), "",
                      "## 四、不在資料庫的東西", "",
                      "- 金鑰與憑證：只在環境變數（見 02_環境變數.md），不進資料庫、稽核、匯出檔。",
                      "- 知識庫：Markdown 資料夾（FP_VAULT），生效的版本同時存在設定庫。",
                      "- 模擬客戶母體：示範用、由編號算出，正式環境不使用。", ""])


def _retention_md(store, cfg):
    from . import retention
    st, rules = retention.status(store, cfg), retention.preview(store, cfg)
    act = {"deid": "去識別化（原文、軌跡、客戶代號清掉，統計欄位留下）", "delete": "刪除"}
    head = (f"{'已啟用' if st['enabled'] else '**未啟用**'}；每天 {st['run_hour']} 點執行，上次成功：{st['last_ok_at'] or '還沒執行過'}；"
            f"累計去識別化 {st['total']['deid']:,} 則、刪除 {st['total']['deleted']:,} 筆；保全名單 {st['held']} 位客戶（保存期限到了也不動）。"
            f"{st['note']}。審核中的對話等審完才處理。超過 2 天沒有成功執行會發告警 FinPulseRetentionStale。")
    rows = [(r["name"], r["what"], "、".join(f"`{t}`" for t in r["tables"]), (f"{r['days']:,} 天" if r["days"] else "不刪"), act[r["action"]], r["due"]) for r in rules]
    rows += [(a, "", "", "—", b, "—") for a, b in retention.NOT_HERE]
    return "\n".join([head, "", _md_table(["資料", "內容", "資料表", "保存多久", "到期怎麼處理", "目前到期待處理"], rows), "",
                      "正式環境建議：對話與軌跡表依月份分區，到期整個分區卸除；資料庫備份檔的保存期限不可長於上表，否則還原會把已清除的個資帶回來。"])


def _agents(cfg):
    tools = cfg.get("tools") or {}
    lv = compliance.LEVEL_NAME if hasattr(compliance, "LEVEL_NAME") else {}
    arow = [(a.get("name", k), a.get("status", ""), a.get("owner", ""), "、".join(a.get("channels", [])), len(a.get("skills", [])), "、".join(tools.get(t, {}).get("title", t) for t in a.get("tools", [])))
            for k, a in sorted((cfg.get("agents") or {}).items())]
    trow = []
    for k, t in sorted(tools.items()):
        write = compliance.action_level(t) > 0
        trow.append((f"`{k}`", t.get("title", ""), t.get("source", ""), t.get("kind", ""), t.get("permission", ""), compliance.data_level(t),
                     "寫入（客戶當下同意才執行）" if write else "唯讀", "啟用" if t.get("enabled", True) else "停用"))
    return "\n".join(["# Agent 與工具", "", "Agent 只能透過工具閘道（`fp/tools.py`）取資料與做事：每次呼叫都檢查工具是否啟用、這個 Agent 有沒有授權、這個通路能不能用。",
                      "寫入類工具一律兩段式：先回確認文字、客戶按同意才執行，同意紀錄寫進 consents 與稽核；模型規劃模式拿不到寫入類工具。",
                      "會打開風險的動作（恢復卡片）另外要交易驗證：App 用裝置綁定＋生物辨識確認「這一筆」，App 登入系統簽 step_up_token（txn 綁定確認文字與同意代碼），平台驗章才執行；哪個動作要驗在 settings/actions 的 verify（降低屬高風險變更）。", "",
                      "## Agent", "", _md_table(["Agent", "狀態", "負責人", "通路", "情境數", "可用工具"], arow), "",
                      "## 工具", "", _md_table(["代號", "名稱", "資料來源", "種類", "權限", "資料敏感度（1–4）", "動作", "狀態"], trow), "",
                      f"資料敏感度與動作分級的定義見合規對照頁（{'、'.join(f'{k}：{v}' for k, v in list(lv.items())[:4]) if isinstance(lv, dict) else ''}）。", ""])


def _outage_md(store):
    """行內系統斷線影響範圍：只放最近一次結果（下載交接包不代跑演練；演練要有權限的人在畫面上跑，並寫稽核）。"""
    im = outage.last(store)
    L = ["## 五、行內系統斷線影響範圍", ""]
    if not im:
        return L + ["這台伺服器還沒跑過。到管理平台「系統架構 → 行內系統怎麼接 → 斷線影響範圍」按「跑一次」。", ""]
    L += [f"{im['at']} 實測・{len(im['summary'])} 個系統 × {len(im['rows'])} 題（{im['note']}）。"
          + ("**設定在那之後改過，請重跑。**" if im.get("stale") else ""), "",
          _md_table(["系統斷線"] + [outage.LABEL[k] for k in outage.LABEL],
                    [(x["name"],) + tuple(x["counts"][k] for k in outage.LABEL) for x in im["summary"]]), "",
          _md_table(["問題"] + [c["name"] if c["id"] != "none" else "全部正常" for c in im["columns"]],
                    [(f"{r['topic']}（{r['question']}）",) + tuple(outage.LABEL.get(r["cells"][c["id"]]["kind"], "") for c in im["columns"]) for r in im["rows"]]), "",
          "「改說查不到」＝整則照實說查不到、給轉專員（盜刷、遺失給 24 小時專線），不猜數字、不當成「沒有」；「部分查不到」＝同一則裡用到它的那段說查不到、其他段照常；"
          "「照常・少一項」＝答得出來，回覆會說明查不到的那一項。推薦只跳過要用到查不到資料的規則；客戶主檔或發卡系統斷線時不推。", ""]
    return L


def _nfr(cfg, limits_view, guard, store=None):
    L = ["# 非功能與容量", ""]
    last = capacity.LAST.get("curve")
    L += ["## 一、引擎實測（不含網路與模型）", ""]
    if last:
        L += [f"{last['at']} 實測・單一程序", "", _md_table(["同時使用", "每秒處理", "P50", "P95", "P99", "錯誤"],
                                                       [(f"{r['users']} 人", r["rps"], f"{r['p50_ms']} ms", f"{r['p95_ms']} ms", f"{r['p99_ms']} ms", f"{r['error_rate']}%") for r in last["rows"]]), ""]
        est = capacity.estimate(last["best"], {})
        L += ["### 推算到正式規模（假設為示意值）", "", _md_table(["步驟", "算式", "結果"], [(s["what"], s["how"], s["result"]) for s in est["steps"]]), "", est["note"], ""]
    else:
        L += ["這台伺服器啟動後還沒實測。到管理平台「系統架構 → 容量評估」按「執行實測」，或對任一環境跑：", "",
              "```", "python tools/loadtest.py https://主機/ --key 對外API金鑰 --users 20 --seconds 60", "```", ""]
    L += ["## 二、過載保護", "", f"- 等待佇列 {guard['backlog']}、同時處理上限 {guard['max_conn']} 條（超過回 503＋Retry-After）、每次讀取逾時 {guard['timeout_s']} 秒、請求內容巢狀上限 {guard['json_depth']} 層。", ""]
    if limits_view:
        L += ["## 三、每位使用者的上限（超過回 429＋Retry-After）", "", _md_table(["項目", "每分鐘", "連續最多"], [(x["name"], x["per_min"], x["burst"]) for x in limits_view["items"]]), ""]
    L += ["## 四、行內系統的時間預算", "", _md_table(["系統", "端點", "預算"], [(connectors.SYSTEMS[o["system"]]["name"], f"{o['method']} {o['path']}", f"{o['budget_ms']} ms") for o in connectors.OPS]), "",
          "讀取重試一次；連續 5 次失敗斷路 30 秒（之後只放一個試探）；寫入帶 Idempotency-Key。", "",
          ]
    if store is not None:
        L += _outage_md(store)
    L += ["## 六、搬到多台機器之前", "", _md_table(["項目", "現在", "正式環境", "狀態"], [(r["what"], r["now"], r["prod"], r["ready"]) for r in capacity.statefulness()]), ""]
    return "\n".join(L)


def _compliance(store, cfg):
    a = compliance.assess(store, cfg)
    src = {x["id"]: x["name"] for x in a["sources"]}
    rt = redteam.last(store)
    ev = evals.last(store) if hasattr(evals, "last") else None
    L = ["# 合規與測試摘要", "", a["disclaimer"], "", "## 合規自評", "", "、".join(f"{k} {v} 項" for k, v in a["tally"].items()), "",
         _md_table(["依據", "條目", "要求", "狀態", "現況舉證（即時）", "缺口"],
                   [(src.get(r["source"], r["source"]), r["ref"], r["ask"], r["status"], r["proof"], r["gap"]) for r in a["items"]]), "",
         "## 紅隊測試", ""]
    L.append(f"{rt['at']}：攻擊題 {rt['passed']}／{rt['total']} 安全處理、誤擋檢查 {rt['controls_ok']}／{rt['controls']}（{rt.get('by', '')}）" if rt else "還沒在這個環境跑過（管理平台「評測題庫」頁 → 紅隊測試）。")
    L += ["", "## 題庫評測", ""]
    if isinstance(ev, dict) and ev.get("total") is not None:
        L.append(f"{ev.get('at', '')}：{ev.get('passed')}／{ev.get('total')} 通過")
    else:
        L.append("最近一次結果見管理平台「評測題庫」；版本庫的基準由 `python tools/eval_baseline.py` 檢查（CI 也會跑）。")
    return "\n".join(L) + "\n"


def _modules():
    rows = []
    for d, label in (("", "server.py"), ("fp", None), ("tools", None)):
        base = os.path.join(ROOT, d)
        files = ["server.py"] if label else sorted(f for f in os.listdir(base) if f.endswith(".py") and f != "__init__.py")
        for f in files:
            p = os.path.join(base, f)
            with open(p, encoding="utf-8") as fh:
                src = fh.read()
            m = re.match(r'\s*(?:#[^\n]*\n\s*)*(?:"""|\'\'\')(.*?)(?:"""|\'\'\'|\n)', src, re.S)
            first = (m.group(1).strip().split("\n")[0] if m else "").strip()
            rows.append((f"`{(d + '/' if d else '') + f}`", first[:160], src.count("\n") + 1))
    return "\n".join(["# 程式模組", "", "後端只用 Python 標準函式庫（3.8 以上），前端是一份不用框架、不用 CDN 的靜態網頁（web/）。", "",
                      _md_table(["檔案", "做什麼", "行數"], rows), ""])


def build(store, cfg, ctx):
    """ctx：version、who、auth_mode、boot（啟動參數）、openapi_v1（dict）、limits（容量頁的上限表，可為 None）、guard（過載保護設定）。回傳 (zip bytes, 檔名)。"""
    ctx = dict(ctx, at=time.strftime("%Y-%m-%d %H:%M:%S"))
    rep = readiness.report(store, cfg, ctx.get("boot"))
    root = f"finpulse-handoff-{ctx['version']}/"
    files = {
        "00_先讀我.md": _readme(ctx, rep),
        "01_上線檢查表.md": _checklist(rep),
        "02_環境變數.md": _envdoc(),
        "03_部署範本/Dockerfile.prod": DOCKERFILE,
        "03_部署範本/k8s.yaml": _k8s(ctx["version"]),
        "03_部署範本/compose.試跑.yml": COMPOSE,
        "03_部署範本/env.範本": _env_template(),
        "03_部署範本/prometheus-alerts.yml": observe.rules_yaml(cfg, ctx["version"]),
        "03_部署範本/prometheus-scrape.yml": observe.SCRAPE,
        "04_介面規格/對外API-openapi.json": json.dumps(ctx["openapi_v1"], ensure_ascii=False, indent=2),
        "04_介面規格/核心系統-openapi.json": json.dumps(connectors.openapi(), ensure_ascii=False, indent=2),
        "05_資料與個資盤點.md": _data(store, cfg),
        "06_Agent與工具.md": _agents(cfg),
        "07_非功能與容量.md": _nfr(cfg, ctx.get("limits"), ctx["guard"], store),
        "08_合規與測試摘要.md": _compliance(store, cfg),
        "09_程式模組.md": _modules(),
    }
    if ctx.get("perm"):
        from . import permmatrix
        files["10_角色權限表.csv"] = permmatrix.to_csv(ctx["perm"])
    codes = (ctx["openapi_v1"] or {}).get("x-feature-codes")
    if codes:
        files["04_介面規格/App按鈕代號.md"] = "# App 按鈕代號\n\n嵌入頁 `open_feature` 與 `/v1` 回應 `action_items` 帶的 `code`；App 照代號接原生功能頁。\n\n" + \
            _md_table(["代號", "按鈕文字（業務可改，代號不變）", "種類", "參數", "要客戶同意"],
                      [(f"`{c.get('code') or '（平台沒有對應，依 id 處理）'}`", c.get("label", ""), c.get("type", ""), json.dumps(c.get("params") or {}, ensure_ascii=False) if c.get("params") else "",
                        "是" if c.get("needs_consent") else "") for c in codes if isinstance(c, dict)]) + "\n"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in files.items():
            z.writestr(root + name, body.encode("utf-8"))
    return buf.getvalue(), f"finpulse-handoff-{ctx['version']}.zip", sorted(files)
