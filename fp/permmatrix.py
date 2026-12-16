"""角色 × 功能的權限實測（IT／資安「最小權限」舉證；金管會資安強化措施防線二）。

不是看程式「宣稱」誰能用，而是**真的用每個角色去呼叫每一個管理 API**，看會不會被擋下：

- 另開一個子程序，用全新的記憶體資料庫（不碰營運資料）、帳號密碼登入模式（正式環境的狀況），
  每個角色各登入一次，對 server.ROUTES 列出的每個入口送一次請求。
- 判斷：401／403＝擋下；其他（成功、參數不對、找不到資料）＝通過了權限檢查。
- 會花時間的動作（壓測、紅隊、題庫、演練、重算名單…）在子程序裡換成「走到這裡就停」，
  所以只驗權限、不真的執行。
- 要看「是誰的東西」才知道能不能做的（例如核准變更單要看風險等級），每次實測前先在子程序裡建一張全新的，
  不會因為前一個角色已經核准過而誤判。
- 結果和版本庫裡的「權限基準表」（fp/perm_baseline.json）逐格比對；不一致就是有人改了權限。
  單元測試每次都跑，新增 API 一定要在 LABELS 寫名稱與分類，並更新權限基準表（人看過才進版本庫）。

    python -m fp.permmatrix                  實測並和權限基準表比對
    python -m fp.permmatrix --write-baseline 實測並把結果寫成新的權限基準表（請在變更說明寫為什麼）
"""
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASELINE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "perm_baseline.json")
ROLE_ORDER = ("pm", "data", "manager", "risk", "auditor", "tester", "admin")
BACK = ("pm", "data", "manager", "risk", "admin")  # 會寫入的後台角色（稽核唯讀、試用同仁只有對話）
COOLDOWN_S = 30
LAST = {}
_LOCK = threading.Lock()

# 入口 → (分類, 白話名稱)。新增 API 一定要加在這裡（單元測試會擋）。
GROUPS = ["設定與變更單", "帳號、登入與權限", "對外介接與金鑰", "客戶資料與對話", "稽核、合規與交接", "知識庫與 AI 學習",
          "模型設定", "測試、演練與實測", "資料保存與備份", "示範工具", "其他畫面資料"]
