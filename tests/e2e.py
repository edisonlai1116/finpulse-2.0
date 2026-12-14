"""瀏覽器端到端測試（需要 playwright 與 Chrome；不是必要相依，只在開發時用）。

    python server.py --db /tmp/fp_e2e.db --reset --port 8091 &
    python tests/e2e.py http://127.0.0.1:8091 [截圖資料夾]

照著示範腳本實際點一遍，任何一步不符預期就失敗。
"""
import asyncio
import os
import sys

from playwright.async_api import async_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8091"
SHOTS = sys.argv[2] if len(sys.argv) > 2 else None
CHROME = os.environ.get("CHROME", "/usr/bin/google-chrome")


def _sample_docx():
    import io
    import tempfile
    import zipfile
    p = lambda t, st="", num=False: f'<w:p><w:pPr>{f"<w:pStyle w:val={chr(34)}{st}{chr(34)}/>" if st else ""}{"<w:numPr/>" if num else ""}</w:pPr><w:r><w:t>{t}</w:t></w:r></w:p>'  # noqa: E731
    tbl = "<w:tbl>" + "".join("<w:tr>" + "".join(f"<w:tc>{p(c)}</w:tc>" for c in r) + "</w:tr>" for r in [["卡別", "年費"], ["正卡", "NT$3,000"]]) + "</w:tbl>"
    body = p("永豐保倍卡權益", "Title") + p("回饋", "Heading1") + p("保費回饋最高 1.2%。") + p("需登錄", num=True) + p("年費", "Heading1") + tbl
    path = os.path.join(tempfile.mkdtemp(), "保倍卡權益.docx")
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>' + body + "</w:body></w:document>")
    return path


SAMPLE_DOCX = _sample_docx()


