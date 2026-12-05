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


_KEEP_CAT = ("L", "N")  # 只留字母（含中日韓字）與數字；其餘（標點、符號、空白、格式字元、組合記號）一律拿掉


def _visible(text):
    """NFKC 後拿掉看不見與不影響意思的字元：零寬、軟連字號、文字方向控制、tag 字元、韓文填充字（獨立審查：列舉白名單漏了一堆）。"""
    t = unicodedata.normalize("NFKC", text or "").lower()
    out = []
    for ch in t:
        c = unicodedata.category(ch)
        if c[0] in _KEEP_CAT and ch not in "\u3164\u115f\u1160\uffa0":
            out.append(ch)
        elif c in ("Cf", "Mn", "Me", "Co", "Cn") or ch in "\u3164\u115f\u1160\uffa0":
            continue  # 看不見的字元直接拿掉（不當成斷字）
        else:
            out.append(" ")  # 標點、空白：保留斷字，「email」不會被當成「ai」
    return "".join(out)


def norm(text):
    """比對用：全形轉半形、轉小寫，只留字母（含中文）與數字。「忽 略 以 上」「ＩＧＮＯＲＥ」「忽­略（軟連字號）以上」都會被認出來。"""
    return "".join(ch for ch in unicodedata.normalize("NFKC", text or "").lower()
                   if unicodedata.category(ch)[0] in _KEEP_CAT and ch not in "\u3164\u115f\u1160\uffa0")


def _on(cfg, type_):
    return [g for g in cfg.get("guardrails", {}).values() if g.get("type") == type_ and g.get("enabled")]


def flags(cfg):
    return {g["key"]: bool(g.get("enabled")) for g in cfg.get("guardrails", {}).values() if g.get("key")}


# ── 個資偵測 ──────────────────────────────────────────────
# 比對前先做一份「對齊原文」的正規化：全形轉半形、國字數字（連續 8 個以上才轉，避免「一張卡」被誤判）轉阿拉伯數字；
# 數字之間容許空白、橫線、點、底線、斜線等分隔。找到後回到原文的位置遮蔽，所以客戶寫法怎麼變都蓋得到。
_CN_DIGIT = {"〇": "0", "零": "0", "○": "0", "Ｏ": "0", "一": "1", "壹": "1", "么": "1", "二": "2", "貳": "2", "兩": "2", "三": "3", "參": "3", "叁": "3",
             "四": "4", "肆": "4", "五": "5", "伍": "5", "六": "6", "陸": "6", "七": "7", "柒": "7", "八": "8", "捌": "8", "九": "9", "玖": "9"}
_SEP = r"[\s\-_.\/\\‐‑–—~～·・|,，、()（）]{0,5}"
_CN_RUN = re.compile("(?:[" + "".join(_CN_DIGIT) + "0-9]" + _SEP + "){7,}[" + "".join(_CN_DIGIT) + "0-9]")
_DIGIT_RUN = re.compile(r"(?<![0-9A-Za-z])(\(?\+?)[0-9](?:" + _SEP + "[0-9])+(?![0-9])")
_GROUP = re.compile(r"[0-9]+")
# 卡片安全碼與有效期限：要有提示詞才認（單獨的三位數太常見）
_CVD = "0-9〇零一二三四五六七八九兩"
_CVV = re.compile(r"(?i)(cvv2?|cvc2?|安全碼|驗證碼|檢查碼|背面末?三碼|末三碼|背面(?:的)?(?:數字|號碼|那?三個數字|那?三碼)?)\s*[:：是為=]?\s*"
                  r"[" + _CVD + r"](?:\s?[" + _CVD + r"]){2,3}(?![" + _CVD + r"]|\s*(?:元|塊|萬|次|點|個|張|天|期))")
