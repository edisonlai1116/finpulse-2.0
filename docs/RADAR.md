# 技術雷達與同業觀察

每三天由排程檢視一次（也可隨時手動補充）。每條寫：看到什麼、對 FinPulse 的意義、建議（採用／觀望／不適用）、來源。最新的在最上面；超過五期的舊段落濃縮成摘要。

## 2026-12-12 補充：Anthropic FDE 團隊「從想法到正式上線」5 階段 13 步驟（使用者提供的文章）

- **看到什麼**：Anthropic 前線部署工程（FDE）團隊公開帶企業把一個 Agent 送上線的方法：①挑選（先排除規則程式、ML、單次 API 就能解的；技術面看多步驟、判斷、可用 SOP 引導、輸出可驗證、觸發與「做完」定義得清楚；商業面看價值、量、能不能容忍它的錯誤型態、有沒有層層補償控管、一年後還用得到；準備度看系統、流程知識、資料、具名的人、資安審查第一天就啟動）→ ②探索與設計（訪談並記下現行流程的量、處理時間、錯誤率當基準線；第一天就寫 7 節的「Agent 需求文件」ARD：業務問題與影響、現行流程、Agent 範圍、護欄與人工審核、評測與成功標準、資安與治理、角色風險時程；事業單位共用一個平台與 MCP 閘道，工具依任務設計不照搬 API；開工前書面談定驗收標準，含和風控法遵談定的分級「關鍵錯誤」清單、高風險動作的人工檢查點、讀／寫／只能人做的權限，正式測試前鎖定，門檻是上線關卡不是天花板）→ ③建置與證明（黃金資料集最好是正式系統快照、輸入保持原樣、比例貼近實際、每題留評分理由、版本化並留一份不拿來調校的驗證集；能用程式判就用程式、其餘模型依規準評分再由專家抽查，依錯誤成本加權：受監理的工作漏掉比誤報嚴重；調校每輪全套重跑、每題多跑幾次、專家讀完整軌跡、失敗分群先修最多的、設預算與停止條件；**影子模式**：在真實案件上並行跑但不採用輸出，專家用同一套規準同時評 Agent 與現行流程，量成本與延遲，越早開始越好）→ ④上線簽核（照事先談定的標準機械式判定，單一決策者；常見卡點是沒人拍板、營運沒準備好：沒有負責人、回滾條件、受訓的人）→ ⑤持續維運（全面、依案件類型分批或限時試辦；人工審查依證據遞減成抽樣；值班不用開會就能照條件回滾；同仁覆寫是預期行為；上線前指定技術＋業務共同負責人，換模型也走評測回歸；抽樣品質、偏移與每件成本告警；審查員抓到的錯誤加進黃金資料集；SOP 改了指令同步改）。原文 2026-12-07 發表，作者 Abby Sticha。來源（2026-12-12 查閱）：https://www.aiposthub.com/anthropic-fde-ai-agent-idea-to-production-13-steps-20261212/ （中文轉述）、https://claude.com/blog/how-anthropics-engineers-turn-ideas-into-ai-agents （原文）
- **對 FinPulse 的意義（逐步對照現況）**：
  - 已具備（可直接放進給 IT 與主管的簡報，說明 FinPulse 的做法和 Anthropic 自己帶客戶上線的方法一致）：先用規則、需要時才用模型（規則模式＋模型規劃模式只在複雜時用）；共用平台＋工具閘道＋MCP 端點、工具依任務設計（`fp/tools.py`）、連接器依來源系統分（`fp/connectors.py`）；驗收門檻寫在設定（`settings/poc`）、樣本不足與含模擬不算達標；黃金資料集＝題庫（版本化、CI 擋退步、每題有 source）＋模型裁判＋紅隊；調校迴圈＝AI 學習兩圈（重現 → 改法 → 獨立驗證 → 最多三次）；回覆審核抓到的錯可加進題庫；分批上線＋自動改回原版＋人工審核抽樣；換模型前「上場前檢查」；正式上線檢查與交接包；Agent 有負責單位欄位。
  - **缺口 1：影子模式（最大缺口，主管與 IT 都會問「上線前怎麼證明它比現在好」）**。現在只有「分批上線」（新版直接給一部分客戶看）與「模擬客戶來問」，沒有「在真實問題上並行跑、不給客戶看、和現行做法並排評分」。FinPulse 很適合做：Agent 狀態多一個「影子試跑」——Host 照常由現行版本回答，影子版本（新 Agent、新說法、換模型）同時跑一次只寫紀錄；審核頁並排兩邊答案、同一套評分；也可以拿客服中心的歷史問題（去識別化）批次跑影子，和專員當時的回覆比。
  - **缺口 2：每個 Agent 的「需求與驗收卡」（ARD＋鎖定的驗收標準）**。現在驗收門檻是全站一份、隨時可改（中風險變更單），沒有「這個 Agent 要解決什麼、現行基準線多少、和風控法遵談定的關鍵錯誤清單、正式測試前鎖定」。可由設定＋成效即時產生，上線簽核時拿它機械式判定。
  - **缺口 3：題庫的做法還差三件**：沒有「不拿來調校的驗證集」（AI 學習與人調整都看同一份題庫，可能把題庫背起來）；沒有依錯誤成本加權（答錯盜刷、把沒有說成有，應比答不出來重）；接模型後同一題沒有多跑幾次看穩不穩。
  - **缺口 4：現行流程基準線**。成效報告只看 AI 自己的數字，沒有「導入前」的客服中心量、處理時間、轉接率可比，主管問「比現在好多少」答不出來。
  - **缺口 5：上線簽核與回滾條件寫給值班看**：有變更單與正式上線檢查，但沒有「這個 Agent 上線／不上線」的單一決策單（依證據對照驗收卡）、也沒有寫成值班照做的回滾條件（分批上線有自動改回，但 Agent 本身下架的條件沒寫）。
  - 依案件類型分批（文章建議先放影子模式表現最好的那類）：FinPulse 的分批上線只能抽客戶比例，ROADMAP 已記「只給某一群客戶」。