LABELS = {
    "GET /api/bootstrap": ("其他畫面資料", "載入畫面基本資料"),
    "GET /api/cfg/{x}": ("設定與變更單", "檢視設定"),
    "GET /api/versions/{x}/{x}": ("設定與變更單", "檢視設定的歷史版本"),
    "POST /api/rollback": ("設定與變更單", "復原到舊版（以商品實測；其他設定同各自的送出變更）"),
    "GET /api/tools": ("其他畫面資料", "檢視工具清單"),
    "GET /api/changes": ("設定與變更單", "檢視變更單"),
    "POST /api/changes/{n}/approve#中": ("設定與變更單", "核准中風險變更單"),
    "POST /api/changes/{n}/approve#高": ("設定與變更單", "核准高風險變更單"),
    "POST /api/changes/{n}/reject#中": ("設定與變更單", "退回中風險變更單"),
    "POST /api/changes/{n}/reject#高": ("設定與變更單", "退回高風險變更單"),
    "GET /api/changes/{n}/impact": ("設定與變更單", "檢視變更影響評估"),
    "GET /api/integrity": ("設定與變更單", "設定體檢（有沒有斷掉的參照）"),
    "GET /api/usedby/{x}/{x}": ("設定與變更單", "看一份設定被誰用到"),
    "POST /api/integrity/drill": ("測試、演練與實測", "設定體檢演練（設定副本上試危險變更）"),
    "GET /api/audit": ("稽核、合規與交接", "檢視稽核紀錄"),
    "GET /api/audit/verify": ("稽核、合規與交接", "驗證稽核紀錄沒被竄改"),
    "GET /api/audit/drill": ("稽核、合規與交接", "稽核竄改演練（記憶體副本）"),
    "GET /api/audit/export": ("稽核、合規與交接", "匯出稽核紀錄"),
    "GET /api/report": ("稽核、合規與交接", "檢視成效報告"),
    "GET /api/report/export": ("稽核、合規與交接", "匯出成效報告"),
    "GET /api/package": ("設定與變更單", "檢視環境搬遷單"),
    "GET /api/package/export": ("設定與變更單", "匯出設定包"),
    "POST /api/package/preview": ("設定與變更單", "預覽設定包差異"),
    "POST /api/package/submit": ("設定與變更單", "送出環境搬遷單"),
    "POST /api/package/{n}/approve": ("設定與變更單", "核准環境搬遷單"),
    "POST /api/package/{n}/reject": ("設定與變更單", "退回環境搬遷單"),
    "POST /api/package/{n}/revert": ("設定與變更單", "還原已套用的搬遷單"),
    "POST /api/embed/demo": ("對外介接與金鑰", "App 嵌入預覽（示範客戶）"),
    "GET /api/apiclients": ("對外介接與金鑰", "檢視對外 API 用戶端"),
    "POST /api/apiclients/{x}/key": ("對外介接與金鑰", "產生 API 金鑰"),
    "POST /api/apiclients/{x}/rotate": ("對外介接與金鑰", "輪替 API 金鑰"),
    "POST /api/apiclients/{x}/revoke": ("對外介接與金鑰", "撤銷 API 金鑰"),
    "POST /api/apiclients/{x}/try": ("對外介接與金鑰", "不發金鑰試打對外 API"),
    "POST /api/interop/try": ("對外介接與金鑰", "試打 MCP／A2A"),
    "POST /api/customer-token": ("對外介接與金鑰", "簽發示範客戶權杖"),
    "GET /api/compliance": ("稽核、合規與交接", "檢視合規對照"),
    "GET /api/compliance/report": ("稽核、合規與交接", "下載合規對照報告"),
    "POST /api/auth/login": ("帳號、登入與權限", "登入（登入頁，不需權限）"),
    "POST /api/auth/logout": ("帳號、登入與權限", "登出自己"),
    "POST /api/auth/password": ("帳號、登入與權限", "變更自己的密碼"),
    "GET /api/accounts": ("帳號、登入與權限", "檢視帳號與登入狀態"),
    "POST /api/sso/drill": ("帳號、登入與權限", "單一登入攻擊演練"),
    "POST /api/sso/block": ("帳號、登入與權限", "急件停權（單一登入同仁）"),
    "POST /api/sso/revoke": ("帳號、登入與權限", "強制登出單一登入同仁"),
    "POST /api/accounts/{x}/temp": ("帳號、登入與權限", "發臨時密碼"),
    "POST /api/accounts/{x}/unlock": ("帳號、登入與權限", "解除帳號鎖定"),
    "POST /api/accounts/{x}/revoke": ("帳號、登入與權限", "強制登出帳號"),
    "POST /api/accounts/batch": ("帳號、登入與權限", "批次建立試用帳號"),
    "POST /api/security/mode/decide": ("帳號、登入與權限", "核准切回示範模式"),
    "POST /api/security/mode": ("帳號、登入與權限", "切換登入方式"),
    "POST /api/chat": ("客戶資料與對話", "對話（以客戶身分發問）"),
    "GET /api/chat/pending/{x}": ("客戶資料與對話", "取回背景補上的回答"),
    "GET /api/home": ("客戶資料與對話", "App 首頁推薦"),
    "POST /api/events": ("客戶資料與對話", "回報曝光、點擊、👍👎"),
    "GET /api/conversations": ("客戶資料與對話", "列出對話紀錄"),
    "GET /api/conversations/real.csv": ("客戶資料與對話", "下載同仁實際問過的問題"),
    "GET /api/conversations/{n}": ("客戶資料與對話", "打開一則對話逐字稿"),
    "GET /api/conversations/{n}/otlp": ("客戶資料與對話", "下載對話的監控軌跡（OTLP）"),
    "POST /api/conversations/{n}/review": ("客戶資料與對話", "審核回覆"),
    "GET /api/learn": ("知識庫與 AI 學習", "檢視 AI 學習建議"),
    "POST /api/learn/run": ("知識庫與 AI 學習", "啟動 AI 學習"),
    "POST /api/learn/{n}/accept": ("知識庫與 AI 學習", "採用 AI 學習建議（以詞庫建議實測；筆記、題庫建議看各自的編輯者＋主管）"),
    "POST /api/learn/{n}/reject": ("知識庫與 AI 學習", "不採用 AI 學習建議（以詞庫建議實測）"),
    "POST /api/learn/{n}/revert": ("知識庫與 AI 學習", "撤回已採用的詞庫建議"),
    "GET /api/unmatched": ("知識庫與 AI 學習", "檢視還不認得的詞"),
    "POST /api/unmatched/map": ("知識庫與 AI 學習", "把不認得的詞歸到概念（送變更單）"),
    "POST /api/unmatched/ignore": ("知識庫與 AI 學習", "忽略不認得的詞"),
    "GET /api/kb": ("知識庫與 AI 學習", "檢視知識庫"),
    "GET /api/kb/diagnose": ("知識庫與 AI 學習", "答不出來的問題診斷"),
    "POST /api/kb/sync": ("知識庫與 AI 學習", "從知識庫資料夾同步筆記（送變更單）"),
    "POST /api/kb/search": ("知識庫與 AI 學習", "試搜尋知識庫"),
    "POST /api/kb/teach-try": ("知識庫與 AI 學習", "教新說法前先試答（設定副本）"),
    "POST /api/wealth/try": ("設定與變更單", "DAWHO 等級規則改之前先試答（設定副本）"),
    "POST /api/kb/index": ("知識庫與 AI 學習", "重建語意檢索索引"),
    "POST /api/kb/import": ("知識庫與 AI 學習", "匯入 Word／Markdown 轉成筆記草稿"),
    "POST /api/kb/gaps": ("知識庫與 AI 學習", "標記知識缺口已補充／忽略"),
    "GET /api/arch": ("其他畫面資料", "檢視系統架構"),
    "GET /api/handoff": ("稽核、合規與交接", "下載給 IT 的交接包"),
    "GET /api/retention": ("資料保存與備份", "檢視個資保存期限"),
    "POST /api/retention/drill": ("資料保存與備份", "保存期限演練（記憶體副本）"),
    "POST /api/retention/run": ("資料保存與備份", "立即清除到期資料"),
    "GET /api/dbbackup": ("資料保存與備份", "檢視資料庫備份"),
    "POST /api/dbbackup/drill": ("資料保存與備份", "立即備份並做還原演練"),
    "GET /api/capacity": ("測試、演練與實測", "檢視容量評估"),
    "POST /api/capacity/http": ("測試、演練與實測", "HTTP 容量實測"),
    "POST /api/capacity/monitor": ("測試、演練與實測", "監控查詢實測"),
    "POST /api/capacity/run": ("測試、演練與實測", "引擎容量實測"),
    "GET /api/connectors": ("其他畫面資料", "檢視行內系統介接"),
    "GET /api/connectors/openapi.json": ("對外介接與金鑰", "下載核心系統介面規格"),
    "POST /api/connectors/check": ("測試、演練與實測", "核心系統合約測試"),
    "POST /api/connectors/drill": ("示範工具", "行內系統斷線演練"),
    "POST /api/secalert/test": ("稽核、合規與交接", "送一則測試資安告警（確認推送接得通）"),
    "POST /api/connectors/impact": ("測試、演練與實測", "斷線影響範圍（每個行內系統單獨斷線，代表性問題怎麼答）"),
    "GET /api/graph": ("其他畫面資料", "檢視知識圖譜"),
    "GET /api/graph-bench": ("測試、演練與實測", "檢視評分方式擂台結果"),
    "POST /api/graph-bench/run": ("測試、演練與實測", "執行評分方式擂台"),
    "GET /api/customer/{x}": ("客戶資料與對話", "查看客戶資料（客戶 360）"),
    "POST /api/demo/customer/{x}": ("示範工具", "調整示範客戶的狀態"),
    "GET /api/population": ("客戶資料與對話", "檢視模擬客戶母體統計"),
    "POST /api/population/rebuild": ("客戶資料與對話", "重算推薦名單"),
    "GET /api/customers": ("客戶資料與對話", "搜尋客戶"),
    "POST /api/evals/run": ("測試、演練與實測", "執行題庫評測"),
    "GET /api/evals/model-job": ("測試、演練與實測", "檢視模型評測進度"),
    "GET /api/llm": ("模型設定", "檢視模型連線設定（不含金鑰）"),
    "GET /api/backup": ("資料保存與備份", "檢視測試紀錄備份"),
    "POST /api/backup/now": ("資料保存與備份", "立即備份測試紀錄"),
    "POST /api/voice/stt": ("客戶資料與對話", "語音轉文字"),
    "POST /api/voice/tts": ("客戶資料與對話", "文字轉語音"),
    "PUT /api/llm": ("模型設定", "修改模型連線與金鑰"),
    "POST /api/llm/models": ("模型設定", "查詢端點有哪些模型"),
    "POST /api/llm/test": ("模型設定", "測試模型連線"),
    "POST /api/llm/preflight": ("模型設定", "上場前模型檢查"),
    "GET /api/llm/preflight": ("模型設定", "檢視上場前檢查結果"),
    "POST /api/llm/preflight/cancel": ("模型設定", "取消上場前檢查"),
    "GET /api/evals/last": ("測試、演練與實測", "檢視最近一次題庫評測"),
    "GET /api/redteam": ("測試、演練與實測", "檢視紅隊測試結果"),
    "POST /api/redteam/run": ("測試、演練與實測", "執行紅隊測試"),
    "GET /api/redteam/report": ("測試、演練與實測", "下載紅隊報告"),
    "POST /api/evals/judge": ("測試、演練與實測", "模型裁判抽樣檢查"),
    "GET /api/metrics": ("其他畫面資料", "檢視總覽數字"),
    "GET /api/nudges": ("客戶資料與對話", "App 通知匣"),
    "POST /api/nudges/{n}/open": ("客戶資料與對話", "打開一則主動提醒"),
    "POST /api/act": ("客戶資料與對話", "代客戶辦理（要客戶同意）"),
    "POST /api/act/stepup-demo": ("示範工具", "模擬客戶指紋確認"),
    "POST /api/nudge-sim": ("示範工具", "產生模擬事件"),
    "POST /api/nudge-reset": ("示範工具", "清空主動提醒紀錄"),
    "GET /api/rollouts": ("設定與變更單", "檢視分批上線"),
    "POST /api/rollouts/{x}/simulate": ("示範工具", "模擬分批上線流量"),
    "POST /api/rollouts/preview": ("設定與變更單", "情境回覆新說法先試答（設定副本）"),
    "GET /api/funnel": ("其他畫面資料", "檢視推薦成效"),
    "POST /api/funnel/convert": ("客戶資料與對話", "示範 App 頁面：客戶完成申辦或登錄"),
    "POST /api/funnel/simulate": ("示範工具", "模擬推薦成效流量"),
    "GET /api/nudge-stats": ("其他畫面資料", "檢視主動提醒統計"),
    "GET /api/talk-stats": ("其他畫面資料", "檢視「為您整理」看到與點擊次數"),
    "GET /api/shadow": ("客戶資料與對話", "檢視影子試跑並排（新 Agent 試答與現行回答）"),
    "POST /api/shadow/{n}/verdict": ("設定與變更單", "評比影子試跑的一則（只記評比，不改設定）"),
    "GET /api/charter": ("其他畫面資料", "檢視 Agent 的需求與驗收卡＋上線簽核"),
    "GET /api/live": ("其他畫面資料", "即時看板"),
    "POST /api/simulate": ("示範工具", "產生模擬流量"),
    "POST /api/reset": ("示範工具", "重置示範資料"),
    "GET /api/perm": ("稽核、合規與交接", "檢視權限實測結果"),
    "POST /api/perm/run": ("稽核、合規與交接", "執行權限實測"),
    "POST /api/stepup/drill": ("測試、演練與實測", "交易驗證攻擊演練（記憶體副本）"),
    "PUT /api/cfg/{coll}/{x}": ("設定與變更單", "送出變更：{name}"),
    "DELETE /api/cfg/{coll}/{x}": ("設定與變更單", "刪除：{name}"),
}
# 所有後台角色都能用的動作：為什麼可以（畫面列給 IT 看；新出現的沒寫原因會標「請確認」）
WHY_OPEN = {"POST /api/package/preview": "只比對差異，不寫入", "POST /api/integrity/drill": "在設定副本上試，不寫入設定與對話", "POST /api/embed/demo": "只限示範客戶、對話標成模擬", "POST /api/apiclients/{x}/try": "不產生金鑰、對話標成模擬",
            "POST /api/auth/logout": "自己的登入", "POST /api/auth/password": "自己的密碼", "POST /api/chat": "對話體驗（以示範客戶身分）", "POST /api/events": "對話體驗的曝光與回饋", "POST /api/funnel/convert": "對話體驗：示範 App 頁面上客戶完成申辦（只能用示範客戶、只記成效）",
            "POST /api/kb/search": "只讀", "POST /api/kb/import": "只轉換格式，不儲存", "POST /api/graph-bench/run": "只讀模擬母體，不改設定", "POST /api/evals/run": "只跑題庫，不改設定",
            "POST /api/voice/stt": "對話體驗的語音", "POST /api/voice/tts": "對話體驗的語音", "POST /api/llm/test": "只測連線，不改設定", "POST /api/nudges/{n}/open": "對話體驗的通知",
            "POST /api/act": "對話體驗；每次都要客戶按同意", "POST /api/act/stepup-demo": "示範用；設了正式驗章一律不能用",
            "POST /api/shadow/{n}/verdict": "只記這一則影子試答的評比（誰評的），不改設定、不給客戶看；上架仍要走變更單"}
