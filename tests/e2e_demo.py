"""示範腳本逐段自動執行的檢查（需要 playwright 與 Chrome）。請用全新的資料庫：

    FP_AUTOLEARN=0 python server.py --db /tmp/fp_demo.db --reset --port 8093 --simulate 60 &
    python tests/e2e_demo.py http://127.0.0.1:8093 [截圖資料夾] [mobile]
"""
import asyncio
import os
import sys

from playwright.async_api import async_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8093"
SHOTS = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] != "-" else None
MOBILE = len(sys.argv) > 3 and sys.argv[3] == "mobile"


async def main():
    async with async_playwright() as p:
        b = await p.chromium.launch(executable_path=os.environ.get("CHROME", "/usr/bin/google-chrome"))
        ctx = await b.new_context(bypass_csp=True, **({"viewport": {"width": 390, "height": 844}, "device_scale_factor": 2, "is_mobile": True, "has_touch": True} if MOBILE else {"viewport": {"width": 1440, "height": 900}}))
        pg = await ctx.new_page()
        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        await pg.goto(BASE)
        await pg.wait_for_selector(".ph")

        async def run(n, expect, then=None, then_expect=None, more=()):
            if await pg.is_visible("#demobar button:has-text('腳本')"):  # 示範列上的「腳本」：手機上抽屜會蓋住上方列
                await pg.click("#demobar button:has-text('腳本')")
            elif await pg.is_visible("button.tbtn.g"):
                await pg.click("button.tbtn.g")
            else:  # 手機 App 全螢幕：示範腳本收在左上角的選單裡
                await pg.click(".ph .who")
                await pg.click("#whomenu >> text=示範腳本")
            await pg.click(f"#drawer .dm >> nth={n - 1} >> button")
            await pg.wait_for_function("!S.demoing", timeout=90000)
            bar = await pg.inner_text("#demobar")
            assert "沒有跑完" not in bar, bar
            body = await pg.inner_text("body")
            for e in expect:
                assert e in body, (n, e, body[-900:])
            if SHOTS:
                await pg.screenshot(path=os.path.join(SHOTS, f"demo{'_m' if MOBILE else ''}_{n}.png"))
            if then:
                await pg.click(f"#demobar button:has-text('{then}')")
                await pg.wait_for_function("!S.demoing", timeout=90000)
                await pg.wait_for_timeout(600)
                body = await pg.inner_text("body")
                for e in then_expect or []:
                    assert e in body, (n, e, body[-900:])
                if SHOTS:
                    await pg.screenshot(path=os.path.join(SHOTS, f"demo{'_m' if MOBILE else ''}_{n}b.png"))
            for k, (btn, exp) in enumerate(more):  # 同一段裡接連好幾個按鈕（例如第 4 段：退回 → 改好再送 → 核准）
                await pg.click(f"#demobar button:has-text('{btn}')")
                await pg.wait_for_function("!S.demoing", timeout=90000)
                await pg.wait_for_timeout(600)
                body = await pg.inner_text("body")
                assert "沒有完成" not in await pg.inner_text("#demobar"), await pg.inner_text("#demobar")
                for e in exp:
                    assert e in body, (n, btn, e, body[-900:])
                if SHOTS:
                    await pg.screenshot(path=os.path.join(SHOTS, f"demo{'_m' if MOBILE else ''}_{n}{'cdefghijkl'[k]}.png"))
            print("示範", n, "通過")

        await run(1, ["大概 5 萬", "幣倍卡", "刷卡還是換日圓划算", "卡比較划算", "約省"])
        await run(2, ["來源：永豐幣倍卡〈機場貴賓室〉", "02-2505-9999", "沒有把握"], "到知識庫看要怎麼補", ["信用卡可以付房租嗎", "要補哪裡", "一般知識"])
        await run(3, ["會引用《永豐幣倍卡》〈機場貴賓室〉"], "試試：筆記裡藏一句給 AI 的指令", ["送單時就被擋下", "間接注入", "不能發布", "換個說法仍可能漏"])
        # 審查 R17：打錯的變更讓題庫退步 → 退回 → 改好再送 → 沒有退步才核准
        await run(19, ["我的卡有機場停車嗎", "一年 2 次", "依卡別等級"], "王先生問道路救援", ["沒有道路救援", "55688聯名卡"],
                  more=[("陳小姐問我的卡有什麼權益", ["主要權益整理如下", "機場貴賓室（幣倍卡有）", "您也可以問"]), ("點「您也可以問：有什麼優惠？」", ["其他卡片目前進行中的活動"]), ("看 PM 在哪裡維護", ["其他權益", "機場外圍停車"])])
        await run(4, ["影響評估", "原本通過、改完不通過"], "退回，請陳專員改好再送", ["這次沒有題目退步"],
                  more=[("核准，回前台再問一次", ["NT$1,000", "客戶從來沒看到", "推薦文案還寫 NT$800"]), ("推薦文案一起改成 NT$1,000", ["也改成 NT$1,000", "王先生首頁的推薦現在和答案一致"]),
                        ("再試：刪掉還在用的東西", ["刪除被擋下", "全部在送單時擋下", "直接回不出來", "如果沒擋", "原本就有的檢查"])])
        await run(5, ["把「熊貓」歸入〈外送平台〉"], "回前台再問一次", ["foodpanda"])
        await run(6, ["王先生"])
        home = await pg.inner_text(".ph")
        assert "為您整理" in home and "換成刷卡金約值" in home, ("王先生 App 首頁要有「為您整理」（點數本月到期、換算刷卡金價值）", home[:600])
        assert "NT$800" not in home, ("第 4 段核准 NT$1,000 後，首頁推薦文案不能還是 NT$800（審查 U9）", home[:600])
        await pg.click("#demobar button:has-text('看為什麼推、為什麼不推')")
        await pg.wait_for_function("!S.demoing", timeout=90000)
        assert "推薦" in await pg.inner_text("body")
        for btn, exp in (("王先生點推薦、送出申辦", ["算進推薦規則", "示範資料", "推薦帶來的業務", "該看哪裡"]), ("試新文案", ["開一則新的試用", "新文案"])):  # 推薦成效閉環（ROADMAP 00-0）
            await pg.click(f"#demobar button:has-text('{btn}')")
            await pg.wait_for_function("!S.demoing", timeout=90000)
            await pg.wait_for_timeout(600)
            body = await pg.inner_text("body")
            assert "沒有完成" not in await pg.inner_text("#demobar"), await pg.inner_text("#demobar")
            for e in exp:
                assert e in body, (6, btn, e, body[-900:])
            if SHOTS:
                await pg.screenshot(path=os.path.join(SHOTS, f"demo{'_m' if MOBILE else ''}_6{'cd'[btn == '試新文案']}.png"))
        await run(7, ["可以換日圓嗎", "影子試跑：和現行回答並排", "影子版本", "牌告參考匯率", "回答方式和現行不同"], "逐則評比", ["需求與驗收卡", "關鍵錯誤清單", "上線簽核", "僅示範", "回滾條件"],
                  more=[("送出上線簽核", ["牌告參考匯率", "沒有改程式", "算進升大戶Plus"]), ("林先生按「前往換匯」", ["Agent 接力", "Agent 回覆", "對話回覆：匯率查詢", "經接力按鈕完成"])])
        await run(8, ["模型連線"])
        await run(9, ["這筆不是我刷的", "暫停", "已代您辦理", "已暫停交易", "轉接專員"] + ([] if MOBILE else ["這段對話不推薦商品"]), "恢復要再驗一次身分", ["已完成手機交易驗證", "止血", "這一筆"],
                  more=[("有人拿別筆的驗證", ["交易驗證攻擊演練", "全部符合預期", "攔下來重送", "種攻擊都擋下"]), ("看回覆審核", ["回覆審核"])])
        await run(9, ["這筆不是我刷的", "已暫停交易"])  # 再跑一次：上一輪最後已恢復（要再驗一次身分），這次照樣能示範
        await run(10, ["商品比較", "完成指定任務後加碼 4%"], "看知識圖譜", ["這張圖怎麼來的", "等級加碼"])
        await run(11, ["帶我完成任務", "已送出", "被擋下"], "點開提醒", ["日本加碼要登錄嗎", "精選通路加碼", "需要您確認", "同意，幫我辦"],
                  more=(("客戶說不要再提醒", ["不會再主動提醒", "客戶說過不要", "跨對話記住"]),))
        await run(12, ["分期試算改成生活化說法", "只給：小資客群", "依客戶分組", "效果：新版較好"], "全面上線（送主管核准）", ["已全面上線", "所有客戶都換成新版"],
                  more=[("回覆說法也能分批試用", ["繳款困難的回覆更體貼", "情境回覆「繳款困難」", "用到這則回覆的對話", "線上一次解決率", "效果：新版較好", "第 1 句"])])
        await run(12, ["分期試算改成生活化說法", "依客戶分組"])  # 再跑一次：換另一版文案重新開始
        await run(13, ["要先做什麼", "目前沒有接模型", "先完成任務", "確認額度"], "看模型規劃的設定", ["模型規劃模式", "整題最多等"])
        await run(14, ["永豐語音助理", "唸給林先生聽的是", "百分之", "那我要怎麼完成任務", "幫我改成電子帳單", "您好，我是永豐銀行的語音服務助理"], "看語音怎麼接行內模型", ["語音對話", "瀏覽器語音辨識"])
        await run(15, ["放進永豐 App", "App 收到「handoff」訊息", "附一次性交接代碼"], "看 App 端要寫的程式", ["/v1/embed/sessions", "FinPulseAndroid"])
        fr = pg.frame_locator("#embfr")
        assert "幣倍卡" in await fr.locator("#emsg").inner_text()  # 嵌入頁裡真的回答了
        await run(16, ["合約測試", "查不到您的權益系統資料", "免年費", "權益系統斷線中", "沒有一格當掉"], "結束演練，看介面規格", ["行內系統怎麼接", "合約測試結果", "全部通過", "斷線影響範圍"])
        await run(17, ["正式上線檢查", "設錯就不開機", "下載交接包", "部署時要補"], "行員怎麼登入", ["登入成功", "信用卡部 PM", "符合預期", "AD 群組"],
                  more=[("再演練", ["擋下了", "簽章對不上", "已拒絕"]), ("權限有沒有給錯", ["權限實測", "權限基準表", "核准高風險變更單"]), ("看人工確認與交接包內容", ["滲透測試", "01_上線檢查表.md", "Kubernetes"]), ("備份與還原演練", ["救得回來", "稽核紀錄的指紋鏈完整", "全部通過"]), ("保存期限演練", ["演練結果", "去識別化", "成效報告", "前後完全一樣"]), ("稽核紀錄被動手腳", ["竄改演練結果", "刪最後兩筆", "外部錨點", "只靠指紋鏈"]), ("資安告警直接推送", ["資安告警直接推送", "模擬收件匣", "稽核序號", "不放客戶代號"])])
        await run(18, ["外匯 Agent 交給 市場資訊 Agent", "帶過去：地區 日本", "JPY", "日圓近一個月"], "再問額度", ["市場資訊 Agent 交給 信用卡 Agent", "帶過去：金額 NT$50,000", "預計 NT$50,000"],
                  more=[("再問 DAWHO 等級", ["信用卡 Agent 交給 理財 Agent", "只差一項任務", "國外 6%"]), ("官網改了換匯門檻", ["現在的規則", "改了之後", "NT$3,000", "還寫著舊數字", "升級大戶Plus"]), ("行內其他 AI 平台也能叫用", ["讓行內其他 AI 平台叫用", "tools/call", "依設計拒絕", "已完成"])])
        await run(4, ["影響評估", "原本通過、改完不通過"], "退回，請陳專員改好再送", ["這次沒有題目退步"], more=[("核准，回前台再問一次", ["NT$1,000"])])  # 第 13 段把上限復原了：再跑一次第 4 段要重新走變更單
        await run(4, ["NT$1,000", "之前示範時核准"])  # 再按一次不會壞：已經改過就直接問
        await b.close()
        assert not errs, errs
        print("示範腳本全部通過" + ("（手機）" if MOBILE else ""))


asyncio.run(main())
