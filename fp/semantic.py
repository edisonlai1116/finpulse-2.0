"""語意層：把客戶的口語對到銀行的概念。

詞庫（glossary）裡每個概念有一組同義詞。這裡做的事很單純：找出問題裡出現了哪些概念、
抽出金額與期數，並把「對不到的詞」留下來，回流給維護團隊歸入。
之後可以把比對換成向量模型或語言模型，介面不變。
"""
import re

_AMT_WAN = re.compile(r"(\d+(?:\.\d+)?)\s*萬")
_AMT_K = re.compile(r"(\d+)\s*千")
_AMT_N = re.compile(r"(\d{4,7})")
_PERIODS = re.compile(r"(\d+)\s*期")


def understand(cfg, text):
    low = text.lower()
    rest = low
    hits = []
    pairs = []
    for g in cfg.get("glossary", {}).values():
        for s in g.get("synonyms", []):
            pairs.append((s.lower(), g))
    pairs.sort(key=lambda p: -len(p[0]))
    seen = set()
    for s, g in pairs:
        if s and s in low:
            if g["id"] not in seen:
                seen.add(g["id"])
                hits.append({"id": g["id"], "name": g["name"], "kind": g["kind"], "said": s, "value": g.get("value")})
            rest = rest.replace(s, " ")

    periods = None
    m = _PERIODS.search(text)
    if m:
        periods = int(m.group(1))
    amount = None
    amt_text = _PERIODS.sub(" ", text)
    m = _AMT_WAN.search(amt_text)
    if m:
        amount = float(m.group(1)) * 10000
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