SPECIAL_SETTINGS = {"business": "業務參數（話題門檻、高資產門檻）", "security": "登入與密碼政策", "sso": "單一登入的 AD 群組對應", "retention": "資料保存期限", "legal_hold": "保全名單"}
SKIP = {"POST /api/auth/login": "登入頁：還沒登入就要能用（帳號鎖定與限流另外把關）"}
# 能不能做要看「是哪一個東西」的：每次實測前在子程序裡建一筆全新的（不會因為前一個角色處理過而誤判）
FIXTURES = {"POST /api/learn/{n}/accept": "learn_pending", "POST /api/learn/{n}/reject": "learn_pending", "POST /api/learn/{n}/revert": "learn_accepted",
            "POST /api/rollback": "rollback"}
# 沒有變更政策的設定集合：後台一律不能改（角色與政策本身寫在程式的種子資料，改要走版本發布）
NO_POLICY = {"roles": "角色定義", "policies": "變更政策本身"}
# 不在 /api/ 底下、但有權限關卡的入口
EXTRA = [("GET", "/download/package", "稽核、合規與交接", "下載公司電腦版（含原始碼）"), ("GET", "/download/installer", "稽核、合規與交接", "下載公司電腦版安裝程式")]
# 不在這張表的入口：不是用登入身分把關，另有測試涵蓋
OTHER_GATES = "對外 API（/v1，用 API 金鑰＋客戶權杖）、App 嵌入頁（/embed，用一次性開啟票）、監控（/metrics，用監控金鑰）不是用行員登入身分把關，不在這張表：由合約測試、紅隊測試與各自的單元測試涵蓋"


