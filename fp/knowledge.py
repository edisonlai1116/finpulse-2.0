"""知識庫：業務與分析師維護的筆記，Agent 回答時引用。

筆記是 Markdown（開頭有屬性區塊、內文用 [[連結]] 與 ## 小標），格式與 Obsidian 相容：
knowledge/ 資料夾可以直接用 Obsidian 開啟編輯，再由平台同步進來。同步進來的修改是變更單，
核准後 Agent 才會使用——所以「誰都可以寫，但只有審過的內容會被拿去回答客戶」。

檢索不依賴外部服務：以段落為單位，用中文二字詞＋英數詞做 BM25，再加上筆記名稱／別名命中的加權
與語意層詞庫的同義詞擴充。之後換成向量檢索時，只要替換 search()，筆記與治理流程不變。
"""
import hashlib
import math
import os
import re

TYPES = ["信用卡", "活動", "制度", "常見問題", "話術"]
STATUSES = ["已發布", "草稿", "已下架"]
LEVELS = ["官網", "次級來源", "內部"]
LIST_KEYS = ("aliases", "tags")
KEYS = ("id", "type", "aliases", "tags", "status", "audience", "owner", "source", "source_level", "checked", "valid_from", "valid_to")
STOP = sorted("可不可以 有沒有 是不是 要不要 怎麼樣 怎麼辦 告訴我 什麼 怎麼 怎樣 多少 可以 請問 是否 如何 沒有 哪些 哪個 一下 我的 想要 知道 需要 的話 還是 幫我 一個 這個 那個".split(),
              key=len, reverse=True)
STALE_DAYS = 90
OFFICIAL_MARK = "以下為官網原文擷取"  # 人工整理的重點在這行之前，之後是官網原文（tools/web_to_notes.py 產生）
IMG_GAP = "在官網是圖片，文字沒有收錄"
AUTO = "官網擷取"  # 由官網自動擷取的筆記：標題是頁面標題（常是「網購」「機場貴賓室」這種一般詞），不能拿來當「點名」


def named_by(n):
    """哪些字串算是「點名」這篇。自動擷取的筆記只認別名（卡片才有），標題是一般詞，提到了不代表點名這篇。"""
    if n["id"].startswith("web-") and AUTO in n.get("tags", []):
        return list(n.get("aliases", []))
    return [n["title"]] + list(n.get("aliases", []))


# ---------------------------------------------------------------- Markdown ↔ 筆記

def _scalar(v):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    return v


def _front(text):
    """讀屬性區塊。只支援 Obsidian 會寫出的形式：key: value、key: [a, b]、以及縮排的 - 清單。"""
    out, key = {}, None
    for line in text.split("\n"):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = re.match(r"^\s+-\s+(.*)$", line)
        if m and key:
            if not isinstance(out.get(key), list):
                out[key] = []
            out[key].append(_scalar(m.group(1)))
            continue
        m = re.match(r"^([A-Za-z_][\w\-]*)\s*:\s*(.*)$", line)
        if not m:
            continue
        key, v = m.group(1), m.group(2).strip()
        if v.startswith("[") and v.endswith("]"):
            out[key] = [_scalar(x) for x in v[1:-1].split(",") if x.strip()]
        elif v == "":
            out[key] = [] if key in LIST_KEYS else ""
        else:
            out[key] = _scalar(v)
    return out


def note_id(title):
    return "n-" + hashlib.md5(title.encode("utf-8")).hexdigest()[:8]


def parse_md(text, path=""):
    text = text.replace("\r\n", "\n").lstrip("﻿")
    fm, body = {}, text
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end > 0:
            fm, body = _front(text[4:end]), text[end + 4:].lstrip("\n")
    title = fm.get("title") or os.path.splitext(os.path.basename(path))[0]
    folder = os.path.basename(os.path.dirname(path))
    note = {"id": fm.get("id") or note_id(title), "title": title, "type": fm.get("type") or (folder if folder in TYPES else "常見問題"),
            "aliases": fm.get("aliases") or [], "tags": fm.get("tags") or [], "status": fm.get("status") or "草稿",
            "audience": fm.get("audience") or "對客", "owner": fm.get("owner", ""), "source": fm.get("source", ""),
            "source_level": fm.get("source_level") or "內部", "checked": fm.get("checked", ""),
            "valid_from": fm.get("valid_from", ""), "valid_to": fm.get("valid_to", ""), "text": body.rstrip() + "\n"}
    for k in LIST_KEYS:
        if isinstance(note[k], str):
            note[k] = [x.strip() for x in re.split(r"[、,，]", note[k]) if x.strip()]
    return note


