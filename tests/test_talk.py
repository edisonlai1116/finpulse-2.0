"""行員助理「這位客戶最近該聊什麼」（ROADMAP 00-0 Persona 與市場資訊更有感）：訊號由客戶資料算、說法由話題規則設定。"""
import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fp import connectors, governance, reco, runtime, seed, talk  # noqa: E402
from fp.store import Store  # noqa: E402


class TalkTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.s.reset(seed.CONFIG)
        self.cfg = self.s.snapshot()
        connectors.DRILL.clear()

    def pts(self, cid, down=None):
        bank = connectors.MockBank(self.cfg, drill=False, down=down)
        f = reco.features(self.cfg, connectors.MockBank(self.cfg, drill=False), cid)
        return talk.points(self.cfg, bank, cid, f)

    def test_pickup_and_fee_signals(self):
        """機場接送今年還沒用、年費做一件事就能免：陳小姐首頁原本沒有任何小提醒（獨立審查 0.27.67 應做）。"""
        bank = connectors.MockBank(self.cfg, drill=False)
        f = reco.features(self.cfg, bank, "C002")
        app = talk.points(self.cfg, bank, "C002", f, limit=talk.CUST_SHOW, app=True)
        self.assertIn("2 次機場接送", " ".join(x["text"] for x in app["items"]))
        self.assertIn("有機場接送嗎？", [x["ask"] for x in app["items"]])
        home = runtime.home(self.s, "C002")["insights"]  # 首頁：上方推薦已經在講網購，「為您整理」只剩機場接送
        self.assertEqual([x["ask"] for x in home if x.get("kind") != "market"], ["有機場接送嗎？", "我現在是什麼等級？升級還差什麼？"])  # 0.27.78 加 DAWHO 升級只差一步
        self.assertIn("2 次", runtime.reply_text(runtime.turn(self.s, "C002", "有機場接送嗎？", log=False)))
        biz = self.cfg["settings"]["business"]
        sig = lambda cid, today: talk._signals(self.cfg, bank, cid, reco.features(self.cfg, bank, cid), "fee_waive", today, biz["this_month"])  # noqa: E731
        self.assertEqual(sig("C002", biz["today"]), [])  # 已設電子帳單：年費已免，不提
        self.assertEqual([(x["card"], x["way"]) for x in sig("C001", biz["today"])], [("A", "ebill")])  # 幣倍卡已達標不提；DAWHO 沒設電子帳單 → 改電子帳單就免
        soon = sig("C001", "2027-08-15")  # DAWHO 2027 年 11 月收年費、還差 8 次：快收了先提再刷幾次
        self.assertEqual((soon[0]["way"], soon[0]["how"]), ("spend", "2027 年 11 月收年費前再刷 8 次"))
        r = talk.points(self.cfg, bank, "C001", reco.features(self.cfg, bank, "C001"), limit=9)
        self.assertIn("年費 NT$3,000 還沒免：改成電子或行動帳單（取消紙本）就能免", " ".join(x["text"] for x in r["items"]))

    def test_points_worth_and_ways(self):
        """點數那則：快到期的換算成刷卡金價值，點了問「怎麼辦」助理列出官網的兌換方式（獨立審查 0.27.67 應做：只回餘額）。"""
        bank = connectors.MockBank(self.cfg, drill=False)
        app = talk.points(self.cfg, bank, "C003", dict(reco.features(self.cfg, bank, "C003"), consent=True), limit=9, app=True)
        one = [x for x in app["items"] if x["id"] == "T6"][0]
        self.assertIn("換成刷卡金約值 NT$250", one["text"])
        ans = runtime.reply_text(runtime.turn(self.s, "C003", one["ask"], log=False))
        self.assertIn("約值 NT$250", ans)
        self.assertIn("折抵帳單", ans)
        self.assertIn("捐 NT$150", ans)
        self.cfg["settings"]["business"]["params"]["points_unit"] = 500  # 比例在設定：App 首頁與助理一起變
        bank = connectors.MockBank(self.cfg, drill=False)
        app = talk.points(self.cfg, bank, "C003", dict(reco.features(self.cfg, bank, "C003"), consent=True), limit=9, app=True)
        self.assertIn("約值 NT$500", [x for x in app["items"] if x["id"] == "T6"][0]["text"])
        self.cfg["settings"]["business"]["params"]["points_unit"] = 1000
        self.cfg["mock_customers"]["C003"]["points"] = {"balance": 900, "expiring": 600}  # 不到 1,000 點：換不了刷卡金，不寫 NT$0
        bank = connectors.MockBank(self.cfg, drill=False)
        sig = talk._signals(self.cfg, bank, "C003", reco.features(self.cfg, bank, "C003"), "points_expiring",
                            self.cfg["settings"]["business"]["today"], self.cfg["settings"]["business"]["this_month"])
        self.assertEqual(sig[0]["worth"], "")
        self.assertNotIn("NT$0", talk.points(self.cfg, bank, "C003", dict(reco.features(self.cfg, bank, "C003"), consent=True), limit=9, app=True)["items"][-1]["text"])

    def test_c001_points_from_data(self):
        r = self.pts("C001")
        names = [x["name"] for x in r["items"]]
        self.assertEqual(names[0], "活動快到期還沒完成")
        self.assertIn("快出國了：刷哪張、額度夠不夠", names)
        self.assertLessEqual(len(r["items"]), talk.SHOW)
        self.assertIn("12/31", r["items"][0]["text"])
        self.assertTrue(all(x["why"] for x in r["items"]))  # 每則都有依據
        self.assertIn("日圓", r["market"]["title"])  # 旅遊族：聊匯率
        self.assertIn("不構成投資建議", r["market"]["say"])

    def test_tier_near(self):
        """DAWHO 升級只差一步：林先生資產已達大戶Plus、只差任務；陳小姐大大差 5 萬（或做換匯任務）；王先生已是最高級不提。"""
        bank = connectors.MockBank(self.cfg, drill=False)
        b = self.cfg["settings"]["business"]
        sig = lambda cid, cfg=None: talk._signals(cfg or self.cfg, bank, cid, {}, "tier_near", b["today"], b["this_month"])  # noqa: E731
        self.assertEqual(sig("C001")[0]["way"], "task")
        self.assertIn("只差一項任務", sig("C001")[0]["how"])
        c2 = sig("C002")[0]
        self.assertEqual((c2["way"], c2["gap"], c2["next"]), ("any", "5 萬", "大戶"))
        self.assertEqual(sig("C003"), [])
        cfg = copy.deepcopy(self.s.snapshot())
        cfg["settings"]["business"]["params"]["talk_tier_gap"] = 30000  # 門檻調小：差 5 萬就不算「只差一步」
        self.assertEqual(sig("C002", cfg), [])
        cfg["settings"]["business"]["params"]["talk_tier_gap"] = 100000
        cfg["settings"]["wealth"]["until"] = "2026-01-01"  # 優惠期間過了：等官網新公告再提
        self.assertEqual(sig("C001", cfg), [])
        home = runtime.home(self.s, "C002", "cust")["insights"]
        self.assertIn("下個月就能升大戶", [x for x in home if x["id"] == "T13"][0]["text"])

    def test_thresholds_from_settings(self):
        """訊號門檻放在設定（PM 在個人化話題頁調），不寫死在程式；寫壞的值用預設。"""
        cfg = copy.deepcopy(self.s.snapshot())
        self.assertIn("T3", [x["id"] for x in talk.points(cfg, connectors.MockBank(cfg, drill=False), "C001", reco.features(cfg, connectors.MockBank(cfg, drill=False), "C001"))["items"]])
        cfg["settings"]["business"]["params"]["talk_tight"] = 10  # 可用額度不到一成才提：林先生還有兩成多，不提
        self.assertNotIn("T3", [x["id"] for x in talk.points(cfg, connectors.MockBank(cfg, drill=False), "C001", reco.features(cfg, connectors.MockBank(cfg, drill=False), "C001"))["items"]])
        cfg["settings"]["business"]["params"]["talk_tight"] = "壞掉"
        self.assertEqual(talk.th(cfg, "talk_tight"), talk.TH["talk_tight"][0])
        for k in talk.TH:
            self.assertIn(k, seed.CONFIG["settings"][0]["params"] if seed.CONFIG["settings"][0]["id"] == "business" else
                          [d for d in seed.CONFIG["settings"] if d["id"] == "business"][0]["params"])

    def test_c002_persona_driven(self):
        r = self.pts("C002")
        self.assertIn("網購", r["items"][0]["text"])
        self.assertIsNone(r["market"])  # 小資客群、不是旅遊族：不硬塞市場話題

    def test_paused_card_campaign_not_mentioned(self):
        self.cfg["mock_customers"]["C001"]["frozen"] = ["B"]
        r = self.pts("C001")
        self.assertNotIn("活動快到期還沒完成", [x["name"] for x in r["items"]])

    def test_system_down_skips_and_marks_partial(self):
        r = self.pts("C001", down={"campaigns": "斷線"})
        self.assertNotIn("活動快到期還沒完成", [x["name"] for x in r["items"]])
        self.assertTrue(r["partial"])

    def test_rule_is_config(self):
        t = dict(self.cfg["talks"]["T1"], enabled=False)
        self.cfg["talks"]["T1"] = t
        self.assertNotIn("活動快到期還沒完成", [x["name"] for x in self.pts("C001")["items"]])
        bad = dict(t, signal="nope")
        with self.assertRaises(governance.Invalid):
            governance.validate(self.cfg, "talks", bad)

    def test_submit_checks(self):
        """獨立審查：禁用詞、打錯欄位、大括號沒關、條件型別錯，送單時都要擋下並說白話；條件可以用 s。"""
        base = dict(self.cfg["talks"]["T6"])
        for patch, word in ((dict(say="保證幫您一定核准"), "禁用詞"), (dict(text="{s.nmae} 點"), "s.nmae"), (dict(say="{s.points|num 點"), "大括號"),
                            (dict(text="「{s.name}」到期"), "s.name"), (dict(when="f.persona"), "f.persona"), (dict(when="f.segment > 3"), "算不出來")):
            with self.assertRaises(governance.Invalid) as e:
                governance.validate(self.cfg, "talks", dict(base, **patch))
            self.assertIn(word, str(e.exception), patch)
        governance.validate(self.cfg, "talks", dict(base, when="s.points >= 1000"))
        self.cfg["talks"]["T6"] = dict(base, when="s.points >= 1000")
        self.assertIn("點數快到期", [x["name"] for x in self.pts("C003")["items"]])

    def test_market_and_repeat(self):
        s = {}
        r1 = runtime.turn(self.s, "C002", "這期卡費多少", channel="staff", log=False, session=s)
        self.assertIsNone(r1["reply"]["insight"]["market"])  # 話題規則沒挑市場話題：不退回原本的挑法
        r2 = runtime.turn(self.s, "C002", "額度還剩多少", channel="staff", log=False, session=s)
        self.assertEqual(r2["reply"]["insight"]["talk"], [])  # 同一段對話只列一次
        q = runtime.turn(self.s, "C001", "我要客訴 你們很爛", channel="staff", log=False, session={})
        ins = q["reply"]["insight"] or {}
        self.assertFalse(ins.get("market"))

    def test_staff_insight_has_talk(self):
        r = runtime.turn(self.s, "C001", "這期卡費多少", channel="staff", log=False, session={})
        ins = r["reply"]["insight"]
        self.assertTrue(ins["talk"])
        self.assertIn("日圓", ins["market"]["title"])
        cust = runtime.turn(self.s, "C001", "這期卡費多少", channel="cust", log=False, session={})
        self.assertIsNone(cust["reply"]["insight"])  # 客戶 App 看不到


