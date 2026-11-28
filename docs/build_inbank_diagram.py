# 產生「FinPulse Agent Platform 行內建置目標架構」單檔 HTML（規劃稿）。
import sys
from html import escape as E
NAVY, GOLD, MUT, LINE, GREY = '#13294B', '#D4892A', '#6B7685', '#D5DBE5', '#8E9BAE'
out = []
def rect(x, y, w, h, fill='#fff', stroke=LINE, rx=7, dash='', sw=1.2):
    out.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}" stroke="{stroke}" stroke-width="{sw}"{f" stroke-dasharray={chr(34)}{dash}{chr(34)}" if dash else ""}/>')
def text(x, y, s, size=12, weight=700, fill='#1F2937', anchor='start'):
    out.append(f'<text x="{x}" y="{y}" font-size="{size}" font-weight="{weight}" fill="{fill}" text-anchor="{anchor}">{E(s)}</text>')
def box(x, y, w, h, title, lines=(), top=NAVY, dash='', fill='#fff', tsize=13, lsize=11.5):
    rect(x, y, w, h, fill=fill, dash=dash, stroke=GREY if dash else LINE)
    out.append(f'<rect x="{x}" y="{y}" width="{w}" height="4" rx="2" fill="{top}"/>')
    text(x + 9, y + 21, title, tsize, 900, NAVY)
    for i, l in enumerate(lines):
        text(x + 9, y + 38 + i * 15.5, l, lsize, 700, '#4F5B6B')
