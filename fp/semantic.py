"""語意層：把客戶的口語對到銀行的概念。

詞庫（glossary）裡每個概念有一組同義詞。這裡做的事很單純：找出問題裡出現了哪些概念、
抽出金額與期數，並把「對不到的詞」留下來，回流給維護團隊歸入。
之後可以把比對換成向量模型或語言模型，介面不變。
"""
import functools
import re

_AMT_WAN = re.compile(r"(\d+(?:\.\d+)?)\s*萬")
_AMT_K = re.compile(r"(\d+)\s*千")
_AMT_N = re.compile(r"(\d{4,7})")
_PERIODS = re.compile(r"(\d+)\s*期")
_AMT_WAN_TAIL = re.compile(r"\s*(?:(\d)\s*千|(\d)(?![\d.千百萬]))")
_AMT_WAN_TAIL_CN = re.compile(r"([一二兩三四五六七八九])(?:千|(?![十百千萬零一二兩三四五六七八九]))")
_AMT_WAN_CN = re.compile(r"([一二兩三四五六七八九十]{1,4})\s*萬")
_CN_N = {"一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_num(t):
    """十、二十、三十五、兩 這類一到九十九的國字數字。"""
    if "十" in t:
        a, _, b = t.partition("十")
        return (_CN_N.get(a, 1) if a else 1) * 10 + (_CN_N.get(b, 0) if b else 0)
    return _CN_N.get(t, 0) if len(t) == 1 else 0


@functools.lru_cache(maxsize=4096)
def _edge(s):
    """英數說法要整個字對到：「etf」不能對到「Netflix」、「0050」不能對到「10050」（中文前後不算字的一部分）。"""
    head = r"(?<![a-z0-9])" if re.match(r"[a-z0-9]", s) else ""
    tail = r"(?![a-z0-9])" if re.search(r"[a-z0-9]$", s) else ""
    return re.compile(head + re.escape(s) + tail) if head or tail else None


def _has(text, s):
    rx = _edge(s)
    return bool(rx.search(text)) if rx else s in text


def _drop(text, s):
    rx = _edge(s)
    return rx.sub(" ", text) if rx else text.replace(s, " ")


def understand(cfg, text):
    low = text.lower()
    # 卡名與「用特色指卡」的說法先拿掉再比對概念：「DAWHO現金回饋信用卡年費多少」「現金回饋那張年費」問的是年費，不是回饋
    from .tools import nick_phrases
    cardish = [str(p.get("name", "")).lower() for p in cfg.get("products", {}).values() if len(str(p.get("name", ""))) >= 4] + nick_phrases(cfg, text)
    for w in sorted(set(cardish), key=len, reverse=True):
        low = low.replace(w, " ")
    rest = low
    hits = []
    pairs = []
    for g in cfg.get("glossary", {}).values():
        for s in g.get("synonyms", []):
            pairs.append((s.lower(), g))
    pairs.sort(key=lambda p: -len(p[0]))
    seen = set()
    for s, g in pairs:
        if s and _has(low, s):
            if g["id"] not in seen:
                seen.add(g["id"])
                hits.append({"id": g["id"], "name": g["name"], "kind": g["kind"], "said": s, "value": g.get("value")})
            rest = _drop(rest, s)

    periods = None
    m = _PERIODS.search(text)
    if m:
        periods = int(m.group(1))
    amount = None
    amt_text = re.sub(r"(?<=\d),(?=\d{3})", "", _PERIODS.sub(" ", text))  # 「30,000」
    m = _AMT_WAN.search(amt_text)
    mc = _AMT_WAN_CN.search(amt_text)
    if m:
        amount = float(m.group(1)) * 10000
        tail = _AMT_WAN_TAIL.match(amt_text, m.end())  # 「2萬5」「2萬5千」＝25,000（萬後面只接一位數是千位）
        if tail:
            amount += int(tail.group(1) or tail.group(2)) * 1000
    elif mc and _cn_num(mc.group(1)):
        amount = _cn_num(mc.group(1)) * 10000
        tail = _AMT_WAN_TAIL_CN.match(amt_text, mc.end())  # 「一萬五」「兩萬五千」
        if tail:
            amount += _CN_N[tail.group(1)] * 1000
    else:
        m = _AMT_K.search(amt_text)
        if m:
            amount = int(m.group(1)) * 1000
        else:
            m = _AMT_N.search(amt_text)
            if m:
                amount = int(m.group(1))

    stop = cfg.get("settings", {}).get("semantic", {}).get("stopwords", [])
    for w in sorted(stop, key=len, reverse=True):
        rest = rest.replace(w, " ")
    unknown = [w for w in re.split(r"[\s\d.]+", rest) if len(w) >= 2]

    def first(kind):
        for h in hits:
            if h["kind"] == kind:
                return h["value"]
        return None

    return {"hits": hits, "ids": [h["id"] for h in hits], "kinds": [h["kind"] for h in hits],
            "region": first("地區"), "category": first("消費類別"), "time": first("時間"),
            "amount": amount, "periods": periods, "unknown": unknown}


def suggest_concept(cfg, term):
    """幫待歸入的新說法猜一個概念（PoC 用對照表模擬向量模型的建議）。"""
    hints = cfg.get("settings", {}).get("semantic", {}).get("hints", {})
    return hints.get(term)


# ---------------------------------------------------------------- 錯字容錯
# 客戶打字常用同音字（「幣陪卡的貴兵室」）。只對「名詞」做：商品名稱、活動名稱、地區與消費類別的說法、權益名稱。
# 規則刻意保守：三個字以上、只差中間的一個字、那個字不是虛詞、候選只有一個、那一段本身不是詞庫或知識庫裡的名稱。
# 寧可改不到（「大護卡」「日笨」改不到，交給知識缺口回報）也不要改錯。
# 問法（「繳多少」「哪張卡」）不做，避免把「這張卡」改成「哪張卡」這種誤判。
FUZZY_CONCEPTS = ("BENEFIT", "PICKUP")
FUZZY_KINDS = ("地區", "消費類別")
_FUNC = set("這那哪此該每各本上下前後的了嗎呢吧啊我你他她它們有沒是不在要會能可也都就還再很太多少幾什麼怎")
_CJK = re.compile(r"^[一-鿿]+$")


def _vocab(cfg):
    words = set()
    for g in cfg.get("glossary", {}).values():
        if g.get("kind") in FUZZY_KINDS or g.get("id") in FUZZY_CONCEPTS:
            words.update(s for s in g.get("synonyms", []))
    for p in cfg.get("products", {}).values():
        words.update(w.replace(" ", "") for w in (p.get("short", ""), p.get("name", "")))
    for c in cfg.get("campaigns", {}).values():
        words.add(c.get("name", "").replace(" ", ""))
    return {w for w in words if len(w) >= 3 and _CJK.match(w)}


def _known(cfg):
    """所有「本來就是正確名稱」的詞：知識庫筆記的標題與別名（例如「保倍卡」是另一張真的卡，不能改成「幣倍卡」）。"""
    from . import knowledge
    out = set()
    for n in cfg.get("notes", {}).values():
        for x in knowledge.named_by(n):
            x = (x or "").replace(" ", "")
            out.add(x)
            if x.startswith("永豐"):
                out.add(x[2:])
    return {w for w in out if len(w) >= 2}


def correct(cfg, text):
    """回傳（改過的文字, [(原字, 改成)]）。沒有把握就不改。"""
    vocab = _vocab(cfg)
    if not vocab or not text:
        return text, []
    protect = vocab | _known(cfg)
    exact = [(i, i + len(w)) for w in protect for i in range(len(text)) if text.startswith(w, i)]
    fixes, out = [], text
    for L in sorted({len(w) for w in vocab}, reverse=True):
        words = [w for w in vocab if len(w) == L]
        i = 0
        while i + L <= len(out):
            win = out[i:i + L]
            if win in protect or any(a < i + L and i < b for a, b in exact) or not _CJK.match(win):
                i += 1
                continue
            cands = []
            for w in words:
                diff = [k for k in range(L) if w[k] != win[k]]
                if len(diff) == 1 and 0 < diff[0] < L - 1 and win[diff[0]] not in _FUNC:  # 只改中間的字：頭尾不同多半是另一個真的詞（東海道≠北海道、貴賓卡≠貴賓室）
                    cands.append(w)
            if len(set(cands)) == 1:
                fixes.append((win, cands[0]))
                out = out[:i] + cands[0] + out[i + L:]
                exact.append((i, i + L))
                i += L
            else:
                i += 1
    return out, fixes
