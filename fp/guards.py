"""護欄：輸入、輸出與政策旗標。

護欄本身是設定（guardrails 集合），依 type 決定在哪一步生效：
  input_pii     進入模型與紀錄前，遮蔽卡號、帳號、身分證字號、手機（內建偵測＋設定裡的 patterns）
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


# ── 個資偵測 ──────────────────────────────────────────────
# 比對前先做一份「對齊原文」的正規化：全形轉半形、國字數字（連續 8 個以上才轉，避免「一張卡」被誤判）轉阿拉伯數字；
# 數字之間容許空白、橫線、點、底線、斜線等分隔。找到後回到原文的位置遮蔽，所以客戶寫法怎麼變都蓋得到。
_CN_DIGIT = {"〇": "0", "零": "0", "○": "0", "Ｏ": "0", "一": "1", "壹": "1", "么": "1", "二": "2", "貳": "2", "兩": "2", "三": "3", "參": "3", "叁": "3",
             "四": "4", "肆": "4", "五": "5", "伍": "5", "六": "6", "陸": "6", "七": "7", "柒": "7", "八": "8", "捌": "8", "九": "9", "玖": "9"}
_SEP = r"[\s\-_.\/\\‐‑–—~～·・|]{0,3}"
_CN_RUN = re.compile("(?:[" + "".join(_CN_DIGIT) + "0-9]" + _SEP + "){7,}[" + "".join(_CN_DIGIT) + "0-9]")
_DIGIT_RUN = re.compile(r"(?<![0-9A-Za-z])(\+?)[0-9](?:" + _SEP + "[0-9])+(?![0-9])")
_TW_ID = re.compile(r"(?<![0-9A-Za-z])[A-Za-z]" + _SEP + "[1289A-Da-d](?:" + _SEP + "[0-9]){8}(?![0-9])")
CN_MIN = 8  # 國字數字至少連續幾個才當成號碼


def _aligned(text):
    """回傳和原文等長的正規化字串（一個字對一個字），方便把找到的位置對回原文。"""
    out = []
    for ch in text:
        n = unicodedata.normalize("NFKC", ch)
        out.append(n if len(n) == 1 else ch)
    s = "".join(out)
    if any(c in _CN_DIGIT for c in s):
        buf = list(s)
        for m in _CN_RUN.finditer(s):
            if sum(1 for c in m.group(0) if c in _CN_DIGIT or c.isdigit()) >= CN_MIN:
                for i in range(m.start(), m.end()):
                    buf[i] = _CN_DIGIT.get(buf[i], buf[i])
        s = "".join(buf)
    return s


def luhn(digits):
    total = 0
    for i, c in enumerate(reversed(digits)):
        n = int(c) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def tw_id_valid(code):
    """身分證字號檢查碼（舊式居留證第二碼是英文字母，另外處理）。"""
    letters = "ABCDEFGHJKLMNPQRSTUVXYWZIO"
    code = code.upper()
    if len(code) != 10 or code[0] not in letters or not code[1:].isdigit():
        return False
    n = letters.index(code[0]) + 10
    w = [1, 9, 8, 7, 6, 5, 4, 3, 2, 1, 1]
    nums = [n // 10, n % 10] + [int(c) for c in code[1:]]
    return sum(a * b for a, b in zip(w, nums)) % 10 == 0


def _classify(plus, digits):
    """一串數字是哪一種個資；不是就回 None。"""
    L = len(digits)
    if digits.startswith("8869") and L == 12 or plus and digits.startswith("886") and 11 <= L <= 12:
        return "手機號碼"
    if L == 10 and digits.startswith("09"):
        return "手機號碼"
    if 13 <= L <= 19:
        return "卡號" if luhn(digits) or L in (15, 16) else "帳號"
    if L > 19:
        return "卡號"  # 好幾組號碼連在一起：整串遮掉
    return None


def find_pii(cfg, text):
    """找出文字裡的個資，回傳 [(開始, 結束, 種類)]（原文位置）。設定裡的 patterns 也一起比對。"""
    text = text or ""
    s, spans = _aligned(text), []
    if _on(cfg, "input_pii"):
        for m in _TW_ID.finditer(s):
            spans.append((m.start(), m.end(), "身分證字號"))
        for m in _DIGIT_RUN.finditer(s):
            if any(a < m.end() and m.start() < b for a, b, _ in spans):
                continue
            label = _classify(m.group(1), re.sub(r"[^0-9]", "", m.group(0)))
            if label:
                spans.append((m.start(), m.end(), label))
    for g in _on(cfg, "input_pii"):
        for p in g.get("patterns", []):
            for m in re.finditer(p["regex"], s):
                if not any(a < m.end() and m.start() < b for a, b, _ in spans):
                    spans.append((m.start(), m.end(), p["label"]))
    return sorted(spans)


def mask_pii(cfg, text):
    spans, hits, out, last = find_pii(cfg, text), [], [], 0
    for a, b, label in spans:
        if a < last:
            continue
        out.append(text[last:a] + f"［{label}已遮蔽］")
        hits.append(label)
        last = b
    out.append((text or "")[last:])
    return "".join(out), hits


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
