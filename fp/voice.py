"""語音對話：客戶用說的問，助理用口語唸回答。

兩件事分開：
1. 「唸什麼」（spoken）：把畫面上的回答整理成適合聽的說法——去掉粗體與條列符號、來源與但書留在畫面上、
   金額／百分比／日期改成好唸的寫法、太長只唸前面幾句。只做格式整理，不改核准文案的內容，也不交給模型改寫。
2. 「誰來聽、誰來唸」（engines）：
   - 行內語音模型（建議正式用）：走「模型」頁設定的同一個 OpenAI 相容端點（例如公司 LiteLLM）的
     /audio/transcriptions（語音轉文字）與 /audio/speech（文字轉語音），聲音不出行內網路。
   - 瀏覽器內建：語音辨識（Chrome 送到 Google、Edge 送到 Microsoft 的雲端）只在雲端示範站預設開啟；
     朗讀優先用這台電腦本機的中文語音（不送出去）。
不綁單一廠商：要換 Google、AWS、Microsoft 的語音服務，只要它提供 OpenAI 相容端點（或在閘道轉接）。
"""
import re

MAX_CHARS = 140  # 唸太長客戶記不住：超過就只唸前面幾句，其他留在畫面上

_DIGITS = "零一二三四五六七八九"


def _int_zh(n):
    """整數轉成好唸的中文（32000 → 三萬兩千）。超過一兆就照阿拉伯數字。"""
    n = int(n)
    if n == 0:
        return "零"
    if n >= 10 ** 12:
        return str(n)

    def four(x, lead):
        out, zero = "", False
        for unit, v in (("千", 1000), ("百", 100), ("十", 10), ("", 1)):
            d = x // v % 10
            if d:
                if zero:
                    out += "零"
                    zero = False
                w = "兩" if d == 2 and unit in ("千", "百") else _DIGITS[d]
                if unit == "十" and d == 1 and not out and lead:
                    w = ""  # 「十二」不唸「一十二」
                out += w + unit
            elif out:
                zero = True
        return out

    parts, first = [], True
    for unit, v in (("億", 10 ** 8), ("萬", 10 ** 4), ("", 1)):
        x = n // v % 10000
        if x:
            if parts and x < 1000:
                parts.append("零")
            seg = four(x, first)
            if unit and seg == "二":
                seg = "兩"
            parts.append(seg + unit)
            first = False
        elif parts:
            pass
    s = "".join(parts)
    return re.sub("零+", "零", s).rstrip("零")


def _num(m):
    raw = m.group(0).replace(",", "")
    try:
        if "." in raw:
            a, b = raw.split(".", 1)
            return _int_zh(a) + "點" + "".join(_DIGITS[int(c)] for c in b if c.isdigit())
        return _int_zh(raw)
    except ValueError:
        return m.group(0)


def say_numbers(t):
    """金額、百分比、日期改成好唸的寫法。"""
    t = re.sub(r"NT\$\s?([\d,]+(?:\.\d+)?)\s?([萬億])", lambda m: _num(re.match(r"[\d,.]+", m.group(1))) + m.group(2) + "元", t)  # NT$10 萬 → 十萬元（不是「十元萬」）
    t = re.sub(r"NT\$\s?([\d,]+(?:\.\d+)?)", lambda m: _num(re.match(r"[\d,.]+", m.group(1))) + "元", t)
    t = re.sub(r"([\d.]+)\s?%", lambda m: "百分之" + _num(re.match(r"[\d.]+", m.group(1))), t)
    t = re.sub(r"(?<![\d/])(\d{1,2})/(\d{1,2})(?![\d/])", lambda m: f"{_int_zh(m.group(1))}月{_int_zh(m.group(2))}日", t)
    t = re.sub(r"\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?", _num, t)
    t = t.replace("＋", "、").replace("～", "到").replace("~", "到")
    return re.sub(r"(?<=[^\x00-\x7f])\s+|\s+(?=[^\x00-\x7f])", "", t)  # 中文字旁邊的空白拿掉（唸起來不會斷）