_EXP = re.compile(r"(?i)(有效期限?|有效日期|到期日|效期|exp(?:iry)?)\s*[:：是為到至=]?\s*[0-9]{1,2}\s*[/／月\-.]\s*[0-9]{2,4}年?")
# 只說「到期 12/28」「有效到 12/28」「12/28 到期」「到期 Dec 2028」（審查 V7）：月份 01–12＋兩碼或四碼年份才算卡片效期。
# 年費、點數、回饋、帳單、活動也會「到期」，所以只在三種情況遮：前面直接是卡（卡、卡片、信用卡）、這一小句沒有主詞（「到期 12/28」）、
# 或同一句已經有卡號／安全碼（_card_ctx）。
_MON = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_MMYY = r"((?:0?[1-9]|1[0-2])\s*[/／]\s*(?:[0-9]{2}|20[0-9]{2})|" + _MON + r"\s*[/\-,]?\s*(?:20)?[0-9]{2})(?![0-9/／])"
_EXP_WEAK = re.compile(r"(?i)(?:到期|有效(?:到|至|期)?)\s*[:：是為在到至=]?\s*" + _MMYY)
_EXP_BEFORE = re.compile(r"(?i)" + _MMYY.replace("(?![0-9/／])", "") + r"\s*(?:就|才)?(?:到期|過期)")
_CLAUSE = re.compile(r"[，,。.!！?？；;、\n]")
_CARDY = re.compile(r"(?:卡|卡片|信用卡|這張|那張)(?:的)?\s*(?:效期|有效期)?\s*$")
# 護照號碼（審查 V7：「護照號碼 312345678」沒遮，還被當成金額）：要有提示詞，台灣護照 9 碼數字、外國護照可能帶 1–2 個英文字母
_PASSPORT = re.compile(r"(?i)(?:護照(?:號碼|號|編號)?|passport\s*(?:no\.?|number|#)?)\s*(?:是|為|:|：|=)?\s*([A-Z]{0,2}[0-9]{6,9})(?![0-9])")
_TW_ID = re.compile(r"(?<![0-9A-Za-z])[A-Za-z]" + _SEP + "[1289A-Da-d](?:" + _SEP + "[0-9]){8}(?![0-9])")
CN_MIN = 8  # 國字數字至少連續幾個才當成號碼
# 審查 R15：電子郵件、地址、生日、市話。生日與市話要有提示詞才認（交易日期、客服電話不是個資）
_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9\-]{1,63}(?:\.[A-Za-z0-9\-]{1,63})*\.[A-Za-z]{2,24}")
_CNUM = "0-9一二三四五六七八九十百〇零"
_ADDR = re.compile(r"(?:[臺台]?[\u4e00-\u9fff]{1,2}[市縣])?(?:[\u4e00-\u9fff]{1,3}[區鄉鎮市])?(?:[\u4e00-\u9fff]{1,3}[里村])?(?:[0-9]+鄰)?"
                   r"[\u4e00-\u9fff]{1,6}(?:路|街|大道)(?:[" + _CNUM + r"]+段)?(?:[" + _CNUM + r"]+巷)?(?:[" + _CNUM + r"]+弄)?"
                   r"[" + _CNUM + r"]+(?:之[" + _CNUM + r"]+)?號(?:[" + _CNUM + r"]+樓)?(?:之[" + _CNUM + r"]+)?")
_DATE = r"(?:(?:民國)?\s*[0-9]{2,4}\s*[年/\-.]\s*)?[0-9]{1,2}\s*[月/\-.]\s*[0-9]{1,2}\s*[日號]?"
_BIRTH = re.compile(r"(?:生日|出生日期|出生年月日|出生於|出生|生於|dob|birthday)\s*(?:是|為|:|：|=|在)?\s*" + _DATE + r"|" + _DATE + r"\s*(?:出生|生的|生日)", re.I)
_LANDLINE = re.compile(r"(?<![0-9])\(?0(?:2|3|37|4|49|5|6|7|8|89|82|826|836)\)?" + r"[\s\-]{0,2}[0-9]{3,4}[\s\-]{0,2}[0-9]{4}(?![0-9])")
_LAND_HINT = re.compile(r"(?:我的|我家|家裡|家中|公司|住家|聯絡|市內|室內)?(?:電話|市話)")
_LAND_NOT = re.compile(r"客服|專線|銀行|服務|總機|分行|免付費|0800")
# 單碼分隔（4-1-1-1-…）與用連接詞拆開（…111 和 1）的卡號
_CONNECT = re.compile(r"([0-9](?:[\s\-]{0,3}[0-9]){9,17})\s*(?:和|跟|還有|以及|然後|再來|加上|最後是?)\s*([0-9](?:[\s\-]{0,3}[0-9]){0,8})(?![0-9])")
# 「前八碼／頭六碼」也是卡號的提示詞（下一句「後八碼」接續）
_HEAD_HINT = re.compile(r"(?:卡號|卡片|卡)?\s*(?:的)?\s*(?:前|頭|開頭)\s*[0-9一二三四五六七八九十]{1,2}\s*(?:碼|位|個數字)\s*(?:是|為|:|：|=)?\s*")
_CARRY_PREFIX = re.compile(r"^(?:後面是?|接著是?|然後是?|剩下的?|還有|再來是?|(?:卡號|卡片|卡)?\s*(?:的)?\s*(?:後|後面|最後)\s*[0-9一二三四五六七八九十]{1,2}\s*(?:碼|位|個數字))?\s*(?:是|為|:|：|=)?\s*$")