def template(pattern):
    """路由的正規式 → 入口代號（數字參數寫 {n}、其他參數寫 {x}；多選一的分開列）。回傳 [(代號, 實際路徑樣板)]。"""
    p = pattern.lstrip("^").rstrip("$")
    alts = re.findall(r"\(([a-z\-]+(?:\|[a-z\-]+)+)\)", p)
    out = [p]
    for a in alts:
        out = [x.replace(f"({a})", v, 1) for x in out for v in a.split("|")]
    res = []
    for x in out:
        key = re.sub(r"\(\\d\+\)", "{n}", x)
        key = re.sub(r"\([^)]*\)", "{x}", key)
        res.append((key.replace("\\", ""), key.replace("\\", "")))
    return res


def entries(routes, cfg):
    """每個要實測的入口：代號、方法、路徑、分類、名稱、事前準備（fixture）。"""
    out = []
    for method, pat, fn in routes:
        for key, path in template(pat.pattern):
            k = f"{method} {key}"
            if method in ("PUT", "DELETE") and key == "/api/cfg/{x}/{x}":
                g, name = LABELS[f"{method} /api/cfg/{{coll}}/{{x}}"]
                pols = dict(cfg.get("policies", {}), **{c: {"name": n} for c, n in NO_POLICY.items() if c not in cfg.get("policies", {})})
                for coll, pol in sorted(pols.items()):
                    docs = [("{x}", pol.get("name", coll))] + ([(d, SPECIAL_SETTINGS[d]) for d in SPECIAL_SETTINGS] if coll == "settings" else [])
                    for doc, nm in docs:
                        out.append({"key": f"{method} /api/cfg/{coll}/{doc}", "method": method, "path": f"/api/cfg/{coll}/" + ("probe_doc" if doc == "{x}" else doc),
                                    "group": g, "label": name.format(name=nm), "fn": fn.__name__})
                continue
            if key in ("/api/changes/{n}/approve", "/api/changes/{n}/reject"):
                for risk in ("中", "高"):
                    g, name = LABELS[f"{k}#{risk}"]
                    out.append({"key": f"{k}#{risk}", "method": method, "path": path, "group": g, "label": name, "fn": fn.__name__, "fixture": "change_" + risk})
                continue
            if k not in LABELS:
                out.append({"key": k, "method": method, "path": path, "group": "", "label": "", "fn": fn.__name__})
                continue
            g, name = LABELS[k]
            e = {"key": k, "method": method, "path": path, "group": g, "label": name, "fn": fn.__name__}
            if k in SKIP:
                e["skip"] = SKIP[k]
            if k in FIXTURES:
                e["fixture"] = FIXTURES[k]
            out.append(e)
    for method, path, g, name in EXTRA:
        out.append({"key": f"{method} {path}", "method": method, "path": path, "group": g, "label": name, "fn": ""})
    return out


