"""對內標準介面（主線 8）：MCP 2026-07-28 無狀態版（/v1/mcp）與 A2A v1.0／v0.3（/v1/a2a、Agent 名片）。
重點是 IT 會問的：照規格驗標頭與版本、只開查詢類工具、寫入類不開、認證與客戶身分沿用 /v1、讀客戶資料留稽核、不外流內部欄位。"""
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
from fp import apigw, identity, interop, observe, ratelimit  # noqa: E402

V = "2026-07-28"


class InteropTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = server.make_store(":memory:", reset=True)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        app = dict(cls.s.snapshot()["api_clients"]["app_backend"], protocols=["mcp", "a2a"])  # 權杖用戶端也開放，測客戶身分規則
        cls.s.put("api_clients", "app_backend", app, "測試")
        cls.hub = apigw.issue(cls.s, cls.s.snapshot(), "ai_hub", "測試")
        cls.app = apigw.issue(cls.s, cls.s.snapshot(), "app_backend", "測試")
        cls.desk = apigw.issue(cls.s, cls.s.snapshot(), "cc_desk", "測試")

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        ratelimit.reset()
        apigw._hits.clear()
        interop.reset()

    def http(self, method, path, body=None, headers=None):
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        req = urllib.request.Request(self.base + path, method=method, data=json.dumps(body).encode() if body is not None else None, headers=h)
        try:
            with urllib.request.urlopen(req) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None), r.headers
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw), e.headers
            except ValueError:
                return e.code, raw.decode("utf-8", "replace"), e.headers

    def meta(self, cid="C001", version=V):
        m = {"io.modelcontextprotocol/protocolVersion": version, "io.modelcontextprotocol/clientInfo": {"name": "測試平台", "version": "1"},
             "io.modelcontextprotocol/clientCapabilities": {}}
        if cid:
            m[interop.CUST_META] = cid
        return m

    def mcp(self, method, params=None, key=None, name=None, headers=None, rid=1, meta=None):
        h = {"Authorization": "Bearer " + (key or self.hub), "MCP-Protocol-Version": V, "Mcp-Method": method, "Accept": "application/json, text/event-stream"}
        if name:
            h["Mcp-Name"] = name
        h.update(headers or {})
        body = {"jsonrpc": "2.0", "id": rid, "method": method, "params": dict(params or {}, _meta=meta if meta is not None else self.meta())}
        return self.http("POST", "/v1/mcp", body, h)

    def call(self, name, args, **kw):
        return self.mcp("tools/call", {"name": name, "arguments": args}, name=name, **kw)

    def test_discover_list_and_call(self):
        code, r, h = self.mcp("server/discover")
        self.assertEqual(code, 200, r)
        self.assertEqual(r["result"]["supportedVersions"], [V])
        self.assertEqual(r["result"]["resultType"], "complete")
        self.assertIn("io.modelcontextprotocol/serverInfo", r["result"]["_meta"])
        self.assertEqual(h.get("MCP-Protocol-Version"), V)
        code, r, _ = self.mcp("tools/list")
        names = [t["name"] for t in r["result"]["tools"]]
        self.assertEqual(names, sorted(names))  # 順序固定（方便對方快取）
        self.assertIn("compare_overseas", names)
        for bad in ("freeze_card", "unfreeze_card", "set_ebill", "recommend_card"):
            self.assertNotIn(bad, names)  # 寫入類、核准文案類不開放
        self.assertTrue(all(t["annotations"]["readOnlyHint"] and "why" in t["inputSchema"]["required"] for t in r["result"]["tools"]))
        self.assertIn(r["result"]["cacheScope"], ("private", "public"))
        code, r, _ = self.call("compare_overseas", {"why": "客戶下週去日本", "region": "JP", "days_from_now": 7})
        self.assertEqual(code, 200, r)
        res = r["result"]
        self.assertFalse(res["isError"])
        self.assertTrue(any("幣倍卡" in x for x in res["structuredContent"]["found"]))
        self.assertEqual(res["structuredContent"]["args"]["region"], "日本")
        for leak in ("spans", "trace", "cost", "tokens"):
            self.assertNotIn(f'"{leak}"', json.dumps(r, ensure_ascii=False))

    def test_header_and_version_rules(self):
        code, r, _ = self.mcp("tools/list", headers={"MCP-Protocol-Version": ""})
        self.assertEqual((code, r["error"]["code"]), (400, -32020))
        code, r, _ = self.call("get_cards", {"why": "x"}, headers={"Mcp-Name": "get_points"})
        self.assertEqual((code, r["error"]["code"]), (400, -32020))
        code, r, _ = self.call("get_cards", {"why": "x"}, headers={"Mcp-Name": "=?base64?Z2V0X2NhcmRz?="})  # base64 包起來的名稱解開後比對
        self.assertEqual(code, 200, r)
        code, r, _ = self.mcp("tools/list", headers={"Mcp-Method": "tools/call"})
        self.assertEqual((code, r["error"]["code"]), (400, -32020))
        code, r, _ = self.mcp("tools/list", headers={"MCP-Protocol-Version": "2025-11-25"}, meta=self.meta(version="2025-11-25"))
        self.assertEqual((code, r["error"]["code"]), (400, -32022))
        self.assertEqual(r["error"]["data"]["supported"], [V])
        code, r, _ = self.mcp("initialize", {"protocolVersion": "2025-11-25"})
        self.assertEqual((code, r["error"]["code"]), (400, -32022))
        code, r, _ = self.mcp("resources/list")
        self.assertEqual((code, r["error"]["code"]), (404, -32601))
        code, r, _ = self.http("POST", "/v1/mcp", {"jsonrpc": "2.0", "method": "notifications/x", "params": {}}, {"Authorization": "Bearer " + self.hub, "MCP-Protocol-Version": V})
        self.assertEqual((code, r), (202, None))
        self.assertEqual(self.http("GET", "/v1/mcp", None, {"Authorization": "Bearer " + self.hub})[0], 405)
        self.assertEqual(self.mcp("tools/list", headers={"Origin": "http://evil.example"})[0], 403)  # 防 DNS rebinding
        code, r, _ = self.mcp("tools/list", key="fp_bad_key")
        self.assertEqual((code, r["error"]["data"]["code"]), (401, "unauthorized"))

    def test_write_tools_not_callable(self):
        before = json.dumps(self.s.q("SELECT * FROM customer_state") if self.s.q("SELECT name FROM sqlite_master WHERE name='customer_state'") else [], default=str)
        code, r, _ = self.call("freeze_card", {"why": "測試"})
        self.assertEqual(r["error"]["code"], -32602)
        code, r, _ = self.call("recommend_card", {"why": "測試"})
        self.assertEqual(r["error"]["code"], -32602)
        after = json.dumps(self.s.q("SELECT * FROM customer_state") if self.s.q("SELECT name FROM sqlite_master WHERE name='customer_state'") else [], default=str)
        self.assertEqual(before, after)
        code, r, _ = self.call("compare_overseas", {"why": "x", "region": "XX"})  # 參數檢查和模型規劃同一套
        self.assertTrue(r["result"]["isError"])

    def test_token_client_needs_customer_token(self):
        code, r, _ = self.call("get_cards", {"why": "x"}, key=self.app, meta=self.meta(cid=None))
        self.assertEqual((code, r["error"]["data"]["code"]), (401, "customer_token_required"))
        code, r, _ = self.call("get_cards", {"why": "x"}, key=self.app, meta=self.meta(cid=None), headers={"X-Customer-Token": identity.sign("C002")})
        self.assertEqual(code, 200, r)
        code, r, _ = self.call("get_cards", {"why": "x"}, key=self.app, meta=self.meta(cid="C001"), headers={"X-Customer-Token": identity.sign("C002")})
        self.assertEqual((code, r["error"]["data"]["code"]), (403, "customer_mismatch"))

    def test_customer_reads_are_audited_once_per_window(self):
        n0 = self.s.q("SELECT COUNT(*) n FROM audit WHERE action='MCP 工具查詢客戶資料'")[0]["n"]
        self.call("get_points", {"why": "客戶問點數"}, meta=self.meta(cid="C003"))
        self.call("get_points", {"why": "客戶問點數"}, meta=self.meta(cid="C003"))
        rows = self.s.q("SELECT * FROM audit WHERE action='MCP 工具查詢客戶資料' ORDER BY id DESC")
        self.assertEqual(len(rows) - n0, 1)
        self.assertIn("客戶問點數", rows[0]["detail"])
        self.assertNotIn(self.hub, json.dumps(self.s.q("SELECT * FROM audit"), ensure_ascii=False))

    def test_a2a_send_continue_and_get(self):
        h = {"Authorization": "Bearer " + self.hub, "A2A-Version": "1.0"}
        msg = lambda t, ctx=None: {"jsonrpc": "2.0", "id": "a", "method": "SendMessage", "params": {"message": dict(
            {"role": "ROLE_USER", "messageId": "m", "parts": [{"text": t}], "metadata": {"customerId": "C001"}}, **({"contextId": ctx} if ctx else {}))}}
        code, r, _ = self.http("POST", "/v1/a2a", msg("下週去東京大概刷5萬，刷哪張卡最划算？"), h)
        self.assertEqual(code, 200, r)
        t = r["result"]["task"]
        self.assertEqual(t["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertIn("幣倍卡", t["artifacts"][0]["parts"][0]["text"])
        self.assertNotIn("kind", t["artifacts"][0]["parts"][0])
        code, r, _ = self.http("POST", "/v1/a2a", msg("那這張卡額度夠嗎？", t["contextId"]), h)  # 帶 contextId 接續同一段對話：沿用 5 萬
        self.assertIn("預計 NT$50,000", r["result"]["task"]["artifacts"][0]["parts"][0]["text"])
        code, r, _ = self.http("POST", "/v1/a2a", {"jsonrpc": "2.0", "id": "g", "method": "GetTask", "params": {"id": t["id"]}}, h)
        self.assertEqual(r["result"]["task"]["id"], t["id"])
        code, r, _ = self.http("POST", "/v1/a2a", {"jsonrpc": "2.0", "id": "g", "method": "GetTask", "params": {"id": t["id"]}},
                               {"Authorization": "Bearer " + self.app, "A2A-Version": "1.0", "X-Customer-Token": identity.sign("C001")})
        self.assertEqual(r["error"]["code"], -32001)  # 別的用戶端開的對話：找不到
        dump = json.dumps(r, ensure_ascii=False)
        self.assertNotIn("spans", dump)

    def test_a2a_v03_and_errors(self):
        h = {"Authorization": "Bearer " + self.hub}
        code, r, _ = self.http("POST", "/v1/a2a", {"jsonrpc": "2.0", "id": 1, "method": "message/send", "params": {"message": {
            "role": "user", "messageId": "m", "parts": [{"kind": "text", "text": "額度還剩多少"}], "metadata": {"customerId": "C001"}}}}, h)
        self.assertEqual(code, 200, r)
        self.assertEqual((r["result"]["kind"], r["result"]["status"]["state"]), ("task", "completed"))
        self.assertEqual(r["result"]["artifacts"][0]["parts"][0]["kind"], "text")
        code, r, _ = self.http("POST", "/v1/a2a", {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": {"parts": [{"text": "hi"}]}}}, dict(h, **{"A2A-Version": "9.9"}))
        self.assertEqual(r["error"]["code"], -32009)
        code, r, _ = self.http("POST", "/v1/a2a", {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": {"parts": [{"text": "hi"}]}}},
                               {"Authorization": "Bearer " + self.app, "A2A-Version": "1.0"})
        self.assertEqual(r["error"]["data"]["code"], "customer_token_required")

    def test_agent_card_public_and_clean(self):
        code, card, _ = self.http("GET", "/.well-known/agent-card.json")
        self.assertEqual(code, 200)
        self.assertTrue(card["supportedInterfaces"][0]["url"].startswith("http") and card["supportedInterfaces"][0]["url"].endswith("/v1/a2a"))
        self.assertEqual(card["supportedInterfaces"][0]["protocolVersion"], "1.0")
        cfg = self.s.snapshot()
        self.assertEqual({x["id"] for x in card["skills"]}, {a["id"] for a in cfg["agents"].values() if a["status"] == "已上架"})
        dump = json.dumps(card, ensure_ascii=False)
        for c in cfg["mock_customers"]:
            self.assertNotIn(c, dump)
        self.assertNotIn("fp_", dump)

    def test_metrics_and_openapi(self):
        self.mcp("tools/list")
        self.mcp("evil/customer-C001")
        text = observe.render(self.s)
        self.assertIn('finpulse_interop_requests_total{protocol="mcp",method="tools/list"} 1', text)
        self.assertNotIn("evil", text)  # 方法名只用固定的幾個當標籤
        spec = self.http("GET", "/v1/openapi.json")[1]
        self.assertIn("/v1/mcp", spec["paths"])
        self.assertIn("/v1/a2a", spec["paths"])

    def test_try_route_runs_both_protocols(self):
        code, r, _ = self.http("POST", "/api/interop/try", {}, {"X-User": "u_data"})
        self.assertEqual(code, 200, r)
        st = {s_["title"][:2]: s_ for s_ in r["steps"]}
        self.assertEqual(st["3."]["status"], 200)
        self.assertEqual(st["4."]["body"]["error"]["code"], -32602)  # 寫入類不開放
        self.assertEqual(st["6."]["body"]["result"]["task"]["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertNotIn(self.hub, json.dumps(r, ensure_ascii=False))

    def test_review_fixes(self):
        """獨立審查 2026-12-04 的必修與應做。"""
        # 沒勾「標準協定」的用戶端不能用（最小授權）
        code, r, _ = self.mcp("tools/list", key=self.desk)
        self.assertEqual((code, r["error"]["data"]["code"]), (403, "protocol_not_enabled"))
        code, r, _ = self.http("POST", "/v1/a2a", {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": {"parts": [{"text": "hi"}], "metadata": {"customerId": "C001"}}}},
                               {"Authorization": "Bearer " + self.desk, "A2A-Version": "1.0"})
        self.assertEqual(r["error"]["data"]["code"], "protocol_not_enabled")
        # 參數型別怪異：白話錯誤，不是 500
        for args in ({"why": "x", "region": ["JP"]}, {"why": "x", "region": {"a": 1}}):
            code, r, _ = self.call("compare_overseas", args)
            self.assertEqual(code, 200, r)
            self.assertTrue(r["result"]["isError"])
        code, r, _ = self.call("check_limit", {"why": "x", "amount": "1e400"})
        self.assertEqual(code, 200, r)
        self.assertTrue(r["result"]["isError"])
        # 不同工具各自留稽核
        n0 = self.s.q("SELECT COUNT(*) n FROM audit WHERE action='MCP 工具查詢客戶資料' AND target='C002'")[0]["n"]
        for t in ("get_cards", "get_statement", "recent_transaction"):
            self.call(t, {"why": "對帳"}, meta=self.meta(cid="C002"))
        self.assertEqual(self.s.q("SELECT COUNT(*) n FROM audit WHERE action='MCP 工具查詢客戶資料' AND target='C002'")[0]["n"] - n0, 3)
        # Origin: null 也擋
        self.assertEqual(self.mcp("tools/list", headers={"Origin": "null"})[0], 403)
        # 不是 JSON：JSON-RPC 的解析錯誤
        req = urllib.request.Request(self.base + "/v1/mcp", data=b"{bad", method="POST", headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.hub})
        try:
            urllib.request.urlopen(req)
        except urllib.error.HTTPError as e:
            self.assertEqual(json.loads(e.read())["error"]["code"], -32700)
        # 別的用戶端開的對話，拿 contextId 接不上
        code, r, _ = self.http("POST", "/v1/chat", {"customer_id": "C001", "text": "下週去東京大概刷5萬，刷哪張卡最划算？"}, {"Authorization": "Bearer " + self.desk})
        self.assertEqual(code, 200, r)
        code, r, _ = self.http("POST", "/v1/a2a", {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": {
            "parts": [{"text": "那額度夠嗎？"}], "contextId": r["session_id"], "metadata": {"customerId": "C001"}}}}, {"Authorization": "Bearer " + self.hub, "A2A-Version": "1.0"})
        self.assertEqual(r["error"]["data"]["code"], "session_mismatch")
        # 平台反問客戶：INPUT_REQUIRED；時間是 RFC 3339
        code, r, _ = self.http("POST", "/v1/a2a", {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": {
            "parts": [{"text": "我的卡不見了"}], "metadata": {"customerId": "C001"}}}}, {"Authorization": "Bearer " + self.hub, "A2A-Version": "1.0"})
        st = r["result"]["task"]["status"]
        self.assertEqual(st["state"], "TASK_STATE_INPUT_REQUIRED")
        self.assertRegex(st["timestamp"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$")
        code, g, _ = self.http("POST", "/v1/a2a", {"jsonrpc": "2.0", "id": 2, "method": "GetTask", "params": {"id": r["result"]["task"]["id"]}}, {"Authorization": "Bearer " + self.hub, "A2A-Version": "1.0"})
        self.assertRegex(g["result"]["task"]["status"]["timestamp"], r"T\d\d:\d\d:\d\d[+-]\d\d:\d\d$")
        # 名片不放客訴、範圍外的範例
        card = self.http("GET", "/.well-known/agent-card.json")[1]
        ex = " ".join(e for k in card["skills"] for e in k["examples"])
        self.assertNotIn("客訴", ex)
        self.assertNotIn("股票", ex)
        # 試打只限系統管理員與數據團隊，而且留稽核
        self.assertEqual(self.http("POST", "/api/interop/try", {}, {"X-User": "u_pm"})[0], 403)
        n0 = self.s.q("SELECT COUNT(*) n FROM audit WHERE action='試打對內標準介面'")[0]["n"]
        self.assertEqual(self.http("POST", "/api/interop/try", {}, {"X-User": "u_admin"})[0], 200)
        self.assertEqual(self.s.q("SELECT COUNT(*) n FROM audit WHERE action='試打對內標準介面'")[0]["n"], n0 + 1)


if __name__ == "__main__":
    unittest.main()