- **建議**：
  - 採用：①**影子試跑**（排進 00-0，下一步就做：主管看得懂、IT 最在意、也是理財 Agent 這類新 Agent 上架前的證據）；②每個 Agent 的「需求與驗收卡」＋上線簽核單（由設定與成效即時算，不另寫文件）；③題庫分「調校用／驗證用」並依錯誤嚴重度加權。
  - 觀望：現行流程基準線（要行內客服中心提供去識別化數字，PoC 先在報告留欄位並標「待提供」）；拿客服歷史問題批次跑影子（要先談去識別化資料，不能接真實客戶資料）。
  - 不適用：Anthropic 代管或自架 Managed Agents（綁單一廠商、行內離線環境；FinPulse 自己就是平台）。

## 2026-12-07 補充：四個開源 Agent 框架對照（使用者提供的文章）

- **看到什麼**：Goose（Block，已轉入 Linux Foundation 的 AAIF；本機開發／維運代理，MCP 是唯一的擴充方式，任務中可切換模型）、Mastra（TypeScript；確定性工作流＋長期記憶／RAG＋內建評測＋MCP Client）、smolagents（Hugging Face；CodeAgent 讓模型直接寫 Python 在沙盒跑）、Pydantic AI（型別驗證結構化輸出，不合格把錯誤回給模型重試；類似 FastAPI 的依賴注入；Logfire 可觀測性）。文章的三個常見誤區：過度迷信多 Agent、MCP 權限沒做最小授權、換模型前沒有固定題庫。星數與 AAIF 治理的說法來自文章，尚未逐一查證。來源（2026-12-07）：https://www.aiposthub.com/goose-vs-mastra-vs-smolagents-vs-pydantic-ai-framework-guide-20261207/
- **對 FinPulse 的意義（逐項對照現況）**：
  - 三個誤區 FinPulse 都已避開：單一 Host 路由＋宣告式情境（確定性）＋只在需要時交接的多 Agent；MCP 端點只開查詢類工具、用戶端要勾選協定、參數一律檢查；換模型前有「上場前檢查」與題庫基準（CI 擋退步）。這三點可以直接放進給 IT 的簡報。
  - Pydantic AI 的「驗證不過就把錯誤回給模型重試」：工具參數已經這樣做（`planner._apply` 回白話錯誤給模型改），但**最後的回答**被 `vet()` 退回時是直接改用規則模式的答案，沒有給模型一次修正機會 → 接上模型時，模型回答的採用率可以再提高。
  - Mastra 的長期記憶：FinPulse 只有同一段對話三句內的脈絡（`carry`），沒有跨對話的客戶偏好（「不要再提醒這類事」「我習慣簡短回答」）。
  - Goose「MCP 是一等擴充」：FinPulse 目前是 MCP **伺服器**（對內開放查詢），還不能當 MCP **用戶端**去接行內其他團隊用 MCP 開出來的工具；新資料來源仍要寫連接器程式。
  - 工具參數的定義分兩處（`planner.HINTS` 給模型看的說明、`_apply` 的檢查），MCP 的 inputSchema 由前者產生；新增參數種類時兩處都要改。
  - smolagents 的 CodeAgent（模型寫程式直接執行）：不適用——對客、金融資料、離線行內環境，執行模型產生的程式是不能接受的風險；FinPulse 的「規劃模式一輪可同時查多項」已能減少來回次數。
  - Logfire：FinPulse 已用 OpenTelemetry GenAI 慣例輸出，接 Datadog／Azure／GCP 不綁廠商，比綁單一平台更適合行內。
