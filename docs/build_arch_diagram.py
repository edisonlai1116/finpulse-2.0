# 產生「FinPulse Agent Platform 系統架構圖」單檔 HTML。內容依程式碼現況（commit ef3dc03）。
from html import escape as E
NAVY, GOLD, MUT, LINE = '#13294B', '#D4892A', '#6B7685', '#D5DBE5'
out = []
def rect(x, y, w, h, fill='#fff', stroke=LINE, rx=7, dash='', sw=1.2):
    out.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}" stroke="{stroke}" stroke-width="{sw}"{f" stroke-dasharray={chr(34)}{dash}{chr(34)}" if dash else ""}/>')
def text(x, y, s, size=12, weight=700, fill='#1F2937', anchor='start', mono=False):
    fam = ' font-family="Consolas,Menlo,monospace"' if mono else ''
    out.append(f'<text x="{x}" y="{y}" font-size="{size}" font-weight="{weight}" fill="{fill}" text-anchor="{anchor}"{fam}>{E(s)}</text>')
def box(x, y, w, h, title, lines=(), top=NAVY, dash='', fill='#fff', tsize=13, lsize=11.5, mono_last=False):
    rect(x, y, w, h, fill=fill, dash=dash)
    out.append(f'<rect x="{x}" y="{y}" width="{w}" height="4" rx="2" fill="{top}"/>')
    text(x + 9, y + 21, title, tsize, 900, NAVY)
    for i, l in enumerate(lines):
        text(x + 9, y + 38 + i * 15.5, l, lsize, 700, '#4F5B6B', mono=(mono_last and i == len(lines) - 1))