def unlabeled(routes, cfg):
    return [e["key"] for e in entries(routes, cfg) if not e["label"]]


# ---------------------------------------------------------------- 子程序裡做的事

def _sample(path, e, ctx):
    """把路徑參數換成實測用的值：存在的客戶、對話、用戶端；數字參數用不存在的編號（權限要先擋）。"""
    if "fixture" in e:
        v = ctx["fixture"](e["fixture"])
        if isinstance(v, dict):  # 要放在請求內容裡的（例如復原哪一版）
            ctx["body"] = v
            return path
        return path.replace("{n}", str(v))
    rep = {"/api/versions/{x}/{x}": f"/api/versions/products/{ctx['product']}", "/api/cfg/{x}": "/api/cfg/glossary",
           "/api/chat/pending/{x}": "/api/chat/pending/probe00000000000", "/api/customer/{x}": "/api/customer/C001",
           "/api/demo/customer/{x}": "/api/demo/customer/C001"}
    for a, b in rep.items():
        if path == a:
            return b
    if path.startswith("/api/conversations/{n}"):
        return path.replace("{n}", str(ctx["conv"]))
    if path.startswith("/api/apiclients/{x}"):
        return path.replace("{x}", "app_backend")
    if path.startswith("/api/accounts/{x}"):
        return path.replace("{x}", "u_test")
    if path.startswith("/api/rollouts/{x}"):
        return path.replace("{x}", "probe_rollout")
    return path.replace("{n}", "999999").replace("{x}", "probe")


def _classify(code, body):
    """y＝做成了；f＝通過權限檢查，但參數不對或找不到資料；n＝被擋下；demo＝只在示範模式有；e＝無法判定（伺服器錯誤、忙碌、限流）。"""
    msg = ""
    try:
        d = json.loads(body or b"{}")
        msg = d.get("error") if isinstance(d.get("error"), str) else ""
    except ValueError:
        pass
    if code in (401, 403):
        return ("demo" if "只在示範模式提供" in msg else "n"), msg[:120]
    if code == 429 or code >= 500:  # 忙碌、限流、伺服器錯誤：權限檢查有沒有跑到不知道，一律算「無法判定」，不能當成通過
        return "e", msg[:120]
    if code >= 400:
        return "f", ""
    return "y", ""


def _stub(server):
    """會花時間的動作換成「走到這裡就停」：權限檢查都寫在呼叫它們之前，所以停在這裡＝通過了權限檢查。"""
    from fp import httpbench, capacity, redteam, graph_bench, learn, population, dbbackup, retention, contract, evals, backup, anchor, oidc, package, stepup, integrity, outage, charter

    def stop(*a, **k):
        raise server.Http(202, "權限實測：已通過權限檢查，不實際執行")
    import fp.permmatrix as me
    for mod, names in ((me, ("run",)), (httpbench, ("run",)), (capacity, ("curve", "monitor")), (redteam, ("run",)), (graph_bench, ("run",)), (learn, ("run",)),
                       (population, ("index_async",)), (dbbackup, ("drill",)), (retention, ("drill", "run")), (contract, ("run",)),
                       (evals, ("run", "judge_run")), (backup, ("save",)), (anchor, ("drill",)), (oidc, ("drill",)), (stepup, ("drill",)), (integrity, ("drill",)), (outage, ("run",)), (charter, ("view",))):
        for n in names:
            if hasattr(mod, n):
                setattr(mod, n, stop)
    package.zip_bytes = lambda root: b"probe"  # 下載公司電腦版：通過權限就回一個小檔，不真的打包
    package.installer_text = lambda root: "probe"


def _pick(cfg, risk):
    """挑一類「這個風險等級、有人能送」的設定來建待覆核變更單（照這個環境目前的政策，不寫死哪一類）。"""
    for coll, pol in sorted(cfg.get("policies", {}).items()):
        if pol.get("risk") == risk and pol.get("editors") and cfg.get(coll) and coll not in ("users", "settings", "api_clients"):
            return coll, pol["editors"][0]
    return None, None