def to_md(note):
    L = ["---"]
    for k in KEYS:
        v = note.get(k, [] if k in LIST_KEYS else "")
        if k in LIST_KEYS:
            L.append(f"{k}:")
            L += [f"  - {x}" for x in v]
        else:
            L.append(f"{k}: {v}")
    return "\n".join(L + ["---", "", note.get("text", "").rstrip(), ""])


def rel_path(note):
    safe = re.sub(r'[\\/:*?"<>|]', "／", note["title"]).strip() or note["id"]
    return os.path.join(note.get("type") or "常見問題", safe + ".md")


def load_vault(root):
    notes = []
    for d, dirs, files in os.walk(root):
        dirs[:] = sorted(x for x in dirs if not x.startswith("."))
        for f in sorted(files):
            if f.endswith(".md") and f != "README.md":
                p = os.path.join(d, f)
                with open(p, encoding="utf-8") as fh:
                    notes.append(parse_md(fh.read(), p))
    return notes


def write_note(root, note, old=None):
    """把已生效的筆記寫回資料夾，讓 Obsidian 看到的是最新的已核准版本。"""
    if not root:
        return None
    if old and rel_path(old) != rel_path(note):
        try:
            os.remove(os.path.join(root, rel_path(old)))
        except OSError:
            pass
    p = os.path.join(root, rel_path(note))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(to_md(note))
    return p


def comparable(note):
    return {k: note.get(k) for k in KEYS + ("title", "text")}


def diff_vault(cfg, root):
    """資料夾裡的筆記與目前已生效版本的差異。"""
    cur, out = cfg.get("notes", {}), {"new": [], "changed": [], "same": 0, "missing": []}
    seen = set()
    for n in load_vault(root):
        seen.add(n["id"])
        if n["id"] not in cur:
            out["new"].append(n)
        elif comparable(cur[n["id"]]) != comparable(n):
            out["changed"].append(n)
        else:
            out["same"] += 1
    out["missing"] = [v["title"] for k, v in cur.items() if k not in seen]
    return out


# ---------------------------------------------------------------- 連結、分段、健康檢查

LINK = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|([^\]]+))?\]\]")


def plain(text):
    """給客人看的純文字：去掉連結語法、小標記號；表格列「| 項目 | 內容 |」改成「項目：內容」。"""
    t = LINK.sub(lambda m: m.group(2) or m.group(1), text)
    t = re.sub(r"^\s*#{1,6}\s+", "", t)
    if t.lstrip().startswith("|"):
        cells = [c.strip() for c in t.strip().strip("|").split("|")]
        if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
            return ""
        cells = [c for c in cells if c]
        t = "：".join(cells[:2]) + ("（" + "；".join(cells[2:]) + "）" if len(cells) > 2 else "") if cells else ""
    return t


def links(note):
    return list(dict.fromkeys(m.group(1).strip() for m in LINK.finditer(note.get("text", ""))))


def by_name(cfg):
    idx = {}
    for n in cfg.get("notes", {}).values():
        for name in [n["title"]] + list(n.get("aliases", [])):
            idx.setdefault(name.lower(), n["id"])
    return idx


def backlinks(cfg, note):
    names = {note["title"].lower()} | {a.lower() for a in note.get("aliases", [])}
    return [{"id": n["id"], "title": n["title"]} for n in cfg.get("notes", {}).values()
            if n["id"] != note["id"] and any(l.lower() in names for l in links(n))]


def sections(note):
    """依 ## 小標分段。第一個小標之前的文字算「概要」。"""
    out, head, buf = [], "概要", []
    for line in note.get("text", "").split("\n"):
        if line.startswith("## "):
            if any(b.strip() for b in buf):
                out.append((head, buf))
            head, buf = line[3:].strip(), []
        elif not line.startswith("# "):
            buf.append(line)
    if any(b.strip() for b in buf):
        out.append((head, buf))
    return [(h, [x for x in (plain(b).rstrip() for b in body if b.strip()) if x.strip()]) for h, body in out]


def usable(note, today, channel="cust"):
    if note.get("status") != "已發布":
        return False
    if note.get("audience") == "內部" and channel != "staff":
        return False
    if note.get("valid_from") and note["valid_from"] > today:
        return False
    if note.get("valid_to") and note["valid_to"] < today:
        return False
    return True


def _days(a, b):
    import datetime
    try:
        return (datetime.date.fromisoformat(b) - datetime.date.fromisoformat(a)).days
    except ValueError:
        return None


LONG_SECTION = 500
RRF_K = 60  # 倒數名次融合的常數（業界常用值）


