# FinPulse Agent Platform 架構

## 為什麼要有平台

現況是每個功能各自開發：調一段文案要走 BRD → PRD → IT 換版，口語對不到資料，推薦不夠懂客戶。
平台把「會變的東西」從程式裡拿出來，變成可以在後台管理、覆核、回復的設定資料。

## 參考的業界做法

設計前比對了三家雲端廠商的 Agent 平台（2026/11 查閱官方文件），它們的組成高度一致：

| 能力 | AWS Bedrock AgentCore | Microsoft Foundry | Google Agent Platform | 本平台對應模組 |
|---|---|---|---|---|
| 執行與編排 | Runtime | Agent Service | Agent Engine Runtime | `fp/runtime.py` |
| 對話狀態與記憶 | Memory | Agent memory | Sessions／Memory Bank | `sessions` 資料表 |
| 工具與資料存取 | Gateway（每次呼叫都過 Policy） | Foundry Tools／MCP | Cloud API Registry | `fp/tools.py`（工具閘道） |
| 身分與權限 | Identity | Entra Agent ID／RBAC | IAM agent identity | `fp/governance.py`（角色與 Agent 身分） |
| 護欄與政策 | Policy | Guardrails／Controls | Governance Policies | `fp/guards.py` |
| 可觀測性 | Observability（OpenTelemetry） | Control Plane 追蹤 | Cloud Trace | `traces`、`fp/metrics.py` |
| 評測 | Evaluations | Evaluations | Gen AI Evaluation | `fp/evals.py` |
| Agent 目錄 | — | Control Plane 註冊 | Agent Registry | `agents` 設定集合 |
| 模型接入 | 任意模型 | Foundry Models／AI Gateway | 模型無關（ADK） | `fp/llm.py`（Provider 介面） |

三家都強調：框架與模型可替換、Agent 用設定而非硬寫、工具呼叫要經過政策檢查、追蹤採 OpenTelemetry。
本平台照同一套切法做，日後任何一層都可以換成雲端廠商的對應服務。

FinPulse 另外多兩層，是銀行情境特有、廠商不會幫你做的：

- **語意層**：口語詞庫、客戶本體、資料字典。讓所有 Agent 用同一份對客戶的理解。
- **個人化**：Persona、交叉銷售規則、文案與活動。決定推什麼、怎麼說、什麼不能推。

## 分層

```
通路        客戶 App ｜ 行員助理（客服・理專・櫃員）
              │  POST /api/chat
執行與編排   輸入護欄 → 語意層理解 → Host 路由 → Agent → Skills → 個人化 → 輸出護欄 → 回覆
              │                         │
語意層       詞庫・本體・資料字典        工具閘道（權限檢查、留存每次資料存取）
              │                         │
設定庫       agents / skills / rules / offers / guardrails / models …（SQLite，含版本）
              │                         │
治理         角色權限・變更單與覆核・版本復原・稽核紀錄・回覆審核・評測・營運指標
資料連接器   MockBank（示意資料）→ 之後換成行內 API 或 MCP Server
模型         Provider 介面：mock（預設）／OpenAI 相容端點／Azure・Vertex・Bedrock 轉接
```

## 三個核心設計決定

**1. Agent 與情境是設定，不是程式。**
Agent 是一份文件：有哪些情境、可用哪些工具、哪些通路、用哪個模型。
情境（Skill）也是文件：觸發概念、要呼叫的工具、回覆樣板與條件。
新增或上下架 Agent 只是改狀態並經過覆核，不需要部署。
樣板裡的條件用一個受限的運算式語言（`fp/expr.py`，只允許比較、布林、四則與白名單函式），所以業務可以改條件，但不能執行任意程式。

**2. 工具是唯一能碰資料的地方，而且每次呼叫都過閘道。**
工具由數據／IT 用程式實作（之後可以是 MCP Server），情境只能組合已核准的工具。
閘道檢查三件事：工具是否啟用、這個 Agent 有沒有被授權、通路是否允許。每次存取都寫進執行軌跡。

**3. 任何設定變更都是一張變更單。**
依風險分流：低風險自動生效，中風險主管覆核，高風險風控法遵覆核；送審人不能自己核准。
核准前可以跑「影響評估」：把變更套在副本上重跑評測題庫，列出哪些題目的答案會變。
每個版本都留存，可以復原。

## 不綁廠商的作法

- 模型：`fp/llm.py` 定義 Provider 介面，預設 `mock` 不呼叫任何外部服務。要接真實模型時只換 Provider，執行流程不變。
- 工具：介面刻意貼近 MCP（名稱、說明、輸入、唯讀或動作），可以包成 MCP Server 給任何廠商的 Runtime 用。
- 追蹤：span 結構（名稱、種類、耗時、屬性）對齊 OpenTelemetry GenAI 慣例，可以匯出到任何 APM。
- 設定：全部是 JSON 文件，可以匯出後餵給 Bedrock AgentCore、Foundry 或 Google Agent Platform 的設定式 API。
- 後端只用 Python 內建函式庫，沒有任何套件相依。

## 資料