def probe_here():
    """在子程序裡執行：全新記憶體資料庫＋帳號密碼登入，每個角色 × 每個入口真的呼叫一次。回傳結果 dict。"""
    sys.path.insert(0, ROOT)
    import server
    from http.server import ThreadingHTTPServer
    from fp import accounts, governance, runtime, learn, __version__
    t0 = time.time()
    st = server.make_store(":memory:", reset=True)
    live = os.environ.get("FP_PERM_CFG")
    if live:  # 用這個環境現在的角色、變更政策與平台設定（例如四眼原則）實測，不是只測出廠設定
        with open(live, encoding="utf-8") as f:
            snap = json.load(f)
        for coll in ("roles", "policies", "settings"):
            for doc_id in [d for d in st.snapshot().get(coll, {}) if coll == "roles" and d not in snap.get(coll, {})]:
                st.delete(coll, doc_id)
            for doc_id, doc in (snap.get(coll) or {}).items():
                st.put(coll, doc_id, doc, "權限實測：照這個環境的設定")
    cfg = st.snapshot()
    conv = runtime.turn(st, "C001", "這期卡費多少？", channel="cust")["conv_id"]
    _stub(server)
    accounts.set_mode(st, "accounts")
    who, sub = {}, {}
    for rid, r in sorted(cfg["roles"].items()):  # 每個角色一位實測帳號＋一位「送單的人」（四眼原則：送單的人不能核准自己的，所以要分開）
        who[rid], sub[rid] = "probe_" + rid, "probe_sub_" + rid
        for uid, nm in ((who[rid], "權限實測"), (sub[rid], "權限實測・送單")):
            st.put("users", uid, {"id": uid, "name": f"{nm}（{r.get('name', rid)}）", "role": rid, "dept": "", "enabled": True}, "權限實測")
    cfg = st.snapshot()
    roles = [r for r in ROLE_ORDER if r in who] + sorted(r for r in who if r not in ROLE_ORDER)
    pid = sorted(cfg["products"])[0]
    concept = sorted(cfg["glossary"])[0]
    n = {"i": 0}

    def fixture(kind):  # 每次都建一筆全新的：前一個角色處理過，下一個角色才不會看到「已經處理過」而誤判
        c = st.snapshot()
        n["i"] += 1
        if kind.startswith("change_"):
            coll, editor = _pick(c, kind[-1])
            if not coll:
                raise RuntimeError(f"這個環境沒有{kind[-1]}風險、可送出的設定類別")
            doc_id = sorted(c[coll])[0]
            doc = dict(c[coll][doc_id], probe_note=f"權限實測 {n['i']}")
            return governance.submit(st, governance.user_of(st, sub[editor]), coll, doc_id, doc)["id"]
        if kind.startswith("learn_"):
            status = learn.PENDING if kind == "learn_pending" else learn.ACCEPTED
            return learn._upsert(st, {}, "glossary", f"probe{n['i']}", "權限實測", {"term": f"實測說法{n['i']}", "concept": concept}, {}, 0.5, "中", "rule", status)
        if kind == "rollback":
            v = st.versions("products", pid)
            return {"coll": "products", "id": pid, "version": v[-1]["version"] if v else 1}
        raise ValueError(kind)
    ctx = {"fixture": fixture, "conv": conv, "product": pid}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    items, cells, errors = entries(server.ROUTES, cfg), {}, []
    items.sort(key=lambda e: GROUPS.index(e["group"]) if e["group"] in GROUPS else len(GROUPS))  # 依分類排（同分類內照程式順序）
    try:
        for e in items:
            if e.get("skip") or not e["label"]:
                continue
            row = {}
            for role in roles:
                if accounts.mode(st) != "accounts":
                    accounts.set_mode(st, "accounts")
                # 只驗權限：前面的實測（例如發臨時密碼、鎖定）不能讓下一次被「請先變更密碼」擋在門外
                st.x("UPDATE credentials SET must_change=0, changed_at=?, fails=0, locked_until=0", (int(time.time()),))
                token = accounts.start_session(st, who[role], "127.0.0.1")
                ctx["body"] = None
                path = _sample(e["path"], e, ctx)
                body = dict({"customer": "C001"}, **(ctx["body"] or {}))  # 對話體驗類的 API 要指定示範客戶（試用同仁只能用示範客戶）；其他參數不給，看權限會不會先擋
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
                hdr = {"Cookie": f"{accounts.COOKIE}={token}", "X-FP-Request": "1", "Content-Type": "application/json"}
                try:
                    conn.request(e["method"], path + ("&" if "?" in path else "?") + "customer=C001" if e["method"] == "GET" else path,
                                 body=None if e["method"] == "GET" else json.dumps(body).encode(), headers=hdr)
                    r = conn.getresponse()
                    code, raw = r.status, r.read()
                finally:
                    conn.close()
                cls, why = _classify(code, raw if "json" in (r.getheader("Content-Type") or "") else b"{}")
                row[role] = [cls, code] + ([why] if why else [])
                if cls == "e":
                    errors.append({"key": e["key"], "role": role, "code": code})
            cells[e["key"]] = row
    finally:
        srv.shutdown()
    return {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "seconds": round(time.time() - t0, 1), "mode": "帳號密碼登入（不含正式環境專屬的設定）",
            "version": __version__, "baseline_sha": baseline_sha(), "front_api": [list(x) for x in server.FRONT_API],
            "roles": roles, "role_names": {r: cfg["roles"][r]["name"] for r in roles},
            "items": [{k: e[k] for k in ("key", "method", "group", "label", "skip") if k in e} for e in items if e["label"]],
            "unlabeled": [e["key"] for e in items if not e["label"]], "cells": cells, "errors": errors,
            "calls": sum(len(v) for v in cells.values())}