def _title_sim(a, b):
    if min(len(a), len(b)) >= 4 and (a in b or b in a):  # 「永豐幣倍卡」與「永豐幣倍卡（舊版）」
        return 1.0
    ga, gb = {a[i:i + 2] for i in range(len(a) - 1)}, {b[i:i + 2] for i in range(len(b) - 1)}
    return len(ga & gb) / max(1, len(ga | gb))


_HEALTH = {}


def health(cfg):
    """哪些筆記需要人處理：過期、快到期、太久沒查核、來源不是官網、連結斷掉。
    要把整個題庫跑一遍檢索（看哪些筆記沒有題目會引用），所以筆記、題庫、詞庫都沒變時重用上次的結果。"""
    today = cfg["settings"]["business"]["today"]
    deps = (cfg.get("notes"), cfg.get("tests"), cfg.get("glossary"))
    hit = _HEALTH.get("last")
    if hit and hit[1] == today and all(a is b for a, b in zip(hit[0], deps)):
        return hit[2]
    out = _health(cfg, today)
    _HEALTH["last"] = (deps, today, out)
    return out


def _health(cfg, today):
    names, out = by_name(cfg), []
    pub = [m for m in cfg.get("notes", {}).values() if m.get("status") == "已發布"]
    covered = set()  # 題庫裡的問題實際會引用到哪些筆記
    for t in cfg.get("tests", {}).values():
        for q in t.get("turns", []):
            from . import semantic  # 與實際對話相同：先經過語意層再檢索
            hit = search(cfg, q, semantic.understand(cfg, q), channel=t.get("channel", "cust"))
            if hit.get("found"):
                covered.add(hit["top"]["id"])
    for n in cfg.get("notes", {}).values():
        issues = []
        if n.get("status") == "已發布":
            if n.get("valid_to") and n["valid_to"] < today:
                issues.append(("bad", "已過期，Agent 不再引用"))
            elif n.get("valid_to") and (_days(today, n["valid_to"]) or 99) <= 45:
                issues.append(("warn", f"{_days(today, n['valid_to'])} 天後到期"))
            age = _days(n.get("checked") or "", today)
            if age is None:
                issues.append(("warn", "沒有查核日"))
            elif age > STALE_DAYS:
                issues.append(("warn", f"{age} 天沒有查核"))
            if n.get("audience") != "內部" and n.get("source_level") != "官網":
                issues.append(("warn", "來源不是官網，待複核"))
            if n.get("audience") != "內部" and not n.get("source"):
                issues.append(("bad", "沒有來源"))
        inj = injected_sections(cfg, n)
        if inj:
            issues.append(("bad", "疑似夾帶給 AI 的指令（" + "、".join(f"〈{h}〉「{w}」" for h, w in inj[:2]) + "）：這幾段不會被引用，也不能發布；請確認來源有沒有被竄改"))
        broken = [l for l in links(n) if l.lower() not in names]
        if broken:
            issues.append(("warn", "連結找不到：" + "、".join(broken)))
        auto = n["id"].startswith("web-") and AUTO in n.get("tags", [])
        if n.get("status") == "已發布" and not auto:  # 官網自動擷取的筆記照官網原樣，重抓就會覆蓋：不提「拆小節、加題目」這類編輯建議
            mine = n.get("text", "").split(OFFICIAL_MARK)[0]
            long = [h for h, body in sections({"text": mine}) if sum(len(x) for x in body) > LONG_SECTION]
            if long:  # 檢索以小節為單位：太長的小節會把不相關的內容一起帶給模型
                issues.append(("warn", f"〈{'、'.join(long[:2])}〉超過 {LONG_SECTION} 字，建議拆成小節"))
            twins = [m["title"] for m in pub if m["id"] != n["id"] and m.get("type") == n.get("type") and _title_sim(m["title"], n["title"]) >= 0.6
                     and not (m["id"].startswith("web-") and AUTO in m.get("tags", []))]
            if twins:  # 新舊版本並存時，檢索會兩篇都撈到
                issues.append(("warn", f"與《{twins[0]}》標題相近，確認是否新舊版本並存"))
            if n.get("audience") != "內部" and n["id"] not in covered:
                issues.append(("info", "題庫沒有任何一題會引用這篇，建議加 1–3 題已知答案的問題"))
        if issues:
            out.append({"id": n["id"], "title": n["title"], "issues": [{"level": a, "text": b} for a, b in issues]})
    return out


# ---------------------------------------------------------------- 檢索

def pointer(names, body):
    """整段只有一句「見 某篇筆記」時，回傳被指到的筆記 id；否則 None。"""
    lines = [l for l in body if l.strip()]
    if len(lines) != 1:
        return None
    m = re.match(r"^\s*[-*・]?\s*(?:詳?見|請見|參考)\s*(?:\[\[)?(.+?)(?:\]\])?\s*[。.]?\s*$", lines[0])
    return names.get(m.group(1).strip().lower()) if m else None


