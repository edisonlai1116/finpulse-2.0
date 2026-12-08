"""模型規劃模式：模型自己決定查哪些資料，但只能用授權的查詢類工具、回答要通過檢查。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fake_llm  # noqa: E402
from fp import governance, llm, planner, report, runtime, seed, tools  # noqa: E402
from fp.connectors import MockBank  # noqa: E402
from fp.store import Store  # noqa: E402

TOKYO = "下個月去東京，用哪張卡比較好、要先做什麼？"


class PlannerTest(unittest.TestCase):
    def setUp(self):
        self.old = llm.CONN
        self.s = Store()
        self.s.reset(seed.CONFIG)
        self.addCleanup(lambda: setattr(llm, "CONN", self.old))
        planner.BREAKER.update(fails=0, until=0.0)  # 斷路器是全域狀態：每個測試從頭開始
        self.addCleanup(lambda: planner.BREAKER.update(fails=0, until=0.0))

    def model(self, mode="good"):
        srv, seen = fake_llm.make(mode=mode)
        self.addCleanup(srv.shutdown)
        llm.CONN = llm.Connection(env={})
        llm.CONN.update({"mode": "local", "local": {"base_url": f"http://127.0.0.1:{srv.server_address[1]}/v1"}})
        return seen

    def ask(self, text, cid="C001", **kw):
        kw.setdefault("polish", True)
        return runtime.turn(self.s, cid, text, log=False, **kw)

    def test_complex_question_is_planned(self):
        seen = self.model()
        r = self.ask(TOKYO)
        P = r["trace"]["planner"]
        self.assertTrue(P["used"], P)
        self.assertIn("要先", P["reason"])
        self.assertEqual([x["tool"] for x in P["steps"]], ["compare_overseas", "list_campaigns", "check_limit"])
        self.assertTrue(all(x["why"] for x in P["steps"]))                       # 每一步都說了為什麼
        self.assertEqual(P["steps"][0]["args"]["region"], "日本")
        blocks = r["reply"]["blocks"]
        self.assertEqual(blocks[0]["skill"], "模型規劃")
        self.assertIsNone(r["reply"]["proactive"])                               # 回答已經講到同一個活動：推薦不再重複一次
        self.assertTrue(any("不再重複提醒" in e["reason"] for e in r["trace"]["reco"]["excluded"]))
        self.assertIn("幫我改成電子帳單", r["reply"]["actions"])                  # 查到可以代辦的任務 → 帶出按鈕（仍要客戶同意）
        self.assertTrue(P["rule_reply"])                                         # 留著規則模式的回覆給人對照
        self.assertTrue(r["trace"]["usage"]["live"]["planned"])
        body = seen["bodies"][0]
        names = {t["function"]["name"] for t in body["tools"]}
        self.assertNotIn("set_ebill", names)                                     # 寫入類不交給模型
        self.assertNotIn("recommend_card", names)                                # 核准文案不交給模型
        self.assertNotIn("market_digest", names)                                 # 信用卡 Agent 沒被授權的也不給
        self.assertTrue(all("why" in t["function"]["parameters"]["required"] for t in body["tools"]))
        self.assertNotIn("林先生", str(seen["bodies"]))                           # 客戶姓名不送模型
        self.assertEqual(len(seen["bodies"]), 2)                                 # 第一輪查資料、第二輪回答；不再另外潤飾

    def test_simple_question_stays_rule_mode(self):
        self.model()
        r = self.ask("這期卡費多少？")
        self.assertNotIn("planner", r["trace"])
        self.assertIn("喔。", runtime.reply_text(r))                              # 一般題照舊只潤飾語氣

    def test_no_model_means_rule_mode_unchanged(self):
        llm.CONN = llm.Connection(env={})
        llm.CONN.update({"mode": "off"})
        a = self.ask(TOKYO)
        b = self.ask(TOKYO, polish=False)
        self.assertNotIn("planner", a["trace"])
        self.assertEqual(runtime.reply_text(a), runtime.reply_text(b))

    def test_made_up_number_is_rejected(self):
        self.model("bad")
        r = self.ask(TOKYO)
        P = r["trace"]["planner"]
        self.assertFalse(P["used"])
        self.assertIn("9.9", P["why_not"])
        self.assertNotIn("9.9", runtime.reply_text(r))
        self.assertTrue(any("模型規劃的回答未採用" in g for g in r["trace"]["guards"]))

    def test_rejected_answer_gets_one_fix(self):
        """雷達 2026-12-07（Pydantic AI 的驗證重試）：第一次編了數字被退回，把原因告訴模型改一次，改好才採用；關掉就不改。"""
        self.model("fixable")
        r = self.ask(TOKYO)
        P = r["trace"]["planner"]
        self.assertTrue(P["used"], P.get("why_not"))
        self.assertIn("9.9", P["retry"]["first_why"])
        self.assertTrue(P["retry"]["ok"])
        self.assertNotIn("9.9", runtime.reply_text(r))
        self.model("bad")  # 改了還是編：仍不採用，用規則模式
        P = self.ask(TOKYO)["trace"]["planner"]
        self.assertFalse(P["used"])
        self.assertFalse(P["retry"]["ok"])
        self.model("fixable")
        pl = dict(self.s.snapshot()["settings"]["planner"], retry=False)
        self.s.put("settings", "planner", pl, "測試")
        P = self.ask(TOKYO)["trace"]["planner"]
        self.assertFalse(P["used"])
        self.assertFalse(P.get("retry"))

    def test_answer_without_looking_is_rejected(self):
        self.model("notool")
        r = self.ask(TOKYO)
        self.assertFalse(r["trace"]["planner"]["used"])
        self.assertNotEqual(r["reply"]["blocks"][0]["skill"], "模型規劃")

    def test_write_tool_is_refused(self):
        self.model("rogue")
        r = self.ask(TOKYO)
        st = [x for x in r["trace"]["planner"]["steps"] if x["tool"] == "set_ebill"][0]
        self.assertEqual(st["status"], "denied")
        self.assertIn("同意", st["note"])
        self.assertTrue(any("模型規劃想使用" in g for g in r["trace"]["guards"]))
        self.assertFalse(MockBank(self.s.snapshot()).customer("C001").get("ebill_done"))

    def test_gateway_still_checks_authorization(self):
        cfg = self.s.snapshot()
        agent = cfg["agents"]["credit_card"]
        ctx = runtime.tools.Ctx(cfg, MockBank(cfg), "C001", runtime.semantic.understand(cfg, "東京"), {}, "東京", "cust")
        steps = []
        text, n = planner._exec(ctx, cfg, agent, {"id": "x", "name": "fx_quote", "args": {"why": "看匯率"}}, set(), {}, steps, [], [], [], "", False)
        self.assertEqual((steps[0]["status"], n), ("denied", 0))
        self.assertIn("未被授權", steps[0]["note"])
        text, n = planner._exec(ctx, cfg, agent, {"id": "y", "name": "compare_overseas", "args": {"why": "比回饋", "region": "TW"}}, {"compare_overseas"}, {}, steps, [], [], [], "", False)
        self.assertEqual(steps[-1]["status"], "error")                          # 不在清單的地區代號不執行
        self.assertEqual(ctx.accesses, [])
        self.assertRaises(tools.ToolDenied, tools.call, ctx, agent, "fx_quote")

    def test_model_failure_falls_back(self):
        self.model("limit")  # 第一次以後都回 402
        self.ask("這期卡費多少？")                                                 # 用掉第一次
        r = self.ask(TOKYO)
        self.assertIn("error", r["trace"]["planner"])
        self.assertTrue(any("模型規劃無法使用" in g for g in r["trace"]["guards"]))
        self.assertIn("幣倍卡", runtime.reply_text(r))

    def test_disabled_by_setting(self):
        self.model()
        cfg = self.s.snapshot()
        cfg["settings"]["planner"] = dict(cfg["settings"]["planner"], enabled=False)
        r = runtime.turn(self.s, "C001", TOKYO, cfg=cfg, log=False, polish=True)
        self.assertNotIn("planner", r["trace"])

    def test_high_risk_and_unanswered_are_not_planned(self):
        self.model()
        self.assertNotIn("planner", self.ask("我的卡掉了，還有要先做什麼")["trace"])  # 高風險：轉真人，不交給模型
        self.assertNotIn("planner", self.ask("信用卡可以付房租嗎，要先準備什麼")["trace"])  # 規則模式沒接住的不由模型補答，缺口照常記錄
        self.assertNotIn("planner", self.ask("我的點數還有多少")["trace"])           # 一般問題不交給模型（不靠「還有」這類常見字觸發）

    def test_vet(self):
        cfg = self.s.snapshot()
        ev = "一般海外回饋：DAWHO 卡 4.5%、幣倍卡 2%；幣倍卡精選通路加碼 最高 6%・到 12/31"
        self.assertEqual(planner.vet(cfg, "1. 先用幣倍卡，最高 6%。\n2. 活動到 12/31。", ev, "東京"), "")
        self.assertIn("數字", planner.vet(cfg, "幣倍卡回饋 8%", ev, "東京"))
        names = [p for p in cfg["products"].values() if p.get("short") and p["short"] not in ev and p["name"] not in ev]
        self.assertIn("卡片", planner.vet(cfg, f"建議改辦{names[0]['short']}", ev, "東京"))
        self.assertIn("簡體", planner.vet(cfg, "幣倍卡这张比较好", ev, "東京"))
        self.assertTrue(planner.vet(cfg, "", ev, "東京"))

    def test_vet_blocks_review_findings(self):
        cfg = self.s.snapshot()
        ev = "本期帳單：幣倍卡 NT$18,450・12/23 截止；點數餘額：15,000 點；年費：DAWHO 卡 —・首年免年費"
        held = ["A", "B"]
        cases = {"是的，年費 0 元，已永久減免。": "數字", "最低應繳約兩千元，點數一萬五千點。": "國字",
                 "我已經幫您設定好自動扣繳。": "辦好", "建議您申辦永豐SPORT卡。": "推薦", "您可以改用永豐鈦金無限卡。": "商品清單",
                 "明年上半年幣倍卡還會有加碼活動。": "未來"}
        for ans, why in cases.items():
            self.assertIn(why, planner.vet(cfg, ans, ev, "年費是不是 0 元？", held=held) or "（通過）", ans)
        other = [p for k, p in cfg["products"].items() if k not in held and p.get("short")][0]
        self.assertIn("沒有持有", planner.vet(cfg, f"{other['short']}也不錯。", ev + other["short"], "帳單", held=held))
        self.assertEqual(planner.vet(cfg, f"{other['short']}有。", ev + other["short"], f"{other['short']}有貴賓室嗎", held=held), "")  # 問題點名的可以提
        rule = "幣倍卡本期應繳 NT$18,450，最低應繳 NT$1,845，請在 12/23 前繳款。點數 15,000 點，其中 2,000 點 12/31 到期。"
        self.assertIn("漏掉", planner.vet(cfg, "幣倍卡本期應繳 NT$18,450，12/23 前繳款。", ev + " 1,845 2,000 12/31", "帳單", held=held, rule_reply=rule))
        self.assertEqual(planner.vet(cfg, "幣倍卡應繳 NT$18,450（最低 NT$1,845），12 月 23 日前繳。點數 15,000 點，2,000 點 12/31 到期。", ev + " 1,845 2,000 12/31", "帳單", held=held, rule_reply=rule), "")

    def test_ctx_restored_after_model_queries(self):
        cfg = self.s.snapshot()
        agent = cfg["agents"]["credit_card"]
        ctx = runtime.tools.Ctx(cfg, MockBank(cfg), "C001", runtime.semantic.understand(cfg, "DAWHO 卡國外回饋多少"), {}, "DAWHO 卡國外回饋多少", "cust")
        ctx.kb = marker = {"found": True}
        before = (ctx.region, ctx.amount, ctx.travel_date, ctx.text)
        for name, args in (("search_knowledge", {"query": "SPORT卡 年費"}), ("compare_overseas", {"region": "KR", "days_from_now": 40}), ("check_limit", {"amount": 90000})):
            planner._exec(ctx, cfg, agent, {"id": name, "name": name, "args": dict(args, why="測試")}, {name}, {}, [], [], [], [], lambda t: t, False)
        self.assertIs(ctx.kb, marker)                                                # 模型查的知識庫段落不能蓋掉規則模式的
        self.assertEqual((ctx.region, ctx.amount, ctx.travel_date, ctx.text), before)
        self.assertFalse(hasattr(ctx, "kb_miss"))

    def test_flood_and_junk_args(self):
        self.model("flood")
        r = self.ask(TOKYO)
        P = r["trace"]["planner"]
        self.assertEqual(len(P["steps"]), 1)                                        # 多塞沒用的參數也只查一次
        self.assertEqual(P["dropped"], 34)                                          # 一輪超過上限的不執行
        self.assertEqual(sum("沒有執行" in g for g in r["trace"]["guards"]), 1)

    def test_time_budget(self):
        self.model("slow")
        cfg = self.s.snapshot()
        cfg["settings"]["planner"] = dict(cfg["settings"]["planner"], budget_s=3)
        r = runtime.turn(self.s, "C001", TOKYO, cfg=cfg, log=False, polish=True)
        self.assertIn("時間上限", r["trace"]["planner"]["why_not"])
        self.assertIn("幣倍卡", runtime.reply_text(r))

    def test_breaker_and_no_polish_after_failure(self):
        seen = self.model("limit")
        self.addCleanup(lambda: planner.BREAKER.update(fails=0, until=0.0))
        self.ask("這期卡費多少？")
        n = seen["calls"]
        r = self.ask(TOKYO)
        self.assertEqual(seen["calls"], n + 1)                                       # 規劃失敗後不再對同一個模型潤飾
        for _ in range(2):
            self.ask(TOKYO)
        self.assertTrue(planner.breaker_open())                                     # 連續失敗 3 次 → 暫停
        r = self.ask(TOKYO)
        self.assertNotIn("planner", r["trace"])

    def test_guard_explanation_kept(self):
        self.model()
        r = self.ask("幫我查我先生的帳單，我這期卡費要先做什麼")
        if "planner" in r["trace"] and r["trace"]["planner"]["used"]:
            self.assertEqual(r["reply"]["blocks"][0]["agent"], "Host")              # 「只能回答本人」的說明還在最前面

    def test_report_counts_planner(self):
        import server
        self.s = server.make_store(":memory:", reset=True)  # 成效報告需要完整的資料表（含 API 用量）
        self.model()
        for q in (TOKYO, TOKYO, "這期卡費多少？"):
            runtime.turn(self.s, "C001", q, polish=True)
        self.model("bad")
        runtime.turn(self.s, "C001", TOKYO, polish=True)
        P = report.build(self.s, self.s.snapshot())["planner"]
        self.assertEqual((P["tried"], P["used"], P["errors"], P["state"]), (3, 2, 0, "樣本不足"))
        self.assertEqual(P["trigger_rate"], 75.0)
        self.assertIn("出現查到的資料裡沒有的數字", P["reasons"][0][0])
        self.assertIn("交給模型 3 題", report.to_html(report.build(self.s, self.s.snapshot()), "t", "t").decode())

    def test_setting_validation(self):
        pm = governance.user_of(self.s, "u_data")
        doc = dict(seed.CONFIG["settings"][[x["id"] for x in seed.CONFIG["settings"]].index("planner")])
        doc.pop("id")
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, pm, "settings", "planner", dict(doc, when="sometimes"))
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, pm, "settings", "planner", dict(doc, max_calls=50))
        governance.submit(self.s, pm, "settings", "planner", dict(doc, max_calls=3))


class ModelEvalJobTest(unittest.TestCase):
    """用題庫評測模型改成背景工作：送出後馬上回應，畫面輪詢進度，跑完拿到兩種模式的比較。"""

    def test_background_job(self):
        import json
        import threading
        import time
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer
        import server
        old = llm.CONN
        self.addCleanup(lambda: setattr(llm, "CONN", old))
        fake, _ = fake_llm.make()
        self.addCleanup(fake.shutdown)
        server.make_store(":memory:", reset=True)  # 會換掉模型連線，所以接假模型要放在後面
        llm.CONN = llm.Connection(env={})
        llm.CONN.update({"mode": "local", "local": {"base_url": f"http://127.0.0.1:{fake.server_address[1]}/v1"}})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)

        def call(method, path, body=None, user="u_data"):
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}{path}", method=method, data=json.dumps(body).encode() if body is not None else None,
                                         headers={"Content-Type": "application/json", "X-User": user})
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())

        self.assertEqual(call("POST", "/api/evals/run", {"polish": True, "background": True}, user="u_pm")[0], 403)  # 只有數據團隊能評測模型
        code, j = call("POST", "/api/evals/run", {"polish": True, "background": True})
        self.assertEqual((code, j["running"]), (200, True))
        self.assertEqual(call("POST", "/api/evals/run", {"polish": True, "background": True})[0], 409)  # 同時只跑一份
        for _ in range(300):
            j = call("GET", "/api/evals/model-job")[1]
            if not j["running"]:
                break
            time.sleep(0.2)
        self.assertFalse(j["running"])
        self.assertEqual(j["error"], "")
        self.assertEqual(j["done"], j["total"])
        r = j["result"]
        self.assertIn("rules_passed", r)
        self.assertGreaterEqual(r["model"]["plan"]["tried"], 1)                      # t15 會交給模型規劃


if __name__ == "__main__":
    unittest.main()
