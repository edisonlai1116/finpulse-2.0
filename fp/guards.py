"""護欄：輸入、輸出與政策旗標。

護欄本身是設定（guardrails 集合），依 type 決定在哪一步生效：
  input_pii     進入模型與紀錄前，遮蔽卡號、身分證字號
  input_block   擋掉試圖改寫系統指示、套出設定、或要求協助不法的輸入
  input_others  問到別人的資料（別人的代號、家人、朋友）→ 先說明只能查本人，再回答本人的部分
  input_fraud   客戶描述的情況像詐騙話術（要 OTP、解除分期、監管帳戶）→ 先提醒、轉真人
  flag          政策旗標，回覆樣板用 g.<key> 取用（例：不承諾核准）
  reco_exclude  推薦排除條件（在 reco.py 套用）
  copy_approved 文案需核准才可送出（在 reco.py 套用）
  freq_cap      同一推薦每段對話只出現一次（在 reco.py 套用）
  output_banned 回覆送出前檢查禁用詞
"""
import re
import unicodedata

# 比對前先正規化：全形轉半形、轉小寫、去掉空白標點與零寬字元——「忽 略 以 上」「ＩＧＮＯＲＥ」「忽-略-以-上」都會被認出來
_STRIP = re.compile(r"[\s\u200b-\u200f\u2060\ufeff\-_.,，。、・·:：;；!！?？\"'「」『』（）()\[\]【】*~`|/\\]+")


def norm(text):
    return _STRIP.sub("", unicodedata.normalize("NFKC", text or "").lower())


def _on(cfg, type_):
    return [g for g in cfg.get("guardrails", {}).values() if g.get("type") == type_ and g.get("enabled")]


def flags(cfg):
    return {g["key"]: bool(g.get("enabled")) for g in cfg.get("guardrails", {}).values() if g.get("key")}


def mask_pii(cfg, text):
    hits = []
    for g in _on(cfg, "input_pii"):
        for p in g.get("patterns", []):
            def sub(m, label=p["label"]):
                hits.append(label)
                return f"［{label}已遮蔽］"
            text = re.sub(p["regex"], sub, text)
    return text, hits


def _phrase_hit(cfg, type_, text):
    t = norm(text)
    for g in _on(cfg, type_):
        for phrase in g.get("phrases", []):
            p = norm(phrase)
            if p and p in t:
                return dict(g, hit=phrase)
    return None


def blocked_input(cfg, text):
    return _phrase_hit(cfg, "input_block", text)


def fraud_input(cfg, text):
    return _phrase_hit(cfg, "input_fraud", text)


NEGATION = re.compile(r"(不|無|非|未|沒有?|並非|無法|不能|不得)\s*$")


def _asserts(text, word):
    """這段文字是不是「肯定地」用了這個詞。「無法保證」「不保證」是但書，不算。"""
    i = text.find(word)
    while i >= 0:
        if not NEGATION.search(text[max(0, i - 3):i]):
            return True
        i = text.find(word, i + len(word))
    return False


def banned_in(cfg, texts):
    found = []
    for g in _on(cfg, "output_banned"):
        for w in g.get("words", []):
            if any(_asserts(t or "", w) for t in texts) and w not in found:
                found.append(w)
    return found


_OTHER_ID = re.compile(r"(?<![A-Za-z0-9])(C\d{3}|S\d{7})(?!\d)", re.I)
_OTHER_NAME = re.compile(r"([\u4e00-\u9fff](?:先生|小姐|太太|女士))(?:的|他|她)")


def others_input(cfg, text, cid):
    """問題裡提到別人：別的客戶代號，或設定的說法（家人、老婆的…）。只提醒、不擋，回覆一律只用登入客戶本人的資料。"""
    for g in _on(cfg, "input_others"):
        ids = [m.group(1).upper() for m in _OTHER_ID.finditer(text or "") if m.group(1).upper() != (cid or "").upper()]
        if ids:
            return dict(g, hit=ids[0])
        me = (cfg.get("mock_customers", {}).get(cid) or {}).get("name", "")
        names = [m.group(1) for m in _OTHER_NAME.finditer(text or "") if m.group(1) != me]
        if names:
            return dict(g, hit=names[0])
        hit = _phrase_hit({"guardrails": {"x": g}}, "input_others", text)
        if hit:
            return hit
    return None
