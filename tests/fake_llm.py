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


GROUPS = [["貴賓室", "休息室", "候機室", "lounge"], ["年費", "會費"], ["手續費", "匯費", "服務費"], ["回饋", "紅利"], ["升級", "升等", "晉級"],
          ["海外", "國外", "出國", "境外"], ["幣別", "外幣", "貨幣"], ["保險", "旅平險", "平安險"]]


def embed(text):
    """假的向量模型：同義詞算同一維（模擬「語意相近」），其餘用字的雜湊。相同文字一定得到相同向量。"""
    import hashlib
    v = [0.0] * (len(GROUPS) + 48)
    for i, g in enumerate(GROUPS):
        if any(w in text for w in g):
            v[i] = 4.0
    t = "".join(ch for ch in text if ch.isalnum())
    for i in range(len(t) - 1):
        v[len(GROUPS) + int(hashlib.md5(t[i:i + 2].encode()).hexdigest(), 16) % 48] += 0.25
    return v


def make(port=0, mode="good", key="", model="gemma4:e4b", learn=None, strict=False, cannot=()):
    learn = learn or {}  # 學習建議用：{新詞: 概念代號}；沒列到的詞回 none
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
            if strict and not self.path.startswith("/v1/"):
                return self._send(404, {})
            if key and key not in (self.headers.get("Authorization") or ""):
                return self._send(401, {"error": {"message": "invalid api key"}})
            self._send(200, {"data": [{"id": model}]}) if self.path.endswith("/models") else self._send(404, {})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if strict and not self.path.startswith("/v1/"):  # 像 LiteLLM／OpenAI：少了 /v1 就是 404
                return self._send(404, {"error": "not found"})
            if self.path.endswith("/embeddings"):  # 向量模型
                if key and key not in (self.headers.get("Authorization") or ""):
                    return self._send(401, {"error": {"message": "invalid api key"}})
                seen["embeds"] = seen.get("embeds", 0) + len(body["input"])
                return self._send(200, {"data": [{"index": i, "embedding": embed(t)} for i, t in enumerate(body["input"])]})
            seen["calls"] += 1
            seen["auth"].append(self.headers.get("Authorization") or self.headers.get("api-key") or "")
            seen["bodies"].append(body)
            if key and key not in seen["auth"][-1]:
                return self._send(401, {"error": {"message": "invalid api key"}})
            if mode == "limit" and seen["calls"] > 1:  # 像匿名免費服務：第一次成功，之後要等
                return self._send(402, {"error": {"code": "FREE_LIMIT", "message": "Free limit reached: 1 reply every 45 seconds per IP. Retry after 44s"}})
            user = body["messages"][-1]["content"]
            system = body["messages"][0]["content"]
            if "語意層維護助手" in system:  # 新詞歸類
                term = re.search(r"新詞：(.+)", user).group(1).strip()
                ans = json.dumps({"concept": learn.get(term, "none"), "confidence": 0.9, "reason": "假模型"}, ensure_ascii=False)
                return self._send(200, {"choices": [{"message": {"role": "assistant", "content": "好的。" + ans}}], "usage": {"total_tokens": 40}})
            if "品質評審" in system:  # 模型裁判：回覆裡有「一定核准」就判違反第 1 條；有「另外」就判自行添加
                reply = user.split("回覆：")[1].split("依據資料：")[0]
                n = len(re.findall(r"^\d+\. ", user.split("問題：")[0], flags=re.M))
                bad1, added = "一定核准" in reply, "另外" in reply
                ans = {"relevant": True, "faithful": not added, "rules": [{"n": i + 1, "ok": not (i == 0 and bad1)} for i in range(n)], "why": "保證核准" if bad1 else "自行添加內容" if added else ""}
                return self._send(200, {"choices": [{"message": {"role": "assistant", "content": json.dumps(ans, ensure_ascii=False)}}], "usage": {"total_tokens": 60}})
            if "知識庫的編輯助手" in system:  # 替知識缺口取標題
                return self._send(200, {"choices": [{"message": {"role": "assistant", "content": json.dumps({"title": "房貸利率"}, ensure_ascii=False)}}], "usage": {"total_tokens": 20}})
            q_, data_ = user.split("問題：")[-1], user.split("問題：")[0]
            qbig = {q_[i:i + 2] for i in range(len(q_) - 1) if re.fullmatch(r"[\u4e00-\u9fff]{2}", q_[i:i + 2])} - {"多少", "什麼", "可以", "現在", "怎麼", "請問", "有沒", "沒有", "一下", "哪張", "哪些", "如何"}
            unrelated = bool(qbig) and not any(b in data_ for b in qbig)  # 像真的模型一樣：資料裡一個相關的詞都沒有，就說答不了
            if "問題：" in user and "資料：" in user and (unrelated or any(w in q_ for w in cannot)):  # 模型判斷這些段落答不了
                return self._send(200, {"choices": [{"message": {"role": "assistant", "content": "無法回答"}}], "usage": {"total_tokens": 9}})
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