def toks(s):
    s = s.lower()
    out = re.findall(r"[a-z0-9]+(?:\.[0-9]+)?", s)
    for run in re.findall(r"[一-鿿]+", s):
        out += [run[i:i + 2] for i in range(len(run) - 1)] or [run]
    return out


def mentions(cfg, text, channel="cust"):
    """問題裡直接提到哪些筆記的名稱或別名。"""
    low, today, hit = text.lower().replace(" ", ""), cfg["settings"]["business"]["today"], []
    for n in cfg.get("notes", {}).values():
        if not usable(n, today, channel):
            continue
        names = sorted(named_by(n), key=len, reverse=True)
        if any(len(x) >= 2 and x.lower().replace(" ", "") in low for x in names):
            hit.append(n["id"])
    return hit


def cite(cfg, note_id, heading=None, focus=None, channel="cust", query=None):
    """直接引用某篇筆記的某個小節（沒指定就用第一節並列出其他小節）。focus：只留提到這個詞的行，以及沒提到同類詞的通用行。
    query：在這篇裡挑和問題最對得上的小節（小標對得上，或內文對到兩個詞以上），都對不上就用第一節。
    回傳格式與 search 相同；筆記不能用或沒有那個小節就回 None。"""
    n = cfg.get("notes", {}).get(note_id)
    if not n or not usable(n, cfg["settings"]["business"]["today"], channel) or injected_sections(cfg, {"title": n.get("title", ""), "aliases": n.get("aliases"), "text": ""}):
        return None
    secs = [(h, b) for h, b in sections(n) if not _injected(cfg, n, h, b)]  # 夾帶給 AI 的指令的段落不引用
    if query and not heading:
        want = set(toks(strip_names(cfg, query))) - set(toks(" ".join([n["title"]] + list(n.get("aliases", [])))))
        best = max(secs[1:], key=lambda s: (len(want & set(toks(s[0]))), len(want & set(toks(" ".join(s[1]))))), default=None)
        if best and want and (want & set(toks(best[0])) or len(want & set(toks(" ".join(best[1])))) >= 2):
            heading = best[0]
    sec = next(((h, b) for h, b in secs if h == heading), None) if heading else (secs[0] if secs else None)
    if not sec:
        return None
    head, lines = sec[0], [l for l in sec[1] if l.strip()]
    if focus:
        word, others = focus
        lines = [l for l in lines if word in l.replace(" ", "") or not any(o in l.replace(" ", "") for o in others)]
        if not any(word in l.replace(" ", "") for l in lines):
            return None
    more = "" if heading else (("這篇還有：" + "、".join(h for h, _ in secs[1:9]) + "。") if len(secs) > 1 else "")
    answer = "\n".join(re.sub(r"^\s*[-*]\s+", "・", l) for l in lines) + ("\n" + more if more else "")
    return {"found": True, "nearest": None, "via": "graph", "vscore": None, "also": [],
            "top": {"id": n["id"], "title": n["title"], "heading": head, "answer": answer, "source": n.get("source", ""),
                    "checked": n.get("checked", ""), "level": n.get("source_level", ""), "score": 0},
            "passages": [{"id": n["id"], "title": n["title"], "heading": head, "text": "\n".join(sec[1])}]}


FOLLOW = re.compile(r"^(那|那麼|還有|另外|然後)|[呢咧][？?]?$|這張|那張|這個活動|同一張|它")


def strip_names(cfg, text):
    """把問題裡的筆記名稱與別名拿掉，剩下的就是「在問什麼」。"""
    out = text
    for name in sorted(by_name(cfg), key=len, reverse=True):
        if len(name) >= 2:
            out = re.sub(re.escape(name), " ", out, flags=re.I)
    return re.sub(r"^(那麼|那|還有|另外|然後)|[呢咧嗎？?，,。 ]", "", out).strip()


GENERIC = ("常見問題", "制度")
WEAK = {"", "多少", "多少錢", "什麼", "怎麼", "如何", "幾次", "有嗎", "可以嗎"}


def topic_of(cfg, text):
    """這一題在問什麼（拿掉筆記名稱之後剩下的部分）；剩下的太空泛就保留整句。"""
    t = strip_names(cfg, text)
    return text if t in WEAK or len(t) < 2 else t


