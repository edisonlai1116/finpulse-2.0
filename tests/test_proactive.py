"""主動式 Agent：事件 → 規則 → 治理檢查 → 送出或擋下（都有原因）→ 客戶點開帶著脈絡進對話。"""
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402
from fp import governance, proactive, runtime  # noqa: E402


def first(res, status=None):
    return next(r for r in res["results"] if status is None or r["status"] == status)


class ProactiveTest(unittest.TestCase):
    def setUp(self):
        self.s = server.make_store(":memory:", reset=True)

    def fire(self, cid, kind, hour=10):
        cfg = self.s.snapshot()
        return proactive.fire(self.s, cfg, cid, proactive.sample_event(cfg, cid, kind, hour))

    def test_travel_booking_nudges_unfinished_campaign_and_opens_into_chat(self):
        r = first(self.fire("C001", "travel_booking"))
        self.assertEqual(r["status"], "已送出")
        self.assertIn("長榮航空", r["text"])
        self.assertIn("幣倍卡精選通路加碼", r["text"])
        self.assertTrue(all(c["ok"] for c in r["checks"]))
        box = proactive.inbox(self.s, "C001")
        self.assertEqual((len(box), box[0]["status"]), (1, "已送出"))
        self.assertIsNone(proactive.open_(self.s, box[0]["id"], "C002"))  # 別人的提醒打不開
        o = proactive.open_(self.s, box[0]["id"], "C001")
        self.assertEqual(o["status"], "已點開")
        t = runtime.reply_text(runtime.turn(self.s, "C001", o["ask"], channel="cust"))
        self.assertIn("精選通路加碼", t)

    def test_governance_reasons(self):
        self.assertEqual(first(self.fire("C001", "travel_booking", hour=23))["reason"].split("：")[0], "夜間不推")
        self.assertEqual(first(self.fire("C001", "travel_booking"))["status"], "已送出")
        self.assertEqual(first(self.fire("C001", "travel_booking"))["reason"].split("：")[0], "同一件事不重複")
        self.assertEqual(first(self.fire("C001", "suspicious_txn"))["reason"].split("：")[0], "風險等級")
        first(self.fire("C001", "bill_issued"))
        first(self.fire("C001", "limit_high"))
        self.assertEqual(proactive.stats(self.s, self.s.snapshot())["sent"], 3)
        c = dict(self.s.snapshot()["mock_customers"]["C001"])
        self.s.put("mock_customers", "C001", dict(c, points={"balance": 9000, "expiring": 3000}), "test")
        self.assertEqual(first(self.fire("C001", "points_expiring"))["reason"].split("：")[0], "每週上限")

    def test_consent_blocks_marketing_but_not_service_notices(self):
        c = dict(self.s.snapshot()["mock_customers"]["C001"], consent=False)
        self.s.put("mock_customers", "C001", c, "test")
        self.assertEqual(first(self.fire("C001", "travel_booking"))["reason"].split("：")[0], "行銷同意")
        self.assertEqual(first(self.fire("C001", "limit_high"))["status"], "已送出")  # 額度通知屬服務通知

    def test_high_asset_is_not_offered_installments(self):
        self.assertEqual(first(self.fire("C003", "bill_issued"))["status"], "不適用")

    def test_more_business_events(self):
        """活動快結束、權益還沒用、繳款前 3 天：符合的客戶送出，不符合的照實說原因；點開代問的那句答得出來。"""
        r = first(self.fire("C001", "campaign_ending"))
        self.assertEqual(r["status"], "已送出")
        self.assertIn("幣倍卡精選通路加碼", r["text"])
        self.assertIn("12/31", r["text"])
        t = runtime.reply_text(runtime.turn(self.s, "C001", r["ask"], channel="cust"))
        self.assertIn("電子或行動帳單", t)
        r = first(self.fire("C001", "benefit_unused"))
        self.assertEqual(r["status"], "已送出")
        self.assertIn("還有 4 次", r["text"])
        r = first(self.fire("C001", "due_soon"))
        self.assertEqual(r["status"], "已送出")
        self.assertIn("還沒收到您的繳款", r["text"])
        self.assertIn("12/23", r["text"])
        self.assertEqual(first(self.fire("C002", "due_soon"))["status"], "不適用")  # 已設自動扣繳：不打擾
        self.assertEqual(first(self.fire("C003", "due_soon"))["status"], "不適用")  # 已繳清
        self.assertEqual(first(self.fire("C002", "benefit_unused"))["status"], "不適用")  # 沒有貴賓室權益
        self.assertEqual(first(self.fire("C003", "campaign_ending"))["status"], "不適用")  # 沒有適用的活動

    def test_due_soon_is_service_notice_and_partial_payment(self):
        c = dict(self.s.snapshot()["mock_customers"]["C001"], consent=False)
        c["bill"] = dict(c["bill"], paid=8000)
        self.s.put("mock_customers", "C001", c, "test")
        r = first(self.fire("C001", "due_soon"))
        self.assertEqual(r["status"], "已送出")  # 繳款提醒是服務通知，不看行銷同意
        self.assertIn("已入帳 NT$8,000，還沒繳清", r["text"])
        self.assertEqual(first(self.fire("C001", "campaign_ending"))["reason"].split("：")[0], "行銷同意")

    def test_same_campaign_not_repeated_across_rules(self):
        self.assertEqual(first(self.fire("C001", "travel_booking"))["status"], "已送出")
        self.assertEqual(first(self.fire("C001", "campaign_ending"))["reason"].split("：")[0], "同一件事不重複")

    def test_paused_card_campaign_not_nudged(self):
        c = dict(self.s.snapshot()["mock_customers"]["C001"], frozen=["B"])
        self.s.put("mock_customers", "C001", c, "test")
        self.assertEqual(first(self.fire("C001", "campaign_ending"))["status"], "不適用")
        self.assertEqual(first(self.fire("C001", "benefit_unused"))["status"], "不適用")

    def test_rules_are_validated_config(self):
        user = governance.user_of(self.s, "u_pm")
        bad = dict(self.s.snapshot()["nudges"]["N4"], id="N9", event="lottery")
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, user, "nudges", "N9", bad)
        bad = dict(self.s.snapshot()["nudges"]["N4"], id="N9", when="e.points >= ")
        with self.assertRaises(governance.Invalid):
            governance.submit(self.s, user, "nudges", "N9", bad)
        ok = governance.submit(self.s, user, "nudges", "N9", dict(self.s.snapshot()["nudges"]["N4"], id="N9", name="測試"))
        self.assertEqual(ok["status"], "待覆核")  # 中風險：要主管核准


class ProactiveApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        server.make_store(":memory:", reset=True)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        from fp import ratelimit
        ratelimit.reset()  # 這裡測的是代辦流程，不是限流：每題從滿的桶子開始（限流在 test_capacity）

    def call(self, method, path, body=None, user="u_pm"):
        req = urllib.request.Request(self.base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json", "X-User": user, "X-FP-Request": "1"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_flow_and_front_only_access(self):
        self.call("POST", "/api/nudge-reset", {"customer": "C001"})
        code, r = self.call("POST", "/api/nudge-sim", {"customer": "C001", "event": "travel_booking"})
        self.assertEqual((code, first(r)["status"]), (200, "已送出"))
        code, box = self.call("GET", "/api/nudges?customer=C001", user="u_test")  # 試用同仁：看得到通知、點得開
        self.assertEqual(code, 200)
        nid = box["items"][0]["id"]
        code, o = self.call("POST", f"/api/nudges/{nid}/open", {"customer": "C001"}, user="u_test")
        self.assertEqual((code, o["nudge"]["status"]), (200, "已點開"))
        self.assertEqual(self.call("POST", "/api/nudge-sim", {"customer": "C001", "event": "travel_booking"}, user="u_test")[0], 403)
        self.assertEqual(self.call("GET", "/api/nudge-stats", user="u_test")[0], 403)
        self.assertEqual(self.call("GET", "/api/nudge-stats")[1]["opened"], 1)
        self.assertEqual(self.call("POST", "/api/nudge-sim", {"customer": "S0000001", "event": "travel_booking"})[0], 400)
        code, c = self.call("POST", "/api/chat", {"customer": "C001", "text": "日本加碼要登錄嗎？", "channel": "cust", "nudge": nid}, user="u_test")
        self.assertNotEqual((c["reply"]["proactive"] or {}).get("offer_id"), "O1")  # 提醒推過的不在回覆後再推一次
        live = self.call("GET", "/api/live")[1]["kpi"]
        self.assertEqual((live["nudge_sent"], live["nudge_open"]), (1, 1))

    def test_act_needs_consent_and_leaves_a_record(self):
        code, t = self.call("POST", "/api/chat", {"customer": "C001", "text": "日本加碼要登錄嗎？", "channel": "cust"})
        self.assertIn("幫我改成電子帳單", t["reply"]["actions"])
        self.assertIn("✗ 電子或行動帳單", t["reply"]["blocks"][1]["text"])
        act = {"customer": "C001", "action": "幫我改成電子帳單", "conv_id": t["conv_id"]}
        self.assertEqual(self.call("POST", "/api/act", {"customer": "C001", "action": "幫我改成電子帳單"}, user="u_test")[0], 400)  # 沒有對話編號不發代碼
        code, p = self.call("POST", "/api/act", act, user="u_test")
        self.assertEqual(code, 200)
        self.assertIn("幣倍卡", p["confirm"])  # 只回確認文字與同意代碼，還沒執行
        self.assertTrue(len(p["token"]) >= 24)
        self.assertFalse(server.STORE.snapshot()["mock_customers"]["C001"]["ebill"])
        self.assertFalse(server.STORE.q("SELECT 1 FROM consent_asks WHERE hash=?", (p["token"],)))  # 只存雜湊
        # 審查 R3：沒有代碼、偽造代碼、別人的代碼、換客戶，都不能辦
        self.assertEqual(self.call("POST", "/api/act", dict(act, confirm=True), user="u_test")[0], 400)
        self.assertEqual(self.call("POST", "/api/act", dict(act, confirm=True, token="x" * 32), user="u_test")[0], 400)
        self.assertEqual(self.call("POST", "/api/act", dict(act, confirm=True, token=p["token"]))[0], 400)  # 顯示確認的不是同一位
        self.assertEqual(self.call("POST", "/api/act", dict(act, confirm=True, token=p["token"], customer="C002"), user="u_test")[0], 400)
        self.assertFalse(server.STORE.snapshot()["mock_customers"]["C001"]["ebill"])
        self.assertTrue(server.STORE.q("SELECT 1 FROM audit WHERE action='代辦同意驗證失敗'"))
        code, r = self.call("POST", "/api/act", dict(act, confirm=True, token=p["token"]), user="u_test")
        self.assertEqual(code, 200)
        self.assertIn("已經改成電子帳單", r["done"])
        self.assertTrue(server.STORE.snapshot()["mock_customers"]["C001"]["ebill"])
        self.assertEqual(self.call("POST", "/api/act", dict(act, confirm=True, token=p["token"]), user="u_test")[0], 400)  # 只能用一次
        rec = server.STORE.q("SELECT * FROM consents WHERE customer_id='C001'")
        self.assertEqual((len(rec), rec[0]["result"], rec[0]["conv_id"]), (1, "完成", t["conv_id"]))
        self.assertTrue(rec[0]["asked_at"] and rec[0]["ask_id"])  # 顯示確認與按同意兩個時間都留
        self.assertIn("幣倍卡", rec[0]["shown"])
        self.assertTrue(server.STORE.q("SELECT 1 FROM audit WHERE action='代客戶辦理'"))
        code, t2 = self.call("POST", "/api/chat", {"customer": "C001", "text": "日本加碼要登錄嗎？", "channel": "cust"})
        self.assertIn("✓ 電子或行動帳單", t2["reply"]["blocks"][1]["text"])
        self.assertNotIn("幫我改成電子帳單", t2["reply"]["actions"])
        self.assertEqual(self.call("POST", "/api/act", {"customer": "C001", "action": "幫我改成電子帳單", "conv_id": t2["conv_id"]})[0], 400)  # 已經改過：回覆不再提出這個動作
        self.assertEqual(self.call("POST", "/api/act", {"customer": "S0000001", "action": "幫我改成電子帳單", "conv_id": t["conv_id"]})[0], 400)
        self.assertEqual(self.call("POST", "/api/act", {"customer": "C002", "action": "幫我轉帳", "confirm": True})[0], 400)

    def test_act_token_expires(self):
        from fp import actions
        c = dict(server.STORE.snapshot()["mock_customers"]["C001"], ebill=False)
        server.STORE.put("mock_customers", "C001", c, "測試", note="還原")
        code, t = self.call("POST", "/api/chat", {"customer": "C001", "text": "日本加碼要登錄嗎？", "channel": "cust"})
        p = self.call("POST", "/api/act", {"customer": "C001", "action": "幫我改成電子帳單", "conv_id": t["conv_id"]})[1]
        server.STORE.x("UPDATE consent_asks SET exp=0 WHERE hash=?", (actions._h(p["token"]),))
        code, r = self.call("POST", "/api/act", {"customer": "C001", "action": "幫我改成電子帳單", "conv_id": t["conv_id"], "confirm": True, "token": p["token"]})
        self.assertEqual(code, 400)
        self.assertIn("重新", r["error"])
        self.assertEqual(self.call("POST", "/api/act", {"customer": "C001", "action": "幫我改成電子帳單", "conv_id": t["conv_id"], "channel": "web"})[0], 400)  # 通路不符

    def test_dispute_offers_freeze_with_consent_then_restore(self):
        """審查 S7：盜刷先給「先暫停這張卡」（要同意、留紀錄、可恢復），再轉專員；暫停後不再給暫停按鈕。"""
        snap = lambda: server.STORE.snapshot()["mock_customers"]["C003"].get("frozen") or []  # noqa: E731
        code, t = self.call("POST", "/api/chat", {"customer": "C003", "text": "這筆不是我刷的", "channel": "cust"})
        self.assertEqual(t["reply"]["actions"], ["先暫停這張卡", "轉接專員"])
        self.assertEqual(self.call("POST", "/api/act", {"customer": "C003", "action": "先暫停這張卡", "conv_id": t["conv_id"], "confirm": True})[0], 400)
        self.assertEqual(snap(), [])
        p = self.call("POST", "/api/act", {"customer": "C003", "action": "先暫停這張卡", "conv_id": t["conv_id"]})[1]
        self.assertIn("暫停DAWHO 卡", p["confirm"])
        code, r = self.call("POST", "/api/act", {"customer": "C003", "action": "先暫停這張卡", "conv_id": t["conv_id"], "confirm": True, "token": p["token"]})
        self.assertEqual((code, snap()), (200, ["A"]))
        self.assertIn("轉接專員", r["done"])
        self.assertTrue(self.call("GET", "/api/customer/C003")[1]["cards"][0]["frozen"])
        code, t2 = self.call("POST", "/api/chat", {"customer": "C003", "text": "這筆不是我刷的", "channel": "cust"})
        self.assertEqual(t2["reply"]["actions"], ["轉接專員"])
        self.assertIn("已經暫停", " ".join(b["text"] for b in t2["reply"]["blocks"]))
        code, t3 = self.call("POST", "/api/chat", {"customer": "C003", "text": "卡片找到了，恢復這張卡", "channel": "cust"})
        self.assertIn("恢復這張卡", t3["reply"]["actions"])
        p = self.call("POST", "/api/act", {"customer": "C003", "action": "恢復這張卡", "conv_id": t3["conv_id"]})[1]
        self.assertTrue(p["verification"]["required"])  # 恢復會讓卡重新可以刷：還要交易驗證
        self.assertEqual(self.call("POST", "/api/act", {"customer": "C003", "action": "恢復這張卡", "conv_id": t3["conv_id"], "confirm": True, "token": p["token"]})[0], 403)
        su = self.call("POST", "/api/act/stepup-demo", {"customer": "C003", "txn_digest": p["verification"]["txn_digest"]})[1]["step_up"]
        self.assertEqual(self.call("POST", "/api/act", {"customer": "C003", "action": "恢復這張卡", "conv_id": t3["conv_id"], "confirm": True, "token": p["token"], "step_up": su})[0], 200)
        self.assertEqual(snap(), [])
        rec = [r["action"] for r in server.STORE.q("SELECT action FROM consents WHERE customer_id='C003' ORDER BY id")]
        self.assertEqual(rec[-2:], ["先暫停這張卡", "恢復這張卡"])

    def test_freeze_targets_the_named_card_and_restore_needs_clear_intent(self):
        """獨立審查：持多張卡要暫停點名的那張、沒點名先問；「又掉了／不要恢復／還沒找到」不能當成要恢復；模擬母體客戶不出按鈕。"""
        from fp import tools
        code, t = self.call("POST", "/api/chat", {"customer": "C001", "text": "我的幣倍卡掉了", "channel": "cust"})
        self.assertIn("先暫停這張卡", t["reply"]["actions"])
        p = self.call("POST", "/api/act", {"customer": "C001", "action": "先暫停這張卡", "conv_id": t["conv_id"]})[1]
        self.assertIn("暫停幣倍卡", p["confirm"])
        self.assertEqual(self.call("POST", "/api/act", {"customer": "C001", "action": "先暫停這張卡", "conv_id": t["conv_id"], "confirm": True, "token": p["token"]})[0], 200)
        self.assertEqual(server.STORE.snapshot()["mock_customers"]["C001"]["frozen"], ["B"])
        code, t = self.call("POST", "/api/chat", {"customer": "C001", "text": "卡片掉了怎麼辦", "channel": "cust"})
        self.assertNotIn("先暫停這張卡", t["reply"]["actions"])
        self.assertIn("哪一張", " ".join(b["text"] for b in t["reply"]["blocks"]))
        code, t = self.call("POST", "/api/chat", {"customer": "C001", "text": "海外刷哪張卡比較好", "channel": "cust"})
        whole = " ".join(b["text"] for b in t["reply"]["blocks"])
        self.assertNotIn("幣倍卡較划算", whole)  # 暫停中的卡不推（ROADMAP 00-0）
        self.assertIn("幣倍卡目前暫停交易中", whole)  # 回答提到暫停中的卡：講清楚現在刷不過
        for q in ("上次卡片找到了，但今天又掉了", "不要恢復這張卡，幫我暫停", "卡不見了，還沒找到了", "恢復這張卡，但我又發現一筆不是我刷的"):
            self.assertFalse(tools.wants_restore(q), q)
        self.assertTrue(tools.wants_restore("卡片找到了，可以恢復這張卡嗎"))
        self.assertTrue(tools.wants_restore("幫我解除暫停"))
        code, t = self.call("POST", "/api/chat", {"customer": "S0000123", "text": "這筆不是我刷的", "channel": "cust"})
        self.assertEqual(t["reply"]["actions"], ["轉接專員"])  # 不能代辦的客戶不出按鈕，不要按了同意才失敗
        c = dict(server.STORE.snapshot()["mock_customers"]["C001"], frozen=[])
        server.STORE.put("mock_customers", "C001", c, "測試", note="還原")

    def test_lost_card_follow_up_and_typed_yes(self):
        """獨立審查第三輪：持兩張卡說「卡片掉了」後只回卡名、「兩張都掉了」要接得上；打字「好」帶出確認卡，但仍要按同意才辦。"""
        snap = lambda: server.STORE.snapshot()["mock_customers"]["C001"].get("frozen") or []  # noqa: E731
        txt = lambda t: " ".join(b["text"] for b in t["reply"]["blocks"])  # noqa: E731
        code, t = self.call("POST", "/api/chat", {"customer": "C001", "text": "卡片掉了", "channel": "cust"})
        sid = t["session_id"]
        self.assertIn("哪一張", txt(t))
        code, t = self.call("POST", "/api/chat", {"customer": "C001", "text": "兩張都掉了", "channel": "cust", "session_id": sid})
        self.assertIn("先暫停全部卡片", t["reply"]["actions"])
        code, t = self.call("POST", "/api/chat", {"customer": "C001", "text": "好，先暫停", "channel": "cust", "session_id": sid})
        self.assertEqual(t["reply"].get("open_act"), "先暫停全部卡片")
        self.assertIn("請確認", txt(t))
        self.assertEqual(snap(), [])  # 打字「好」不會直接執行
        p = self.call("POST", "/api/act", {"customer": "C001", "action": "先暫停全部卡片", "conv_id": t["conv_id"]})[1]
        self.assertIn("幣倍卡", p["confirm"])
        self.assertIn("DAWHO", p["confirm"])
        code, r = self.call("POST", "/api/act", {"customer": "C001", "action": "先暫停全部卡片", "conv_id": t["conv_id"], "confirm": True, "token": p["token"]})
        self.assertEqual(code, 200)
        self.assertEqual(sorted(snap()), ["A", "B"])
        code, t = self.call("POST", "/api/chat", {"customer": "C001", "text": "兩張都找到了，幫我恢復", "channel": "cust"})
        self.assertIn("恢復全部卡片", t["reply"]["actions"])
        p = self.call("POST", "/api/act", {"customer": "C001", "action": "恢復全部卡片", "conv_id": t["conv_id"]})[1]
        su = self.call("POST", "/api/act/stepup-demo", {"customer": "C001", "txn_digest": p["verification"]["txn_digest"]})[1]["step_up"]
        self.assertEqual(self.call("POST", "/api/act", {"customer": "C001", "action": "恢復全部卡片", "conv_id": t["conv_id"], "confirm": True, "token": p["token"], "step_up": su})[0], 200)
        self.assertEqual(snap(), [])
        # 只回卡名接得上；回「等一下」不算同意；客戶沒回答哪一張就不再等
        code, t = self.call("POST", "/api/chat", {"customer": "C001", "text": "卡片掉了", "channel": "cust"})
        sid = t["session_id"]
        code, t = self.call("POST", "/api/chat", {"customer": "C001", "text": "DAWHO 那張", "channel": "cust", "session_id": sid})
        self.assertEqual((t["reply"]["actions"][0], t["reply"].get("action_card")), ("先暫停這張卡", "A"))
        code, t = self.call("POST", "/api/chat", {"customer": "C001", "text": "等一下再說", "channel": "cust", "session_id": sid})
        self.assertFalse(t["reply"].get("open_act"))
        self.assertEqual(snap(), [])
        # 獨立審查：按鈕辦好之後回「好的謝謝」不能再跳出確認；暫停全部後「找到一張了」要問哪一張，不能說「目前沒有暫停」
        code, t = self.call("POST", "/api/chat", {"customer": "C001", "text": "兩張都掉了", "channel": "cust"})
        sid, conv = t["session_id"], t["conv_id"]
        p = self.call("POST", "/api/act", {"customer": "C001", "action": "先暫停全部卡片", "conv_id": conv})[1]
        self.call("POST", "/api/act", {"customer": "C001", "action": "先暫停全部卡片", "conv_id": conv, "confirm": True, "token": p["token"]})
        for q in ("好的謝謝", "好"):
            code, t = self.call("POST", "/api/chat", {"customer": "C001", "text": q, "channel": "cust", "session_id": sid})
            self.assertFalse(t["reply"].get("open_act"), q)
        code, t = self.call("POST", "/api/chat", {"customer": "C001", "text": "我的卡找到一張了", "channel": "cust", "session_id": sid})
        self.assertIn("哪一張", txt(t))
        self.assertNotIn("沒有暫停", txt(t))
        c = dict(server.STORE.snapshot()["mock_customers"]["C001"], frozen=[])
        server.STORE.put("mock_customers", "C001", c, "測試", note="還原")
        # 提出太久（超過 30 分鐘）的代辦不承接打字同意
        from fp import runtime
        sess = {}
        runtime.turn(server.STORE, "C003", "我的卡掉了", session=sess, log=False)
        sess["pending_act"]["ts"] -= 4000
        self.assertFalse(runtime.turn(server.STORE, "C003", "好", session=sess, log=False)["reply"].get("open_act"))
        sess = {}
        runtime.turn(server.STORE, "C003", "我的卡掉了", session=sess, log=False, typed_consent=False)
        self.assertFalse(runtime.turn(server.STORE, "C003", "好", session=sess, log=False, typed_consent=False)["reply"].get("open_act"))  # 對外 API 不走打字同意


if __name__ == "__main__":
    unittest.main()


class MuteTest(unittest.TestCase):
    """客戶說「不要再提醒這類事」：按同意後跨對話記住，主動提醒的治理檢查擋下這一類；說恢復就恢復。"""

    def setUp(self):
        self.s = server.make_store(":memory:", reset=True)
        self.u = {"id": "u_demo"}

    def fire(self, cid, kind):
        cfg = self.s.snapshot()
        return first(proactive.fire(self.s, cfg, cid, proactive.sample_event(cfg, cid, kind)))

    def say(self, cid, q, sid):
        r = runtime.turn(self.s, cid, q, channel="cust", session_id=sid)
        return r, runtime.reply_text(r)

    def agree(self, cid, r, name):
        from fp import actions
        a = actions.ask(self.s, self.s.snapshot(), self.u, cid, name, conv_id=r["conv_id"])
        return a, actions.perform(self.s, self.s.snapshot(), self.u, cid, name, conv_id=r["conv_id"], token=a["token"])

    def test_mute_last_nudge_topic_then_blocked_then_restore(self):
        self.assertEqual(self.fire("C001", "travel_booking")["status"], "已送出")
        r, t = self.say("C001", "不要再提醒這類事", "m1")
        self.assertIn("活動與加碼", t)
        self.assertEqual(r["reply"]["actions"], ["不要再提醒這類事"])
        self.assertEqual(proactive.muted(self.s, "C001"), {})  # 還沒按同意：什麼都沒記
        a, d = self.agree("C001", r, "不要再提醒這類事")
        self.assertIn("活動與加碼", a["confirm"])
        self.assertIn("服務通知", a["confirm"])
        self.assertIn("不會再主動提醒", d["done"])
        self.assertEqual(list(proactive.muted(self.s, "C001")), ["campaign"])
        b = self.fire("C001", "campaign_ending")
        self.assertEqual((b["status"], b["reason"].split("：")[0]), ("被擋下", "客戶說過不要"))
        self.assertEqual(self.fire("C001", "due_soon")["status"], "已送出")  # 別類照常
        self.assertTrue(self.s.q("SELECT 1 FROM consents WHERE customer_id='C001' AND tool='mute_nudges'"))
        _, t = self.say("C001", "不要再提醒活動", "m2")  # 新的一段對話也記得
        self.assertIn("之前已經說過", t)
        r, t = self.say("C001", "不要繼續提醒我活動", "m2b")  # 「不要繼續」不是恢復
        self.assertNotIn("恢復這類提醒", r["reply"]["actions"])
        r, t = self.say("C001", "恢復提醒", "m3")
        self.assertEqual(r["reply"]["actions"], ["恢復這類提醒"])
        self.agree("C001", r, "恢復這類提醒")
        self.assertEqual(proactive.muted(self.s, "C001"), {})

    def test_service_notices_cannot_be_muted(self):
        self.assertEqual(self.fire("C001", "due_soon")["status"], "已送出")
        r, t = self.say("C001", "不要再提醒這類事", "s1")
        self.assertIn("服務通知", t)
        self.assertNotIn("不要再提醒這類事", r["reply"]["actions"])
        self.assertIn("設定自動扣繳", r["reply"]["actions"])
        _, t = self.say("C001", "不要再提醒我繳款", "s2")
        self.assertIn("服務通知", t)
        _, t = self.say("C001", "刷卡通知可以關嗎", "s3")
        self.assertIn("交易安全通知", t)
        r, _ = self.say("C001", "全部都不要提醒", "s4")
        self.agree("C001", r, "不要再提醒這類事")
        self.assertEqual(self.fire("C001", "limit_high")["status"], "已送出")  # 額度通知照常
        self.assertEqual(self.fire("C001", "bill_issued")["reason"].split("：")[0], "客戶說過不要")  # 分期建議是行銷

    def test_named_topic_all_and_ask(self):
        r, t = self.say("C002", "不要再提醒了", "a1")
        self.assertIn("想停掉哪一類", t)
        self.assertEqual(r["reply"]["actions"], [])
        r, t = self.say("C002", "點數的", "a1")  # 接著回答哪一類
        self.assertIn("點數", t)
        self.assertEqual(r["reply"]["actions"], ["不要再提醒這類事"])
        r, t = self.say("C002", "可以不要再推播活動嗎", "a2")
        self.assertIn("活動與加碼", t)
        r, t = self.say("C002", "全部都不要提醒", "a3")
        self.agree("C002", r, "不要再提醒這類事")
        self.assertEqual(set(proactive.muted(self.s, "C002")), set(proactive.TOPICS))
        _, t = self.say("C002", "恢復提醒", "a4")
        self.assertIn("活動與加碼", t)

    def test_other_needs_in_same_sentence_still_handled(self):
        r, t = self.say("C001", "這筆不是我刷的，以後不要再通知我活動", "b0")
        self.assertIn("暫停", t + " ".join(r["reply"]["actions"]))  # 盜刷止血照常
        _, t = self.say("C001", "不要再提醒繳款", "b1")
        self.assertNotIn("應繳", t)
        r, _ = self.say("C001", "我要停卡", "b2")
        self.assertNotIn("不要再提醒這類事", r["reply"]["actions"])
        r, _ = self.say("C001", "不要再傳紙本帳單給我", "b3")
        self.assertNotIn("不要再提醒這類事", r["reply"]["actions"])

    def test_cannot_agree_without_topic(self):
        from fp import actions
        r, _ = self.say("C001", "不要再提醒了", "c1")
        with self.assertRaises(actions.ActionError):
            actions.ask(self.s, self.s.snapshot(), self.u, "C001", "不要再提醒這類事", conv_id=r["conv_id"])