def arrow(pts, color=NAVY, dash='', label='', lx=0, ly=0, w=2, la='start'):
    d = 'M' + ' L'.join(f'{x},{y}' for x, y in pts)
    mk = {NAVY: 'aN', GOLD: 'aG'}.get(color, 'aM')
    out.append(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{w}"{f" stroke-dasharray={chr(34)}{dash}{chr(34)}" if dash else ""} marker-end="url(#{mk})"/>')
    if label:
        out.append(f'<text x="{lx}" y="{ly}" font-size="11.5" font-weight="900" fill="{color}" text-anchor="{la}" paint-order="stroke" stroke="#fff" stroke-width="4">{E(label)}</text>')
def band(x, y, w, h, label, sub, fill):
    rect(x, y, w, h, fill=fill, stroke='#E2E6EC', rx=10)
    text(x + 16, y + 24, label, 14, 900, NAVY)
    for i, s in enumerate(sub):
        text(x + 16, y + 42 + i * 15, s, 11, 700, MUT)

# ---------------- 總圖 viewBox 1400 x 850
band(10, 10, 1150, 104, '使用者', ['誰在用'], '#F6F7F9')
band(10, 124, 1150, 84, '對外服務區', ['只有客戶通路', '會經過'], '#FBEDEC')
band(10, 218, 1150, 280, '內部應用區', ['Agent Platform', '本專案要建的'], '#E9EEF6')
band(10, 508, 1150, 120, '平台資料區', ['平台自己的資料', '行內標準資料庫 ◇'], '#FDF4E7')
band(10, 638, 680, 200, '行內既有系統', ['只讀', '名稱為通稱 ◇'], '#F6F7F9')
rect(700, 638, 460, 200, fill='#F1ECFF', stroke='#E2E6EC', rx=10)
text(790, 662, '模型區', 14, 900, NAVY)
text(846, 662, '所有模型呼叫只走行內 LiteLLM 閘道', 11, 700, MUT)
rect(1170, 124, 220, 714, fill='#F6F7F9', stroke='#E2E6EC', rx=10)
text(1186, 148, '行內共用服務 ◇', 14, 900, NAVY)

# 使用者
box(160, 24, 300, 78, '維護與覆核', ['業務 PM・數據・主管・風控法遵・稽核', '行內電腦＋單一登入'], top=GOLD)
box(480, 24, 325, 78, '客戶｜DAWHO App・網銀', ['階段 3 才開放', '沿用 App 既有的登入'], dash='5 4')
box(825, 24, 325, 78, '行員｜客服・理專・櫃員', ['階段 2 先用；回覆是「建議話術」', '行內電腦＋單一登入'])
# 對外區
box(480, 138, 325, 58, '既有 App 後端閘道 ◇', ['防火牆・限流・驗 App 登入｜只轉送客戶代碼＋問題'], lsize=10.8)
text(170, 170, '維護者走行內網路', 11.5, 800, MUT)
text(1140, 170, '行員走行內網路，不經過對外區', 11.5, 800, MUT, 'end')
# 內部應用區：左欄 管理與學習
box(160, 250, 300, 122, '管理平台（23 頁）', ['知識・商品・活動・文案・情境・規則', 'Agent・工具・語意層・題庫', '變更單 → 覆核 → 版本 → 稽核', '單一登入；角色對應行內職務'], top=GOLD)
box(160, 386, 300, 96, '學習與評測（排程）', ['從對話訊號產生優化建議', '重問舊問題＋跑題庫驗證', '有把握的自動套用，其餘限量送審'], top=GOLD)
# 右欄 對話執行
rect(480, 250, 670, 150, fill='#fff', stroke='#C9D5E8', rx=9)
text(494, 271, '對話執行服務', 13.5, 900, NAVY)
text(590, 271, '不保存狀態，至少兩份、跨機房；客戶與行員共用同一個引擎', 11.5, 700, MUT)
CH = [('① 輸入護欄', ['遮蔽卡號等', '擋改寫指令'], NAVY), ('② 語意層', ['詞庫・客戶本體', '知識圖譜'], GOLD), ('③ 路由', ['選 Agent', '與情境'], NAVY),
      ('④ 情境／知識', ['宣告式情境', '筆記檢索'], NAVY), ('⑤ 個人化', ['Persona', '推薦規則'], GOLD), ('⑥ 輸出護欄', ['禁用詞', '高風險轉真人'], NAVY)]
for i, (t, ls, c) in enumerate(CH):
    x = 490 + i * 110
    box(x, 284, 100, 76, t, ls, top=c, tsize=12, lsize=10.8)
    if i:
        arrow([(x - 9, 322), (x - 1, 322)], w=1.6)
text(494, 384, '答不出來就說不知道並轉真人；每一步都留軌跡', 11.5, 800, MUT)
box(480, 420, 217, 62, '工具閘道', ['唯一取數口：授權、最小欄位'], lsize=11)
box(707, 420, 216, 62, '模型接入', ['唯一送模型口：遮蔽、逐段檢查'], lsize=11)
box(933, 420, 217, 62, '軌跡與稽核輸出', ['每步一筆軌跡；每次變更一筆稽核'], lsize=11)
# 資料區
D = [('設定庫', ['Agent・情境・規則・詞庫', '題庫・護欄；含每一版']), ('對話與軌跡庫', ['問題・回覆・執行軌跡', '機敏：加密、設保存年限']), ('客戶特徵庫', ['標籤・級距・Persona', '＋圖特徵（GNN）◇；每日批次']),
     ('知識庫', ['Markdown 筆記（版控）', '＋檢索索引']), ('工作階段快取', ['多輪對話的暫存', '逾時清除'])]
for i, (t, ls) in enumerate(D):
    box(160 + i * 202, 540, 182, 76, t, ls, top=GOLD, lsize=10.8)
# 既有系統
rect(160, 652, 410, 40, fill=NAVY, stroke=NAVY, rx=5)
text(170, 668, '行內 API 管理平台／整合層 ◇', 12, 900, '#fff')
text(170, 684, 'Agent 用服務帳號呼叫；只開「查詢型」API', 10.8, 700, '#C8D3E3')
for i, t in enumerate(['信用卡系統', '核心帳務', 'CRM・客戶 360', '活動登錄', '行銷同意', '推播・通知']):
    x, y = 160 + (i % 3) * 140, 704 + (i // 3) * 58
    rect(x, y, 130, 48, dash='5 4', stroke=GREY)
    text(x + 65, y + 29, t, 12.5, 900, NAVY, 'middle')
rect(585, 652, 95, 158, dash='5 4', stroke=GREY)
text(632, 676, '資料倉儲', 12.5, 900, NAVY, 'middle')
for i, l in enumerate(['每日批次', '產生標籤', '不即時查']):
    text(632, 698 + i * 16, l, 10.8, 700, '#4F5B6B', 'middle')
# 模型區
box(716, 674, 428, 66, '行內 LiteLLM 閘道（既有）', ['模型路由・金鑰・用量與費用・存取紀錄', '平台只要填它的網址與金鑰（已支援）'], top='#6D4FD0')
box(716, 756, 209, 70, 'OpenAI 模型（現行）', ['經閘道呼叫', '◇ 可否用於對客待確認'], top='#6D4FD0', lsize=10.8)
box(935, 756, 209, 70, '其他來源（保留彈性）', ['行內地端模型', 'Google・AWS・Microsoft'], top='#6D4FD0', dash='5 4', lsize=10.8)
arrow([(820, 740), (820, 755)], color='#6D4FD0', w=1.6)
arrow([(1040, 740), (1040, 755)], color='#6D4FD0', w=1.6, dash='4 3')
# 共用服務
SV = [('單一登入・身分管理', ['行員身分與職務', '服務帳號（Agent 專用）']), ('金鑰與憑證管理', ['模型金鑰、資料庫密碼', '不由人在畫面輸入']), ('監控與告警', ['收平台的執行軌跡', '回答率、延遲、轉真人']),
      ('資安監控・日誌平台', ['稽核紀錄即時送出', '不可竄改、可調閱']), ('版控・自動部署', ['程式與知識都進版控', '測試通過才能上線']), ('備援中心', ['資料庫複寫', '服務異地啟動'])]
for i, (t, ls) in enumerate(SV):
    box(1182, 162 + i * 106, 196, 94, t, ls, top=GREY, dash='5 4', lsize=10.8)
# 箭頭
arrow([(310, 102), (310, 249)], GOLD, '6 4', '維護流', 318, 228)
arrow([(642, 102), (642, 137)], NAVY)
arrow([(642, 196), (642, 249)], NAVY, label='① 問題', lx=650, ly=228)
arrow([(987, 102), (987, 249)], NAVY, label='① 問題', lx=995, ly=228)
arrow([(588, 400), (588, 419)], NAVY, w=1.6)
arrow([(815, 400), (815, 419)], NAVY, w=1.6)
arrow([(1041, 400), (1041, 419)], NAVY, w=1.6)
arrow([(251, 482), (251, 539)], GOLD, '6 4', '核可後生效（設定庫・知識庫）', 259, 527)
arrow([(430, 540), (430, 483)], GREY, '4 3', '訊號', 438, 513)
arrow([(554, 482), (554, 651)], NAVY, label='② 查這位客戶的資料', lx=562, ly=504, la='start')
arrow([(756, 482), (756, 673)], NAVY, label='③ 潤飾或依筆記作答', lx=764, ly=504)
arrow([(632, 652), (632, 617)], GREY, '4 3')
arrow([(1150, 451), (1181, 451)], GREY, w=1.6)
SVG = '\n'.join(out)

CSS = '''*{box-sizing:border-box;margin:0;padding:0}body{font-family:"Microsoft JhengHei","PingFang TC","Noto Sans CJK TC",Arial,sans-serif;color:#1F2937;background:#F6F7F9;font-size:14px;line-height:1.6}
.wrap{max-width:1440px;margin:0 auto;padding:22px 20px 60px}header{background:#13294B;color:#fff;border-radius:12px;padding:22px 26px;border-left:8px solid #D4892A}
h1{font-size:26px;font-weight:900}h1 em{font-style:normal;color:#D4892A}header p{color:#C8D3E3;font-weight:700;margin-top:4px}
.meta{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}.meta span{background:rgba(255,255,255,.12);border-radius:4px;padding:2px 10px;font-size:12.5px;font-weight:800}.meta .w{background:#D4892A}
section{background:#fff;border:1px solid #E2E6EC;border-radius:12px;padding:18px 20px;margin-top:16px}
h2{font-size:18px;font-weight:900;color:#13294B;border-left:5px solid #D4892A;padding-left:10px;margin-bottom:12px}h2 small{font-size:13px;color:#6B7685;font-weight:700;margin-left:10px}
.scroll{overflow-x:auto;-webkit-overflow-scrolling:touch}svg{display:block;width:100%;min-width:1040px;height:auto;font-family:inherit}
.lg{display:flex;gap:16px;flex-wrap:wrap;font-size:12.5px;font-weight:800;color:#4F5B6B;margin-bottom:8px}.lg i{display:inline-block;width:26px;border-top:3px solid #13294B;vertical-align:middle;margin-right:6px}.lg i.g{border-top:3px dashed #D4892A}.lg i.m{border-top:2px dashed #8E9BAE}.lg b{display:inline-block;width:16px;height:11px;border:1.5px dashed #8E9BAE;border-radius:2px;vertical-align:middle;margin-right:6px}
.note{background:#FDF4E7;border:1px solid #EBC88F;border-radius:8px;padding:9px 13px;font-weight:700;color:#7A4A12;margin-top:10px;font-size:13.5px}.note.b{background:#E8EEF7;border-color:#CBD8EC;color:#13294B}.note.r{background:#FDE4E2;border-color:#F0B8B2;color:#8E2B20}
.g3{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}.g4{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}
.c{border:1px solid #E2E6EC;border-top:4px solid #13294B;border-radius:8px;padding:12px 14px;background:#FBFCFD}.c.g{border-top-color:#D4892A}.c.x{border-top-color:#8E9BAE}.c h3{font-size:15px;font-weight:900;color:#13294B;margin-bottom:4px}.c h3 span{font-size:11.5px;font-weight:900;border-radius:3px;padding:1px 7px;margin-left:6px;background:#EEF1F5;color:#13294B;white-space:nowrap}.c h3 span.on{background:#E3F5EC;color:#1E7A4D}
.c ul{margin:4px 0 0 18px;font-size:13px;font-weight:600}.c p{font-size:13px;font-weight:600}.c .k{font-size:12px;font-weight:900;color:#A3621A;margin-top:8px}
table{width:100%;border-collapse:collapse;min-width:820px}th{font-size:12.5px;color:#6B7685;font-weight:900;text-align:left;padding:8px 10px;background:#FAFBFC;border-bottom:2px solid #E2E6EC;white-space:nowrap}
td{padding:8px 10px;border-bottom:1px solid #F0F2F5;font-size:13px;font-weight:600;vertical-align:top}td b{color:#13294B}td:first-child{white-space:nowrap}
.t{display:inline-block;font-size:11.5px;font-weight:900;border-radius:3px;padding:0 7px;white-space:nowrap;background:#EEF1F5;color:#13294B}.t.ok{background:#E3F5EC;color:#1E7A4D}.t.g{background:#FDF4E7;color:#A3621A}.t.r{background:#FDE4E2;color:#C0392B}.t.p{background:#F1ECFF;color:#6D4FD0}
ol.st{margin:0 0 0 20px;font-weight:600;font-size:13.5px}ol.st li{margin:5px 0}ol.st b{color:#13294B}
footer{margin-top:16px;font-size:12.5px;color:#6B7685;font-weight:700}footer a{color:#13294B}
@media(max-width:900px){.g3,.g4{grid-template-columns:1fr}.wrap{padding:12px 10px 40px}h1{font-size:21px}section{padding:14px 12px}}
@media print{body{background:#fff}section{break-inside:avoid}svg{min-width:0}}'''

def rows(rs):
    return ''.join('<tr>' + ''.join(f'<td>{c}</td>' for c in r) + '</tr>' for r in rs)

HTML = f'''<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>FinPulse Agent Platform｜行內建置目標架構</title><style>{CSS}</style></head><body><div class="wrap">
<header><h1>FinPulse Agent Platform｜<em>行內建置目標架構</em></h1>
<p>把現在的 PoC 搬進行內之後，系統長什麼樣子：分區、資料流、資料放哪裡、分幾步走、還有哪些事要決定</p>
<div class="meta"><span>規劃稿・2026/11/28（v3：補知識圖譜與 GNN）</span><span>對應程式：GitHub edisonlai1116/finpulse-2.0（私有）</span><span class="w">標 ◇ 的是依一般銀行架構推定，實際名稱與分區以資訊處為準</span><span class="w">不含時程</span></div></header>

<section><h2>一、三個設計原則<small>整張圖都是從這三句話長出來的</small></h2>
<div class="g3">
<div class="c"><h3>客戶資料留在原來的系統</h3><p>平台不複製帳務與交易明細。要用時透過「工具閘道」向既有系統查，只拿這一題需要的欄位。平台自己只存：設定、知識、對話紀錄、標籤。</p></div>
<div class="c g"><h3>兩個唯一的出入口</h3><p><b>取數</b>只走工具閘道，<b>送模型</b>只走行內 LiteLLM 閘道。權限、遮蔽、紀錄都卡在這兩個點，Agent 再多也不會多出新的資料出口。</p></div>
<div class="c x"><h3>程式與內容分開上線</h3><p>程式（很少改）走行內的變更管理。內容（知識、活動、情境、詞庫，天天改）走平台內的覆核。業務不用等版本就能更新內容，每一筆都有版本與稽核。</p></div>
</div></section>

<section><h2>二、目標架構總圖<small>由外到內：使用者 → 對外服務區 → 內部應用區 → 資料 → 既有系統與模型</small></h2>
<div class="lg"><span><i></i>對話流：問題 → 回覆</span><span><i class="g"></i>維護流：修改 → 覆核 → 生效</span><span><i class="m"></i>批次與紀錄</span><span><b></b>虛線框：行內既有或之後才接</span><span>◇ 待資訊處確認</span></div>
<div class="scroll"><svg viewBox="0 0 1400 850" role="img" aria-label="行內建置目標架構總圖"><defs>
<marker id="aN" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="{NAVY}"/></marker>
<marker id="aG" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="{GOLD}"/></marker>
<marker id="aM" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="{GREY}"/></marker></defs>
{SVG}</svg></div>
<div class="note b">怎麼讀：客戶或行員問一句話（①），對話執行服務依序做完六步；需要這位客戶的資料時經工具閘道去查（②），需要潤飾語氣或依知識筆記作答時經 LiteLLM 呼叫模型（③），回覆原路送回。左邊金色是維護者改內容的路；灰色是每天的批次與紀錄。</div>
</section>

<section><h2>三、一則問題跨過哪些邊界<small>每過一道邊界，帶了什麼、沒帶什麼</small></h2>
<div class="scroll"><table><tr><th>邊界</th><th>通過的內容</th><th>不通過</th><th>卡在這裡的控制</th></tr>{rows([
 ['App → 對外服務區', '問題文字、App 登入憑證；回程是回覆與按鈕', '—', '沿用 App 既有的驗證與限流 ◇'],
 ['對外服務區 → 內部應用區', '<b>客戶代碼</b>＋問題文字', '身分證字號、密碼、裝置資訊', '只開對話這一個入口；管理平台不對外'],
 ['對話執行 → 既有系統', '服務帳號、客戶代碼、要查的欄位', '任何「寫入」或交易指令', '工具閘道：每個 Agent 能用哪些工具、哪個通路能用，都是設定且有紀錄'],
 ['對話執行 → LiteLLM → 模型', '遮蔽後的問題、引用的知識段落、回覆草稿（<b>含這位客戶的金額數字</b>，例如可用額度）', '姓名（換成代號）、卡號、身分證字號；高風險情境、合規說明、核准過的推薦文案整段不送', '逐段檢查：數字被改、出現禁用詞或簡體字就不採用，保留原草稿'],
 ['資料倉儲 → 客戶特徵庫', '標籤、級距、Persona 所需欄位；之後加上 GNN 算出的關聯分數（只有分數，不含交易對象）◇', '交易明細', '每日批次；欄位清單由數據團隊與資料管理單位核定 ◇。GNN 由數據團隊在行內訓練，平台只讀分數'],
 ['平台 → 監控・日誌平台', '執行軌跡、稽核紀錄', '—', '只出不進；對話內容以遮蔽後的版本送出'],
])}</table></div>
<div class="note r">要先決定的一點：回覆草稿裡有客戶的金額數字。若 LiteLLM 後面的模型在行外（例如 OpenAI），這些數字就離開了銀行。兩個做法：<b>甲</b>、含客戶數字的段落不送行外模型，保留規則草稿（平台本來就是逐段決定送不送，加一條規則即可）；<b>乙</b>、完成委外與個資評估後才送。行員先用的階段建議採甲。</div>
</section>

<section><h2>四、資料放在哪裡<small>平台自己的資料只有六種；客戶的帳務資料不在裡面</small></h2>
<div class="scroll"><table><tr><th>資料</th><th>內容</th><th>建議機敏度 ◇</th><th>行內放哪</th><th>現在 PoC</th><th>會不會送模型</th></tr>{rows([
 ['設定', 'Agent、情境、規則、詞庫、本體、護欄、題庫，以及每一版', '<span class="t">內部</span>', '設定庫（行內標準資料庫）', 'SQLite 的 docs／versions 表', '否'],
 ['知識筆記', '商品、活動、制度、常見問題、內部話術', '<span class="t">對客的可公開</span> <span class="t g">話術屬內部</span>', '行內版控（Markdown）＋檢索索引；Obsidian 仍可編輯', 'knowledge/ 資料夾', '引用到的段落會'],
 ['對話與軌跡', '客戶的問題、回覆、每一步的執行紀錄、👍👎', '<span class="t r">機敏</span>', '對話與軌跡庫：加密、設保存年限與調閱權限 ◇', 'conversations／traces 表', '當下這一題會'],
 ['稽核紀錄', '誰在何時改了什麼、誰核准', '<span class="t r">機敏・不可改</span>', '平台留一份，同時即時送行內日誌平台', 'audit／changes 表', '否'],
 ['客戶特徵', '等級、客群、Persona、推薦所需標籤', '<span class="t r">機敏</span>', '客戶特徵庫，每日由資料倉儲產生', '模擬（由編號計算）', '否（只用來選規則）'],
 ['優化建議', '聽不懂的詞、知識缺口、AI 的建議與驗證結果', '<span class="t">內部</span>', '設定庫', 'unmatched／kb_gaps／suggestions 表', '詞與例句會'],
 ['向量索引', '每個筆記小節一筆向量（由知識筆記算出來，可隨時重建）', '<span class="t">同知識筆記</span>', '設定庫（量大時換向量庫）', 'kb_vectors 表', '筆記小節與客戶的問題會送向量模型'],
 ['模型金鑰', 'LiteLLM 的金鑰', '<span class="t r">機密</span>', '金鑰管理系統注入；關閉畫面輸入', '伺服器記憶體（畫面輸入）', '—'],
 ['<span class="mut">帳務、交易、額度</span>', '客戶的實際資料', '<span class="t r">機敏</span>', '<b>留在既有系統</b>，平台只在回答當下查詢，不落地', '模擬連接器', '算進草稿的數字會（見上）'],
])}</table></div></section>

<section><h2>五、持續優化的閉環放在哪<small>AI 自己學，但人審得完</small></h2>
<div class="g4">
<div class="c"><h3>① 訊號</h3><p>對話執行服務把三種訊號寫進對話與軌跡庫：聽不懂的詞、知識庫答不出來的問題、被按 👎 的回覆。</p></div>
<div class="c g"><h3>② 建議</h3><p>「學習與評測」排程讀訊號，經 LiteLLM 請模型判斷新詞屬於哪個概念、替知識缺口命名。模型只提建議，不能直接改設定。</p></div>
<div class="c g"><h3>③ 驗證</h3><p>把過去含這個詞的問題重問一次，再跑一次題庫。有改善、沒退步才算通過。</p></div>
<div class="c x"><h3>④ 生效</h3><p>詞庫類：次數夠、信心高、驗證通過 → 自動套用，可撤回。其餘進待審清單，每週有上限、依影響力排序。知識內容 AI 只建草稿，答案由業務寫。</p></div>
</div>
<div class="note">行內要補的：排程改用行內排程工具 ◇；「AI 提出＋一位維護者採用」是否符合雙人覆核、哪些類型可以自動套用，由風控法遵訂。這些都是設定，不用改程式。</div></section>

<section><h2>六、環境與上線流程</h2>
<div class="g3">
<div class="c x"><h3>開發<span>模擬資料</span></h3><ul><li>現在的 PoC 就是這一層（本機、Render）</li><li>一百萬位模擬客戶（仿客戶主檔）、假模型服務</li><li>不接任何行內系統</li></ul></div>
<div class="c g"><h3>測試<span>去識別化資料</span></h3><ul><li>行內測試環境，接 LiteLLM 測試金鑰</li><li>既有系統接測試環境的查詢 API</li><li>題庫、模型實測、資安檢測在這裡做</li></ul></div>
<div class="c"><h3>正式<span>真實資料</span></h3><ul><li>對話執行服務至少兩份、跨機房</li><li>資料庫主備＋備援中心複寫</li><li>復原時間與資料損失目標依行內同級系統標準 ◇</li></ul></div>
</div>
<div class="note b"><b>程式</b>：行內版控 → 自動測試（現有 57 個單元測試＋題庫）→ 測試環境 → 行內變更管理 → 正式。<br><b>內容</b>：管理平台修改 → 變更單（低風險自動、其餘主管或風控法遵覆核，可先看影響評估）→ 立即生效，可回到任一版。</div></section>

<section><h2>七、分幾步走<small>每一步多接一樣東西；不含日期</small></h2>
<div class="g4">
<div class="c x"><h3>0　PoC<span class="on">現況</span></h3><p>行外、全部模擬資料。驗證「平台做得出來、業務維護得動」。</p><div class="k">往下一步要過</div><p>副總看過；資訊處同意開測試環境與權限。</p></div>
<div class="c g"><h3>1　行內測試環境</h3><p>程式搬進行內；模型改接 LiteLLM；資料用去識別化。<b>第一次用真實模型跑題庫。</b></p><div class="k">往下一步要過</div><p>題庫通過率與模型採用率；資安檢測；查詢型 API 可用。</p></div>
<div class="c"><h3>2　行員先用</h3><p>客服、理專、櫃員。接單一登入、真實的查詢型 API、行內監控與日誌。不經過對外服務區。</p><div class="k">往下一步要過</div><p>使用期間的回覆審核結果、轉真人比例；代理 AI 場景風險自評；壓力測試與備援演練。</p></div>
<div class="c"><h3>3　對客</h3><p>經 App 既有閘道開放給客戶，仍是「帶你辦」：回答並導向既有功能頁。</p><div class="k">之後另案</div><p>串接交易系統，才能在對話裡直接辦理。</p></div>
</div></section>

<section><h2>八、PoC 的每個零件，進行內變成什麼</h2>
<div class="scroll"><table><tr><th>PoC 現在</th><th>行內</th><th>工作</th><th>說明</th></tr>{rows([
 ['Agent、情境、規則、詞庫、知識、題庫', '原樣匯入', '<span class="t ok">沿用</span>', '都是設定與 Markdown，不是程式'],
 ['模型接入 <code>fp/llm.py</code>', '指向行內 LiteLLM', '<span class="t ok">沿用</span>', '已支援 OpenAI 相容端點；只要網址、金鑰、模型名稱'],
 ['學習閉環 <code>fp/learn.py</code>、評測、覆核、版本、稽核', '原樣', '<span class="t ok">沿用</span>', '排程改行內工具'],
 ['模擬連接器 <code>fp/connectors.py</code>', '行內查詢型 API', '<span class="t r">新做</span>', '<b>最大的相依</b>：查詢型 API 目前還沒有，要由資訊處提供或共同開發'],
 ['SQLite 單檔 <code>fp/store.py</code>', '行內標準資料庫 ◇', '<span class="t g">改接</span>', '資料存取集中在一個檔，換資料庫只動這裡'],
 ['存取密碼 <code>fp/auth.py</code>', '行內單一登入', '<span class="t g">改接</span>', '角色（業務、數據、主管、風控法遵、稽核）對應行內職務'],
 ['金鑰由畫面輸入', '金鑰管理系統注入', '<span class="t g">改接</span>', '關閉畫面輸入；程式已支援由環境變數帶入'],
 ['稽核與軌跡存在平台資料庫', '另外即時送行內監控與日誌平台', '<span class="t r">新做</span>', '軌跡已是 OpenTelemetry 格式，缺的是傳送程式'],
 ['知識圖譜：由商品、活動、筆記等設定導出，關係型問題沿著圖回答（已做）', '節點在十萬以內放記憶體即可，更大再評估圖資料庫 ◇', '<span class="t">沿用</span>', '圖不是另一份資料，設定改了圖就跟著變，所以沒有同步問題'],
 ['圖上的接近程度：隨機漫步（基準演算法，已做）', '數據團隊以行內真實交易訓練 GNN，分數寫入客戶特徵庫 ◇', '<span class="t g">改接</span>', '分數來源是一個可替換的小介面；推薦規則用同一個函式取分數，換來源不用改規則。要先以離線評測證明比基準好，才上線'],
 ['知識檢索：關鍵字＋語意向量（選用，已做）', '向量模型走 LiteLLM；向量先放行內資料庫', '<span class="t g">改接</span>', '向量存放是一個可替換的小介面。小節數在十萬以內不需要專門的向量庫；行內若用 PostgreSQL 可接 pgvector，到數百萬筆以上再評估 Milvus 這類向量資料庫 ◇'],
 ['網頁伺服器：Python 內建', '行內標準的應用平台 ◇', '<span class="t g">改接或重寫</span>', '若行內規定特定語言或框架，執行服務需依規範重寫；設定與內容不受影響'],
 ['一百萬位模擬客戶', '不帶入正式', '<span class="t">移除</span>', '只留在開發與測試環境'],
])}</table></div></section>

<section><h2>九、對照監理的要求<small>金管會 2026/10/13 發布「金融業運用代理 AI 安全諮詢文件」徵詢意見，尚非正式指引</small></h2>
<div class="scroll"><table><tr><th>諮詢文件的方向</th><th>這個架構怎麼對應</th><th>還缺什麼</th></tr>{rows([
 ['以「應用場景」為管理單位，講清楚可取用的資料、可用的工具、可做的動作', '每個 Agent 是一份設定：能用哪些情境、哪些工具、哪個通路，管理平台上看得到也改得了', '把三個 Agent 各寫成一份場景說明，送風控法遵'],
 ['可觀測', '每則對話每一步一筆軌跡；營運指標即時算出', '接行內監控與告警'],
 ['可限制', '工具閘道＋服務帳號最小權限；現階段只開查詢，不開寫入', '查詢型 API 的欄位清單'],
 ['可阻斷', 'Agent 可隨時下架；輸入輸出護欄；高風險轉真人；自動學習可整個關閉', '在 LiteLLM 層加一道總開關 ◇'],
 ['可復原', '所有設定有版本、可回到任一版；AI 自動套用的每一筆可撤回', '—（不寫入既有系統，沒有交易要沖正）'],
 ['可回溯', '變更單、覆核人、稽核紀錄、對話軌跡都留存', '送行內日誌平台、訂保存年限'],
 ['依資料敏感度、動作影響、能力邊界分級', '現階段：讀客戶資料、不做交易、回覆直接給客戶', '由風控依文件自評等級。<b>直接回覆客戶屬於對外動作，預期不會是最低等級</b>'],
])}</table></div>
<div class="note">雲端與委外：若模型在行外，依現行委外規範要評估的重點包括客戶資料加密或代碼化、資料儲存地、以及金融機構自己的最終監督責任。條文與是否需申請，請法遵依最新版本判斷。</div></section>

<section><h2>十、要請誰決定什麼<small>依影響排序</small></h2>
<ol class="st">
<li><b>查詢型 API 誰來做、哪些欄位</b>（資訊處）。沒有它，階段 2 之後都動不了。</li>
<li><b>LiteLLM 能不能用在對客服務</b>；模型在行外時的委外與個資評估（資訊處、資安、法遵）。目前行內 AI 平台只支援內部使用。</li>
<li><b>含客戶金額的內容能不能送行外模型</b>（法遵、資安）。見第三節的甲、乙兩案。</li>
<li><b>部署在什麼平台、用哪種資料庫、程式語言有沒有規定</b>（資訊處）。決定執行服務要改接還是重寫。</li>
<li><b>語意層歸誰、放哪</b>（數據團隊、顧問公司）。顧問目前著重內部資料定義，口語詞庫與客戶本體要談清楚是否納入。</li>
<li><b>對話紀錄留多久、誰能調閱</b>（法遵、稽核）。</li>
<li><b>AI 的建議誰能核、哪些可以自動套用</b>（風控法遵）。</li>
<li><b>代理 AI 場景的風險等級</b>（風控）。</li>
</ol></section>

<footer>依據：平台程式碼現況（2026/11/28）；金管會「金融業運用代理 AI 安全諮詢文件」相關報導
（<a href="https://cna.com.tw/news/afe/202610130306.aspx">中央社</a>、<a href="https://udn.com/news/story/6656/9812705">聯合報</a>、<a href="https://www.ithome.com.tw/news/179681">iThome</a>）；
金融機構作業委外與雲端規範相關報導（<a href="https://www.ithome.com.tw/news/131515">iThome</a>、<a href="https://www.ithome.com.tw/news/159371">iThome</a>）。行內既有系統的名稱、分區與標準為推定，非資訊處提供。</footer>
</div></body></html>'''
dst = sys.argv[1] if len(sys.argv) > 1 else '/home/claude/archdoc/FinPulse_行內目標架構圖.html'
open(dst, 'w', encoding='utf-8').write(HTML)
print(dst, len(HTML))