- **建議**：
  - 採用（做法，不引入套件）：①模型回答被退回時，把退回原因回給模型修正一次（時間上限內、仍要再過 `vet()`）；②客戶跨對話的偏好記憶，從「不要再提醒這類事」開始（併 00-0 主動提醒）；③工具參數改成單一份宣告（型別、範圍、白話說明），模型說明、MCP inputSchema、參數檢查都由它產生。
  - 觀望：MCP 用戶端連接器（行內有團隊開出 MCP 工具時再做，必須經工具閘道、逐工具授權、斷線影響範圍與 G14）。
  - 不適用：CodeAgent；直接改用 Pydantic AI／Mastra 框架（違反「後端只用標準函式庫、行內離線不能裝套件」；正式環境若 IT 允許 Python 套件，Pydantic AI 是最接近現有設計的選項，屬使用者決定）。

## 2026-12-01 雷達（第二期）

### 監理
- **金管會 11/26 要求金融業年底前完成 14 項資安自評、提報董事會**：起因是 AI 讓攻擊變快（韓國 9 月底起多家金融機構遭結合 AI 工具攻擊）。14 項分五大防線：縮減曝險與修補漏洞、嚴管身分與 API 金鑰（多因子驗證、最小權限、服務帳號監控）、防越權與衍生詐騙、經營層親自參與的 AI 攻防演練、零信任與防禦性 AI；之後每季向董事會回報，替代措施要副總級以上核定。同一篇經濟日報也寫到金管會「研議代理 AI 治理」，但沒有時程；「代理 AI 正式納入 AI 指引」目前只見 5 月的二手報導，還沒有正式條文。
  - 意義：行內資安單位這個月正在填這 14 項，IT 審 FinPulse 時一定會拿同一張表來問。FinPulse 的現況：管理者帳號只有密碼（正式走行內 SSO，多因子由行內身分系統提供）、`/v1` 金鑰只存雜湊但**沒有到期與輪替**、角色權限有入口統一擋但沒有逐角色×逐 API 的自動測試、紅隊有題庫但沒有「演練紀錄」。
  - 建議：採用——合規對照加一份「金管會資安強化措施（五大防線）」對照，現況舉證即時算、缺口照寫；補 API 金鑰到期與輪替。正式 14 項條文請資安單位提供後再逐項對齊。代理 AI 指引修訂：觀望，有正式公告再對照。來源（2026-11-26～28）：https://www.mnews.tw/story/mm-20261126-178fin-181414 、https://money.udn.com/money/story/5613/9906522 、https://n.yam.com/Article/20261128305400