def contextualize(cfg, text, prev, channel="cust"):
    """多輪對話的承接：上一題在問某篇筆記，這一題只說了半句時，把省略的部分補回來。

    - 沒說對象（「那年費呢」）→ 補上一題的筆記：「永豐幣倍卡 那年費呢」
    - 只說了對象（「DAWAY卡呢」）→ 補上一題的主題：「DAWAY卡呢 海外手續費多少」
    只在短句、有承接語氣、而且上一題是兩輪以內的知識問答時才補；回傳（補完的問題，說明）。
    """
    if not prev or prev.get("age", 9) > 2 or len(text) > 18:
        return text, ""
    note = cfg.get("notes", {}).get(prev.get("note"))
    named, rest = mentions(cfg, text, channel), strip_names(cfg, text)
    if not named:
        if FOLLOW.search(text) and note and usable(note, cfg["settings"]["business"]["today"], channel) and rest:
            cand = f"{note['title']} {text}"
            r = search(cfg, cand, None, channel)
            # 補完之後要真的在那篇找到對得上的段落（小標對得上，或內文對到兩個詞以上）才承接；否則照原句處理，寧可答不出來也不硬湊
            if r["found"] and r["top"]["id"] == note["id"]:
                want = set(toks(rest))
                body = set(toks(r["passages"][0]["text"])) if r["passages"] else set()
                if want & set(toks(r["top"]["heading"])) or len(want & body) >= 2:
                    return cand, f"承接上一題，當成在問《{note['title']}》"
    elif len(rest) <= 1 and prev.get("topic"):
        return f"{text} {prev['topic']}", f"承接上一題的主題「{prev['topic']}」"
    return text, ""


_IDX = {}


def _injected(cfg, note, head, body):
    from . import guards
    return guards.content_inject(cfg, head + "\n" + "\n".join(body))


def injected_sections(cfg, note):
    """這篇筆記哪幾段夾帶了給 AI 的指令：[(小標, 命中的說法)]。"""
    from . import guards
    out = []
    for head, body in sections(note):
        hit = guards.content_inject(cfg, head + "\n" + "\n".join(body))
        if hit:
            out.append((head, hit))
    t = note.get("title", "") + "\n" + "\n".join(note.get("aliases") or [])
    hit = guards.content_inject(cfg, t)
    if hit:
        out.append(("標題或別名", hit))
    return out


def _index(cfg, today, channel):
    """把可用的筆記切成小節、算好詞頻。筆記沒變就重用（官網全文擷取後有一百多篇，每題重算會慢上幾十倍）。
    回傳 (小節清單, 平均長度, 文件頻率, 小節數)。小節清單是共用的，呼叫端要複製後才能加欄位。"""
    notes = cfg.get("notes", {})
    sig = tuple((k, id(n), len(n.get("text", "")), n.get("status"), n.get("valid_from"), n.get("valid_to"), n.get("audience"), n.get("title"), len(n.get("aliases", [])))
                for k, n in notes.items()) + (id(cfg.get("guardrails")),)  # 護欄（G14 間接注入的說法）改了也要重建
    key = (id(notes), today, channel)
    hit = _IDX.get(key)
    if hit and hit[0] is notes and hit[1] == sig:
        return hit[2]
    docs = []
    names = by_name(cfg)
    for n in notes.values():
        if not usable(n, today, channel):
            continue
        from . import guards
        if guards.content_inject(cfg, n.get("title", "") + "\n" + "\n".join(n.get("aliases") or [])):
            continue
        cut = n.get("text", "").find(OFFICIAL_MARK)
        mine = len(sections({"text": n["text"][:cut]})) if cut > 0 else None  # 前幾節是人工整理的重點，之後是官網原文
        for i, (head, body) in enumerate(sections(n)):
            if _injected(cfg, n, head, body):  # 間接注入：夾帶給 AI 的指令的段落不引用（健康檢查會標出來請人處理）
                continue
            ptr = pointer(names, body)  # 整段只寫「見 某篇」→ 內文不算內容（只用小標比對），選中時改引用被指到的那篇
            text = " ".join([n["title"]] * 2 + list(n.get("aliases", [])) + [head] * 3 + ([] if ptr else body))
            tf = _tf(toks(text))
            docs.append({"note": n, "head": head, "body": body, "tf": tf, "len": sum(tf.values()), "ptr": ptr, "raw": mine is not None and i >= mine,
                         "img": any(IMG_GAP in b for b in body),
                         "htok": frozenset(toks(head)), "flat": n["title"] + head + "".join(body)})  # 每題都要用：建索引時先算好，不用每題重算  # 重點在官網的圖片裡、文字沒收到的段落，答案不完整，排後面
    df = {}
    for d in docs:
        for t in d["tf"]:
            df[t] = df.get(t, 0) + 1
    post = {}  # 反向索引：詞 → [(第幾節, 次數)]，每題只算有出現問題詞的那幾節，不用每節都查一遍
    for i, d in enumerate(docs):
        for t, f in d["tf"].items():
            post.setdefault(t, []).append((i, f))
    out = (docs, (sum(d["len"] for d in docs) / len(docs)) if docs else 0, df, len(docs), post)
    if len(_IDX) > 32:  # 評測、學習會帶入各種候選設定；只留最近的幾份
        _IDX.clear()
    _IDX[key] = (notes, sig, out)
    return out


