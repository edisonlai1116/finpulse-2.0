"""執行軌跡匯出（OTLP/JSON）對齊 OpenTelemetry GenAI 語意慣例：監控後端只認這些名稱。"""
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fake_llm  # noqa: E402
from fp import llm, otel, planner, runtime, seed  # noqa: E402
from fp.store import Store  # noqa: E402

TOKYO = "下個月去東京，用哪張卡比較好、要先做什麼？"


def attrs(span):
    out = {}
    for a in span["attributes"]:
        v = a["value"]
        out[a["key"]] = v.get("stringValue", v.get("intValue", v.get("boolValue", v.get("doubleValue", v.get("arrayValue")))))
    return out


class OtelTest(unittest.TestCase):
    def setUp(self):
        self.old = llm.CONN
        self.s = Store()
        self.s.reset(seed.CONFIG)
        self.addCleanup(lambda: setattr(llm, "CONN", self.old))
        llm.CONN = llm.Connection(env={})
        llm.CONN.update({"mode": "off"})
        planner.BREAKER.update(fails=0, until=0.0)
        self.addCleanup(lambda: planner.BREAKER.update(fails=0, until=0.0))

    def export(self, res, parent=None):
        c = dict(self.s.q("SELECT * FROM conversations WHERE id=?", (res["conv_id"],))[0])
        c.update(json.loads(self.s.q("SELECT spans FROM traces WHERE conv_id=?", (res["conv_id"],))[0]["spans"]))
        return otel.export(c, self.s.snapshot(), "test")["resourceSpans"][0]["scopeSpans"][0]["spans"]

    def test_rule_mode_has_agent_and_tools_but_no_model(self):
        r = runtime.turn(self.s, "C001", "這期卡費多少？")
        spans = self.export(r)
        root = spans[0]
        a = attrs(root)
        self.assertEqual(root["name"], "invoke_agent 信用卡 Agent")
        self.assertEqual(root["kind"], otel.KIND_INTERNAL)
        self.assertEqual((a["gen_ai.operation.name"], a["gen_ai.agent.id"], a["gen_ai.agent.name"]), ("invoke_agent", "credit_card", "信用卡 Agent"))
        self.assertEqual(a["gen_ai.conversation.id"], r["session_id"])
        self.assertNotIn("gen_ai.provider.name", a)                       # 沒接模型：不能假裝有模型
        self.assertNotIn("gen_ai.usage.input_tokens", a)
        self.assertEqual(a["fp.mode"], "rules")
        tools = [sp for sp in spans if sp["name"].startswith("execute_tool ")]
        self.assertTrue(tools)
        self.assertIn("execute_tool get_statement", [sp["name"] for sp in tools])
        for sp in tools:
            t = attrs(sp)
            self.assertEqual((t["gen_ai.operation.name"], t["gen_ai.tool.type"]), ("execute_tool", "function"))
            self.assertTrue(t["gen_ai.tool.name"] and t["gen_ai.tool.description"])
            self.assertNotEqual(sp["parentSpanId"], root["spanId"])         # 工具掛在平台步驟（情境執行）底下
        self.assertFalse([sp for sp in spans if sp["name"].startswith("chat ")])
        ids = {sp["spanId"] for sp in spans}
        self.assertEqual(len(ids), len(spans))
        self.assertTrue(all(sp.get("parentSpanId") in ids for sp in spans[1:]))
        for sp in spans:                                                  # 子節點的時間在根節點範圍內
            self.assertGreaterEqual(int(sp["startTimeUnixNano"]), int(root["startTimeUnixNano"]))
            self.assertLessEqual(int(sp["endTimeUnixNano"]), int(root["endTimeUnixNano"]) + 1_000_000)
        dump = json.dumps(spans, ensure_ascii=False)
        self.assertNotIn("這期卡費多少", dump)                              # 不輸出客戶原話

    def test_planner_mode_has_chat_spans_with_split_tokens(self):
        srv, _ = fake_llm.make(mode="good")
        self.addCleanup(srv.shutdown)
        llm.CONN.update({"mode": "local", "local": {"base_url": f"http://127.0.0.1:{srv.server_address[1]}/v1"}})
        r = runtime.turn(self.s, "C001", TOKYO, polish=True)
        spans = self.export(r)
        a = attrs(spans[0])
        self.assertEqual(a["gen_ai.provider.name"], "ollama")
        self.assertEqual(a["fp.mode"], "planner")
        chats = [sp for sp in spans if sp["name"].startswith("chat ")]
        self.assertEqual(len(chats), 2)                                   # 查資料一輪、回答一輪
        for sp in chats:
            t = attrs(sp)
            self.assertEqual(sp["kind"], otel.KIND_CLIENT)
            self.assertEqual((t["gen_ai.operation.name"], t["gen_ai.provider.name"]), ("chat", "ollama"))
            self.assertEqual((t["gen_ai.usage.input_tokens"], t["gen_ai.usage.output_tokens"]), ("120", "30"))
            self.assertEqual(t["gen_ai.request.model"], sp["name"].split(" ", 1)[1])
        self.assertEqual((a["gen_ai.usage.input_tokens"], a["gen_ai.usage.output_tokens"]), ("240", "60"))
        plan = next(sp for sp in spans if sp["name"] == "planner.plan")
        self.assertTrue(all(sp["parentSpanId"] == plan["spanId"] for sp in chats))   # 模型呼叫掛在「模型規劃」底下
        planned_tools = [sp for sp in spans if sp["name"].startswith("execute_tool ") and sp["parentSpanId"] == plan["spanId"]]
        self.assertEqual({attrs(sp)["gen_ai.tool.name"] for sp in planned_tools}, {"compare_overseas", "list_campaigns", "check_limit"})

    def test_denied_tool_is_error_span(self):
        rec = otel.recording()
        with rec:
            agent = dict(self.s.snapshot()["agents"]["credit_card"], tools=[])
            from fp import tools
            with self.assertRaises(tools.ToolDenied):
                tools.call(type("C", (), {"cfg": self.s.snapshot(), "channel": "cust"})(), agent, "get_cards")
        self.assertEqual(rec.events[0]["status"], "denied")
        self.assertFalse(rec.events[0]["ok"])
        self.assertIsNone(otel.current())                                 # 離開後不再記

    def test_traceparent_joins_callers_trace(self):
        tp = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
        r = runtime.turn(self.s, "C001", "這期卡費多少？", traceparent=tp)
        spans = self.export(r)
        self.assertTrue(all(sp["traceId"] == "4bf92f3577b34da6a3ce929d0e0e4736" for sp in spans))
        self.assertEqual(spans[0]["parentSpanId"], "00f067aa0ba902b7")
        self.assertEqual(r["traceparent"], f"00-4bf92f3577b34da6a3ce929d0e0e4736-{spans[0]['spanId']}-01")
        for bad in ("garbage", "00-" + "0" * 32 + "-00f067aa0ba902b7-01", "00-4bf92f3577b34da6a3ce929d0e0e4736-xyz-01"):
            self.assertIsNone(otel.parse_traceparent(bad))
        r2 = runtime.turn(self.s, "C001", "這期卡費多少？", traceparent="garbage")  # 不合法就照自己的 trace id，不報錯
        self.assertNotEqual(self.export(r2)[0]["traceId"], "4bf92f3577b34da6a3ce929d0e0e4736")

    def test_provider_names(self):
        self.assertEqual(otel.provider_name("cloud", "azure_openai", "https://x.openai.azure.com"), "azure.ai.openai")
        self.assertEqual(otel.provider_name("local", "openai_compat", "http://127.0.0.1:11434/v1"), "ollama")
        self.assertEqual(otel.provider_name("cloud", "openai_compat", "https://generativelanguage.googleapis.com/v1beta/openai"), "gcp.gemini")
        self.assertEqual(otel.provider_name("cloud", "openai_compat", "https://litellm.bank.local/v1"), "openai")

    def test_push_to_collector(self):
        got = []

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                got.append((self.path, self.headers.get("Authorization"), json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        env = {"OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{srv.server_address[1]}", "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Bearer%20abc"}
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v) for k, v in old.items()])
        p = otel.Pusher()
        self.assertTrue(p.push({"resourceSpans": []}))
        import time
        for _ in range(50):
            if got:
                break
            time.sleep(0.05)
        self.assertEqual(got[0][0], "/v1/traces")
        self.assertEqual(got[0][1], "Bearer abc")
        info = p.info()
        self.assertTrue(info["enabled"])
        self.assertNotIn("abc", json.dumps(info))                         # 畫面只看得到主機，看不到標頭內容
        os.environ.pop("OTEL_EXPORTER_OTLP_ENDPOINT")
        self.assertFalse(otel.Pusher().push({"x": 1}))                    # 沒設就不推


if __name__ == "__main__":
    unittest.main()