def _clean(text):
    t = re.sub(r"\*\*([^*]+)\*\*", r"\1", text or "")
    t = re.sub(r"來源[：:][^。\n]*(?:。|$)", "", t)
    t = re.sub(r"[（(][^）)]*查核[^）)]*[）)]", "", t)
    t = t.replace("實際以官網公告為準。", "").replace("以官網公告為準。", "")
    lines = [re.sub(r"^\s*(?:[・•\-–]|\d+[.、)])\s*", "", ln).strip() for ln in t.split("\n")]
    t = "。".join(ln.rstrip("。；;，,") for ln in lines if ln)
    t = re.sub(r"[｜|]", "，", t)
    t = re.sub(r"\s*[✓✔]\s*", "，已完成", t)  # 任務清單的勾叉不要唸成符號
    t = re.sub(r"\s*[✗✕×]\s*", "，還沒完成", t)
    t = re.sub(r"([：:])，", r"\1", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t + ("。" if t and t[-1] not in "。？！?!" else "")


def spoken(blocks, actions=(), looked_up=False, risk="低"):
    """畫面上的回答 → 唸給客戶聽的版本（一段話）。blocks 是回覆的段落（kind：greet／p／cont／note／offer…）。"""
    blocks = blocks or []
    greet = next((b["text"] for b in blocks if b.get("kind") == "greet" and b.get("text")), "").rstrip("，,。 ")
    main = [b for b in blocks if b.get("kind") not in ("greet", "note", "offer", "followup") and b.get("text")]
    if not main:  # 整則回答就是核准文案（例如問「有沒有適合網購的卡」，回答只有一則推薦）：照原文唸，只把數字改成好唸的說法
        main = [b for b in blocks if b.get("kind") == "offer" and b.get("text")][:1]
    if not main:
        main = [b for b in blocks if b.get("kind") == "note" and b.get("text")][:1]  # 只有說明（例如官網原文）：唸第一段
    parts, cur = [], ""
    for b in main:
        if b.get("kind") == "cont" and cur:
            cur += b["text"]
        else:
            if cur:
                parts.append(cur)
            cur = b["text"]
    if cur:
        parts.append(cur)
    text = say_numbers("".join(_clean(p) for p in parts))
    text = re.sub(r"(?<![十百千萬零])二(?=[次張個位天期筆項種份])", "兩", text)
    if len(text) > MAX_CHARS:  # 太長只唸前面幾句（在句號切），其他留在畫面上
        out = ""
        for sent in re.split(r"(?<=[。？！])", text):
            if out and len(out) + len(sent) > MAX_CHARS:
                break
            out += sent
        text = (out or text[:MAX_CHARS]).rstrip("，") + "其他細節我放在畫面上了。"
    if not text:  # 沒有可以唸的內容：不要只唸一句「我幫您查了一下」就停住，請客戶看畫面
        return ((greet + "，") if greet else "") + "答案我放在畫面上了，請您看一下。"
    lead = ""
    if looked_up and risk != "高" and not text.startswith(("請先別擔心", "好的", "了解", "抱歉", "想先跟您確認")):
        lead = "我幫您查了一下，"  # 像真人一樣先回應一句，再講結果
    name = greet.replace("您好", "").strip("，, ")
    if greet and not (name and text.startswith(name)):  # 文案自己已經叫了客戶（「陳小姐，您近兩個月…」）就不再重複問候
        lead = greet + "，" + lead
    text = lead + text
    if any(("暫停" in a or "電子帳單" in a or "恢復" in a) for a in actions or ()) and "按" not in text:
        text += "需要的話，按畫面上的按鈕，確認後我才會幫您辦。"
    return text.replace("。。", "。")


def status(conn, hosted):
    """畫面要知道：可以用哪些語音方式、聲音會送到哪裡。"""
    st = conn.state.get("voice") or {}
    c = conn.state["cloud"]
    host = re.sub(r"^https?://", "", c.get("base_url") or "").split("/")[0]
    server_ok = conn.speech() is not None
    stt = bool(server_ok and st.get("stt_model"))
    tts = bool(server_ok and st.get("tts_model"))
    return {"browser": bool(st.get("browser")), "stt": stt, "tts": tts, "stt_model": st.get("stt_model", ""), "tts_model": st.get("tts_model", ""),
            "tts_voice": st.get("tts_voice", ""), "hosted": bool(hosted),
            "where": {"server": f"行內模型端點（{host}）" if host else "",
                      "browser_stt": "瀏覽器的語音辨識（Chrome 會把聲音送到 Google、Edge 送到 Microsoft 的雲端）",
                      "browser_tts": "這台電腦的中文語音（本機唸，不送出去）"}}