只使用模擬資料。3 位示意客戶的資產、交易、往來與偏好放在 `mock_customers`，一律透過 `fp/connectors.py` 存取。
平台不連任何行內系統，也不存任何真實客戶資料。


## 資料流與布建（2026-11-28 補充）

管理平台「系統架構」頁會讀取執行中的實際狀態；這裡是同一張圖的文字版。

```mermaid
flowchart LR
  subgraph 前台
    A[客戶 App／網銀（規劃）] --> API
    B[行員助理] --> API
  end
  subgraph 中台 Agent Platform
    API[對話 API] --> G1[輸入護欄] --> SEM[語意層] --> HOST[Host 路由]
    HOST --> SK[情境] --> GW[工具閘道]
    HOST --> KB[知識庫檢索]
    SK --> RECO[個人化推薦] --> LLM[模型：潤飾／依筆記作答] --> G2[輸出護欄]
    KB --> LLM
  end
  subgraph 後台 管理平台
    PM[業務 PM：知識、商品、活動、文案、情境]
    DATA[數據團隊：Agent、工具、模型、語意層、題庫]
    RISK[主管・風控法遵：覆核、護欄、審核、稽核]
  end
  subgraph 資料
    CFG[(設定庫：含版本)]
    NOTES[(知識筆記：Markdown 資料夾)]
    LOG[(對話、軌跡、變更、稽核)]
    CORE[(行內系統：唯讀，PoC 為模擬)]
    MODEL[(模型端點：雲端／行內／地端)]
  end
  GW --> CORE
  KB --> NOTES
  LLM --> MODEL
  G2 --> LOG
  PM & DATA & RISK --> CFG
  PM --> NOTES
  CFG --> HOST
```

| 資料 | PoC 存放 | 正式環境建議 |
|---|---|---|
| Agent、情境、語意層、商品、活動、規則、護欄 | SQLite `docs`（每次變更留 `versions`） | 行內關聯式資料庫，變更走覆核 |
| 知識筆記 | `knowledge/` Markdown ＋ SQLite `docs(notes)` | 版本控管的文件庫＋向量索引 |
| 變更單、稽核 | SQLite `changes`、`audit` | 行內資料庫與稽核日誌平台，不可刪改 |
| 對話、執行軌跡 | SQLite `conversations`、`traces` | 加密、遮蔽後保存；軌跡以 OTLP 送監控平台 |
| 客戶、交易、資產 | 模擬資料 | 不複製，經工具閘道即時查行內系統 |
| 模型金鑰 | 伺服器記憶體（勾選才寫本機檔） | 金鑰管理系統 |

PoC 到正式環境要換的接口只有三個：`fp/connectors.py`（模擬 → 行內 API 或 MCP）、`fp/llm.py` 的連線、登入（`fp/auth.py` → 行內單一登入）。

## 持續優化的閉環（2026-11-28 補充）

`fp/learn.py`。對話留下三種訊號（`unmatched` 聽不懂的詞、`kb_gaps` 知識缺口、👎 回饋），學習工作把它們變成 `suggestions` 表裡的建議：

```
對話 → 訊號 → 建議（模型或規則）→ 驗證（重問舊問題＋跑題庫）→ 自動套用 或 待審（每週上限）→ 生效 → 問法進題庫 → 下一輪對話
```

設計上的三個決定：

1. **模型只提建議，不直接改設定。** 生效與否由驗證結果與人決定；模型失敗時退回規則比對，流程不中斷。
2. **自動套用只限「低風險、可驗證、可撤回」的類型**（目前只有詞庫同義詞）。知識內容 AI 只整理客戶的問法、建草稿，不寫答案。
3. **審核量是設計參數。** `settings.learning` 的 `min_count`、`auto_min_count`、`review_cap` 決定多少事情會到人面前；待審清單依「出現次數 ×（1＋回放改變數）× 信心」排序，超過每週上限的排隊。

對應金管會代理 AI 安全諮詢文件的「可觀測、可限制、可阻斷、可復原、可回溯」：建議與依據都留紀錄；自動套用範圍由設定限制；可整個關閉；每筆可撤回；變更單與稽核可回溯。

## 行內目標架構（2026-11-28 補充）

`docs/FinPulse_行內目標架構圖.html`（由 `docs/build_inbank_diagram.py` 產生）：搬進行內後的分區、資料流、資料存放、環境、分階段、零件對照、監理對照與待決事項。行內既有系統的名稱與分區是推定，標 ◇，要與資訊處確認。`docs/FinPulse_系統架構圖.html` 則是 PoC 現況。

## 知識管理對照一般 RAG 做法（2026-11-28 補充）

對照常見的 RAG 流程（切分 → 向量化 → 檢索 → 重排 → 生成）與知識庫管理建議，這個平台目前的狀態：