class AppInsightTest(unittest.TestCase):
    """客戶 App 首頁「為您整理」：同一套訊號與規則，只列填了客戶說法的；行銷同意、不要再提醒、目的地都要照做。"""
    def setUp(self):
        self.s = Store(":memory:")
        self.s.reset(seed.CONFIG)
        connectors.DRILL.clear()

    def home(self, cid, channel="cust"):
        return runtime.home(self.s, cid, channel)

    def test_home_has_insights_with_ask(self):
        ins = self.home("C001")["insights"]
        ids = [x["id"] for x in ins]
        self.assertEqual(ids[:2], ["T2", "T3"])  # 依優先序，最多 2 則＋1 則市場；T1（活動任務）就是上方「為您推薦」那則，不重複
        self.assertLessEqual(len([x for x in ins if x["kind"] == "tip"]), talk.CUST_SHOW)
        self.assertIn("可用額度", ins[1]["text"])
        self.assertEqual(ins[0]["ask"], "去日本刷哪張卡最划算？")  # 訂了東京住宿：看得出目的地
        mk = [x for x in ins if x["kind"] == "market"]
        self.assertTrue(mk and "不構成投資建議" in mk[0]["text"] and not mk[0]["ask"])
        for x in ins:  # 不帶依據、條件這類內部資料
            self.assertNotIn("why", x)
        c2 = self.home("C002")
        self.assertIn("網購", c2["top"]["text"])
        self.assertFalse([x for x in c2["insights"] if "網購" in x["text"]])  # 上方推薦已經在講網購：不重複
        c3 = self.home("C003")["insights"]
        self.assertIn("點數快到期怎麼辦？", [x["ask"] for x in c3])  # 點數本月到期排在常刷通路前面（獨立審查 0.27.74：示範客戶首頁看得到）
        cfg = self.s.snapshot()
        bank = connectors.MockBank(cfg, drill=False)
        more = talk.points(cfg, bank, "C003", dict(reco.features(cfg, bank, "C003"), consent=True), limit=9, app=True)["items"]
        self.assertIn("國內的日常消費", [x for x in more if x["id"] == "T10"][0]["text"])  # 比例的分母要講清楚（獨立審查）
        self.assertNotIn("insights", self.home("C001", "staff"))  # 行員通路不在首頁給（行員有自己的「最近該聊什麼」）

    def test_asks_are_answered(self):
        """每一則「點了會問」的話，助理都要真的答得出來（不能點了變成答不出來或轉客服）。"""
        for cid in ("C001", "C002", "C003"):
            for x in self.home(cid)["insights"]:
                if not x["ask"]:
                    continue
                r = runtime.turn(self.s, cid, x["ask"], channel="cust", log=False, session={})
                self.assertTrue(r["meta"]["skills"], (cid, x["ask"]))
                self.assertFalse(r["meta"]["handoff"], (cid, x["ask"]))
                self.assertNotIn("沒有把握", runtime.reply_text(r), (cid, x["ask"]))

    def test_consent_and_mute(self):
        from fp import proactive
        proactive.set_mute(self.s, "C001", ["campaign"], True, via="測試")
        ids = [x["id"] for x in self.home("C001")["insights"]]
        self.assertNotIn("T1", ids)  # 客戶說過不要再提醒活動與加碼
        self.assertNotIn("T2", ids)
        self.assertIn("T3", ids)  # 額度是服務資訊，照常
        cfg = self.s.snapshot()
        cfg["mock_customers"]["C001"]["consent"] = False
        ins = runtime.home(self.s, "C001", "cust", cfg=cfg)["insights"]
        self.assertTrue(all(x["id"] in ("T3", "T7") for x in ins), ins)  # 沒有行銷同意：只剩額度與繳款

    def test_staff_only_rule_and_checks(self):
        cfg = self.s.snapshot()
        cfg["talks"]["T1"] = dict(cfg["talks"]["T1"], cust="")
        self.assertNotIn("T1", [x["id"] for x in runtime.home(self.s, "C001", "cust", cfg=cfg)["insights"]])  # 空白＝只給行員
        self.assertIn("活動快到期還沒完成", [x["name"] for x in talk.points(cfg, connectors.MockBank(cfg, drill=False), "C001",
                                                                       reco.features(cfg, connectors.MockBank(cfg, drill=False), "C001"))["items"]])
        base = dict(cfg["talks"]["T6"])
        for patch, word in ((dict(cust="您有 {s.pts} 點"), "s.pts"), (dict(cust="", ask="點數怎麼換？"), "客戶 App 看到的說法"),
                            (dict(cust="保證幫您一定核准"), "禁用詞")):
            with self.assertRaises(governance.Invalid) as e:
                governance.validate(cfg, "talks", dict(base, **patch))
            self.assertIn(word, str(e.exception), patch)

    def test_market_by_destination(self):
        cfg = self.s.snapshot()
        mc = cfg["mock_customers"]["C001"]
        mc["tx"] = [dict(t, merchant="Agoda 釜山住宿") if "Agoda" in t["merchant"] else t for t in mc["tx"]]
        bank = connectors.MockBank(cfg, drill=False)
        r = talk.points(cfg, bank, "C001", reco.features(cfg, bank, "C001"))
        self.assertIn("韓元", r["market"]["title"])  # 訂了釜山住宿：市場話題挑韓國的（「首爾」故意留給 AI 學習示範，不在詞庫）
        self.assertTrue(any("目的地：韓國" in x["why"] for x in r["items"]))

    def test_stats_log(self):
        talk.log(self.s, ["T1", "T2"], "shown", sim=False)
        talk.log(self.s, ["T1"], "tap", sim=False)
        talk.log(self.s, ["T1"], "shown", sim=True)
        talk.log(self.s, ["T1"], "shown", sim=False, cid="C001")
        talk.log(self.s, ["T1"], "shown", sim=False, cid="C001")  # 同一位客戶同一天：只算一次
        talk.log(self.s, ["T1"], "used", sim=False)
        talk.log(self.s, ["T1"], "used", sim=False)
        talk.log(self.s, ["T2"], "used", sim=True)
        st = talk.stats(self.s)
        self.assertEqual((st["T1"]["shown"], st["T1"]["tap"], st["T1"]["rate"], st["T1"]["sim_shown"]), (2, 1, 50, 1))
        self.assertEqual(st["T2"]["tap"], 0)
        self.assertEqual((st["T1"]["used"], st["T2"]["used"], st["T2"]["sim_used"]), (2, 0, 1))  # 行員按「已聊過」：示範操作分開算


if __name__ == "__main__":
    unittest.main()
