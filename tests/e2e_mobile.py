"""手機版面檢查（需要 playwright 與 Chrome）：每一頁都不該出現橫向捲動，主要操作要點得到。

    python server.py --db /tmp/fp_m.db --reset --port 8092 --simulate 30 &
    python tests/e2e_mobile.py http://127.0.0.1:8092 [截圖資料夾]
"""
import asyncio
import os
import sys

from playwright.async_api import async_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8092"
SHOTS = sys.argv[2] if len(sys.argv) > 2 else None
PAGES = ["dash", "learn", "arch", "agents", "skills", "tools", "models", "sem", "graph", "kb", "products", "campaigns", "market", "c360", "personas", "reco",
         "review", "replies", "guardrails", "roles", "comply", "api", "report", "migrate", "audit", "evals", "logs"]


async def main():
    async with async_playwright() as p:
        b = await p.chromium.launch(executable_path=os.environ.get("CHROME", "/usr/bin/google-chrome"))
        ctx = await b.new_context(bypass_csp=True, viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True, has_touch=True)
        pg = await ctx.new_page()
        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))

        async def shot(name):
            if SHOTS:
                await pg.screenshot(path=os.path.join(SHOTS, f"m_{name}.png"))

        async def no_sideways(where):
            w = await pg.evaluate("[document.documentElement.scrollWidth, innerWidth, (document.querySelector('#main')||document.querySelector('#front')).scrollWidth, (document.querySelector('#main')||document.querySelector('#front')).clientWidth]")
            if not (w[0] <= w[1] + 1 and w[2] <= w[3] + 1):
                wide = await pg.evaluate("(()=>{const r=innerWidth;return [...document.querySelectorAll('#main *, #front *')].filter(e=>e.getBoundingClientRect().right>r+1).slice(0,5).map(e=>e.tagName+'.'+(e.className.baseVal??e.className)+' '+Math.round(e.getBoundingClientRect().right)+' '+(e.textContent||'').slice(0,24))})()")
                raise AssertionError(f"{where} 出現橫向捲動：{w} {wide}")
            squashed = await pg.evaluate("[...document.querySelectorAll('#main > *, #main .grid > .card')].filter(e => e.scrollHeight > e.clientHeight + 4 && getComputedStyle(e).overflowY === 'visible' || e.clientHeight < 30 && e.scrollHeight > 60).map(e => (e.className || e.tagName) + ':' + e.clientHeight + '/' + e.scrollHeight)")
            assert not squashed, f"{where} 有區塊被壓扁：{squashed}"

        await pg.goto(BASE)
        await pg.wait_for_selector(".ph")
        await no_sideways("前台")
        # 審查 V1：手機打開就是 App 本體——後台工具列、客戶清單、執行軌跡收起來，App 佔滿畫面
        assert not await pg.is_visible(".top") and not await pg.is_visible(".fl") and not await pg.is_visible(".card.tr")
        ph = await pg.locator(".ph").bounding_box()
        assert ph["y"] <= 1 and ph["height"] >= 840, ph
        await shot("app_first")
        await pg.fill("#q", "幣倍卡機場貴賓室可以用幾次")
        await pg.tap(".inp button")
        await pg.wait_for_function("!S.busy")
        await pg.wait_for_timeout(400)
        assert "來源：永豐幣倍卡" in await pg.inner_text("#ms")
        await no_sideways("前台對話後")
        disc = await pg.inner_text(".aidisc")
        assert "不是真人" in disc and "隨時可以輸入" not in disc, disc  # 揭露第一次完整顯示，對話開始後收成一行
        src = await pg.inner_text("#ms .src")
        assert "T24" not in src and "360" not in src, src  # 對客不露系統名稱
        await shot("front")
        await pg.tap(".trb >> nth=0")  # 執行軌跡收進每則回覆的「怎麼產生的」
        await pg.wait_for_selector("#drawer.on .trd")
        await shot("front_trace")
        await pg.tap("#drawer >> text=關閉")
        await pg.tap(".ph .who")  # 切換客戶收在左上角
        await pg.wait_for_selector("#whomenu.on")
        await shot("front_menu")
        await pg.tap("#whomenu .wc >> nth=2")
        await pg.wait_for_function("document.querySelector('.ph .who').innerText.includes('王先生') && !document.querySelector('#whomenu.on')")  # 伺服器忙的時候（例如正在重建客戶索引）會慢一點，等到出現為止
        await pg.tap(".ph .who")
        await pg.tap("#whomenu >> text=示範工具")  # 回到完整的示範畫面
        await pg.wait_for_selector(".fl .cus")
        assert await pg.is_visible(".top") and await pg.is_visible(".card.tr")
        await no_sideways("前台完整畫面")
        await pg.tap(".appback")
        assert not await pg.is_visible(".top")
        await pg.tap(".ph .who")
        await pg.tap("#whomenu >> text=管理平台")
        await pg.wait_for_selector(".navsel")
        assert await pg.is_visible(".navsel") and not await pg.is_visible("#nav button >> nth=0")
        for name in PAGES:
            if name == "report":  # 成效報告併在「總覽與監控」裡，從上方的分頁進去
                await pg.select_option(".navsel", "dash")
                await pg.wait_for_timeout(500)
                await pg.tap(".opsseg button >> nth=1")
            elif name == "audit":  # 稽核紀錄只給稽核、風控法遵、系統管理員（審查 V8）：PM 的選單沒有，換成稽核同仁看
                assert await pg.locator(".navsel option[value=audit]").count() == 0
                await pg.evaluate("asUser('u_audit')")
                await pg.evaluate("renderBack()")
                await pg.wait_for_timeout(400)
                await pg.select_option(".navsel", name)
            else:
                await pg.select_option(".navsel", name)
            await pg.wait_for_timeout(700)
            assert await pg.locator("#main h1").count() == 1, name
            await no_sideways(name)
            if name in ("dash", "learn", "kb", "c360", "models", "arch", "agents", "audit"):
                await shot(name)
            if name == "audit":
                await pg.evaluate("asUser('u_pm')")
        # 推薦成效（推薦與文案 → 成效）：模擬一批示範流量後看漏斗、該看哪裡、規則表，手機不能橫向捲動
        await pg.evaluate("(async () => { await asUser('u_pm'); await api('POST', '/api/funnel/simulate', {n: 1500}); S.tab.reco = 'f'; S.page = 'reco'; await renderBack(); })()")
        await pg.wait_for_function("document.querySelector('#main').innerText.includes('推薦漏斗')", timeout=60000)
        await no_sideways("推薦成效")
        await shot("funnel")
        await pg.evaluate("(async () => { S.tab.reco = 'r'; await renderBack(); })()")
        # 單一登入與 AD 群組（主線 6 身分）：系統管理員看群組對應表＋演練結果，手機不能橫向捲動
        await pg.evaluate("(async () => { await asUser('u_admin'); S.tab.acc = 'sso'; S.page = 'roles'; await renderBack(); })()")
        await pg.wait_for_selector("#ssomap")
        await pg.select_option("#sso_tamper", "nonce")
        await pg.tap("#ssoGo")
        await pg.wait_for_selector("#ssores")
        assert "已拒絕" in await pg.inner_text("#ssores")
        await no_sideways("單一登入與 AD 群組")
        await shot("sso")
        # 權限實測（角色 × 功能）：表格寬，只能在卡片裡左右滑，整頁不能橫向捲動
        await pg.evaluate("(async () => { S.tab.acc = 'perm'; S.page = 'roles'; await renderBack(); })()")
        await pg.wait_for_selector("#permmx", timeout=60000)
        await no_sideways("權限實測")
        await shot("perm")
        await pg.evaluate("(async () => { S.tab.acc = 'acc'; S.tab.ssoDrill = null; await asUser('u_pm'); await renderBack(); })()")
        await pg.select_option(".navsel", "campaigns")
        await pg.wait_for_timeout(600)
        await pg.tap("#main tr.c >> nth=0")
        await pg.wait_for_timeout(900)
        assert await pg.is_visible("#f_end")
        await pg.tap("#llmchip")
        await pg.wait_for_selector("#lq_url")
        assert await pg.is_visible("#lq_key")
        await shot("llm")
        await pg.tap("#drawer >> text=關閉")
        await pg.tap("button.tbtn.g")
        await pg.wait_for_timeout(300)
        box = await pg.locator("#drawer").bounding_box()
        assert box["width"] >= 388, box
        await shot("guide")
        await b.close()
        assert not errs, errs
        print("手機版面檢查通過：前台＋管理平台", len(PAGES), "頁")


asyncio.run(main())
