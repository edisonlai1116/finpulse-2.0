"""測試用的假模型服務（OpenAI 相容介面）。只用來驗證接線與檢查機制，不是語言模型。

    python tests/fake_llm.py 11434            # 佔用 Ollama 的預設連接埠，模擬「地端模型已啟動」
    python tests/fake_llm.py 11434 bad        # 故意竄改數字，用來示範改寫會被擋下
    python tests/fake_llm.py 9001 good 金鑰   # 需要金鑰，模擬雲端端點

行為：good＝每段句尾加上語助詞，數字不動；bad＝第一段偷加一個數字；simp＝輸出簡體字。
"""
import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def make(port=0, mode="good", key="", model="gemma4:e4b"):
    seen = {"calls": 0, "auth": [], "bodies": []}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj):
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._send(200, {"data": [{"id": model}]}) if self.path.endswith("/models") else self._send(404, {})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            seen["calls"] += 1
            seen["auth"].append(self.headers.get("Authorization") or self.headers.get("api-key") or "")
            seen["bodies"].append(body)
            if key and key not in seen["auth"][-1]:
                return self._send(401, {"error": {"message": "invalid api key"}})
            user = body["messages"][-1]["content"]
            if "問題：" in user and "資料：" in user:  # 知識問答：照抄資料的前兩行（bad 模式偷加一個數字）
                src = [l for l in user.split("問題：")[0].split("\n") if l.strip() and not l.startswith(("資料", "《"))][:2]
                ans = "根據資料：" + "".join(src) + ("另外年利率 9.99%。" if mode == "bad" else "")
                return self._send(200, {"choices": [{"message": {"role": "assistant", "content": ans}}], "usage": {"total_tokens": 77}})
            lines = []
            for m in re.finditer(r"^\[(\d+)\]\s*(.+)$", body["messages"][-1]["content"], flags=re.M):
                n, t = m.group(1), m.group(2).rstrip("。")
                if mode == "bad" and n == "1":
                    t += "，另外再加碼 5%"
                if mode == "simp":
                    t += "，请您参考这个说明"
                lines.append(f"[{n}] {t}喔。")
            self._send(200, {"choices": [{"message": {"role": "assistant", "content": "\n".join(lines)}}], "usage": {"total_tokens": 123}})

    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, seen


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 11434
    srv, _ = make(port, sys.argv[2] if len(sys.argv) > 2 else "good", sys.argv[3] if len(sys.argv) > 3 else "")
    print(f"假模型服務：http://127.0.0.1:{port}/v1　（Ctrl+C 結束）")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