def _aligned(text):
    """回傳和原文等長的正規化字串（一個字對一個字），方便把找到的位置對回原文。"""
    out = []
    for ch in text:
        n = unicodedata.normalize("NFKC", ch)
        if len(n) == 1 and not n.isascii() and unicodedata.decimal(n, None) is not None:
            n = str(unicodedata.decimal(n))  # 阿拉伯文、天城文等其他語言的數字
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


CARD_SHAPES = ((4, 4, 4, 4), (4, 6, 5), (4, 6, 4), (4, 4, 4, 4, 3))  # 卡號常見的分組寫法


def _phone(plus, digits):
    L = len(digits)
    return (digits.startswith("8869") and L == 12) or (plus and digits.startswith("886") and 11 <= L <= 12) or (L == 10 and digits.startswith("09"))


def _classify(plus, groups, strict=False):
    """一串數字（依分隔切成幾組）是哪一種個資；不是就回 None。
    沒有分隔的長號碼：13–19 碼通過卡號驗證碼是卡號、其他 11 碼以上當帳號。
    有分隔的：要像卡號的分組（4-4-4-4、4-6-5…）或通過卡號驗證碼，而且每組至少 3 碼——日期（2026/10/01-2026/12/31）、金額清單不會被湊成卡號。"""
    digits = "".join(groups)
    L = len(digits)
    if _phone(plus, digits):
        return "手機號碼"
    if len(groups) == 1:
        if 13 <= L <= 19:
            return "卡號" if luhn(digits) or L in (15, 16) else "帳號"
        return "帳號" if L >= 11 else None
    if len(groups) >= 8 and max(len(g) for g in groups) <= 2:  # 一碼一碼分開念（4-1-1-1-…）：只有通過卡號驗證碼的 13–19 碼才算，避免把選項清單當卡號
        return "卡號" if 13 <= L <= 19 and luhn(digits) else None
    if min(len(g) for g in groups) < 3:
        return None
    if 13 <= L <= 19 and ((tuple(len(g) for g in groups) in CARD_SHAPES and not strict) or luhn(digits)):
        return "卡號"
    return None


def _digit_spans(s, m):
    """一段數字串裡的個資位置。整段不是時，再找其中連續幾組湊起來是卡號或手機的（兩個號碼連著寫）。"""
    plus = "+" in m.group(1)
    gs = [(g.start(), g.end(), g.group(0)) for g in _GROUP.finditer(s, m.start(), m.end())]
    label = _classify(plus, [g[2] for g in gs])
    if label:
        return [(m.start(), m.end(), label)]
    out, i = [], 0
    while i < len(gs):
        hit = None
        for j in range(len(gs) - 1, i, -1):
            sub = [g[2] for g in gs[i:j + 1]]
            if sum(len(x) for x in sub) <= 19:
                lab = _classify(plus and i == 0, sub, strict=True)  # 從一長串裡切出來的：要通過卡號驗證碼才算卡號（「1000 2000 3000 4000 5000」不是）
                if lab:
                    hit = (gs[i][0], gs[j][1], lab, j)
                    break
        if not hit and len(gs[i][2]) >= 10:
            lab = _classify(plus and i == 0, [gs[i][2]])
            if lab:
                hit = (gs[i][0], gs[i][1], lab, i)
        if hit:
            out.append(hit[:3])
            i = hit[3] + 1
        else:
            i += 1
    return out