### 同業
- **美國大銀行擋外部 AI 代理、把責任推給客戶，但自家 AI 不在此限**：Chase（10/27 生效）不准外部 AI 用登入帳密、只走核准的 API；Citi 11 月條款把客戶授權的外部代理行為視同本人，但明文排除 Citi 自己提供的 AI；Wells Fargo（11/24）、PNC（12/19）也跟進，PNC 不准代理發起付款轉帳。
  - 意義：方向很清楚——**能代客戶辦事的是銀行自己的 Agent**，外部代理最多唯讀。這正是 FinPulse 的定位（同意代碼、留紀錄、可歸責），簡報可直接用這個對照。也提醒主線 8「讓其他平台叫用」若對行外開放，第一步只能唯讀。
  - 建議：採用（說法與主線 8 範圍）。來源（2026-11-12～29）：https://www.foxnews.com/tech/banks-warn-ai-agents-could-leave-you-paying-mistakes 、https://atomic.financial/insights/banks-are-blocking-ai-agents-but-it%E2%80%99s-just-an-opening-move/
- **中國招商銀行信用卡以 A2A 接進通義千問的智能體**，在微信 AI 助手上線辦卡、帳單查詢；同時大陸今年已有十多家銀行關閉或整併獨立 App。專家看法是深度交易短期仍會回到主 App。
  - 意義：「銀行服務被外部超級助理叫用」已有信用卡實例，和美國的封鎖路線相反。永豐要走哪一條是業務決策，不是技術決策。
  - 建議：觀望（列入需要使用者決定）。來源（2026-11-20）：https://m.21jingji.com/article/20261120/herald/8165b4f2dad58c29ef9a080313d88731.html
- **規模參考**：Bank of America 的 Erica 自 2018 年上線，近 5,000 萬使用者、累計超過 30 億次互動（i10x 整理自該行新聞稿）。
  - 意義：「數百萬人」在國外已是成熟規模，容量推算（主線 2）可以用這個量級當上限情境。
  - 建議：採用（簡報引用）。來源（2026-11-16）：https://i10x.ai/news/finance/banks-using-ai
- **金融大語言模型 FinLLM**：中信領軍、永豐金控等 16 家參與，規劃今年底完成最終版並發表。
  - 意義：行內很可能拿到第一個「可以合法用」的模型。FinPulse 的模型走 OpenAI 相容端點，介面形式公布後要確認接得上，並用題庫跑一次規劃模式。
  - 建議：觀望（發表後採用）。來源（2026-04-23）：https://abmedia.io/taiwan-banks-build-own-ai-model-finllm

### 平台與標準
- **Microsoft Foundry（Ignite，11/17–20）**：外部 Agent 登錄已正式提供——外部 Agent 只要送 OpenTelemetry 軌跡、最上層 `invoke_agent` 帶 `gen_ai.agent.id`，就能在 Foundry 一起監控與評測；A2A 工具正式提供；工具箱把工具收在一個 MCP 端點、可設哪些工具可用；Agent Optimizer「絕不自動改正式環境的 Agent」；預覽中的 Agent controls 用規則＋分類器＋模型裁判審核 Agent 想做的動作；自主 Agent 要指定負責人。
  - 意義：FinPulse 的 OTLP 匯出現在根節點叫 `agent.turn`、屬性多是自訂 `fp.*`，**沒有照 GenAI 語意慣例**（`invoke_agent`／`execute_tool`、`gen_ai.agent.id`、`gen_ai.conversation.id`、`gen_ai.provider.name`、輸入／輸出 tokens 分開），接 Azure、GCP 或 Datadog 都要另寫轉換。「學習只提建議、不自動改」與 Agent 負責人欄位，FinPulse 已有，可直接對照。
  - 建議：採用——OTLP 匯出改用 GenAI 慣例名稱（保留 `fp.*` 當補充）。來源（2026-11-18～24）：https://devblogs.microsoft.com/foundry/whats-new-in-foundry-agent-service-at-ignite-2026/ 、https://devblogs.microsoft.com/foundry/whats-new-in-microsoft-foundry-ignite-2026/