def arrow(pts, color=NAVY, dash='', label='', lx=0, ly=0, w=2, la='start'):
    d = 'M' + ' L'.join(f'{x},{y}' for x, y in pts)
    mk = {NAVY: 'aN', GOLD: 'aG'}.get(color, 'aM')
    out.append(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{w}"{f" stroke-dasharray={chr(34)}{dash}{chr(34)}" if dash else ""} marker-end="url(#{mk})"/>')
    if label:
        out.append(f'<text x="{lx}" y="{ly}" font-size="11.5" font-weight="900" fill="{color}" text-anchor="{la}" paint-order="stroke" stroke="#fff" stroke-width="4">{E(label)}</text>')
def band(y, h, label, sub, fill):
    rect(10, y, 1380, h, fill=fill, stroke='#E2E6EC', rx=10)
    text(26, y + 24, label, 14, 900, NAVY)
    for i, s in enumerate(sub):
        text(26, y + 42 + i * 15, s, 11, 700, MUT)

# ---------- 圖一：邏輯架構與資料流（viewBox 1400 x 830）
band(10, 118, '使用者', ['誰在用'], '#F6F7F9')
band(138, 96, '接入層', ['server.py', '單一 Python 程式'], '#F6F7F9')
band(244, 262, '中台', ['Agent Platform', 'fp/ 模組'], '#E9EEF6')
band(516, 158, '資料存放', ['PoC：一個 SQLite 檔', '＋一個資料夾'], '#FDF4E7')
band(684, 136, '外部', ['PoC 之外的系統'], '#F6F7F9')

# 使用者
box(160, 30, 235, 80, '客戶 App／網銀', ['規劃中', '內部驗證穩定後才開放'], dash='5 4')
box(410, 30, 235, 80, '行員助理', ['先上線：客服・理專・櫃員', '同一個引擎，回覆為建議話術'])
box(940, 24, 435, 92, '管理平台（21 頁）', ['業務 PM：知識、商品、活動、文案、情境、推薦規則', '數據團隊：Agent、工具、模型連線、語意層、評測題庫', '主管・風控法遵：覆核變更、回覆審核、護欄、稽核'], top=GOLD, lsize=11)
# 接入層
rect(160, 148, 1215, 20, fill=NAVY, stroke=NAVY, rx=4)
text(170, 162, '存取密碼閘門（環境變數 FP_PASSWORD）：設定後，所有頁面與 API 都要先登入；雲端主機未設密碼則整站不開放', 11.5, 800, '#fff')
box(160, 176, 485, 50, '對話 API', ['POST /api/chat・GET /api/home・POST /api/events（點擊、👍👎）'], lsize=11)
box(660, 176, 230, 50, '靜態網頁 web/', ['index.html・app.js・style.css'], lsize=11)
box(940, 176, 435, 50, '管理 API', ['/api/cfg・/api/changes・/api/kb・/api/llm・/api/evals・/api/audit …'], top=GOLD, lsize=11)
# 中台：對話執行
rect(150, 270, 745, 226, fill='#fff', stroke='#C9D5E8', rx=9)
text(222, 291, '對話執行　fp/*.py', 13.5, 900, NAVY)
text(372, 291, '一則問題依序經過 8 步；每一步留下一筆 span（OpenTelemetry 格式）；框內第三行是模組名稱', 11.5, 700, MUT)
P = [('① 輸入護欄', ['遮蔽個資', '攔截改寫指令'], 'guards', NAVY), ('② 語意層', ['詞庫比對', '解析時地金額'], 'semantic', GOLD),
     ('③ Host 路由', ['選 Agent、情境', '或交給知識庫'], 'runtime', NAVY), ('④ 情境／知識', ['宣告式情境', '筆記分段檢索'], 'knowledge', NAVY),
     ('⑤ 工具閘道', ['授權檢查', '唯一取數口'], 'tools', NAVY), ('⑥ 個人化', ['推薦規則', '護欄排除'], 'reco', GOLD),
     ('⑦ 模型接入', ['潤飾或依筆記', '逐段檢查數字'], 'llm', NAVY), ('⑧ 輸出護欄', ['禁用詞檢查', '高風險轉真人'], 'guards', NAVY)]
PX = []
for i, (t, ls, f, c) in enumerate(P):
    x = 160 + i * 91.5
    PX.append(x + 42)
    box(x, 304, 84, 90, t, ls + [f], top=c, tsize=12, lsize=10.5, mono_last=True)
    if i:
        arrow([(x - 7.5, 349), (x - 0.5, 349)], w=1.6)
text(162, 420, '回流（給後台的人處理）', 11.5, 900, NAVY)
text(162, 438, '・知識庫答不出來 → 知識缺口　　・詞庫對不到 → 待歸入的新說法', 11.5, 700, '#4F5B6B')
text(162, 455, '・護欄觸發、高風險、客戶按 👎、隨機抽檢 → 回覆審核', 11.5, 700, '#4F5B6B')
text(162, 480, '模型不可用或改寫沒通過檢查 → 自動退回規則草稿，服務不中斷', 11.5, 800, '#A3621A')
# 中台：治理
rect(930, 270, 450, 226, fill='#fff', stroke='#EBC88F', rx=9)
text(942, 291, '治理　fp/governance.py・evals.py', 13.5, 900, NAVY)
box(940, 304, 136, 74, '變更單', ['任何修改都先成單', '風險分級 低／中／高'], top=GOLD, tsize=12, lsize=10.5)
box(1090, 304, 136, 74, '覆核', ['中：主管｜高：風控法遵', '送審人不能自己核准'], top=GOLD, tsize=12, lsize=10.5)
box(1240, 304, 132, 74, '生效＋版本', ['每次生效留一版', '可復原'], top=GOLD, tsize=12, lsize=10.5)
arrow([(1076, 341), (1089, 341)], GOLD, w=1.6); arrow([(1226, 341), (1239, 341)], GOLD, w=1.6)
box(940, 392, 136, 92, '評測・影響評估', ['27 題固定題庫', '核准前先看哪幾題', '答案會變'], tsize=12, lsize=10.5)
box(1090, 392, 136, 92, '知識同步', ['資料夾 ↔ 筆記', '修改＝變更單', '核准後寫回檔案'], tsize=12, lsize=10.5)
box(1240, 392, 132, 92, '回覆審核・稽核', ['人工判定合格與否', '不合格可轉成題目', '稽核只增不改'], tsize=12, lsize=10.5)
# 資料存放
box(160, 542, 168, 120, '營運紀錄', ['conversations', 'traces（執行軌跡）', 'sessions・events', '含對話內容'], lsize=11)
box(338, 542, 142, 120, '回流佇列', ['kb_gaps', '（知識缺口）', 'unmatched', '（新說法）'], lsize=11)
box(490, 542, 200, 120, '客戶資料（全部模擬）', ['docs：mock_customers 3 位', 'population：10,000 位索引', '明細由客戶編號當場產生', '不落地'], lsize=11)
box(700, 542, 190, 120, '模型連線設定', ['var/llm_connection.json', '端點網址、模型名稱', '金鑰：預設只在記憶體', '勾選才寫入本機檔'], lsize=11)
box(940, 542, 150, 120, '設定庫', ['docs＋versions', 'Agent・情境・語意層', '商品・活動・規則', '護欄・角色・題庫'], top=GOLD, lsize=11)
box(1098, 542, 142, 120, '知識庫', ['knowledge/*.md', '（Markdown 資料夾）', '＋ docs：notes', '（已生效版本）'], top=GOLD, lsize=11)
box(1248, 542, 127, 120, '治理紀錄', ['changes', 'audit', 'evalruns'], top=GOLD, lsize=11)
# 外部
box(160, 708, 168, 96, '監控工具', ['尚未連接', '軌跡可匯出 OTLP/JSON', '任何 OpenTelemetry 工具'], top='#8E9BAE', dash='5 4', lsize=11)
box(338, 708, 352, 96, '行內系統（唯讀）', ['發卡、帳務、活動登錄、客戶 360', '尚未連接：PoC 由 connectors.py 的模擬資料代替', '正式環境改接行內 API 或 MCP，Agent 與情境不用改'], top='#8E9BAE', dash='5 4', lsize=11)
box(700, 708, 190, 96, '模型端點', ['雲端／行內：HTTPS＋金鑰', '（OpenAI 相容、Azure OpenAI）', '地端：Ollama 127.0.0.1:11434'], top='#8E9BAE', dash='5 4', lsize=11)
box(1050, 708, 238, 96, 'Obsidian（選用）', ['直接開啟 knowledge/ 資料夾編輯', '改完到管理平台按「從資料夾同步」'], top=GOLD, dash='5 4', lsize=11)

# ---- 箭頭：對話流（深藍實線）
arrow([(277, 110), (277, 175)], NAVY, '5 4'); arrow([(527, 110), (527, 175)], NAVY)
arrow([(190, 226), (190, 303)], NAVY, label='問題', lx=196, ly=258)
arrow([(843, 304), (843, 250), (600, 250), (600, 227)], NAVY, label='回覆（文字＋導向既有功能的按鈕）', lx=612, ly=245)
arrow([(245, 496), (245, 541)], NAVY, label='寫入', lx=251, ly=524)
arrow([(409, 496), (409, 541)], NAVY, w=1.5)
arrow([(PX[4], 394), (PX[4], 541)], NAVY, label='查詢（唯讀）', lx=PX[4] + 6, ly=524)
arrow([(PX[6], 394), (PX[6], 541)], NAVY, label='讀連線', lx=PX[6] + 6, ly=524)
arrow([(590, 662), (590, 707)], '#8E9BAE', '5 4', label='正式環境改接', lx=596, ly=690)
arrow([(795, 662), (795, 707)], NAVY, label='呼叫', lx=801, ly=690)
arrow([(245, 662), (245, 707)], '#8E9BAE', '5 4', label='匯出', lx=251, ly=690)
arrow([(940, 600), (913, 600), (913, 440), (896, 440)], NAVY, w=1.5)
out.append('<text x="913" y="524" font-size="11.5" font-weight="900" fill="#13294B" text-anchor="middle" paint-order="stroke" stroke="#fff" stroke-width="5">讀取已生效的</text><text x="913" y="538" font-size="11.5" font-weight="900" fill="#13294B" text-anchor="middle" paint-order="stroke" stroke="#fff" stroke-width="5">設定與知識</text>')
# ---- 箭頭：維護流（金色虛線）
arrow([(1157, 116), (1157, 175)], GOLD, '6 4'); arrow([(1157, 226), (1157, 269)], GOLD, '6 4', label='修改', lx=1163, ly=252)
arrow([(1306, 378), (1306, 385), (1233, 385), (1233, 510), (1015, 510), (1015, 541)], GOLD, '6 4', w=1.6, label='生效', lx=1021, ly=530)
arrow([(1306, 484), (1306, 541)], GOLD, '6 4', label='留紀錄', lx=1312, ly=524)
arrow([(1180, 484), (1180, 541)], GOLD, '6 4', label='寫回', lx=1186, ly=524)
arrow([(1140, 541), (1140, 485)], GOLD, '6 4', w=1.6)
arrow([(1169, 707), (1169, 663)], GOLD, '6 4', label='編輯檔案', lx=1175, ly=690)
D1 = '\n'.join(out)

CSS = '''
:root{--navy:#13294B;--gold:#D4892A;--goldbg:#FDF4E7;--goldln:#EBC88F;--gray:#EEF1F5;--gray2:#F6F7F9;--line:#E2E6EC;--mut:#6B7685;--txt:#1F2937;--navybg:#E9EEF6}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:"Microsoft JhengHei","PingFang TC","Noto Sans CJK TC","Noto Sans TC",Arial,sans-serif;color:var(--txt);background:#EEF1F5;line-height:1.55}
.wrap{max-width:1460px;margin:0 auto;padding:22px 24px 40px}
header{background:var(--navy);color:#fff;border-radius:12px;padding:20px 26px;border-left:8px solid var(--gold)}
header h1{font-size:26px;font-weight:900}header h1 em{font-style:normal;color:var(--gold)}
header p{font-size:14px;font-weight:700;color:#C8D3E3;margin-top:4px}
.meta{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}.meta span{font-size:12.5px;font-weight:800;background:rgba(255,255,255,.12);border-radius:4px;padding:2px 10px}
.meta span.w{background:var(--gold);color:#fff}
section{background:#fff;border:1px solid var(--line);border-radius:12px;padding:18px 20px 20px;margin-top:16px}
h2{font-size:19px;font-weight:900;color:var(--navy);border-left:5px solid var(--gold);padding-left:10px}
h2 small{font-size:13px;font-weight:700;color:var(--mut);margin-left:8px}
.lg{display:flex;flex-wrap:wrap;gap:6px 18px;margin:10px 0 8px;font-size:12.5px;font-weight:800;color:#4F5B6B}
.lg i{display:inline-block;width:34px;height:0;border-top:3px solid var(--navy);vertical-align:middle;margin-right:6px}
.lg i.g{border-top:3px dashed var(--gold)}.lg i.m{border-top:3px dashed #8E9BAE}.lg b{display:inline-block;width:14px;height:14px;border:1.5px dashed #8E9BAE;border-radius:3px;vertical-align:-2px;margin-right:6px}
svg{width:100%;height:auto;display:block}svg text{font-family:inherit}
.dep{display:grid;grid-template-columns:1fr 1fr 1.25fr;gap:14px;margin-top:12px}
.dc{border:1px solid var(--line);border-top:5px solid var(--navy);border-radius:10px;padding:13px 15px 15px;background:var(--gray2);display:flex;flex-direction:column;gap:8px}
.dc.g{border-top-color:var(--gold)}.dc.p{border-top-color:#8E9BAE;border-style:dashed;border-top-style:solid}
.dc h3{font-size:16px;font-weight:900;color:var(--navy);display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.st{font-size:11.5px;font-weight:900;border-radius:4px;padding:1px 8px;white-space:nowrap}
.st.ok{background:#E3F4EA;color:#1E7A4D}.st.wt{background:var(--goldbg);color:#A3621A;border:1px dashed var(--gold)}.st.pl{background:#EEF1F5;color:#4F5B6B;border:1px dashed #8E9BAE}
.zone{border:1.5px solid #C9D5E8;border-radius:8px;background:#fff;padding:8px 10px}.zone.d{border-style:dashed}
.zone>b{display:block;font-size:12px;font-weight:900;color:var(--mut);letter-spacing:.5px;margin-bottom:5px}
.nd{border:1px solid var(--line);border-left:4px solid var(--navy);border-radius:5px;background:#fff;padding:5px 9px;font-size:12.5px;font-weight:700;margin-top:5px}
.nd b{color:var(--navy);font-weight:900}.nd.g{border-left-color:var(--gold);background:var(--goldbg)}.nd code,td code,li code{font-family:Consolas,Menlo,monospace;font-size:12px;background:#EEF1F5;border-radius:3px;padding:0 4px}
.ar{text-align:center;font-size:12px;font-weight:900;color:var(--navy);line-height:1.2}
.dc ul{margin-left:16px;font-size:12.5px;font-weight:700;color:#4F5B6B}.dc li{margin-top:2px}
table{width:100%;border-collapse:collapse;margin-top:12px;font-size:13px}
th{background:var(--navy);color:#fff;font-weight:900;text-align:left;padding:7px 10px;font-size:12.5px}
td{border-bottom:1px solid var(--line);padding:7px 10px;vertical-align:top;font-weight:600}
td:first-child{font-weight:900;color:var(--navy);white-space:nowrap}tr:nth-child(even) td{background:#FAFBFC}
.tg{display:inline-block;font-size:11.5px;font-weight:900;border-radius:3px;padding:0 7px;white-space:nowrap}
.tg.y{background:#FBE9E7;color:#C0392B}.tg.n{background:#E3F4EA;color:#1E7A4D}.tg.m{background:var(--goldbg);color:#A3621A}
.swap{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-top:12px}
.sw{border:1px solid var(--goldln);background:var(--goldbg);border-radius:8px;padding:11px 14px}
.sw b{display:block;font-size:15px;font-weight:900;color:var(--navy)}.sw span{display:block;font-size:13px;font-weight:700;color:#4F5B6B;margin-top:3px}
.sw i{font-style:normal;font-weight:900;color:#A3621A}
.note{margin-top:12px;background:var(--navy);border-left:6px solid var(--gold);border-radius:8px;padding:10px 16px;color:#fff;font-size:14px;font-weight:800}.note b{color:var(--gold)}
footer{margin-top:14px;font-size:12px;font-weight:700;color:var(--mut)}
@media print{body{background:#fff}.wrap{padding:0;max-width:none}section,header{break-inside:avoid}@page{size:A3 landscape;margin:10mm}}
@media(max-width:1100px){.dep,.swap{grid-template-columns:1fr}}
'''
ROWS = [
 ('Agent、情境、工具授權', '<code>docs</code>：agents、skills、tools', '數據團隊', 'n', '行內資料庫；變更走覆核'),
 ('語意層', '<code>docs</code>：glossary、ontology、dictionary', '數據團隊、業務 PM', 'n', '行內資料庫；與全行資料治理對齊'),
 ('知識筆記', '<code>knowledge/*.md</code> 資料夾 ＋ <code>docs</code>：notes（已生效版本）', '業務 PM、分析師', 'n', '版本控管的文件庫＋向量索引；保留 Obsidian 編輯方式'),
 ('商品、活動、文案、推薦規則、Persona', '<code>docs</code>：products、campaigns、offers、rules、personas', '業務 PM', 'n', '行內資料庫；可與商品主檔同步'),
 ('護欄、角色、變更政策', '<code>docs</code>：guardrails、roles、users、policies', '風控法遵、主管', 'n', '行內資料庫；高風險變更雙人覆核'),
 ('版本與變更單', '<code>versions</code>、<code>changes</code>', '系統自動', 'n', '行內資料庫；不可刪改'),
 ('稽核紀錄', '<code>audit</code>（只增不改）', '系統自動', 'n', '送行內稽核日誌平台，依規定年限保存'),
 ('對話與執行軌跡', '<code>conversations</code>、<code>traces</code>、<code>sessions</code>', '系統自動', 'y', '加密、遮蔽後保存；軌跡以 OTLP 送監控平台'),
 ('回饋事件、知識缺口、新說法', '<code>events</code>、<code>kb_gaps</code>、<code>unmatched</code>', '系統自動', 'm', '行內資料庫'),
 ('評測題庫與結果', '<code>docs</code>：tests、<code>evalruns</code>', '數據團隊', 'n', '行內資料庫；納入上線前檢核'),
 ('客戶、交易、資產', '模擬資料：<code>docs</code>：mock_customers（3 位）＋ <code>population</code> 索引（10,000 位，明細由編號當場產生）', '—', 'y', '<b>不複製</b>：經工具閘道即時查行內系統，只取必要欄位'),
 ('模型連線與金鑰', '<code>var/llm_connection.json</code>（網址、模型名稱）；金鑰預設只在伺服器記憶體，勾選才寫入這個檔', '數據團隊', 'n', '金鑰管理系統；連線設定納入覆核'),
 ('登入狀態', '瀏覽器 Cookie（簽章由存取密碼導出，12 小時）；角色切換為模擬', '—', 'n', '行內單一登入，角色對應行內職務'),
]
PII = {'y': '<span class="tg y">含個資</span>', 'n': '<span class="tg n">無</span>', 'm': '<span class="tg m">可能</span>'}
HTML = f'''<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>FinPulse Agent Platform｜系統架構圖</title><style>{CSS}</style></head><body><div class="wrap">
<header><h1>FinPulse Agent Platform｜<em>系統架構圖</em></h1>
<p>前台、中台、後台的資料流，三種布建方式，以及每一種資料放在哪裡</p>
<div class="meta"><span>依程式碼現況繪製：2026/11/28・commit ef3dc03</span><span>程式庫：GitHub edisonlai1116/finpulse-2.0（私有）</span><span class="w">PoC：客戶資料全部模擬，未連接行內系統</span><span class="w">行內布建為建議，待與資訊處確認</span></div></header>

<section><h2>一、邏輯架構與資料流<small>客戶問一句話怎麼走；後台改一筆內容怎麼生效</small></h2>
<div class="lg"><span><i></i>對話流：問題 → 回覆</span><span><i class="g"></i>維護流：修改 → 覆核 → 生效</span><span><i class="m"></i>尚未連接／匯出</span><span><b></b>虛線框：PoC 尚未連接或屬規劃</span></div>
<svg viewBox="0 0 1400 830" role="img" aria-label="邏輯架構與資料流"><defs>
<marker id="aN" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="{NAVY}"/></marker>
<marker id="aG" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="{GOLD}"/></marker>
<marker id="aM" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="#8E9BAE"/></marker></defs>
{D1}</svg>
<div class="note">兩條線分開走：<b>對話流</b>只讀取「已生效」的設定與知識；<b>維護流</b>的任何修改都先成為變更單，覆核通過才生效。所以後台改到一半的內容，不會被拿去回答客戶。</div>
</section>

<section><h2>二、布建<small>同一份程式的三種放法</small></h2>
<div class="dep">
 <div class="dc"><h3>A　本機<span class="st ok">現況・已測試</span></h3>
  <div class="zone"><b>一台電腦</b>
   <div class="nd"><b>瀏覽器</b>　http://127.0.0.1:8080</div><div class="ar">⇅ HTTP（只在本機）</div>
   <div class="nd"><b>python server.py</b>　單一程式，只用 Python 標準函式庫</div><div class="ar">⇅ 讀寫檔案</div>
   <div class="nd g"><b>var/finpulse.db</b>　SQLite，全部資料表</div>
   <div class="nd g"><b>knowledge/</b>　知識筆記資料夾（Obsidian 可開）</div>
   <div class="nd g"><b>var/llm_connection.json</b>　模型連線設定</div></div>
  <div class="zone d"><b>選用</b><div class="nd"><b>Ollama</b>　127.0.0.1:11434，地端模型（平台自動偵測）</div></div>
  <ul><li>不需要網路、不用安裝套件</li><li>未設密碼時只接受本機連線輸入金鑰</li><li>已驗證：Linux＋Python 3.11／3.13；Windows 尚未實測</li></ul></div>
 <div class="dc g"><h3>B　雲端示範（Render）<span class="st ok">已上線</span></h3>
  <div class="zone"><b>網際網路</b><div class="nd"><b>瀏覽器（電腦／手機）</b>　finpulse-agent-platform.onrender.com</div></div><div class="ar">⇅ HTTPS（Render 代管憑證）</div>
  <div class="zone"><b>Render 容器（Dockerfile：python:3.12-slim）</b>
   <div class="nd"><b>存取密碼</b>　<code>FP_PASSWORD</code> 必填，未設則整站不開放</div>
   <div class="nd"><b>server.py</b>　啟動時載入初始資料＋60 則模擬對話</div>
   <div class="nd g"><b>容器內磁碟</b>　SQLite 與 knowledge/；<b>重啟即回到初始</b></div></div>
  <div class="ar">⇡ 推送後自動部署</div>
  <div class="zone"><b>GitHub</b><div class="nd"><b>edisonlai1116/finpulse-2.0</b>　私有 repo，含 <code>render.yaml</code></div></div>
  <ul><li>模型金鑰放 Render 環境變數，或登入後在「模型」頁輸入</li><li>連不到您電腦上的地端模型</li><li>公開網路：只放模擬資料與已公開資訊</li><li>免費方案：閒置後第一次開啟要等約一分鐘</li></ul></div>
 <div class="dc p"><h3>C　行內正式環境<span class="st pl">建議・待與資訊處確認</span></h3>
  <div class="zone"><b>對外區</b><div class="nd"><b>App／網銀既有閘道</b>　→ 對話 API（只收問題、回傳回覆），沿用既有身分驗證</div></div><div class="ar">⇅</div>
  <div class="zone"><b>內部應用區</b>
   <div class="nd"><b>Agent Platform 執行服務</b>　無狀態，可水平擴充</div>
   <div class="nd"><b>管理平台</b>　接行內單一登入，角色對應行內職務</div>
   <div class="nd"><b>工具閘道</b>　→ 發卡、帳務、活動登錄、客戶 360 的 API 或 MCP Server（唯讀）</div></div><div class="ar">⇅</div>
  <div class="zone"><b>資料區</b>
   <div class="nd g"><b>行內關聯式資料庫</b>　設定庫、變更單、對話與營運紀錄（取代 SQLite）</div>
   <div class="nd g"><b>文件庫＋向量索引</b>　知識筆記</div>
   <div class="nd g"><b>日誌與監控平台</b>　稽核紀錄、執行軌跡（OTLP）</div>
   <div class="nd g"><b>金鑰管理系統</b>　模型金鑰不落在應用程式</div></div><div class="ar">⇅</div>
  <div class="zone d"><b>模型出口</b><div class="nd"><b>行內 AI 閘道</b>　統一出口；可接 Google、AWS、Microsoft 或地端模型；送出前去識別化</div></div></div>
</div></section>

<section><h2>三、每一種資料放在哪裡<small>PoC 的 SQLite 全部在同一個檔案 var/finpulse.db，共 12 張資料表</small></h2>
<table><tr><th>資料</th><th>PoC 存放位置</th><th>誰維護</th><th>個資</th><th>正式環境建議</th></tr>
{''.join(f'<tr><td>{a}</td><td>{b}</td><td>{c}</td><td>{PII[d]}</td><td>{e}</td></tr>' for a, b, c, d, e in ROWS)}
</table></section>

<section><h2>四、從 PoC 到正式環境，程式上要換的三個接口</h2>
<div class="swap">
 <div class="sw"><b>① 資料連接器</b><span><code>fp/connectors.py</code>　<i>模擬資料 → 行內 API 或 MCP</i></span><span>工具與情境只認連接器的方法，不用改。</span></div>
 <div class="sw"><b>② 模型連線</b><span><code>fp/llm.py</code>　<i>規則草稿／地端 → 行內 AI 閘道</i></span><span>已支援 OpenAI 相容與 Azure OpenAI 端點；真實模型尚未實測。</span></div>
 <div class="sw"><b>③ 登入</b><span><code>fp/auth.py</code>　<i>共用密碼＋模擬角色 → 行內單一登入</i></span><span>角色與覆核權限的設定沿用。</span></div>
</div>
<div class="note">Agent、情境、語意層、知識、規則、護欄、題庫都是設定，<b>可以直接搬</b>。儲存層從 SQLite 換成行內資料庫，集中在 <b>fp/store.py</b> 一個檔案。</div>
</section>
<footer>本圖依 FinPulse Agent Platform 程式碼現況整理。標示「建議」「規劃」者不是現況；行內系統的名稱（發卡、帳務、客戶 360）為示意，實際對應待與資訊處盤點。</footer>
</div></body></html>'''
open(__import__('os').path.join(__import__('os').path.dirname(__import__('os').path.abspath(__file__)), 'FinPulse_系統架構圖.html'), 'w', encoding='utf-8').write(HTML)
print(len(HTML))
