# 技術雷達與同業觀察

每三天由排程檢視一次（也可隨時手動補充）。每條寫：看到什麼、對 FinPulse 的意義、建議（採用／觀望／不適用）、來源。最新的在最上面；超過五期的舊段落濃縮成摘要。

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