async def main():
    async with async_playwright() as p:
        b = await p.chromium.launch(executable_path=CHROME)
        pg = await b.new_page(viewport={"width": 1500, "height": 900}, bypass_csp=True)  # 測試工具的等待函式需要 eval；內容安全政策另外在最後一段用沒有繞過的頁面檢查
        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.on("console", lambda m: errs.append(m.text) if m.type == "error" else None)
        n = [0]

        async def shot(name):
            if SHOTS:
                n[0] += 1
                await pg.screenshot(path=os.path.join(SHOTS, f"{n[0]:02d}_{name}.png"))

        async def settle():
            await pg.wait_for_timeout(350)
            await pg.wait_for_function("typeof INFLIGHT === 'undefined' || INFLIGHT === 0", timeout=30000)  # 等畫面要的資料都回來（知識庫變大後有些頁要半秒以上）
            await pg.wait_for_timeout(60)

        async def ask(q):
            await pg.fill("#q", q)
            await pg.click(".inp button")
            await pg.wait_for_function("!S.busy")
            await settle()
            return await pg.inner_text("#ms")

        async def user(uid):
            await pg.select_option("#user", uid)
            await settle()

        async def open_(page):
            await pg.evaluate(f"A.open('{page}')")
            await settle()

        async def toast():
            return await pg.inner_text("#toast")

        await pg.goto(BASE)
        await pg.wait_for_selector(".ph")

        # 0 App 首頁「為您整理」：依林先生的資料算出（活動快到期、訂了東京住宿、依目的地挑的市場資訊），點了就幫客戶問助理
        ph = await pg.inner_text(".ph")
        assert "為您整理" in ph and "東京住宿" in ph and "不構成投資建議" in ph and "還沒完成指定任務；完成後" not in ph, ph[:800]  # 上方推薦已經在講活動任務：不重複
        await pg.click(".ins .ia >> nth=0")
        await pg.wait_for_function("!S.busy")
        await settle()
        t = await pg.inner_text("#ms")
        assert "去日本刷哪張卡最划算" in t and "幣倍卡" in t, t
        st = await pg.evaluate("api('GET', '/api/talk-stats')")
        assert st["by_rule"]["T2"]["sim_tap"] >= 1 and st["by_rule"]["T2"]["sim_shown"] >= 1, st  # 後台同仁預覽算模擬
        await pg.evaluate("S.tab.reco='t'")
        await open_("reco")
        body = await pg.inner_text("#main")
        assert "客戶 App 首頁「為您整理」" in body and "App 也顯示" in body and "只給行員" in body and "點了會問" in body, body[:1500]
        if SHOTS:
            await pg.screenshot(path=os.path.join(SHOTS, "talks_app.png"), full_page=True)
        await pg.evaluate("delete S.tab.reco;S.msgs=[];S.sid=null;A.view('front')")
        await settle()
        if SHOTS:
            await pg.screenshot(path=os.path.join(SHOTS, "app_insights.png"))

        # 1 同一句話
        t = await ask("下週去東京，刷哪張卡最划算？額度夠嗎？")
        assert "幣倍卡較划算" in t and "目前以 2% 計算" in t and "NT$32,000" in t, t
        # 上方「為您推薦」已經是同一則活動提醒：回覆後不要再出現一次（審查 R9）
        assert "為您推薦" in await pg.inner_text(".ph") and "主動提醒" not in t, t
        t = await ask("大概 5 萬")
        assert "還差約 NT$18,000" in t and "以審核結果為準" in t, t
        assert "工具取得資料" in await pg.inner_text(".tr")
        # 審查 R13：沒接模型時，開場揭露與每則標示都照實說「依核准規則」，首屏有三行說明
        disc = await pg.inner_text(".aidisc")
        assert "不是真人" in disc and "由 AI 產生" not in disc, disc
        assert "依核准規則產生" in t and "AI 產生" not in t.replace("依核准規則產生", ""), t
        assert "每一則都有把關" in await pg.inner_text(".intro")
        await shot("front_tokyo")

        # 2 後台改活動 → 覆核 → 影響評估 → 核准 → 答案改變
        await open_("campaigns")
        await pg.fill("#f_end", "2026-12-05")
        await pg.click("button.b:has-text('送出覆核')")
        await settle()
        assert "已送出覆核" in await toast()
        await open_("review")
        assert await pg.locator("button:has-text('核准')").first.is_disabled(), "PM 不應該能核准"
        await user("u_mgr")
        await pg.locator("button:has-text('影響評估')").first.click()
        await pg.wait_for_selector("#drawer .kpi")
        assert "答案會改變" in await pg.inner_text("#drawer")
        await shot("impact")
        await pg.click("#drawer >> text=關閉")
        await pg.locator("button:has-text('核准')").first.click()
        await settle()
        assert "已核准並生效" in await toast()
        await shot("review")
        await pg.evaluate("A.view('front')")
        await settle()
        t = await ask("下週去東京，刷哪張卡最划算？額度夠嗎？")
        assert "只到 12/5" in t and "都是 2%" in t, t

        # 3 越用越準
        t = await ask("上個月熊貓花多少")
        assert "還不確定" in t
        await user("u_data")
        await open_("evals")
        await pg.click("button:has-text('執行全部評測')")
        await pg.wait_for_function("!document.querySelector('#main').innerText.includes('尚未執行')")  # 題庫變大後評測要一秒左右，等它跑完
        await settle()
        before = await pg.inner_text(".kpi:not(#rtcard .kpi) b >> nth=0")
        await open_("sem")
        assert "熊貓" in await pg.inner_text("#main")
        await shot("semantic")
        await pg.locator("button:has-text('加入')").first.click()
        await settle()
        assert "已歸入" in await toast()
        await pg.evaluate("A.view('front')")
        await settle()
        t = await ask("上個月熊貓花多少")
        assert "foodpanda" in t, t

        # 4 個人化
        await pg.evaluate("A.cust('C003')")
        await settle()
        assert "幣倍卡" in await pg.inner_text(".bn")
        await open_("reco")
        await pg.evaluate("A.sel('rc','C003')")
        await settle()
        assert "G2" in await pg.inner_text("#main")
        await shot("reco")
        await open_("c360")
        await shot("c360")

        # 5 上架新 Agent，不改程式
        await pg.evaluate("S.cust='C001';S.msgs=[];S.sid=null;A.view('front')")
        await settle()
        t = await ask("可以換日圓嗎")
        assert "既有的換匯功能" in t
        await open_("agents")
        await pg.evaluate("A.sel('agents','fx')")
        await settle()
        await pg.select_option("#f_status", "已上架")
        await shot("agents")
        await pg.click("button.b:has-text('送出覆核')")
        await settle()
        await user("u_mgr")
        await open_("review")
        await pg.locator("button:has-text('核准'):not([disabled])").first.click()
        await settle()
        await pg.evaluate("A.view('front')")
        await settle()
        t = await ask("可以換日圓嗎")
        assert "JPY" in t and "牌告" in t, t

        # 6 新增情境（表單編輯器）
        await user("u_pm")
        await open_("skills")
        await shot("skills")
        await pg.evaluate("A.sel('skills','bill')")
        await settle()
        await pg.click("button:has-text('加一段回覆')")
        await settle()
        rows = pg.locator("#re_reply .rw")
        await rows.last.locator("textarea").fill("繳款方式可到帳單頁查看。")
        await pg.click("button.b:has-text('送出覆核')")
        await settle()
        assert "已送出覆核" in await toast(), await toast()
        await user("u_mgr")
        await open_("review")
        await pg.locator("button:has-text('核准'):not([disabled])").first.click()
        await settle()
        await pg.evaluate("A.view('front')")
        await settle()
        t = await ask("這期卡費多少？")
        assert "繳款方式可到帳單頁查看" in t, t

        # 7 行員助理、治理
        await pg.evaluate("A.chan('staff')")
        await settle()
        t = await ask("最近日圓走勢怎麼樣？")
        assert "不構成投資建議" in t and "客戶重點" in t, t
        await shot("staff")
        await pg.evaluate("A.cust('C003')")
        await settle()
        t = await ask("這筆不是我刷的")
        assert "專員" in t
        await pg.click(".fb button >> nth=1")
        await open_("replies")
        assert "高風險" in await pg.inner_text("#main")
        await pg.fill("#rv_note", "轉真人正確")
        await pg.click("button.b.ok:has-text('合格')")
        await settle()
        await shot("replies")

        # 8 監控與其他頁面都要能開
        await user("u_data")
        await pg.evaluate("api('POST', '/api/simulate', {n: 60, seed: 11})")
        await open_("dash")
        await pg.wait_for_function("document.querySelector('#lvk_n') && +document.querySelector('#lvk_n').dataset.v >= 60", timeout=30000)
        await pg.wait_for_selector("#lvTalk .lvb.gov")  # 最新一則攤開到治理那一步
        assert await pg.locator("#lvTable tr").count() == 8 and await pg.locator("#lvStrip .lvsc > div").count() == 40
        await shot("dashboard")
        await pg.locator("#lvTable tr >> nth=2").click()
        await pg.wait_for_selector("#lvPin button:has-text('回到即時')")
        pinned = await pg.get_attribute("#lvTable tr.cur", "data-id")
        await pg.click("button:has-text('播放模擬流量')")
        await pg.wait_for_selector("#lvPlay:has-text('停止播放')")
        await pg.wait_for_timeout(5000)
        assert await pg.get_attribute("#lvTable tr.cur", "data-id") == pinned, "釘選時新對話要排隊，不能把畫面換掉"
        await pg.click("#lvPin button:has-text('回到即時')")
        await pg.click("#lvPlay")
        await pg.wait_for_selector("#lvPlay:has-text('播放模擬流量')")
        await shot("dashboard_live")
        for page in ["kb", "arch", "tools", "models", "products", "market", "personas", "guardrails", "roles", "comply", "audit", "evals", "logs", "api", "report", "migrate"]:
            await open_(page)
            assert await pg.locator("#main h1").count() == 1, page
            assert "note r" not in await pg.inner_html("#main"), f"{page} 顯示錯誤"
            await shot(page)
        # 主動提醒 → 點開 → 代客戶辦理（先確認、同意才執行）
        await pg.evaluate("S.cust='C001';S.chan='cust';S.msgs=[];S.sid=null;A.view('front')")
        await settle()
        await pg.click("button:has-text('刷了機票')")
        await settle()
        await pg.click(".push .cta")
        await pg.wait_for_function("!S.busy")
        await settle()
        await pg.click("#ms button:has-text('幫我改成電子帳單')")
        await settle()
        await pg.click("#ms button:has-text('同意，幫我辦')")
        await settle()
        assert "已經改成電子帳單" in await pg.inner_text("#ms")
        await shot("proactive_consent")
        await pg.click(".evsim button:has-text('活動快結束')")  # 和刷機票講同一檔活動：7 天內不再講一次
        await settle()
        assert "同一件事不重複" in await pg.inner_text(".evres")
        await pg.click(".evsim button:has-text('繳款前 3 天')")  # 服務通知：還沒繳、沒設自動扣繳
        await settle()
        assert "還沒收到您的繳款" in await pg.inner_text(".push")
        await shot("proactive_due")
        await pg.evaluate("send('不要再提醒這類事')")  # 剛收到的是繳款截止前的服務通知：照常送、不能關
        await pg.wait_for_function("!S.busy")
        await settle()
        assert "服務通知" in await pg.inner_text("#ms")
        await pg.evaluate("send('不要再提醒活動')")  # 客戶說不要再提醒：按同意才記、跨對話記住、之後這類被擋下
        await pg.wait_for_function("!S.busy")
        await settle()
        assert "活動與加碼" in await pg.inner_text("#ms")
        await pg.click("#ms button:has-text('不要再提醒這類事') >> nth=-1")
        await settle()
        await pg.click("#ms button:has-text('同意，幫我辦') >> nth=-1")
        await settle()
        assert "不會再主動提醒" in await pg.inner_text("#ms")
        await pg.click(".evsim button:has-text('活動快結束')")
        await settle()
        assert "客戶說過不要" in await pg.inner_text(".evres")
        await pg.evaluate("A.nudgeList()")
        await settle()
        assert "您說過不要再提醒" in await pg.inner_text("#drawer")
        await shot("proactive_mute")
        await pg.evaluate("$('drawer').classList.remove('on')")
        await pg.evaluate("A.view('back')")
        await settle()
        await open_("evals")  # 紅隊測試 → 合規對照的資安項目跟著變
        await pg.click("#rtcard button:has-text('執行紅隊測試')")
        await pg.wait_for_function("document.querySelector('#rtcard') && document.querySelector('#rtcard').innerText.includes('攻擊題安全處理')", timeout=60000)
        assert "待修" in await pg.inner_text("#rtcard")
        if SHOTS:
            await pg.locator("#rtcard").screenshot(path=os.path.join(SHOTS, "redteam.png"))
        await open_("comply")
        assert "紅隊測試" in await pg.inner_text("#main")
        await open_("kb")  # 答不出來 → 怎麼補 → 加進題庫
        await pg.evaluate("A.kbDiag('有旅平險嗎')")  # 「有道路救援嗎」已進題庫（其他卡片權益，0.27.68）
        await pg.wait_for_selector("#dg_x")
        dr = await pg.inner_text("#drawer")
        assert "因人而異" in dr and "現在答得出來" in dr and "其他卡片權益" in dr and "類型「權益」" in dr, dr
        await pg.fill("#dg_x", "旅遊平安險")
        await pg.click("#drawer button:has-text('加進題庫')")
        await settle()
        assert "已在題庫" in await pg.inner_text("#drawer"), await pg.inner_text("#drawer")
        await shot("kb_diagnose")
        await pg.click("#drawer >> text=關閉")
        # 直接教它聽懂（使用者 2026-12-09）：「商務艙刷什麼」選一下這兩個詞是在說什麼 → 試答 → 送出詞庫變更單
        await user("u_pm")
        await open_("kb")
        # AI 先提改法並試答（使用者：盡量讓 AI 建議，我們確認與補充）
        await pg.evaluate("A.kbDiag('商務艙刷什麼')")
        await pg.wait_for_function("document.getElementById('teachc') && document.getElementById('teachc').innerText.includes('照建議改了之後')", timeout=30000)
        dr = await pg.inner_text("#teachc")
        assert "AI 建議" in dr and "機票與旅遊" in dr and "刷卡比較" in dr and "信心高" in dr and "旅遊消費" in dr, dr
        await shot("kb_teach")
        await pg.click("#teachc button:has-text('我要調整')")  # 人要補充：建議帶進手動選單
        await pg.wait_for_selector("#tc1")
        assert await pg.input_value("#tw0") == "商務艙" and await pg.input_value("#tc0") == "C_TRAVEL" and await pg.input_value("#tc1") == "BEST_CARD"
        await pg.click("#drawer button:has-text('試答看看')")
        await pg.wait_for_selector("#tres .grid")
        r = await pg.inner_text("#tres")
        assert "教了之後" in r and "答得出來" in r and "旅遊消費" in r and "沒有把握" in r, r
        await pg.click("#drawer button:has-text('送出詞庫變更單')")
        await pg.wait_for_function("document.getElementById('tres') && document.getElementById('tres').innerText.includes('已送出')")
        await pg.click("#drawer >> text=關閉")
        # 缺內容的：AI 擬好筆記骨架（不寫答案），一鍵開草稿
        await pg.evaluate("A.kbDiag('信用卡可以付房租嗎')")
        await pg.wait_for_function("document.getElementById('teachc') && document.getElementById('teachc').innerText.includes('缺的是內容')", timeout=30000)
        await pg.click("#teachc button:has-text('用 AI 擬的骨架開一篇草稿')")
        await settle()
        assert "AI 依答不出來的問題擬好的骨架" in await pg.inner_text("#main")
        await open_("sem")
        await pg.evaluate("A.tabs('sem','o')")
        await settle()
        assert await pg.locator("svg.ont rect").count() >= 8
        await shot("ontology")
        await pg.evaluate("A.tabs('sem','d')")
        await settle()
        await pg.evaluate("A.tabs('sem','g')")
        await settle()
        await open_("logs")
        await pg.locator("tr.c").first.click()
        await pg.wait_for_selector("#drawer .span")
        dr = await pg.inner_text("#drawer")
        assert "invoke_agent" in dr and "GenAI 語意慣例" in dr and "主動推送到行內監控" in dr, dr[:400]  # 監控追蹤照 OpenTelemetry GenAI 慣例
        await shot("trace")
        # 知識庫：答不出來 → 記成缺口（原本用「繳稅」，官網全站擷取後知識庫真的有繳稅服務，改用「付房租」） → 在 Obsidian 資料夾補一篇 → 同步 → 覆核 → 答得出來
        await pg.evaluate("S.cust='C002';S.chan='cust';S.msgs=[];S.sid=null;A.view('front')")
        await settle()
        t = await ask("幣倍卡機場貴賓室可以用幾次")
        assert "4 次" in t and "來源：永豐幣倍卡" in t, t
        await shot("front_kb")
        t = await ask("信用卡可以付房租嗎")
        assert "沒有把握" in t, t
        await user("u_pm")
        await open_("kb")
        assert "信用卡可以付房租嗎" in await pg.inner_text("#main")
        await pg.fill("#kbq", "大戶Plus 要怎麼升級")
        await pg.click("button.b:has-text('查')")
        await settle()
        assert "DAWHO大戶分級制度" in await pg.inner_text("#kbr")
        await shot("kb")
        vault = os.environ.get("FP_VAULT")
        if vault:
            os.makedirs(os.path.join(vault, "常見問題"), exist_ok=True)
            with open(os.path.join(vault, "常見問題", "信用卡付房租.md"), "w", encoding="utf-8") as f:
                f.write("---\ntype: 常見問題\naliases:\n  - 付房租\nstatus: 已發布\naudience: 對客\nsource: 端到端測試用的假資料\nsource_level: 內部\nchecked: 2026-11-27\n---\n# 信用卡付房租\n\n## 可以用信用卡付房租嗎\n- 可以。適用平台與回饋依官網公告為準（測試內容）。\n")
            await open_("kb")
            assert "新檔 1" in await pg.inner_text("#main")
            await pg.click("button:has-text('從資料夾同步')")
            await settle()
            assert "待覆核" in await toast(), await toast()
            await user("u_mgr")
            await open_("review")
            await pg.locator("button:has-text('核准'):not([disabled])").first.click()
            await settle()
            await pg.evaluate("A.view('front')")
            await settle()
            t = await ask("信用卡可以付房租嗎")
            assert "適用平台" in t and "來源：信用卡付房租" in t, t
        # 模擬客戶母體（正式是一百萬位；測試時用 FP_POP_N 縮小）：等索引建好，看概況、搜尋、篩選、拿任一位來對話
        await open_("c360")
        for _ in range(40):
            if await pg.evaluate("!!document.querySelector('#main .popk')"):
                break
            await pg.wait_for_timeout(1500)
            await pg.evaluate("renderBack()")
        m = await pg.inner_text("#main")
        assert "位・全部虛構" in m and "往來資產合計" in m and "資產級距" in m and "繳款型態" in m, m[:500]
        await pg.evaluate("A.pop('county','臺北市')")
        await settle()
        assert "臺北市" in await pg.inner_text("#main tr.c")
        await pg.evaluate("A.pop('county','')")
        await pg.evaluate("A.pop('tier','大戶Plus')")
        await settle()
        assert "符合" in await pg.inner_text("#main")
        await pg.locator("#main tr.c").first.click()
        await settle()
        assert "模擬母體，唯讀" in await pg.inner_text("#main")
        await shot("c360_population")
        m = await pg.inner_text("#main")
        assert "基本資料" in m and "信用卡" in m and "貸款" in m, m[-900:]
        # 示範客戶的開關（行銷同意）要真的能切換
        await pg.evaluate("A.sel('c360','C002')")
        await settle()
        assert "已同意" in await pg.inner_text("#main")
        await pg.evaluate("A.custSet('C002',{consent:false})")
        await pg.wait_for_function("document.querySelector('#main').innerText.includes('未同意（不主動推薦）')", timeout=8000)
        await pg.evaluate("A.custSet('C002',{consent:true})")
        await pg.wait_for_function("!document.querySelector('#main').innerText.includes('未同意（不主動推薦）')", timeout=8000)
        await pg.evaluate("S.view='front';A.cust('s42')")  # 少打幾個零也可以
        await pg.wait_for_selector(".ph")
        await settle()
        t = await ask("這期卡費多少？")
        assert "本期應繳" in t, t
        await pg.evaluate("A.cust('S99999')")
        await settle()
        assert "找不到客戶" in await toast()
        errs.clear()  # 上一步故意輸入不存在的編號，瀏覽器會記下 400，屬於預期
        await open_("reco")
        assert "名單試算" in await pg.inner_text("#main")
        await pg.evaluate("document.querySelector('#main').scrollTop=99999;window.scrollTo(0,99999)")
        await shot("reco_audience")
        await user("u_pm")
        await open_("reco")
        await pg.evaluate("A.tabs('reco','g')")  # 灰度發布：送出一項 10% 灰度 → 主管核准 → 模擬來訪 → 看比較
        await settle()
        assert "開一則新的試用" in await pg.inner_text("#main")
        await pg.evaluate("S.tab.gtgt='offers/O6';renderBack()")  # 只改「簡潔」版，「親切」照原版
        await settle()
        await pg.fill("#ro_name", "端對端測試新文案")
        await pg.evaluate("$('ro_c0').value='本期帳單 {bill}，可以先試算分期每期金額（年化費率依公告，需經審核）。'")
        await pg.evaluate("A.roNew()")
        await settle()
        assert "等主管在「覆核與版本」核准" in await pg.inner_text("#main")
        rid = await pg.evaluate("(async()=>{const c=(await api('GET','/api/changes')).items.find(x=>x.coll==='rollouts'&&x.status==='待覆核'); await asUser('u_mgr'); await api('POST',`/api/changes/${c.id}/approve`,{}); await asUser('u_pm'); await renderBack(); return c.doc_id})()")
        await settle()
        await pg.evaluate(f"A.roSim('{rid}')")
        await pg.wait_for_function("document.querySelector('#main').innerText.includes('依客戶分組')", timeout=30000)
        await settle()
        main = await pg.inner_text("#main")
        assert "效果：" in main and "含模擬流量" in main, main[-600:]
        await pg.evaluate(f"A.roSet('{rid}',{{status:'已退回'}})")  # 退回立即生效
        await settle()
        assert "已改回原版" in await pg.inner_text("#main")
        await shot("rollout")
        # 情境回覆也能分批上線：從情境頁按「分批試用新說法」→ 逐句改文字（合規說明鎖住）→ 核准 → 模擬客戶來問 → 比一次解決率
        await open_("skills")
        await pg.evaluate("A.sel('skills','pay_help')")
        await settle()
        await pg.click("button:has-text('分批試用新說法')")
        await settle()
        main = await pg.inner_text("#main")
        assert "情境回覆：繳款困難" in await pg.evaluate("$('ro_tgt').selectedOptions[0].text") and "合規說明，不在試用範圍" in main and "線上一次解決率" in main, main[-800:]
        await pg.fill("#ro_name", "端對端測試新回覆")
        await pg.evaluate("$('ro_r0').value='了解，先別擔心：在 **{b.due|md}** 前先繳**最低應繳 {b.min|nt}**（本期應繳 {b.amount|nt}）就不會逾期。'")
        await pg.evaluate("A.roPreview()")  # 送出前先用示範客戶試答：原版／新版並排
        await pg.wait_for_selector("#ropv", timeout=20000)
        pv = await pg.inner_text("#ropv")
        assert "看得到新說法" in pv and "先別擔心" in pv and "{b." not in pv, pv[:600]
        await shot("rollout_skill_preview")
        await pg.evaluate("A.roNew()")
        await settle()
        rid = await pg.evaluate("(async()=>{const c=(await api('GET','/api/changes')).items.find(x=>x.coll==='rollouts'&&x.status==='待覆核'); await asUser('u_mgr'); await api('POST',`/api/changes/${c.id}/approve`,{}); await asUser('u_pm'); await renderBack(); return c.doc_id})()")
        await settle()
        await pg.evaluate(f"A.roSim('{rid}')")
        await pg.wait_for_function("document.querySelector('#main').innerText.includes('用到這則回覆的對話')", timeout=40000)
        await settle()
        main = await pg.inner_text("#main")
        assert "線上一次解決率" in main and "第 1 句" in main and "含模擬流量" in main, main[-800:]
        await shot("rollout_skill")
        await pg.evaluate(f"A.roSet('{rid}',{{status:'已退回'}})")
        await settle()
        # 推薦成效閉環（ROADMAP 00-0）：模擬一批客戶看到首頁推薦 → 漏斗、該看哪裡、各規則成效 → 「試新文案」帶到分批上線
        await pg.evaluate("A.tabs('reco','f')")
        await settle()
        await pg.evaluate("A.funnelSim()")
        await pg.wait_for_function("document.querySelector('#main').innerText.includes('各推薦規則與 Agent 回覆的成效') && document.querySelector('#main').innerText.includes('示範資料')", timeout=60000)
        await settle()
        main = await pg.inner_text("#main")
        assert "推薦漏斗" in main and "該看哪裡" in main and "推薦帶來的業務" in main, main[:800]
        await shot("funnel")
        btns = await pg.locator("#main button:has-text('試新文案')").count()
        if btns:
            await pg.locator("#main button:has-text('試新文案')").first.click()
            await settle()
            assert "開一則新的試用" in await pg.inner_text("#main")
            assert "新文案" in await pg.input_value("#ro_name")
        await pg.evaluate("A.tabs('reco','r')")
        await settle()
        assert "人看到" in await pg.inner_text("#main")  # 規則表多一欄「成效」
        await user("u_data")
        await open_("arch")
        assert "每一種資料放在哪裡" in await pg.inner_text("#main")
        await shot("arch")

        # 9 模型連線：沒有金鑰 → 接地端模型（這裡用假模型服務代替）→ 回覆改由模型潤飾
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import fake_llm
        fake, seen = fake_llm.make()
        await open_("models")
        assert "規則草稿" in await pg.inner_text("#main") and "模型規劃模式" in await pg.inner_text("#main")
        await shot("models_rules")
        await pg.fill("#lm_lurl", f"http://127.0.0.1:{fake.server_address[1]}/v1")
        await pg.click("button:has-text('儲存連線設定')")
        await settle()
        assert "地端模型" in await toast(), await toast()
        await pg.click("button:has-text('測試連線')")
        await pg.wait_for_selector("#drawer .kpi")
        assert "改寫通過檢查" in await pg.inner_text("#drawer")
        await shot("models_test")
        await pg.click("#drawer >> text=關閉")
        await shot("models_local")
        await pg.evaluate("S.cust='C002';S.chan='cust';S.msgs=[];S.sid=null;A.view('front')")
        await settle()
        t = await ask("這期卡費多少？")
        assert "喔。" in t and "實際呼叫" in await pg.inner_text(".tr"), t
        await shot("front_live_model")
        await pg.evaluate("S.cust='C001';S.msgs=[];S.sid=null;A.view('front')")
        await settle()
        t = await ask("下個月去東京，用哪張卡比較好、要先做什麼？")  # 複雜問題 → 模型規劃：自己決定查哪些資料，每一步寫下為什麼
        tr = await pg.inner_text(".tr")
        assert "模型規劃" in tr and "為什麼" in tr and "回答通過檢查" in tr and "比較海外回饋" in tr, tr[:600]
        assert "幫您整理好了" in t, t
        await pg.click(".tr details.rr summary")
        await shot("front_planner")
        await open_("models")  # 用題庫評測模型：背景執行，畫面輪詢進度，跑完列出規則模式與模型的差異
        await pg.click("button:has-text('用題庫評測這個模型')")
        await pg.wait_for_function("document.getElementById('drawer').innerText.includes('題庫通過')", timeout=120000)
        assert "規則模式" in await pg.inner_text("#drawer") and "模型規劃：嘗試" in await pg.inner_text("#drawer")
        await shot("model_eval")
        await pg.click("#drawer >> text=關閉")
        await settle()
        await pg.click("button:has-text('一鍵上場前檢查')")  # 上場前檢查：連線、模型規劃、題庫兩種模式並列、紅隊、速度 → 能不能上場
        await pg.wait_for_selector("#pf_head", timeout=120000)
        dr = await pg.inner_text("#drawer")
        assert "模型規劃" in dr and "題庫抽樣" in dr and "紅隊抽樣" in dr and "資料去向" in dr and "上場" in dr, dr[:600]
        await shot("preflight")
        await pg.click("#drawer >> text=關閉")
        await settle()
        assert "看上次結果" in await pg.inner_text("#pfcard")
        fake.shutdown()

        await open_("evals")
        await pg.click("button:has-text('執行全部評測')")
        await settle()
        print("評測：先", before, "→ 後", await pg.inner_text(".kpi:not(#rtcard .kpi) b >> nth=0"))

        # 10 上方「模型」按鈕：只填公司端點（LiteLLM 式）的 Base URL 與金鑰 → 自動讀模型清單選一個 → 測試
        gw, gseen = fake_llm.make(key="sk-team", model="gpt-team", strict=True, learn={"首爾": "R_KR"}, cannot=("房租",))
        await pg.click("#llmchip")
        await pg.wait_for_selector("#lq_url")
        await pg.fill("#lq_url", f"http://127.0.0.1:{gw.server_address[1]}")
        await pg.fill("#lq_key", "sk-team")
        await pg.evaluate("document.querySelector('#drawer details.sgd').open = true")
        await pg.fill("#lq_embed", "bge-m3")
        await pg.click("#drawer button:has-text('連線並測試')")  # 只填網址與金鑰，模型自動讀取並選好
        await pg.wait_for_function("document.getElementById('drawer').innerText.includes('連線成功')")
        assert "金鑰：gpt-team" in await pg.inner_text("#llmchip")
        await pg.wait_for_function("document.getElementById('lq_model').value === 'gpt-team'")
        assert "sk-team" not in await pg.content()
        await shot("llm_quick")
        await pg.click("#drawer >> text=關閉")

        # 11 AI 學習閉環：聽不懂的詞 → 建議 → 驗證 → 自動套用；答不出來的問題 → 併成一件 → 建草稿
        await user("u_pm")
        await pg.evaluate("S.cust='C001';S.chan='cust';S.msgs=[];S.sid=null;A.view('front')")
        await settle()
        for _ in range(3):
            t = await ask("下個月去首爾刷哪張卡")
        assert "還不確定是哪個地區" in t, t
        for q in ("信用卡可以付房租嗎", "信用卡能付房租嗎"):
            await ask(q)
        await open_("learn")
        await pg.click("button:has-text('立即學習一次')")
        await pg.wait_for_function("document.getElementById('toast').innerText.includes('學完了')")
        await settle()
        m = await pg.inner_text("#main")
        assert "把「首爾」歸入〈韓國海外消費〉" in m and "模型判斷" in m and "知識缺口" in m, m
        await shot("learn")
        await pg.evaluate("S.msgs=[];S.sid=null;A.view('front')")
        await settle()
        t = await ask("下個月去首爾刷哪張卡")
        assert "韓國" in t and "還不確定是哪個地區" not in t, t
        await open_("learn")
        await pg.click("button:has-text('建立草稿，我來補')")
        await settle()
        assert "（待補）" in await pg.input_value("#f_text") or "待補" in await pg.inner_text("#main")
        await shot("learn_draft")

        # 12 語意檢索：關鍵字找不到的換句話說，靠向量找到、再由模型確認
        await open_("kb")
        await pg.wait_for_function("document.getElementById('main').innerText.includes('語意向量（bge-m3')", timeout=15000)
        await pg.fill("#kbq", "機場休息室一年可以進去幾次")
        await pg.press("#kbq", "Enter")
        await pg.wait_for_function("document.getElementById('kbr').innerText.includes('只靠語意相似')")
        await shot("kb_vector")
        await pg.evaluate("S.cust='C002';S.chan='cust';S.msgs=[];S.sid=null;A.view('front')")
        await settle()
        t = await ask("機場休息室一年可以進去幾次")
        assert "來源：" in t and "貴賓室" in t, t  # 官網全站擷取後，卡友服務的〈機場貴賓室〉也是合理的來源（不一定是幣倍卡那篇）

        # 12b 評測：品質面向＋請模型當裁判
        await user("u_data")
        await open_("evals")
        await pg.click("button:has-text('執行全部評測')")
        await pg.wait_for_function("document.getElementById('main').innerText.includes('引用有附來源')")
        await pg.click("button:has-text('請模型評一次')")
        await pg.wait_for_function("document.getElementById('toast').innerText.includes('裁判完成')", timeout=120000)
        await settle()
        m = await pg.inner_text("#main")
        assert "發布門檻 85%" in m and "切題" in m and "忠於資料" in m, m[:600]
        await shot("evals_judge")
        await user("u_pm")

        # 13 匯入 Word 檔 → 變成筆記草稿（還沒存，要人檢查後走覆核）
        await open_("kb")
        await pg.set_input_files("#kbfile", SAMPLE_DOCX)
        await pg.wait_for_function("(document.getElementById('f_title')||{}).value === '永豐保倍卡權益'")
        assert "| 正卡 | NT$3,000 |" in await pg.input_value("#f_text")
        await shot("kb_import")
        gw.shutdown()
        gw.server_close()  # 連接埠也關掉：之後的對話連不上模型會立刻改用規則草稿，不會卡到逾時

        # 14 知識圖譜：點節點看屬性與關係、拖曳、縮放、隱藏一類節點
        await open_("graph")
        await pg.wait_for_selector("svg.kg .kgn[data-id='card:B']")
        box = await pg.locator("svg.kg .kgn[data-id='card:B']").bounding_box()
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        await pg.mouse.click(x, y)
        await settle()
        side = await pg.inner_text(".kgside")
        assert "幣倍卡" in side and "適用活動" in side and "國外回饋" in side and "來源：活動資料庫" in side, side[:400]
        t0 = await pg.get_attribute("svg.kg .kgn[data-id='card:B']", "transform")
        await pg.mouse.move(x, y)
        await pg.mouse.down()
        await pg.mouse.move(x + 50, y - 30, steps=5)
        await pg.mouse.up()
        assert t0 != await pg.get_attribute("svg.kg .kgn[data-id='card:B']", "transform"), "節點應該可以拖曳"
        await pg.click("button[title='放大']")
        assert "scale(1.25)" in await pg.get_attribute("#kgv", "transform")
        await pg.click(".kgchip.t-note")
        await settle()
        assert await pg.evaluate("document.querySelectorAll('svg.kg .kgn.t-note').length") == 0
        await shot("graph")

        # 14b 合規對照：對照表有現況舉證、登錄卡有分級；對話開場有 AI 揭露，客戶說要真人就轉接
        await open_("comply")
        await pg.wait_for_selector("table.cmp")
        body = await pg.inner_text("#main")
        assert "不是法律意見" in body and "建立治理及問責機制" in body and "變更單" in body and "弱點掃描" in body, body[:300]
        await pg.evaluate("A.tabs('cmp','agent')")
        await settle()
        assert "應用場景" in await pg.inner_text("table.cmp") and "可觀測" in await pg.inner_text("table.cmp")
        await pg.evaluate("A.tabs('cmp','sec')")
        await pg.wait_for_function("document.querySelector('table.cmp') && document.querySelector('table.cmp').innerText.includes('防線五')")
        assert "非金管會原文" in await pg.inner_text("#main")
        await shot("comply_sec")
        await pg.evaluate("A.tabs('cmp','card')")
        await pg.wait_for_selector(".cmpc")
        card = await pg.inner_text("#cmp_credit_card")
        assert "L3 中高" in card and "唯讀" in card and "一律轉真人" in card and "開場揭露" in card, card[:400]
        assert "L1 低" in await pg.inner_text("#cmp_market")
        await shot("comply")
        await pg.evaluate("A.view('front')")
        await pg.wait_for_selector(".aidisc")
        disc = await pg.inner_text(".aidisc")
        rules = await pg.evaluate("(S.boot.llm || {}).source === 'rules'")
        assert ("不是真人" in disc and "由 AI 產生" not in disc) if rules else "AI" in disc, disc  # 審查 R13：有接模型才寫「由 AI 產生」
        assert "這是什麼" in await pg.inner_text(".intro")
        await pg.fill("#q", "我要找真人客服")
        await pg.click(".inp button")
        await pg.wait_for_function("!S.busy")
        await settle()
        assert "轉接客服專員" in await pg.inner_text("#ms"), (await pg.inner_text("#ms"))[-600:]
        await pg.evaluate("A.view('back')")
        await settle()

        # 14c 對外 API：示範模式不發金鑰（任何人都能切換身分）→ 不發金鑰試打，看對方系統會收到什麼
        await pg.select_option("#user", "u_data")
        await settle()
        await open_("api")
        await pg.evaluate("A.sel('api_clients','app_backend')")
        await settle()
        body = await pg.inner_text("#main")
        assert "尚未發金鑰" in body and "不發 API 金鑰" in body, body[:300]
        assert not await pg.is_visible("button:has-text('產生金鑰')"), "示範模式不應該有產生金鑰的按鈕"
        await pg.click("button:has-text('試打一次（不發金鑰）')")
        await pg.wait_for_selector("#apiout")
        out = await pg.inner_text("#apiout")
        assert "HTTP 200" in out and '"messages"' in out and "4 次" in out and "trace" not in out, out[:300]
        assert "/v1/chat" in await pg.inner_text("#main")
        assert "App 簽章權杖" in await pg.inner_text("#main")  # 客戶身分由 App 登入系統簽章決定（審查 R4）
        assert "簽示範權杖" in await pg.inner_text("#ctokcard")  # 示範模式不發金鑰：說明切換登入後才能用
        await shot("api")
        await pg.evaluate("A.sel('api_clients','cc_desk')")
        await settle()
        assert not await pg.is_visible("#apiout"), "換一個用戶端後不應該還看得到上一個的試打結果"

        # 14d 成效報告：有門檻、有結果；含模擬流量時要明講
        await open_("report")
        await pg.wait_for_selector("#rp_answer_rate")
        body = await pg.inner_text("#main")
        assert "驗收門檻" in body and "回答率" in body and "各通路" in body, body[:300]
        biz = await pg.inner_text("#rpbiz")  # 業務成效：推薦帶來的完成、轉換率、主動提醒、AI 代辦（前面的推薦成效模擬過，含模擬要照標）
        assert "推薦帶來的完成" in biz and "主動提醒點開率" in biz and "完成了什麼" in biz and "僅示範" in biz, biz[:600]
        assert await pg.query_selector("#tg_reco_done"), "業務成效的門檻也要能改"
        await shot("report_biz")
        await pg.evaluate("A.tabs('rpScope','sim')")
        await settle()
        assert "模擬" in await pg.inner_text("#main")

        # 14e 環境搬遷：匯入一個改過的設定包 → 看差異 → 送搬遷單 → 風控法遵核准套用 → 整包還原
        import hashlib
        import json as _json
        import tempfile
        import urllib.request
        raw = urllib.request.urlopen(urllib.request.Request(BASE + "/api/package/export", headers={"X-User": "u_data"})).read()
        pkg = _json.loads(raw)
        m3 = next(d for d in pkg["collections"]["market"] if d["id"] == "M3")
        old_title = m3["title"]
        m3["title"] = old_title + "（搬遷測試）"
        tampered = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        _json.dump(pkg, tampered, ensure_ascii=False)
        tampered.close()
        pkg["sha256"] = hashlib.sha256(_json.dumps(pkg["collections"], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        good = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        _json.dump(pkg, good, ensure_ascii=False)
        good.close()
        await pg.select_option("#user", "u_data")
        await settle()
        await open_("migrate")
        await pg.set_input_files("#pkgfile", tampered.name)
        await pg.wait_for_selector("#pkgbad")
        assert "指紋" in await pg.inner_text("#pkgbad")
        await pg.set_input_files("#pkgfile", good.name)
        await pg.wait_for_selector("#pkgok")
        assert "更新 1 份" in await pg.inner_text("#pkgok") and "搬遷測試" in await pg.inner_text(".pkgl")
        await pg.fill("#pkgnote", "瀏覽器測試")
        await pg.click("text=送出搬遷單")
        await settle()
        assert "待覆核" in await pg.inner_text("#main") and "核准並套用" not in await pg.inner_text("#main")
        await pg.select_option("#user", "u_risk")
        await settle()
        await pg.click("text=核准並套用")
        await settle()
        assert "已套用" in await pg.inner_text("#main")
        await open_("market")
        assert "搬遷測試" in await pg.inner_text("#main")
        await open_("migrate")
        pg.once("dialog", lambda d: asyncio.ensure_future(d.accept()))
        await pg.click("button:has-text(\"整包還原\")")
        await settle()
        assert "已還原" in await pg.inner_text("#main")
        await open_("market")
        assert "搬遷測試" not in await pg.inner_text("#main")
        await shot("migrate")

        # 14f 導覽收合與分流：系統管理頁預設收合；試用同仁只有對話體驗，進不了管理平台、看不到執行軌跡
        await pg.select_option("#user", "u_pm")
        await settle()
        await pg.evaluate("S.navSys = undefined; A.open('dash')")
        await settle()
        assert not await pg.is_visible("#nav button:has-text('稽核紀錄')") and await pg.is_visible("#nav button:has-text('知識庫')")
        assert await pg.evaluate("document.querySelectorAll('#nav button').length") <= 18
        await pg.click("#navsys")
        await settle()
        assert await pg.is_visible("#nav button:has-text('合規對照')")
        assert not await pg.is_visible("#nav button:has-text('稽核紀錄')"), "稽核紀錄只給稽核、風控法遵、系統管理員（審查 V8）"
        await pg.select_option("#user", "u_audit")
        await settle()
        assert await pg.is_visible("#nav button:has-text('稽核紀錄')")
        await pg.select_option("#user", "u_pm")
        await settle()
        await pg.click(".opsseg button:has-text('成效報告')")
        await pg.wait_for_selector("#rp_answer_rate")
        assert "on" in await pg.get_attribute("#nav button:has-text('總覽與監控')", "class")
        await pg.select_option("#user", "u_test")
        await pg.wait_for_function("document.body.classList.contains('fo')")
        await settle()
        assert await pg.is_visible(".ph") and not await pg.is_visible("#tabB") and not await pg.is_visible(".card.tr") and not await pg.is_visible("#back")
        assert await pg.evaluate("location.pathname") == "/"
        await pg.evaluate("A.open('audit')")
        await settle()
        assert "只能使用對話體驗" in await toast() and not await pg.is_visible("#back")
        await pg.evaluate("A.cust('C001')")
        await pg.wait_for_function("!S.busy && S.cust === 'C001' && document.querySelector('.ph').innerText.includes('林先生')")
        await pg.fill("#q", "這期卡費多少？")
        await pg.click(".inp button")
        await pg.wait_for_function("!S.busy")
        await settle()
        assert "18,450" in await pg.inner_text("#ms")
        await shot("tester")
        await pg.select_option("#user", "u_pm")
        await pg.wait_for_function("!document.body.classList.contains('fo')")
        await settle()
        assert await pg.is_visible("#tabB")
        await pg.click("#tabB")
        await settle()
        assert await pg.evaluate("location.pathname") == "/admin"

        # 14b 單一登入與 AD 群組：群組對應表、正常登入演練、竄改權杖被擋（主線 6 身分）
        await pg.select_option("#user", "u_admin")
        await settle()
        await pg.evaluate("(async () => { S.tab.acc = 'sso'; S.page = 'roles'; await renderBack(); })()")
        await pg.wait_for_selector("#ssomap")
        assert "SG-FinPulse-Admin" in await pg.inner_text("#ssomap")
        await pg.click("#ssoGo")
        await pg.wait_for_selector("#ssores")
        assert "登入成功" in await pg.inner_text("#ssores") and "符合預期" in await pg.inner_text("#ssores")
        await pg.select_option("#sso_tamper", "groups")
        await pg.click("#ssoGo")
        await pg.wait_for_function("document.querySelector('#ssores') && document.querySelector('#ssores').innerText.includes('已拒絕')")
        assert "簽章對不上" in await pg.inner_text("#ssosteps")
        if SHOTS:
            await pg.screenshot(path=os.path.join(SHOTS, "sso.png"), full_page=True)
        await pg.evaluate("(async () => { S.tab.acc = 'acc'; S.tab.ssoDrill = null; await renderBack(); })()")
        # 14c 權限實測：每個角色真的呼叫每個入口、和權限基準表比對（IT／資安最小權限舉證）
        await pg.select_option("#user", "u_risk")
        await settle()
        await pg.evaluate("(async () => { S.tab.acc = 'perm'; S.page = 'roles'; await renderBack(); })()")
        await pg.wait_for_selector("#permGo:not([disabled])", timeout=60000)  # 啟動時背景先跑一次權限實測：跑完才按
        async with pg.expect_response(lambda r: "/api/perm/run" in r.url, timeout=90000):  # 等這次實測真的回來才換身分（否則換成稽核後才送出會被擋 403）
            await pg.click("#permGo")
        await pg.wait_for_function("document.querySelector('#permGo') && !document.querySelector('#permGo').disabled && document.querySelector('#permres')", timeout=60000)
        assert "一致" in await pg.inner_text("#permres"), await pg.inner_text("#permres")
        assert "核准高風險變更單" in await pg.inner_text("#permmx")  # 第一組「設定與變更單」預設展開
        if SHOTS:
            await pg.screenshot(path=os.path.join(SHOTS, "perm.png"), full_page=True)
        await pg.select_option("#user", "u_audit")
        await settle()
        await pg.evaluate("(async () => { S.tab.acc = 'perm'; S.page = 'roles'; await renderBack(); })()")
        await pg.wait_for_selector("#permmx")
        assert not await pg.is_visible("#permGo")  # 稽核看得到結果、不能啟動
        await pg.evaluate("(async () => { S.tab.acc = 'acc'; await renderBack(); })()")
        # 15 帳號與登入：切到帳號密碼 → 發臨時密碼 → 登出 → 錯誤密碼 → 臨時密碼登入被要求先改 → 稽核可驗證 → 切回示範模式
        n_err = len(errs)
        pw_admin, pw_pm = "Tulip-River-2026!", "Maple-Bridge-4471"
        await pg.select_option("#user", "u_admin")
        await settle()
        await open_("roles")
        await pg.wait_for_selector(".mode.on")
        assert "示範模式" in await pg.inner_text(".mode.on")
        await pg.click("text=切換為帳號密碼登入")
        await pg.fill("#md_p", "weak")
        await pg.fill("#md_p2", "weak")
        await pg.click("text=確定切換")
        await settle()
        assert await pg.is_visible("#user"), "密碼太弱不應該切換成功"
        await pg.fill("#md_p", pw_admin)
        await pg.fill("#md_p2", pw_admin)
        await pg.click("text=確定切換")
        await pg.wait_for_selector("#authwall", state="hidden")  # 密碼雜湊要算一下，等登入畫面真的收起來
        await pg.wait_for_selector("#whoName b")
        await settle()
        assert "林管理員" in await pg.inner_text("#whoName") and not await pg.is_visible("#user")
        assert not await pg.is_visible(".top .tbtn.g"), "正式登入後不應該有示範腳本"
        assert "帳號密碼" in await pg.inner_text(".mode.on")
        await pg.evaluate("A.sel('users','u_pm')")
        await settle()
        pg.once("dialog", lambda d: asyncio.ensure_future(d.accept()))
        await pg.click("text=發臨時密碼")
        await pg.wait_for_selector("#tmpw")
        tmp = await pg.inner_text("#tmpw")
        await shot("accounts")
        await pg.click("#btnOut")
        await pg.wait_for_selector("#aw_u")
        await pg.fill("#aw_u", "u_pm")
        await pg.fill("#aw_p", "not-the-password")
        await pg.click(".awbox .b.g")
        await pg.wait_for_function("document.getElementById('aw_e').textContent.includes('不正確')")
        await pg.fill("#aw_p", tmp)
        await pg.click(".awbox .b.g")
        await pg.wait_for_selector("#aw_n")
        assert "請先設定新的密碼" in await pg.inner_text(".awbox")
        await shot("login_change")
        await pg.fill("#aw_o", tmp)
        await pg.fill("#aw_n", pw_pm)
        await pg.fill("#aw_n2", pw_pm)
        await pg.click(".awbox .b.g")
        await pg.wait_for_selector("#authwall", state="hidden")  # 密碼雜湊要算一下，等登入畫面真的收起來
        await pg.wait_for_selector("#whoName b")
        await settle()
        assert "陳專員" in await pg.inner_text("#whoName")
        await open_("roles")
        await pg.wait_for_selector(".mode.on")
        assert "切換登入方式需要系統管理員" in await pg.inner_text("#main")
        await open_("audit")
        assert "只有稽核、風控法遵、系統管理員" in await pg.inner_text("#main")  # PM 看不到稽核紀錄（審查 V8）
        await pg.click("#btnOut")
        await pg.wait_for_selector("#aw_u")
        await pg.fill("#aw_u", "u_admin")
        await pg.fill("#aw_p", pw_admin)
        await pg.click(".awbox .b.g")
        await pg.wait_for_selector("#authwall", state="hidden")  # 密碼雜湊要算一下，等登入畫面真的收起來
        await pg.wait_for_selector("#whoName b")
        await open_("audit")
        await pg.click("text=驗證完整性")
        await pg.wait_for_selector("#audv")
        assert "指紋鏈完整" in await pg.inner_text("#audv")
        body = await pg.inner_text("#main")
        assert "發臨時密碼" in body and "登入失敗" in body and "切換登入方式" in body and tmp not in body, body[:300]
        await shot("audit")
        await open_("roles")
        await pg.wait_for_selector(".mode.on")
        pg.once("dialog", lambda d: asyncio.ensure_future(d.accept()))
        await pg.click("text=切回示範模式")
        await pg.wait_for_function("getComputedStyle(document.getElementById('user')).display !== 'none'")
        await settle()
        assert await pg.is_visible(".top .tbtn.g")
        assert all("401" in e or "403" in e or "422" in e for e in errs[n_err:]), errs[n_err:]  # 登入失敗與被擋下的請求是這一段預期的
        del errs[n_err:]

        # 16 內容安全政策：用沒有繞過政策的頁面把每一頁走一遍，不能有任何東西被擋
        strict, blocked = await b.new_page(viewport={"width": 1500, "height": 900}), []
        strict.on("console", lambda m: blocked.append(m.text) if "Content Security Policy" in m.text else None)
        strict.on("pageerror", lambda e: blocked.append(str(e)))
        await strict.goto(BASE)
        await strict.wait_for_selector("#user option", state="attached")
        for page in await strict.evaluate("NAV.map(n => n[1])"):
            await strict.evaluate(f"A.open('{page}')")
            await strict.wait_for_timeout(350)
        await strict.evaluate("A.view('front')")
        await strict.wait_for_timeout(500)
        assert not blocked, blocked
        # 事件委派：策略下按鈕要照樣能用（切到管理平台再切回來）
        await strict.click("#tabB")
        await strict.wait_for_timeout(400)
        assert await strict.evaluate("S.view") == "back"
        await strict.close()

        # 17 設定字串不能變成畫面上的程式（審查 R10）：
        #    (a) 真的走變更單把 XSS 字串存進本體／Persona／Agent／通路的名稱並核准；
        #    (b) 再把畫面手上每個集合的顯示欄位都塞 XSS 字串；
        #    每一頁走一遍：不能出現被解析成標籤的 <img data-xss>，也不能有 onerror 執行（這個頁面繞過政策，靠的是跳脫）。
        bad = await pg.evaluate("""(async()=>{
          const P = '<img src=x data-xss=1 onerror="window.__xss=(window.__xss||0)+1">', errs = [];
          for (const c of ['ontology', 'personas', 'agents', 'channels']) {
            try { await asUser('u_data'); await need(c); const d = JSON.parse(JSON.stringify(D[c][0])); d.name = (d.name || d.id) + P;
                  await api('PUT', `/api/cfg/${c}/${d.id}`, {body: d, note: 'XSS 測試'}); } catch (e) { errs.push(c + '：' + e.message); }
          }
          for (const u of ['u_mgr', 'u_risk', 'u_admin']) {
            await asUser(u);
            for (const ch of (await api('GET', '/api/changes')).items.filter(x => x.status === '待覆核' && x.note === 'XSS 測試')) {
              try { await api('POST', `/api/changes/${ch.id}/approve`, {}); } catch (e) {}
            }
          }
          const left = (await api('GET', '/api/changes')).items.filter(x => x.status === '待覆核' && x.note === 'XSS 測試');
          if (left.length) errs.push('沒核准：' + left.map(x => x.coll).join('、'));
          await asUser('u_admin');
          return errs; })()""")
        assert not bad, bad
        await pg.evaluate("""(async()=>{
          await need('policies'); const cs = D.policies.map(p => p.id).filter(c => c !== 'users');
          await Promise.all(cs.map(c => need(c).catch(() => {})));
          // 除了 id 與指向別的設定的代號，每個字串欄位（含巢狀、日期、數字欄位被改成字串）都塞：onerror 與「假按鈕」兩種
          const P = '<img src=x data-xss=1 onerror="window.__xss=(window.__xss||0)+1"><b data-xss=1 data-onclick="S.__x=1">x</b>';
          const SKIP = new Set(['id', 'status', 'card', 'region', 'role', 'coll', 'tool', 'kind', 'type', 'from', 'to', 'agent', 'skill', 'as', 'when', 'regex', 'entity_kind', 'audience', 'risk', 'provider', 'source_level']);
          const walk = (o, k) => { if (Array.isArray(o)) return o.map(x => walk(x, k)); if (o && typeof o === 'object') { for (const kk of Object.keys(o)) o[kk] = walk(o[kk], kk); return o; }
                                   return (typeof o === 'string' && !SKIP.has(k)) || ['priority', 'rate', 'score', 'latency_ms'].includes(k) ? String(o) + P : o; };
          for (const c of cs) for (const d of (D[c] || [])) walk(d, '');
        })()""")
        for page in await pg.evaluate("NAV.map(n => n[1])"):
            await pg.evaluate(f"A.open('{page}')")
            await settle()
            hit = await pg.evaluate("[document.querySelectorAll('[data-xss]').length, window.__xss || 0, S.__x || 0]")
            where = await pg.evaluate("[...document.querySelectorAll('[data-xss]')].slice(0, 3).map(e => e.parentElement.outerHTML.slice(0, 200))")
            assert hit == [0, 0, 0], (page, hit, where)
        # 就算有一處漏了跳脫：沒有這次載入標記的 data-onclick 不會被執行
        n_err = len(errs)
        await pg.evaluate("""(()=>{ const d = document.createElement('div'); d.innerHTML = '<b id="fakebtn" data-onclick="S.__x=1">x</b>';
                                   document.body.appendChild(d); document.getElementById('fakebtn').click(); d.remove(); })()""")
        assert await pg.evaluate("S.__x === undefined")
        assert all("不是畫面產生的元素" in e for e in errs[n_err:]), errs[n_err:]
        del errs[n_err:]
        for cid in ("C001", "C003"):
            await pg.evaluate(f"A.view('front'); A.cust('{cid}')")
            await settle()
            hit = await pg.evaluate("[document.querySelectorAll('[data-xss]').length, window.__xss || 0, S.__x || 0]")
            assert hit == [0, 0, 0], ("front", cid, hit)

        await b.close()
        assert not errs, errs
        print("E2E 全部通過")


asyncio.run(main())