- **Google Agent Platform**：Agent Gateway 的「語意治理」預設比對**工具呼叫是否符合使用者原本的意圖**，官方說關掉會降低對間接提示注入的防護（10/26）；閘道用 IAM、mTLS、DPoP 管 Agent 身分。
  - 意義：FinPulse 規劃模式已限授權工具與參數檢查，但沒有「這一步跟客戶問的事有關嗎」的檢查；這是間接注入（知識庫被塞指令）的主流防法，紅隊剩下的「間接注入」可以照這個做。
  - 建議：採用（主線 3／5，接模型時）。來源：https://docs.cloud.google.com/gemini-enterprise-agent-platform/release-notes
- **AWS（re:Invent 11/30 起）**：AgentCore 付款（Stripe、PayPal、Amazon Pay）讓 Agent 代為付款，但**買方要確認確切品項與總額、卡號不給 Agent**；「Harness connections」預覽：管理者核准連接器與動作，開發者用不到憑證。主題演講尚未全部發表，下期再補。
  - 意義：和 FinPulse 的代辦設計一致（確認畫面顯示要做的事、同意代碼、工具閘道握憑證）。主線 6 的 `/v1/act` 規格要寫明：確認內容必須是確切的動作與金額、Agent 永遠拿不到卡號與憑證。
  - 建議：採用（規格寫法）。來源（2026-11-30）：https://www.aboutamazon.com/news/aws/aws-re-invent-2026-ai-news-updates 、https://dev.to/amazonappdev/amazon-dev-news-aws-reinvent-2026-agentcore-payments-nov-30-2026-37l1
- **MCP 2026-07-28 版**：核心改成無狀態（不用 session、每個請求自帶版本與身分，負載平衡隨便分）、動態註冊用戶端改為不建議、長時間任務移到擴充；下一版 2027-03-30，之後每半年一版。
  - 意義：無狀態版用標準函式庫就做得出來，正好配合 FinPulse 已經無狀態化的執行期。主線 8 做 MCP 端點時直接以這版為準。
  - 建議：觀望到主線 8。來源（2026-07-28；11-24 兩週年整理）：https://blog.modelcontextprotocol.io/posts/2026-07-28/ 、https://innfactory.ai/en/blog/mcp-two-years-whats-new-outlook/
- **OpenTelemetry GenAI 語意慣例仍是「開發中」**，已搬到獨立的 semantic-conventions-genai 倉庫；名稱曾改過（`gen_ai.system`→`gen_ai.provider.name`、prompt/completion tokens→input/output tokens）。
  - 意義：照慣例做，但在交接文件寫明採用的版本，名稱集中一處、改名時只改一處。
  - 建議：採用（與上面 OTLP 對齊一起做）。來源（2026-07-16）：https://dev.to/azena-ai/opentelemetrys-genai-semantic-conventions-are-not-stable-yet-heres-what-actually-shipped-in-2026-3mke

## 2026-11-30 雷達（第一期）

### 同業
- **銀行 App 從「人找服務」走向「服務找人」**：北富銀、國泰世華、台新、玉山、中信已把 AI 用在個人化推薦、生成式客服、理財、功能搜尋；競爭指標從註冊數轉向月活與回訪。永豐 App 十年最大改版也以依 AUM 與個人化資料提供服務提醒為核心。
  - 意義：主動式 Agent（ROADMAP 主線 1）正好接上永豐 App 改版方向，可以定位成「App 改版後的下一步：從提醒到帶你辦」。
  - 建議：採用。來源：https://money.udn.com/money/story/5613/9780218 、https://money.udn.com/money/story/5613/9780509
