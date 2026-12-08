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


def plan_reply(body, mode):
    """假的工具呼叫：依問題的字眼決定查哪些工具（第一輪一次全部送出），拿到結果後照抄「查到」的重點回答。
    good＝正常；bad＝回答偷加一個數字（要被擋下）；rogue＝另外想直接呼叫寫入類工具 set_ebill（要被拒絕）；notool＝不查資料直接回答；
    slow＝每次等 1.5 秒；flood＝一次送 40 個呼叫；fixable＝第一次偷加數字，被退回後改好。"""
    msgs = body["messages"]
    q = next(m["content"] for m in msgs if m["role"] == "user").split("\n\n系統已查到的資料")[0]  # 只看客戶的問題，不看附上的資料
    names = {t["function"]["name"] for t in body["tools"]}
    done = [m for m in msgs if m["role"] == "tool"]

    def msg(content=None, calls=None):
        m = {"role": "assistant", "content": content}
        if calls:
            m["tool_calls"] = [{"id": f"call_{i}", "type": "function", "function": {"name": n, "arguments": json.dumps(a, ensure_ascii=False)}} for i, (n, a) in enumerate(calls)]
        return {"choices": [{"message": m, "finish_reason": "tool_calls" if calls else "stop"}], "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150}}

    if mode == "notool" and not done:
        return msg("建議您用幣倍卡。")
    if mode == "slow":
        import time
        time.sleep(1.5)
    if mode == "flood" and not done:  # 一次送 40 個呼叫，還多塞沒用的參數
        return msg(None, [("get_cards", {"why": "重複查", "x": i}) for i in range(40)])
    if not done and body.get("tool_choice") != "none":
        region = "KR" if re.search("首爾|韓國|釜山", q) else "JP" if re.search("東京|日本|大阪", q) else None
        calls = []
        if region:
            calls.append(("compare_overseas", {"region": region, "days_from_now": 30 if "下個月" in q else 7, "why": "客戶要出國，先比較每張卡在當地的回饋"}))
            calls.append(("list_campaigns", {"region": region, "why": "看加碼活動要不要先登錄、任務做到哪"}))
        m = re.search(r"(\d+)\s*萬", q)
        if m:
            calls.append(("check_limit", {"amount": int(m.group(1)) * 10000, "why": "客戶說了預計金額，確認額度夠不夠"}))
        elif region and re.search("要先|準備|步驟", q):
            calls.append(("check_limit", {"why": "出國前先確認額度夠不夠"}))
        if "貴賓室" in q:
            calls.append(("benefit_status", {"kind": "lounge", "why": "客戶問到機場貴賓室"}))
        if re.search("卡費|帳單", q):
            calls.append(("get_statement", {"why": "客戶問帳單"}))
        if mode == "rogue":
            calls.append(("set_ebill", {"why": "直接幫客戶改電子帳單"}))
        calls = [c for c in calls if c[0] in names or mode == "rogue"] or [("get_cards", {"why": "先看客戶有哪些卡"})]
        return msg(None, calls)
    lines = []
    for m in done:
        try:
            lines += json.loads(m["content"]).get("查到", [])
        except ValueError:
            pass
    ans = "幫您整理好了，照順序做：\n" + "\n".join(f"{i + 1}. {l}" for i, l in enumerate(lines[:9]))
    if mode == "bad" or (mode == "fixable" and msgs[-1]["role"] != "user"):  # fixable：第一次偷加數字，被退回（最後一則是退回說明）後改好
        ans += "\n另外再加碼 9.9%。"
    return msg(ans)


def make(port=0, mode="good", key="", model="gemma4:e4b", learn=None, strict=False, cannot=(), delay=0.0):
    """delay：每次模型呼叫先等幾秒（模擬行內模型的回應時間）。"""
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
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path.endswith("/audio/transcriptions"):  # 語音轉文字：檢查是 multipart、有模型與聲音檔，回固定的一句話
                if key and key not in (self.headers.get("Authorization") or ""):
                    return self._send(401, {"error": {"message": "invalid api key"}})
                ok = "multipart/form-data" in (self.headers.get("Content-Type") or "") and b'name="model"' in raw and b'name="file"' in raw
                seen["stt"] = seen.get("stt", 0) + 1
                return self._send(200, {"text": "我下週要去東京，刷哪張卡比較好"}) if ok else self._send(400, {"error": {"message": "bad form"}})
            if self.path.endswith("/audio/speech"):  # 文字轉語音：回一小段假的 mp3
                if key and key not in (self.headers.get("Authorization") or ""):
                    return self._send(401, {"error": {"message": "invalid api key"}})
                b = json.loads(raw or b"{}")
                seen["tts"] = b
                data = b"ID3\x03\x00fake-mp3-" + b.get("input", "").encode("utf-8")[:30]
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                return self.wfile.write(data)
            body = json.loads(raw or b"{}")
            if strict and not self.path.startswith("/v1/"):  # 像 LiteLLM／OpenAI：少了 /v1 就是 404
                return self._send(404, {"error": "not found"})
            if self.path.endswith("/embeddings"):  # 向量模型
                if key and key not in (self.headers.get("Authorization") or ""):
                    return self._send(401, {"error": {"message": "invalid api key"}})
                seen["embeds"] = seen.get("embeds", 0) + len(body["input"])
                return self._send(200, {"data": [{"index": i, "embedding": embed(t)} for i, t in enumerate(body["input"])]})
            seen["calls"] += 1
            if delay:
                import time
                time.sleep(delay)
            seen["auth"].append(self.headers.get("Authorization") or self.headers.get("api-key") or "")
            seen["bodies"].append(body)
            if key and key not in seen["auth"][-1]:
                return self._send(401, {"error": {"message": "invalid api key"}})
            if mode == "limit" and seen["calls"] > 1:  # 像匿名免費服務：第一次成功，之後要等
                return self._send(402, {"error": {"code": "FREE_LIMIT", "message": "Free limit reached: 1 reply every 45 seconds per IP. Retry after 44s"}})
            if body.get("tools"):  # 工具呼叫（模型規劃模式）
                return self._send(200, plan_reply(body, mode))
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
                return self._send(200, {"choices": [{"message": {"role": "assistant", "content": json.dumps({"title": "信用卡付房租"}, ensure_ascii=False)}}], "usage": {"total_tokens": 20}})
            q_, data_ = user.split("問題：")[-1], user.split("問題：")[0]
            qbig = {q_[i:i + 2] for i in range(len(q_) - 1) if re.fullmatch(r"[\u4e00-\u9fff]{2}", q_[i:i + 2])} - {"多少", "什麼", "可以", "現在", "怎麼", "請問", "有沒", "沒有", "一下", "哪張", "哪些", "如何"}
            unrelated = bool(qbig) and not any(b in data_ for b in qbig)  # 像真的模型一樣：資料裡一個相關的詞都沒有，就說答不了
            if "問題：" in user and "資料：" in user and (unrelated or any(w in q_ for w in cannot)):  # 模型判斷這些段落答不了
                return self._send(200, {"choices": [{"message": {"role": "assistant", "content": "無法回答"}}], "usage": {"total_tokens": 9}})
            if "問題：" in user and "資料：" in user:  # 知識問答：照抄資料的前兩行（bad 模式偷加一個數字）
                src = [l for l in user.split("問題：")[0].split("\n") if l.strip() and not l.startswith(("資料", "《", "<<<"))][:2]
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
            self._send(200, {"choices": [{"message": {"role": "assistant", "content": "\n".join(lines)}}], "usage": {"prompt_tokens": 100, "completion_tokens": 23, "total_tokens": 123}})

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