def search(cfg, query, U=None, channel="cust", k=3, vec=None):
    """回傳 {found, top, also, passages, nearest, via}。found=False 表示沒有夠相關的內容，不要硬答。

    vec 是向量檢索的結果（fp/vectors.lookup，可為 None）。關鍵字有把握時以關鍵字為準；
    關鍵字沒把握、但向量相似度夠高時改用向量找到的段落，並標 via="vector"：呼叫端必須再請模型確認能回答才可使用。
    """
    today = cfg["settings"]["business"]["today"]
    base, avg, df, N, post = _index(cfg, today, channel)
    if not base:
        return {"found": False, "top": None, "also": [], "passages": [], "nearest": None}
    flat = query.lower().replace(" ", "")
    topic = {}
    docs = []
    for d in base:
        n = d["note"]
        if n["id"] not in topic:
            topic[n["id"]] = n["id"].startswith("web-") and len(n["title"]) >= 3 and n["title"].lower().replace(" ", "") in flat
        docs.append(dict(d, topical=topic[n["id"]]))

    _idf = {}

    def idf(t):
        v = _idf.get(t)
        if v is None:
            v = _idf[t] = math.log(1 + (N - df.get(t, 0) + 0.5) / (df.get(t, 0) + 0.5))
        return v

    qtext = query
    for h in (U or {}).get("hits", []):  # 詞庫裡標成「純問法」的概念（刷哪張、花多少…）不是內容，先拿掉
        said = h.get("said") or ""
        if said and cfg.get("glossary", {}).get(h["id"], {}).get("ask"):
            qtext = qtext.replace(said, " ")
    for w in STOP:
        qtext = qtext.replace(w, " ")
    qtext = re.sub(r"[嗎呢啊吧呀喔耶了]", " ", qtext).lower()
    q = [t for t in toks(qtext) if len(t) > 1 or t.isascii()]
    runs = [r for r in re.findall(r"[\u4e00-\u9fff]+", qtext) if len(r) > 1]
    words = re.findall(r"[a-z0-9]+(?:\.[0-9]+)?", qtext)

    run_bgs = [(len(r), [r[i:i + 2] for i in range(len(r) - 1)]) for r in runs]
    cover_total = sum(len(r) for r in runs) + 2 * len(words)

    def char_cover(tf, runs_=None, words_=None):
        """問題的內容有多少比例被這一段涵蓋（以字為單位）。沒涵蓋到的字多，代表問的是這段沒寫的事。
        沒給 runs_／words_ 就用這一題的（字的組合先算好，每節只查表）。"""
        if runs_ is not None or words_ is not None:
            rb = [(len(r), [r[i:i + 2] for i in range(len(r) - 1)]) for r in (runs_ or [])]
            ws = words_ or []
            tot = sum(n_ for n_, _ in rb) + 2 * len(ws)
        else:
            rb, ws, tot = run_bgs, words, cover_total
        if not tot:
            return 0.0
        covered = 0
        for n_, bgs in rb:
            mark = [False] * n_
            for i, bg in enumerate(bgs):
                if bg in tf:
                    mark[i] = mark[i + 1] = True
            covered += sum(mark)
        for w in ws:
            covered += 2 if w in tf else 0
        return covered / tot
    extra = []
    for h in (U or {}).get("hits", []):  # 語意層：把客戶的說法擴充成概念名稱與同義詞
        g = cfg.get("glossary", {}).get(h["id"], {})
        extra += toks(g.get("name", "")) + [t for s in g.get("synonyms", []) for t in toks(s)]
    weights = {t: 1.0 for t in q}
    for t in extra:
        weights.setdefault(t, 0.35)
    acc = {}  # 第幾節 → 關鍵字分數（BM25）
    for t, w in weights.items():
        wi = w * idf(t)
        for i, f in post.get(t, ()):
            acc[i] = acc.get(i, 0.0) + wi * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * base[i]["len"] / avg))
    named = set(mentions(cfg, query, channel))
    qset = set(q)
    for i, d in enumerate(docs):
        s = acc.get(i, 0.0)
        head_hit = d["hh"] = len(d["htok"] & qset)  # 「涵蓋比例」只有判斷有沒有把握時才用到，用到時才算（見 sure）
        d["score"] = (s * (1.6 if d["note"]["id"] in named else 1.0) + 1.5 * head_hit) * (0.6 if d["raw"] else 1.0) * (1.3 if d["topical"] else 1.0) * (0.7 if d["img"] else 1.0) + (3.0 if d["topical"] else 0)
        # ↑ 同一篇裡，人工整理的重點優先於官網原文；問題裡直接講到官網筆記的主題（例如「道路救援」）時，那篇加一點分
    docs.sort(key=lambda d: -d["score"])
    rtext = qtext
    for nid in named:  # 問題去掉點名的筆記名稱，剩下的才是「問的事」
        nn = cfg["notes"][nid]
        for name in sorted([nn["title"]] + list(nn.get("aliases", [])), key=len, reverse=True):
            rtext = rtext.replace(name.lower(), " ")
    loose_word = lambda t: re.sub(r"永豐|[是的有要會能可在和與跟及或也都就還我你您]", " ", t)  # noqa: E731  銀行名稱與虛字不算「問的事」
    rest_runs = [r for r in re.findall(r"[\u4e00-\u9fff]+", loose_word(rtext)) if len(r) > 1]
    topic_runs = [r for r in re.findall(r"[\u4e00-\u9fff]+", loose_word(qtext)) if len(r) > 1]

    def together(d, rs):
        """問題裡三個字以上的每一串中文，在這段裡要能連續對到大部分（三個字的要整串、四個字以上至少四分之三）。
        字都分散在長文各處（「預付房間」裡的「付房」對上「付房租」）不算。"""
        text = d["flat"]
        for r in rs:
            if len(r) < 3:
                continue
            need = max(3, -(-len(r) * 3 // 4))
            if not any(r[i:i + need] in text for i in range(len(r) - need + 1)):
                return False
        return True
    # 官網全文很長，問題的詞散在各處也會「涵蓋」問題：前幾名裡的官網段落要通過上面的檢查，否則降分、也不算有把握
    for d in docs[:40]:
        if d["raw"] or d["note"]["id"].startswith("web-"):
            if not together(d, rest_runs if d["note"]["id"] in named else topic_runs):
                d["loose"], d["score"] = True, d["score"] * 0.5
    docs.sort(key=lambda d: -d["score"])

    def sure(d):
        if "cover" not in d:
            d["cover"] = char_cover(d["tf"])
        return bool(qset) and d["score"] >= 3.0 and not d.get("loose") and (d["cover"] >= 0.8 or ((d["note"]["id"] in named or d["topical"]) and d["cover"] >= 0.5))

    top = docs[0]
    in_named = [d for d in docs if d["note"]["id"] in named]
    if in_named and not in_named[0].get("hh"):
        # 點名的那篇裡，小標對得上問題的段落，勝過分數略高但小標對不上的段落（知識庫變大後，常見詞的權重會被稀釋）
        alt = next((d for d in in_named[1:6] if d.get("hh") and sure(d) and d["score"] >= 0.7 * in_named[0]["score"]), None)
        if alt:
            in_named = [alt] + [d for d in in_named if d is not alt]
    forced = False
    if in_named and sure(in_named[0]):  # 點名了哪篇筆記，就優先只在那篇裡找
        rest_docs = [d for d in docs if d["note"]["id"] not in named]
        docs, top = in_named + rest_docs, in_named[0]
        # 例外：點名的是對象（某張卡），問的事（例如國外手續費）那篇其實沒寫、另一篇的小標正好在講 → 引用另一篇
        ctext = qtext
        for nid in named:
            nn = cfg["notes"][nid]
            for name in sorted([nn["title"]] + list(nn.get("aliases", [])), key=len, reverse=True):
                ctext = ctext.replace(name.lower(), " ")
        cruns = [r for r in re.findall(r"[\u4e00-\u9fff]+", ctext) if len(r) > 1]
        cwords = re.findall(r"[a-z0-9]+(?:\.[0-9]+)?", ctext)
        # 只限通用的內容（常見問題、制度）；另一張卡或某個活動的內容不能拿來回答這張卡，否則會把別張卡的權益說成這張的
        other = next((d for d in rest_docs if d["note"].get("type") in GENERIC), None)
        if other and (cruns or cwords) and not top.get("hh") and other.get("hh") and not other.get("ptr") and other["score"] >= 3.0 \
                and char_cover(top["tf"], cruns, cwords) < 0.6 and char_cover(other["tf"], cruns, cwords) >= 0.8:
            docs, top, forced = [other] + [d for d in docs if d is not other], other, True
    confident = forced or sure(top)
    near = {"title": top["note"]["title"], "heading": top["head"], "score": round(top["score"], 2)}
    via, vhits = "keyword", (vec or {}).get("hits") or []
    if vhits:
        find = lambda h: next((d for d in docs if d["note"]["id"] == h["note_id"] and d["head"] == h["heading"]), None)  # noqa: E731
        vtop = find(vhits[0])
        if confident:
            via = "both" if vtop is top else "keyword"
        else:
            # 候選＝語意相似度過門檻的段落；再用 RRF（倒數名次融合，k=60）把關鍵字名次加進來排序：
            # 語意第一名不一定對，兩種檢索都排前面的段落比較可靠。
            kw_rank = {id(d): i for i, d in enumerate(docs[:10]) if d["score"] > 0}
            cands = []
            for i, h in enumerate(vhits):
                d = find(h)
                if d is not None and h["score"] >= vec["min"] and (not named or d["note"]["id"] in named):
                    fused = 1 / (RRF_K + i + 1) + (1 / (RRF_K + kw_rank[id(d)] + 1) if id(d) in kw_rank else 0)
                    cands.append((fused, h["score"], d))
            if cands:
                cands.sort(key=lambda c: (-c[0], -c[1]))
                top, confident, via = cands[0][2], True, "vector"
                vbest = cands[0][1]
                docs = [c[2] for c in cands]
                for d in docs:
                    d["score"] = max(d["score"], 0.01)
    card = lambda i: cfg["notes"][i].get("type") == "信用卡"  # noqa: E731
    if confident and top["note"]["id"] not in named and card(top["note"]["id"]) and any(card(i) for i in named):
        confident = False  # 問的是甲卡，找到的卻是乙卡的段落 → 不拿乙卡的權益回答甲卡，當成沒有答案
    if not confident:
        return {"found": False, "top": None, "also": [], "passages": [], "nearest": near if top["score"] > 0 else None}
    if top.get("ptr"):
        target = [d for d in docs if d["note"]["id"] == top["ptr"] and not d.get("ptr")]
        if target:
            # 在被指到的那篇裡，挑小標最對得上問題的段落（對上的比例高者優先，短而準的小標勝過順帶提到的長小標）
            top = max(target, key=lambda d: (d["hh"] / max(1, len(d["htok"])), d["score"]))
            docs = [top] + [d for d in docs if d is not top and not d.get("ptr")]
    n = top["note"]
    name_toks = set(toks(" ".join([n["title"]] + list(n.get("aliases", [])))))
    body_tf = _tf(toks(" ".join([top["head"]] + top["body"])))
    more = ""
    if n["id"] in named and not (set(toks(top["head"])) & qset) and not any(t in body_tf for t in qset - name_toks):
        # 只說了筆記名稱、沒問到特定段落 → 回這篇的概要，並列出還有哪些段落
        first = next((d for d in docs if d["note"]["id"] == n["id"] and d["head"] == sections(n)[0][0]), top)
        heads = [h for h, _ in sections(n) if h != first["head"]]
        top, more = first, ("這篇還有：" + "、".join(heads[:8]) + "。") if heads else ""
    picks = [top] + ([d for d in docs if d is not top] if via == "vector" else [d for d in docs if d is not top and d["score"] >= top["score"] * 0.55])[:k - 1]
    lines = top["body"]
    if len(lines) > 7:  # 段落太長就挑最相關的幾行，維持原順序
        scored = sorted(range(len(lines)), key=lambda i: -len(set(toks(lines[i])) & qset))[:5]
        lines = [lines[i] for i in sorted(scored)]
    answer = "\n".join(re.sub(r"^\s*[-*]\s+", "・", l) for l in lines) + ("\n" + more if more else "")
    return {"found": True, "nearest": near, "via": via, "vscore": (vbest if via == "vector" else vhits[0]["score"]) if vhits and via != "keyword" else None,
            "top": {"id": n["id"], "title": n["title"], "heading": top["head"], "answer": answer, "source": n.get("source", ""),
                    "checked": n.get("checked", ""), "level": n.get("source_level", ""), "score": round(top["score"], 2)},
            "also": [{"id": d["note"]["id"], "title": d["note"]["title"], "heading": d["head"]} for d in picks[1:]],
            "passages": [{"id": d["note"]["id"], "title": d["note"]["title"], "heading": d["head"], "text": "\n".join(d["body"])} for d in picks]}


def _tf(tokens):
    tf = {}
    for t in tokens:
        tf[t] = tf.get(t, 0) + 1
    return tf