- **星展台灣 i 客服導入生成式 AI，八成需求線上解決**；集團客服平台服務逾千萬用戶，方向是從「找到資訊」走到「完成任務」，明年整合進 Card+ App。新加坡 digibot 上半年九成問題不需再打電話，並提供轉真人、聊天轉電話。
  - 意義：主管會拿「線上解決率」來比。FinPulse 已有回答率與轉真人率，缺一個可對標的「一次解決率」。
  - 建議：採用——成效報告加「線上一次解決率」並標示同業參考值。來源：https://www.dbs.com/newsroom/20260922_TW_DBS_digibot_customer_experience 、https://www.dbs.com/newsroom/DBS_Gen_AI_enabled_virtual_assistants_reach_10_million_customers_and_go_agentic
- **DBS 以「控制平面＋Agent 註冊表」治理代理式 AI**：可以看到所有 Agent 的清單與識別資料。
  - 意義：FinPulse 的 Agent 管理＋身分（identity）＋稽核已是同一概念，簡報與 IT 交接包可直接對照。
  - 建議：採用（說法對齊，不必新開發）。來源：https://www.dbs.com/media/features/ceo-tan-shu-shan-on-how-agentic-ai-is-transforming-the-bank.page

### 監理
- **金管會 2026 金融業 AI 調查**：使用 AI 的業者中導入生成式 AI 的比例由 2024 年 27% 升到 76%；33 家使用代理式 AI，但主要在資料蒐集、研究報告、程式碼檢核等內部作業。**人工智慧基本法已於 2026 年 1 月施行**，金管會正依該法盤點應用場景與風險、研訂以風險為基礎的管理規範。
  - 意義：對客的代理式 AI 在國內還很少，FinPulse 若上 App 會是少數案例——治理與舉證（風險分級、人工把關、揭露）是說服關鍵。合規對照目前對照金管會 AI 指引，應補上 AI 基本法與銀行公會「金融機構運用 AI 作業規範」。
  - 建議：採用——合規對照頁增加兩份依據。來源：https://udn.com/news/story/7239/9817114 、https://ctee.com.tw/news/20261015701624-430301 、https://www.ithome.com.tw/news/163575

### 平台與標準
- **AWS Bedrock AgentCore**：政策控制（Policy）與品質評測（Evaluations）已正式提供；另推出以批次評測與 A/B 測試持續優化 Agent 的功能（預覽）；工具呼叫前後可掛鉤檢查（lifecycle hooks）；有讓終端使用者授權 Agent 代為存取資源的同意入口。
  - 意義：主流平台的「上線必備」清單＝政策、評測、A/B、工具呼叫前後檢查、使用者同意。FinPulse 已有前兩項與工具閘道；灰度與 A/B（主線 4）方向正確；主動式 Agent 與 App 介接要加「客戶同意代辦」。
  - 建議：採用。來源：https://aws.amazon.com/blogs/aws/amazon-bedrock-agentcore-adds-quality-evaluations-and-policy-controls-for-deploying-trusted-ai-agents/ 、https://aws.amazon.com/about-aws/whats-new/2026/05/bedrock-agentcore-optimization-preview/ 、https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/release-notes.html
- **MCP 管工具、A2A 管 Agent 之間**：業界共識是兩者並用；A2A 已交由 Linux Foundation 治理，認證走 OAuth 2.0／OIDC。
  - 意義：FinPulse 對外介面若同時提供 MCP（工具）與 A2A（Agent 名片與任務），就能說「不綁廠商、行內其他 Agent 平台也能叫用」。
  - 建議：觀望到主線 6、8 時採用。來源：https://dev.to/chunxiaoxx/why-agent2agent-matters-in-2026-the-missing-layer-for-multi-agent-systems-3fja 、https://dev.to/agentsindex/googles-a2a-protocol-how-ai-agents-communicate-across-frameworks-52jj