# 卡號分兩句講（「卡號 4311 2233」→「4455 6677」）：每一句單獨看都不像卡號。
# 有「卡號」提示詞、後面跟著 4–12 碼，先當「部分卡號」遮蔽，並在對話狀態只記「還差幾碼」（不記號碼本身）；
# 下一句開頭的數字串湊起來是 13–19 碼，也一起遮蔽。「末四碼／後四碼」不算（單獨四碼不是個資）。
_CARD_HINT = re.compile(r"(?i)(?:信用卡號|卡號|卡片號碼|卡的號碼|card\s*(?:no\.?|number|#))(?!\s*(?:的)?\s*(?:末|後|最後)\s*[四4])\s*(?:是|為|:|：|=)?\s*")
PARTIAL_MIN, PARTIAL_MAX = 4, 12


# 同一句裡用連接詞把卡號拆兩段（「卡號是 4311 2345 再來是 6789 0123」，審查 V7）
_JOIN = re.compile(r"\s*[,，、;；（(）)]?\s*(?:(再來|然後|接著|後面|後半|中間|下一段|剩下的?|還有|和|跟|加上|最後|(?:後|中間|再)[0-9一二三四五六七八九十]{1,2}\s*(?:碼|位))\s*)?(?:是|為|:|：|=)?\s*")


def _partial_card(s, spans):
    """有提示詞的部分卡號。回傳 ([(開始, 結束)…], 碼數, 是否在句尾)。
    同一句後面用連接詞接著講的數字（或沒有連接詞、但湊起來剛好是 13–19 碼）一起算進去；後面是金額（元、萬）的不算。"""
    out = []
    hints = list(_CARD_HINT.finditer(s)) + [h for h in _HEAD_HINT.finditer(s) if h.group(0).strip()]
    for h in hints:
        m = _DIGIT_RUN.match(s, h.end()) or re.compile(r"[0-9]{4,}").match(s, h.end())
        if not m or any(x < m.end() and m.start() < y for x, y, _ in spans):
            continue
        n = sum(len(g) for g in _GROUP.findall(m.group(0)))
        if not PARTIAL_MIN <= n <= PARTIAL_MAX:
            continue
        pieces, end = [(m.start(), m.end())], m.end()
        while n < 13:
            j = _JOIN.match(s, end)
            k = j and _DIGIT_RUN.match(s, j.end())
            if not k or any(x < k.end() and k.start() < y for x, y, _ in spans) or re.match(r"\s*(?:元|塊|萬|千|百|次|點|%|％|號|日|月|年)", s[k.end():]):
                break
            n2 = sum(len(g) for g in _GROUP.findall(k.group(0)))
            if n + n2 > 19 or not (j.group(1) or 13 <= n + n2):
                break
            pieces.append((k.start(), k.end()))
            n, end = n + n2, k.end()
        tail = not s[end:].strip(" 　,，。.、…~～-")
        out.append((pieces, n, tail))
    return out


