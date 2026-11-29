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
        await pg.fill("#q", "幣倍卡機場貴賓室可以用幾次")
        await pg.tap(".inp button")
        await pg.wait_for_function("!S.busy")
        await pg.wait_for_timeout(400)
        assert "來源：永豐幣倍卡" in await pg.inner_text("#ms")
        await no_sideways("前台對話後")
        await shot("front")
        await pg.tap(".cus .cu >> nth=2")
        await pg.wait_for_function("document.querySelector('.ph').innerText.includes('王先生')")  # 伺服器忙的時候（例如正在重建客戶索引）會慢一點，等到出現為止
        await pg.tap("#tabB")
        await pg.wait_for_selector(".navsel")
        assert await pg.is_visible(".navsel") and not await pg.is_visible("#nav button >> nth=0")
        for name in PAGES:
            if name == "report":  # 成效報告併在「總覽與監控」裡，從上方的分頁進去
                await pg.select_option(".navsel", "dash")
                await pg.wait_for_timeout(500)
                await pg.tap(".opsseg button >> nth=1")
            else:
                await pg.select_option(".navsel", name)
            await pg.wait_for_timeout(700)
            assert await pg.locator("#main h1").count() == 1, name
            await no_sideways(name)
            if name in ("dash", "learn", "kb", "c360", "models", "arch", "agents"):
                await shot(name)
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