# ---------------------------------------------------------------- 主程序：開子程序、和權限基準表比對

def allowed(row):
    """這一列實測下來哪些角色通過了權限檢查（做成了，或過了權限只是參數不對）。"""
    return sorted(r for r, c in row.items() if c[0] in ("y", "f"))


def baseline_sha():
    """權限基準表的指紋：實測結果記下當時比對的是哪一版，基準表換了就知道舊結果過期。"""
    import hashlib
    try:
        with open(BASELINE, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()[:16]
    except OSError:
        return ""


def baseline():
    try:
        with open(BASELINE, encoding="utf-8") as f:
            return json.load(f).get("allowed", {})
    except (OSError, ValueError):
        return {}


def compare(res, base=None):
    """和權限基準表逐格比對。回傳不一致的清單：多開了誰、少了誰、新的入口、核定表有但程式已經沒有的。"""
    base = baseline() if base is None else base
    names, out = res.get("role_names", {}), []
    labels = {i["key"]: i["label"] for i in res.get("items", [])}
    for key, row in res.get("cells", {}).items():
        now = allowed(row)
        if key not in base:
            out.append({"key": key, "label": labels.get(key, key), "kind": "新入口", "roles": [names.get(r, r) for r in now]})
            continue
        want = sorted(base[key])
        more, less = [r for r in now if r not in want], [r for r in want if r not in now]
        if more:
            out.append({"key": key, "label": labels.get(key, key), "kind": "多開放", "roles": [names.get(r, r) for r in more]})
        if less:
            out.append({"key": key, "label": labels.get(key, key), "kind": "被收回", "roles": [names.get(r, r) for r in less]})
    for key in base:
        if key not in res.get("cells", {}) and key not in SKIP:
            out.append({"key": key, "label": key, "kind": "入口已移除", "roles": []})
    return out


def _front_ok(key, front):
    m, p = key.split(" ", 1)
    return p.startswith("/api/auth/") or any(m == fm and (p == fp_ or (fp_.endswith("/") and p.startswith(fp_))) for fm, fp_ in front)


def summarize(res, base=None):
    """給畫面與合規舉證的重點：全部從實測結果算，不寫死。"""
    from . import __version__
    items = {i["key"]: i for i in res.get("items", [])}
    cells = res.get("cells", {})
    ok = lambda c: c[0] in ("y", "f")
    acts = [k for k in cells if items.get(k, {}).get("method") != "GET"]
    open_all = [k for k in acts if set(BACK) <= set(allowed(cells[k]))]
    ro_ok = all(not ok(cells[k].get("auditor", ["n"])) for k in acts if not k.startswith("POST /api/auth/"))
    front = sorted(k for k, row in cells.items() if ok(row.get("tester", ["n"])))
    tester_ok = bool(res.get("front_api")) and all(_front_ok(k, res["front_api"]) for k in front)
    adm = lambda k: ok(cells.get(k, {}).get("admin", ["n"]))
    admin_approve = [items[k]["label"] for k in cells if ("/approve" in k or "/decide" in k) and adm(k)]
    admin_cfg = [items[k]["label"].replace("送出變更：", "") for k in cells if k.startswith("PUT /api/cfg/") and adm(k)]
    diff = compare(res, base)
    demo_closed = sorted(k for k, row in cells.items() if row and any(c[0] == "demo" for c in row.values()) and not any(ok(c) for c in row.values()))
    stale = []
    if res.get("version") and res["version"] != __version__:
        stale.append(f"結果是 {res['version']} 版程式實測的，現在是 {__version__} 版")
    if base is None and res.get("baseline_sha") is not None and res.get("baseline_sha") != baseline_sha():
        stale.append("權限基準表在實測之後換過了")
    return {"entries": len(cells), "actions": len(acts), "calls": res.get("calls", 0), "seconds": res.get("seconds"),
            "param_only": sum(1 for row in cells.values() for c in row.values() if c[0] == "f"),
            "open_all": [{"key": k, "label": items[k]["label"], "why": WHY_OPEN.get(k, "")} for k in open_all], "auditor_write_blocked": ro_ok,
            "tester_api": [{"key": k, "label": items[k]["label"]} for k in front], "tester_ok": tester_ok,
            "admin_approve": admin_approve, "admin_cfg": admin_cfg,
            "demo_closed": [{"key": k, "label": items[k]["label"]} for k in demo_closed], "other_gates": OTHER_GATES,
            "diff": diff, "match": not diff and not res.get("errors") and not res.get("unlabeled") and not stale, "stale": stale,
            "errors": res.get("errors", []), "unlabeled": res.get("unlabeled", []), "baseline": bool(baseline() if base is None else base)}


class ProbeFailed(Exception):
    pass


def run(timeout=180, force=False, cfg=None):
    """另開子程序實測（全新記憶體資料庫、拿掉 FP_ 環境變數、關掉限流），結果放在記憶體並回傳。
    cfg：這個環境目前的設定（只取角色、變更政策、平台設定）；不給就用出廠設定（單元測試與權限基準表用）。"""
    if not _LOCK.acquire(blocking=False):
        raise RuntimeError("已經有一份權限實測在跑，請稍候")
    try:
        if not force and LAST.get("t") and time.time() - LAST["t"] < COOLDOWN_S:
            raise RuntimeError(f"剛實測過，請 {int(COOLDOWN_S - (time.time() - LAST['t'])) + 1} 秒後再試")
        # 子程序只帶必要的環境變數（白名單）：不帶雲端主機標記（會被當成沒設密碼的雲端站而整站上鎖）、
        # 監控推送（實測流量不能進行內監控）、金鑰與任何平台設定
        keep = ("PATH", "HOME", "LANG", "LANGUAGE", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR", "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")
        env = {k: v for k, v in os.environ.items() if k in keep or k.startswith("LC_")}
        env.update({"FP_POP_N": "2000", "FP_AUTOLEARN": "0", "FP_RATE_LIMIT": "0", "PYTHONWARNINGS": "ignore", "PYTHONIOENCODING": "utf-8"})
        tmp = None
        if cfg:
            fd, tmp = tempfile.mkstemp(suffix=".json", prefix="fp_perm_")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({c: cfg.get(c, {}) for c in ("roles", "policies", "settings")}, f, ensure_ascii=False)
            env["FP_PERM_CFG"] = tmp
        try:
            p = subprocess.run([sys.executable, "-m", "fp.permmatrix", "--probe"], cwd=ROOT, env=env, capture_output=True, timeout=timeout)
        finally:
            if tmp:
                os.remove(tmp)
        lines = [x for x in p.stdout.decode("utf-8", "replace").splitlines() if x.startswith("{")]
        LAST["t"] = time.time()  # 失敗也算一次（不能一直重試占住機器）
        if p.returncode != 0 or not lines:
            ref = os.urandom(4).hex()  # 詳細原因只寫伺服器紀錄；畫面只給錯誤代碼（不外露例外類別）
            sys.stderr.write(f"[權限實測 {ref}] 子程序沒有跑完：\n" + p.stderr.decode("utf-8", "replace")[-2000:] + "\n")
            raise ProbeFailed(f"權限實測沒有跑完（錯誤代碼 {ref}），請把代碼提供給系統管理員")
        res = json.loads(lines[-1])
        LAST.update(res=res)
        return res
    finally:
        _LOCK.release()


def save(store, res):
    """最近一次實測結果存在資料庫（重開機後畫面與合規舉證還看得到）；只有角色、入口與狀態碼，沒有任何客戶資料或憑證。"""
    store.x("INSERT OR REPLACE INTO sysmeta(k,v) VALUES('perm_probe',?)", (json.dumps(res, ensure_ascii=False),))


def load(store):
    r = store.q("SELECT v FROM sysmeta WHERE k='perm_probe'")
    try:
        return json.loads(r[0]["v"]) if r else None
    except ValueError:
        return None


def to_csv(res):
    """角色權限表（Excel 可開）：每個功能一列、每個角色一欄。"""
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    roles = res.get("roles", [])
    w.writerow(["分類", "功能", "入口", "動作或檢視"] + [res.get("role_names", {}).get(r, r) for r in roles])
    for i in res.get("items", []):
        row = res.get("cells", {}).get(i["key"])
        if not row:
            w.writerow([i["group"], i["label"], i["key"], "", *(["不適用：" + i.get("skip", "")] + [""] * (len(roles) - 1))])
            continue
        w.writerow([i["group"], i["label"], i["key"], "檢視" if i["method"] == "GET" else "動作"]
                   + [("可以" if row[r][0] == "y" else "可以（實測時參數不全）" if row[r][0] == "f" else "示範模式才有" if row[r][0] == "demo" else "無法判定" if row[r][0] == "e" else "不行") for r in roles])
    return "\ufeff" + buf.getvalue()


def write_baseline(res, path=BASELINE):
    data = {"note": "權限基準表：每個入口哪些角色可以用（帳號密碼登入、正式環境的狀況）。由 python -m fp.permmatrix --write-baseline 產生；改這份檔案＝改權限，要在變更說明寫為什麼。",
            "roles": res["roles"], "allowed": {k: allowed(v) for k, v in sorted(res["cells"].items())}}
    lines = ["{", f'"note": {json.dumps(data["note"], ensure_ascii=False)},', f'"roles": {json.dumps(data["roles"])},', '"allowed": {']
    rows = list(data["allowed"].items())
    lines += [f"  {json.dumps(k, ensure_ascii=False)}: {json.dumps(v)}" + ("," if i < len(rows) - 1 else "") for i, (k, v) in enumerate(rows)]
    with open(path, "w", encoding="utf-8") as f:  # 一個入口一行：改權限時版本庫的差異一眼看得出來
        f.write("\n".join(lines + ["}", "}"]) + "\n")


def main(argv):
    if "--probe" in argv:
        print(json.dumps(probe_here(), ensure_ascii=False))
        return 0
    res = run(force=True)
    s = summarize(res)
    print(f"實測 {s['entries']} 個入口 × {len(res['roles'])} 個角色＝{s['calls']} 次呼叫，{s['seconds']} 秒")
    for e in s["errors"]:
        print("  伺服器錯誤：", e)
    for k in s["unlabeled"]:
        print("  沒有名稱與分類的入口（請加到 fp/permmatrix.py 的 LABELS）：", k)
    if "--write-baseline" in argv:
        write_baseline(res)
        print("已寫入權限基準表", BASELINE)
        return 0
    for d in s["diff"]:
        print(f"  和權限基準表不一致：{d['kind']} {d['label']}（{d['key']}）{'、'.join(d['roles'])}")
    print("和權限基準表一致" if s["match"] else "有不一致，請確認")
    return 0 if s["match"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