| 建議 | 現況 |
|---|---|
| 依標題切分、不要切斷上下文與表格 | 以 Markdown 的 `##` 小節為單位，整節一起取用。健檢會標出超過 500 字的小節，提醒拆開 |
| 找不到依據就回答不知道、回答附出處 | 已做：信心不足不回答並記入知識缺口；回答附「筆記〈小節〉＋查核日」 |
| 淘汰舊檔、標註生效日期，避免新舊版本一起被撈到 | 已有生效／到期日與到期提醒；健檢新增「標題相近，可能新舊並存」 |
| 用已知答案的問題測試 | 題庫；健檢新增「這篇筆記沒有任何題目會引用」 |
| 依部門或職級過濾可檢索的範圍 | 已做到對客／內部兩層 |
| 跨全庫的加總統計不要靠檢索 | 已做：帳單、消費統計走工具查資料，不走知識庫 |
| 混合檢索（關鍵字＋向量）與重排序 | 已做，選用（`fp/vectors.py`，預設關閉）：關鍵字有把握時以關鍵字為準；只靠向量找到的段落要由對話模型確認能回答才引用。尚未用真實向量模型驗證；沒有獨立的重排序模型，由對話模型兼做「能不能回答」的判斷 |
| 掃描檔 OCR、表格還原 | Word 檔可匯入（`fp/importer.py`），表格轉成 Markdown 表格並留在同一小節；PDF 與掃描檔不支援 |

## 參考 Langchain-Chatchat 之後的取捨（2026-11-28 補充）

| 它的做法 | 這個平台 |
|---|---|
| 向量＋BM25 的混合檢索 | 採用，見上表。差別是只靠向量的命中要再經模型確認，而且不能蓋過已命中的情境，因為銀行場景答錯的代價比答不出來高 |
| 上傳文件建立知識庫 | 採用一半：Word／Markdown／文字檔轉成草稿，仍要人檢查與覆核後才發布，不是上傳即生效 |
| 應用層與推論層分開，走 OpenAI 相容介面 | 原本就是（`fp/llm.py`）；向量模型也走同一個端點 |
| 多個知識庫分開管理 | 未採用。目前用筆記類型與「對客／內部」分層；要做到每個 Agent 各自的知識範圍是下一步 |
| 檔案對話、搜尋引擎、Text-to-SQL、文生圖等工具 | 未採用。對客服務的資料一律經工具閘道取用核定的欄位，不讓模型自己組查詢 |

## 需不需要向量資料庫（參考 Milvus 的選型建議後，2026-11-28 補充）

目前不需要。知識庫是幾十到幾千個小節，`fp/vectors.py` 把向量放在 SQLite、查詢時全部比一遍，等同向量庫的 FLAT 索引（召回 100%），這個量級比任何近似索引都準也夠快。

採用的兩點：

- **融合排序**：關鍵字沒把握時，候選段落用倒數名次融合（RRF，k=60）把關鍵字名次與語意名次合起來排，不再只看語意第一名。
- **可替換的存放介面**：`vectors.SqliteVectors` 只有 rows／upsert／delete／count 四個方法。之後要換 pgvector 或 Milvus，只實作這四個方法。

何時要換：小節數到十萬以上，或開始把對話紀錄、客戶長期記憶也做成向量時。行內若已有 PostgreSQL，數百萬筆以內優先考慮 pgvector；再往上才評估 Milvus 這類分散式向量資料庫。向量是由筆記算出來的衍生資料，不需要備份，重建即可。

## 評測怎麼分層（參考 MLflow 的 LLM 評估做法後，2026-11-28 補充）

| MLflow 的做法 | 這個平台 |
|---|---|
| 每一步自動留軌跡、OpenTelemetry 相容 | 原本就有：每則對話每一步一筆 span，可匯出 OTLP |
| 資料集＝輸入＋預期，批次評估 | 題庫（`tests`）：預期情境、應包含、不應出現 |
| 確定性規則＋ LLM 裁判兩種 scorer 並用 | 規則檢查五個面向每次都算（`evals.dims`）；模型裁判手動跑（`evals.judge_run`）：切題、忠於資料、符合規範 |
| Guidelines：用自然語言寫合規規範 | `settings.eval.guidelines`，白話條文，修改走覆核 |
| 開發期用便宜的檢查，發版前才用大模型當裁判 | 同樣的分工：規則檢查隨時跑；裁判在發版前或換模型時跑 |
| 黃金題庫接 CI、設分數門檻擋合併 | `settings.eval.pass_rate_min`（預設 85%）；影響評估低於門檻會示警。AI 學習的自動套用另外要求「題庫不退步」。目前是示警，不是硬擋 |
| 抽樣記錄與檢查 | 回覆審核：有風險訊號的全收，其餘依比例隨機抽 |
| Prompt 版本、別名切換、回復 | 設定庫的版本與回復涵蓋 Agent 提示；沒有做 champion／challenger 別名，候選版本用「影響評估」在副本上比較 |
| Trace 會存完整內容，要先去識別化 | 輸入護欄先遮蔽卡號等再進流程；對話紀錄的保存與調閱仍列在行內待決事項 |

沒有直接導入 MLflow：平台已經有自己的軌跡、題庫與版本，而且不能加相依套件。軌跡是 OTLP 格式，行內若有 MLflow 或其他觀測平台，可以直接收。