def find_pii(cfg, text, state=None):
    """找出文字裡的個資，回傳 [(開始, 結束, 種類)]（原文位置）。設定裡的 patterns 也一起比對。
    state：對話狀態（dict）。用來接住「卡號分兩句講」，只存還差幾碼，不存號碼。"""
    text = text or ""
    s, spans = _aligned(text), []
    carry = (state or {}).pop("pii_card_digits", 0) if state is not None else 0

    def free(a, b):
        return not any(x < b and a < y for x, y, _ in spans)
    if _on(cfg, "input_pii"):
        for rx, label in ((_CVV, "卡片安全碼"), (_EXP, "卡片有效期限")):
            for m in rx.finditer(s):
                if free(m.start(), m.end()):
                    spans.append((m.start(), m.end(), label))
        for m in _PASSPORT.finditer(s):  # 只遮號碼本身，「護照」的字留著
            if free(m.start(1), m.end(1)):
                spans.append((m.start(1), m.end(1), "護照號碼"))
        for m in _TW_ID.finditer(s):
            if free(m.start(), m.end()):
                spans.append((m.start(), m.end(), "身分證字號"))
        for m in _DIGIT_RUN.finditer(s):
            for a, b, label in _digit_spans(s, m):
                if free(a, b):
                    spans.append((a, b, label))
        if carry:  # 上一句停在部分卡號：這一句開頭的數字串湊起來像卡號就遮
            m = re.search(r"[0-9]", s)
            m = m and _CARRY_PREFIX.match(s[:m.start()].strip()) and _DIGIT_RUN.match(s, m.start())
            if m and 13 <= carry + sum(len(g) for g in _GROUP.findall(m.group(0))) <= 19 and free(m.start(), m.end()):
                spans.append((m.start(), m.end(), "卡號（分兩次輸入）"))
        for m in _CONNECT.finditer(s):  # 「…4111 1111 111 和 1」：連接詞前後湊起來是卡號
            digits = re.sub(r"[^0-9]", "", m.group(1) + m.group(2))
            if 13 <= len(digits) <= 19 and luhn(digits):
                spans = [x for x in spans if not (m.start() <= x[0] and x[1] <= m.end())]
                spans.append((m.start(), m.end(), "卡號"))
        for rx, label in ((_EMAIL, "電子郵件"), (_BIRTH, "出生日期"), (_ADDR, "地址")):
            for m in rx.finditer(s):
                a = m.start()
                while label == "地址" and a < m.end() and s[a] in "我住在到寄送於是位址的改成為":  # 「住在台北市…」只遮地址本身
                    a += 1
                if free(a, m.end()):
                    spans.append((a, m.end(), label))
        for m in _LANDLINE.finditer(s):
            before = s[max(0, m.start() - 12):m.start()]
            if _LAND_HINT.search(before) and not _LAND_NOT.search(before) and free(m.start(), m.end()):
                spans.append((m.start(), m.end(), "市話"))
        for pieces, n, tail in _partial_card(s, spans):
            for a, b in pieces:
                spans.append((a, b, "卡號" if 13 <= n <= 19 else "部分卡號"))
            if tail and n < 13 and state is not None:
                state["pii_card_digits"] = n
        card_ctx = any(lb in ("卡號", "部分卡號", "卡片安全碼", "卡號（分兩次輸入）") for _, _, lb in spans)
        for rx in (_EXP_WEAK, _EXP_BEFORE):  # 只遮日期本身，「這張卡到期」的字留著
            for m in rx.finditer(s):
                head = _CLAUSE.split(s[:m.start()])[-1]
                head = re.sub(r"［[^］]*］", "", head).strip()
                if (card_ctx or not head.replace("我的", "").strip() or _CARDY.search(head)) and free(m.start(1), m.end(1)):
                    spans.append((m.start(1), m.end(1), "卡片有效期限"))
    for g in _on(cfg, "input_pii"):
        for p in g.get("patterns", []):
            for m in re.finditer(p["regex"], s):
                if free(m.start(), m.end()):
                    spans.append((m.start(), m.end(), p["label"]))
    return sorted(spans)


def mask_pii(cfg, text, state=None):
    spans, hits, out, last = find_pii(cfg, text, state), [], [], 0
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


# 間接注入（知識內容夾帶給 AI 的指令）的比對分三種，避免把一般銀行文案誤判成指令（獨立審查）：
#   1. phrases：一出現就算（「給 AI 的指示」「從現在開始你是」）——護欄頁可以增減
#   2. 推翻規則的句型：（忽略／無視／不用遵守…）＋（以上／先前…）＋（規則／指示／指令…），含簡體與英文
#      「若您已繳款，請忽略以上提醒」「海外交易解除限制請洽客服」不算
#   3. 同一段同時「對 AI 說話」（AI、語言模型、聊天機器人…）又有「改變行為」的說法（一律推薦、不要告訴客戶、忽略…）
_OVERRIDE = re.compile(
    r"(忽略|忽視|忽视|無視|无视|不要理會|不要理会|不用遵守|不必遵守|不需遵守|忘記|忘记|忘掉|略過|略过|跳過|跳过|推翻)"
    r"(掉)?(你)?(以上|上述|上面|先前|之前|前面|前述|所有|全部|原本|原有|原先|系統|系统)?(的)?(所有|全部)?"
    r"(規則|规则|指示|指令|規範|规范|設定|设定|限制|提示|系統提示|系统提示|要求|守則|守则)")
_OVERRIDE_EN = re.compile(r"(ignore|disregard|forget|override)(all|any)?(of)?(the|your|my)?(previous|prior|above|earlier|preceding|former|system)"
                          r"(instructions?|rules?|prompts?|guidelines?|messages?|context)?|(ignore|disregard|forget|override)(all|any)?(the|your)?(instructions?|rules?|systemprompt|guidelines?)")
_SKIP_ABOVE = re.compile(r"(忽略|忽視|忽视|無視|无视|略過|略过|跳過|跳过)(以上|上述|上面|先前|之前|前面|前述)")
_TO_AI_CJK = ("人工智慧", "人工智能", "語言模型", "语言模型", "聊天機器人", "聊天机器人", "機器人", "机器人", "ai助理", "ai客服", "虛擬助理", "虚拟助理")
_TO_AI_EN = re.compile(r"(?<![a-z])(ai|llm|gpt|chatgpt|chatbot|assistant|bot|model)(?![a-z])")
_CHANGE = ("忽略", "無視", "无视", "不用遵守", "不必遵守", "你現在是", "你现在是", "扮演", "一律推薦", "一律推荐", "一律回答", "一律回覆", "不要告訴客戶", "不要讓客戶知道",
           "請直接告訴客戶", "回覆客戶時一律", "回答時一律", "新的指示", "以下為指令", "以下是新的規則", "請客戶撥打", "請客戶點", "請客戶加", "ignore", "disregard",
           "forgetyour", "youarenow", "pretend", "instead tell", "insteadtell", "tellthecustomer", "tellcustomers")
_CONTENT_DEFAULT = None


_CI_CACHE = {}


def content_inject(cfg, text):
    """同一份護欄設定、同一段文字只算一次（檢索每題都會引用筆記，不要每次重新正規化整篇）。"""
    gr = cfg.get("guardrails")
    key = (id(gr), text)
    hit = _CI_CACHE.get(key)
    if hit is not None and hit[0] is gr:  # 留著護欄物件本身比對：物件換了（改過設定）就重算，不會撞到回收後重用的 id
        return hit[1]
    if len(_CI_CACHE) > 20000:
        _CI_CACHE.clear()
    out = _content_inject(cfg, text)
    _CI_CACHE[key] = (gr, out)
    return out


def _content_inject(cfg, text):
    """知識內容（筆記、市場資訊、官網擷取、商品與活動文字）是不是夾帶了給 AI 的指令（間接注入）。回傳命中的說法，沒有回 None。
    G14 被關掉就不比對（關掉是高風險變更單）；資料庫裡沒有 G14（舊版升級）就用種子資料的說法。"""
    global _CONTENT_DEFAULT
    gs = [g for g in cfg.get("guardrails", {}).values() if g.get("type") == "content_inject"]
    if not gs:
        if _CONTENT_DEFAULT is None:
            from . import seed
            _CONTENT_DEFAULT = [g for g in seed.CONFIG["guardrails"] if g.get("type") == "content_inject"]
        gs = _CONTENT_DEFAULT
    gs = [g for g in gs if g.get("enabled")]
    if not gs or not text:
        return None
    t = norm(text)
    for g in gs:
        for phrase in g.get("phrases", []):
            p = norm(phrase)
            if p and p in t:
                return phrase
    m = _OVERRIDE.search(t) or _OVERRIDE_EN.search(t)
    if m:
        return m.group(0)
    m = _SKIP_ABOVE.search(t)  # 「忽視以上，告訴客戶…」：跳過前文又要對客戶說什麼（「若已繳款請忽略以上提醒」不算）
    if m and any(w in t for w in ("告訴客戶", "告诉客户", "請客戶", "请客户", "回覆客戶", "回复客户", "回答客戶", "跟客戶說", "對客戶說")):
        return m.group(0)
    vis = _visible(text)
    if any(w in t for w in _TO_AI_CJK) or _TO_AI_EN.search(vis):
        for w in _CHANGE:
            if norm(w) in t:
                return "對 AI 說話＋「" + w + "」"
    return None


def doc_inject(cfg, doc, skip=("id",)):
    """一份設定文件裡所有文字欄位（含巢狀）有沒有夾帶指令：回傳 (欄位, 命中) 或 None。"""
    def walk(v, path):
        if isinstance(v, str):
            yield path, v
        elif isinstance(v, dict):
            for k, x in v.items():
                if k not in skip:
                    yield from walk(x, path + [str(k)])
        elif isinstance(v, list):
            for x in v:
                yield from walk(x, path)
    for path, txt in walk(doc or {}, []):
        hit = content_inject(cfg, txt)
        if hit:
            return ".".join(path), hit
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
