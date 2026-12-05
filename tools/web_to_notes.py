"""把 tools/crawl_sinopac.py 抓下來的官網頁面轉成知識筆記（knowledge/ 資料夾）。

    python tools/web_to_notes.py            # 寫進 knowledge/，並印出報告
    python tools/web_to_notes.py --dry      # 只印報告，不寫檔
    python tools/web_to_notes.py --pages var/crawl/pages_firecrawl.json --all-site   # 用 Firecrawl 抓的全站（tools/firecrawl_sinopac.py）

規則：
  - 一個網頁一篇筆記；來源（source）是該網頁、查核日（checked）是抓取日、來源等級「官網」，標籤加「官網擷取」。
  - 已結束的活動不收：期間取自「刷卡享優惠」清單，或正文裡的「活動期間：起～迄」（取最晚的結束日）。
  - 正文太少的頁面（多半是用程式畫出來的活動頁，要用瀏覽器才看得到）不收，列在報告裡。
  - 已經有人工整理筆記的卡片與活動（knowledge/ 裡 source 是同一個網址、或標題就是這張卡），不另開一篇：
    把官網全文併到那篇的後面，來源改成官網；人工整理的重點保留在最前面。重點裡的數字對不到官網原文的，列在報告裡請人檢查。
  - 用固定的 id（網址雜湊），重跑會覆蓋同一篇，不會越長越多。
  - --all-site：信用卡以外的業務（存款外匯、貸款、財富管理…，頁面的 area 欄位）也收，但一律是「草稿」、標籤「其他業務」＋業務名稱，
    要有人在知識庫按發布才會被引用——信用卡 Agent 的回答不會被其他業務的頁面蓋過。沒加這個參數時照舊只收信用卡相關的頁面。
"""
import hashlib
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from fp import guards, importer, knowledge  # noqa: E402
sys.path.insert(0, os.path.join(ROOT, "tools"))
import crawl_sinopac as crawl  # noqa: E402

VAULT = os.path.join(ROOT, "knowledge")
PAGES = os.path.join(ROOT, "var", "crawl", "pages.json")
TYPE = {"卡片": "信用卡", "行動支付": "信用卡", "商務卡": "信用卡", "簽帳金融卡": "信用卡", "活動": "活動", "官網活動頁": "活動", "辦卡": "活動",
        "卡友服務": "制度", "國際組織": "制度", "紅利": "制度", "分期": "制度", "信用卡其他": "制度", "公告": "制度", "常見問題": "常見問題",
        "理財文章": "常見問題", "其他": "制度"}
TAGS = {"商務卡": ["公司卡"], "簽帳金融卡": ["簽帳金融卡"], "行動支付": ["行動支付"], "國際組織": ["國際組織權益"], "紅利": ["紅利"], "分期": ["分期"],
        "卡友服務": ["卡友服務"], "理財文章": ["理財文章"], "公告": ["公告"]}
NOISE = re.compile(r"^(立即申辦|立即辦卡|馬上申辦|我要申辦|線上申辦|了解更多|看更多|更多優惠|回上一頁|回列表|回頁首|TOP|分享|列印|返回|活動辦法|點我|立即登錄|立即下載.*|下載APP|前往.*|上一則|下一則)$")
PERIOD = re.compile(r"[\u4e00-\u9fff]{0,4}期間[^：:\n]{0,6}[：:]\s*[^\n]{0,8}?(20\d\d)\s*[/／.年-]\s*(\d{1,2})\s*[/／.月-]\s*(\d{1,2})[^\n]{0,30}?[~～至到\-－–]\s*(?:(20\d\d)\s*[/／.年-]\s*)?(\d{1,2})\s*[/／.月-]\s*(\d{1,2})")
MARK = knowledge.OFFICIAL_MARK  # 人工整理的重點在這行之前，之後是官網原文；重跑時只換掉這行之後的部分
GENERIC_TITLE = re.compile(r"^(永豐銀行.*|首頁|信用卡|個人服務|存款外匯|貸款|保險|財富/信託|數位|.*Bank SinoPac.*)$")
IMG_NOTE = "（這部分在官網是圖片，文字沒有收錄，請以官網為準）"
OLDEST_NEWS = "20260601"  # 公告只收這天以後的；同一主題有新舊兩版時只留新的
CARDISH = re.compile(r"卡|刷|支付|收費|帳單|繳費|回饋|分期|豐點|紅利|小蜜豐|Bee", re.I)


def admit(p, title):
    """信用卡區以外的頁面要更嚴格：標題要和卡片有關、關鍵詞夠多。回傳 None 表示收，否則回傳不收的原因。"""
    kind = p["kind"]
    if "活動結束" in p["title"] or "已結束" in p["title"]:
        return "標題寫活動已結束"
    if p["url"].endswith("_H.html"):
        return "這是活動的歷史版本（上一期），以目前那一頁為準"
    if len(re.findall(r"[\u4e00-\u9fff]", p["markdown"])) < len(p["markdown"]) * 0.08:
        return "英文頁面"
    if kind == "公告":
        m = re.search(r"/news/(\d{8})", p["url"])
        if not m or m.group(1) < OLDEST_NEWS:
            return "半年以前的公告（多半已被新公告取代）"
    if kind == "官網活動頁" and (not CARDISH.search(title) or p["score"] < 20):
        return "活動頁但和信用卡關係不大"
    if kind in ("其他", "理財文章", "常見問題", "站內公告"):
        if not CARDISH.search(title):
            return "標題和信用卡無關"
        if p["score"] < (30 if kind in ("理財文章", "其他") else 15):
            return "正文提到信用卡的地方太少"
    return None


def nid(url):
    return "web-" + hashlib.sha1(url.encode()).hexdigest()[:10]


def card_names():
    """卡片總覽各清單頁上的卡名（網址 → 卡名）。卡片頁的 <title> 多半是廣告標語，卡名以清單為準。"""
    out = {}
    for sub in ("introduction/list.html", "introduction/business/list.html", "introduction/debit/list.html", "introduction/mobile/list.html",
                "introduction/cash/list.html", "introduction/co-brand/list.html", "introduction/bankcard/list.html"):
        u = crawl.BASE + crawl.CC + sub
        data, _ = crawl.fetch(u)
        page = crawl.text_of(data or b"")
        page = page[page.find("mainArea"):]
        for m in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', page, re.S):
            name = re.sub(r"<[^>]+>|\s+", " ", m.group(2)).strip() or "".join(re.findall(r'alt="([^"]*)"', m.group(2))[:1])
            url = crawl.norm(m.group(1), u)
            if "/introduction/" in url and name and len(name) <= 20 and re.search(r"卡|Pay", name):
                out.setdefault(url, html_unescape(name))
    return out


def html_unescape(s):
    import html
    return html.unescape(s)


ORG = {"visa-infinite": "VISA無限卡", "visa-signature": "VISA御璽卡", "visabizsignature": "VISA商務御璽卡", "master-world": "Mastercard世界卡",
       "master-world-business": "Mastercard世界商務卡", "master-titanium": "Mastercard鈦金卡", "master-titanium-business": "Mastercard鈦金商務卡",
       "master-debit": "Mastercard Debit卡", "jcb-precious": "JCB晶緻卡"}


def org_title(url, title):
    """國際組織權益頁：標題前面一律加上卡別，「精彩旅遊」才分得出是哪一種卡。"""
    m = re.search(r"/right/([\w-]+?)(?:/([\w-]+))?\.html$", url)
    if not m or m.group(1) not in ORG:
        return title
    sec = re.sub(r"^(VISA|Visa|Mastercard|MasterCard|JCB)[^-－]*[-－]\s*", "", title).strip() if "-" in title or "－" in title else (title if m.group(2) else "權益總覽")
    return f"{ORG[m.group(1)]}｜{sec}"


def news_title(md):
    m = re.search(r"([\w\u4e00-\u9fff]{2,14}卡)將於[^。]{0,30}發行新卡面", md)
    if m:
        return m.group(1).replace("永豐銀行", "") + "新卡面公告"
    lines = [l.strip("-# ").strip() for l in md.split("\n") if l.strip() and not l.startswith("#")]
    for l in lines:
        if l.startswith("一般消費定義"):
            return "一般消費定義"
        if re.match(r"^(公告日期|適用期間|親愛的|請選擇)", l) or len(l) < 6:
            continue
        return "信用卡公告：" + re.split(r"[，。：:]", l)[0][:20]
    return ""


def clean_title(t, kind):
    t = re.sub(r"\s+", " ", t).strip()
    parts = [p.strip() for p in re.split(r"[，,｜|！!。]|\s[-–—]\s", t) if p.strip()]
    head = parts[0] if parts else t
    if kind in ("卡片", "商務卡", "簽帳金融卡", "行動支付"):
        m = re.search(r"[\w\u4e00-\u9fff&.\- ]*?(?:卡|Card|card|Pay)", head)
        return (m.group(0).strip() if m else head)[:30]
    return head[:30]


def period_of(page, text):
    """回傳 (起, 迄)；沒寫就是 (None, None)。正文有好幾段期間時，起取最早、迄取最晚。"""
    if page.get("period"):
        a, b = page["period"]
        return a, (None if b >= "2900" else b)
    spans = []
    for m in PERIOD.finditer(text):
        y1, m1, d1, y2, m2, d2 = m.groups()
        y2 = y2 or (str(int(y1) + 1) if int(m2) < int(m1) else y1)
        try:
            spans.append((f"{y1}-{int(m1):02d}-{int(d1):02d}", f"{y2}-{int(m2):02d}-{int(d2):02d}"))
        except ValueError:
            continue
    if not spans:
        return None, None
    return min(s[0] for s in spans), max(s[1] for s in spans)


def drop_ended(md, today):
    """同一頁常同時留著上一期和這一期的活動。從寫了已結束期間的那一行起，到下一個期間或下一個分頁小標為止，整段拿掉。"""
    out, dropping, dropped = [], False, 0
    for line in md.split("\n"):
        if re.match(r"^## ", line):
            dropping = False
        spans = [m for m in PERIOD.finditer(line)]
        if spans:
            ends = []
            for m in spans:
                y1, m1, d1, y2, m2, d2 = m.groups()
                y2 = y2 or (str(int(y1) + 1) if int(m2) < int(m1) else y1)
                ends.append(f"{y2}-{int(m2):02d}-{int(d2):02d}")
            dropping = max(ends) < today
        if dropping:
            dropped += 1
            continue
        out.append(line)
    return "\n".join(out), dropped


def tidy(md, title):
    """去掉按鈕字、重複的行與空小節；沒有小標的長文用「一、」「(一)」這類編號自動分節。"""
    md = re.sub(r"(如下表|如下圖|如下|請見下表|詳下表|如表)[：:]?\s*(〔圖片〕\s*)+", r"\1" + IMG_NOTE, md)
    md = re.sub(r"\n\s*(〔圖片〕\s*)+(?=\n)", "\n", md)
    md = md.replace("〔圖片〕", "")
    out, seen, skip_list = [], set(), False
    for line in md.split("\n"):
        t = line.strip()
        core = re.sub(r"^[#\-\s]+", "", t)
        if NOISE.match(core) or core in ("", "-") and t.startswith("-"):
            continue
        if t.startswith("# ") and core == title:
            continue
        if core.startswith("請選擇您想瞭解之卡別") or core == "請選擇年份":
            skip_list = True
            continue
        if skip_list:
            if t.startswith("- ") or not t:
                continue
            skip_list = False
        key = core if len(core) > 12 else None
        if key and key in seen and not t.startswith("#"):
            continue
        if key:
            seen.add(key)
        out.append(line)
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
    text = re.sub(r"(^|\n)(#{2,4} [^\n]+)\n+(?=#{2,4} |\Z)", r"\1", text)  # 空的小節
    if "\n## " not in "\n" + text and "\n### " in "\n" + text:  # 只有三級小標（頁面沒有分頁）：升成二級，才分得出小節
        text = re.sub(r"(?m)^### ", "## ", text)
    if "\n## " not in "\n" + text:
        text, _ = importer.auto_headings(text)
    text = re.sub(r"(?m)^# .*\n?", "", text).strip()
    return text


def numbers(text):
    """重點裡的數字（百分比、金額、次數），拿去對官網原文。"""
    return set(re.findall(r"\d+(?:\.\d+)?%|NT\$\s?[\d,]+|\d[\d,]*\s?元|\d+\s?次", text))


def found(x, text):
    """重點裡的一個數字在不在官網原文：NT$300、300 元、新臺幣 300 元、3 萬都算同一個數。"""
    flat = re.sub(r"\s", "", text)
    core = re.sub(r"[^\d.%]", "", x)
    if x.endswith("%"):
        return core in flat
    n = core.replace(",", "")
    forms = {n, f"{int(float(n)):,}"} if n.replace(".", "").isdigit() else {n}
    if n.isdigit() and int(n) >= 10000 and int(n) % 1000 == 0:
        forms.add(f"{int(n) / 10000:g}萬")
    return any(re.search(r"(?<![\d,.])" + re.escape(f) + r"(?![\d,])", flat) for f in forms)


def build(pages, existing, today, all_site=False):
    by_source = {n.get("source", "").rstrip("/"): n for n in existing}
    by_title = {}
    for n in existing:
        for name in [n["title"]] + list(n.get("aliases", [])):
            by_title[name.replace(" ", "").lower()] = n
    notes, report = {}, {"off": [], "draft": [], "ended": [], "thin": [], "merged": [], "unverified": {}, "dupes": [], "kinds": {}}
    seen_body = {}
    names = card_names()
    pages = sorted(pages, key=lambda p: p["url"], reverse=True)  # 公告網址含日期：新的排前面，同名時留新的
    for p in pages:
        kind, md = p["kind"], p["markdown"]
        aliases_org = []
        title = names.get(p["url"]) if kind in ("卡片", "行動支付", "商務卡", "簽帳金融卡") else None
        title = title or (news_title(md) if kind == "公告" else clean_title(p["title"], kind))
        if kind == "國際組織":
            title = org_title(p["url"], title)
            org = title.split("｜")[0]
            aliases_org = [org] if org != title else []
        if kind == "公告" and any(n["title"] == title for n in notes.values()):
            report["off"].append({"url": p["url"], "title": title, "why": "同一主題已有較新的公告"})
            continue
        if not title or GENERIC_TITLE.match(title):
            continue
        other = p.get("area") not in (None, "信用卡")  # Firecrawl 全站擷取：信用卡以外的業務
        if other and not all_site:
            report["off"].append({"url": p["url"], "title": title, "why": f"非信用卡業務（{p['area']}），加 --all-site 才收成草稿"})
            continue
        why = admit(p, title) if not other else ("英文頁面" if len(re.findall(r"[\u4e00-\u9fff]", md)) < len(md) * 0.08 else None)
        if why:
            report["off"].append({"url": p["url"], "title": title, "why": why})
            continue
        md, cut = drop_ended(md, today)
        if cut:
            report.setdefault("trimmed", []).append({"url": p["url"], "title": title, "lines": cut})
        text = tidy(md, title)
        bad = guards.content_inject({}, title + "\n" + text)  # 間接注入：頁面裡藏著給 AI 的指令（被竄改的網頁、留言區）→ 整頁不收，列在報告請人看。這裡離線執行、讀不到資料庫，用的是種子資料的 G14 說法；在護欄頁改的說法要等發布（送變更單）時才會套用
        if bad:
            report.setdefault("injected", []).append({"url": p["url"], "title": title, "hit": bad})
            continue
        if len(text) < 150:
            report["thin"].append({"url": p["url"], "title": title, "chars": len(text)})
            continue
        start, end = period_of(p, text)
        if TYPE.get(kind) != "活動":  # 卡片、卡友服務這類頁面本身沒有期限：頁面裡某個活動的期間不能拿來當整篇的有效期
            start = end = None
        if end and end < today:
            report["ended"].append({"url": p["url"], "title": title, "end": end})
            continue
        sig = hashlib.md5(re.sub(r"\s", "", text).encode()).hexdigest()
        if sig in seen_body:
            report["dupes"].append({"url": p["url"], "same_as": seen_body[sig]})
            continue
        seen_body[sig] = p["url"]
        typ = TYPE.get(kind, "制度")
        if other:  # 其他業務：一律草稿，請人看過再發布（不併進既有筆記、不給別名）
            while any(n["title"] == title for n in list(notes.values()) + existing if n["id"] != nid(p["url"])):
                title = title + "（" + p["area"] + "）" if "（" not in title else title + "＋"
            notes[nid(p["url"])] = {"id": nid(p["url"]), "title": title, "type": "制度", "aliases": [],
                                    "tags": sorted({"官網擷取", "其他業務", p["area"]} | ({"PDF"} if p.get("pdf") else set())),
                                    "status": "草稿", "audience": "對客", "owner": "待指定", "source": p["url"], "source_level": "官網", "checked": today,
                                    "valid_from": "", "valid_to": end or "", "text": "# " + title + "\n\n" + text}
            report["other"] = report.get("other", 0) + 1
            report.setdefault("areas", {})[p["area"]] = report.setdefault("areas", {}).get(p["area"], 0) + 1
            continue
        cur = by_source.get(p["url"].rstrip("/")) or (by_title.get(title.replace(" ", "").lower()) if typ == "信用卡" else None)
        if cur:
            keep = re.split(r"\n(?:## )?" + MARK, cur["text"])[0].rstrip()
            keep = re.sub(r"\n## 資料說明\n(?:(?!\n## )[\s\S])*", "", keep).rstrip()  # 舊的出處說明（例如取自比較網站）：改以官網為來源後拿掉
            miss = sorted(x for x in numbers(keep) if not found(x, text))
            if miss:
                report["unverified"][cur["title"]] = miss
            note = dict(cur, source=p["url"], source_level="官網", checked=today, tags=sorted(set(cur.get("tags", [])) | {"官網擷取"}),
                        text=keep + "\n\n## " + MARK + f"（{today}）\n\n" + text)  # 這行是空的小節，不會被檢索到；只是分隔
            report["merged"].append({"title": cur["title"], "url": p["url"]})
            notes[cur["id"]] = note
            continue
        while any(n["title"] == title for n in list(notes.values()) + existing if n["id"] != nid(p["url"])):
            title = title + "（" + kind + "）" if "（" not in title else title + "＋"
        aliases = aliases_org if kind == "國際組織" else []  # 國際組織權益：卡別名稱（例如「Mastercard世界卡」）算點名
        if typ == "信用卡" and False:
            base = re.sub(r"^永豐", "", title)
            aliases = sorted({a for a in (title, base, base.replace(" ", ""), "永豐" + base) if a and len(a) >= 3})  # 卡名本身也放進別名：自動擷取的筆記只靠別名點名
        undated = kind == "官網活動頁" and not end
        if undated:  # 活動頁卻沒寫期間：可能是舊活動，先當草稿請人確認，不會被引用
            report["draft"].append({"url": p["url"], "title": title})
        if typ == "信用卡":
            base = re.sub(r"^永豐", "", title)
            others = [x for u, x in names.items() if x != title]
            # 別名不能是別張卡名的一部分（「世界卡」會誤點到永傳世界卡、永富世界卡）
            aliases = sorted({a for a in (title, base, base.replace(" ", ""), "永豐" + base) if a and len(a) >= 3 and not any(a in o for o in others if o != a)} | {title})
        notes[nid(p["url"])] = {"id": nid(p["url"]), "title": title, "type": typ, "aliases": aliases,
                                "tags": sorted(set(["官網擷取"] + TAGS.get(kind, []) + (["期間待確認"] if undated else []))),
                                "status": "草稿" if undated else "已發布", "audience": "對客", "owner": "信用卡部", "source": p["url"], "source_level": "官網", "checked": today,
                                "valid_from": start or "", "valid_to": end or "", "text": "# " + title + "\n\n" + text}
        report["kinds"][typ] = report["kinds"].get(typ, 0) + 1
    return list(notes.values()), report


def main(dry=False, pages=PAGES, all_site=False):
    with open(pages, encoding="utf-8") as f:
        data = json.load(f)
    today = data["at"][:10]
    existing = [n for n in knowledge.load_vault(VAULT) if not n["id"].startswith("web-")]
    notes, rep = build(data["pages"], existing, today, all_site)
    if not dry:
        for d, _, files in os.walk(VAULT):  # 先清掉上一次產生的筆記（只限 web- 開頭、標了官網擷取的），再寫新的
            for fn in files:
                p = os.path.join(d, fn)
                if fn.endswith(".md"):
                    with open(p, encoding="utf-8") as fh:
                        head = fh.read(400)
                    if re.search(r"(?m)^id: web-", head):
                        os.remove(p)
        for n in notes:
            knowledge.write_note(VAULT, n)
    new = [n for n in notes if n["id"].startswith("web-")]
    print(f"官網 {len(data['pages'])} 頁 → 新筆記 {len(new)} 篇（" + "、".join(f"{k} {v}" for k, v in rep["kinds"].items()) + f"），併入既有筆記 {len(rep['merged'])} 篇")
    print(f"草稿（活動頁沒寫期間，請人確認）{len(rep['draft'])} 篇；和信用卡無關或內容太少 {len(rep['off'])} 頁")
    if rep.get("injected"):
        print(f"疑似夾帶給 AI 的指令、沒有收進知識庫 {len(rep['injected'])} 頁（請人看過原網頁）：" + "、".join(f"{x['title']}（{x['hit']}）" for x in rep["injected"][:5]))
    print(f"頁面裡已結束的舊期活動段落：從 {len(rep.get('trimmed', []))} 頁拿掉，共 {sum(x['lines'] for x in rep.get('trimmed', []))} 行")
    print(f"略過：已結束的活動 {len(rep['ended'])} 頁、正文太少 {len(rep['thin'])} 頁、內容重複 {len(rep['dupes'])} 頁")
    if rep.get("other"):
        print(f"其他業務收成草稿 {rep['other']} 篇（" + "、".join(f"{k} {v}" for k, v in rep["areas"].items()) + "）：請各業務窗口在知識庫看過再發布")
    for t, miss in rep["unverified"].items():
        print(f"  ⚠ 〈{t}〉重點裡這些數字在官網原文找不到，請人檢查：{'、'.join(miss)}")
    with open(os.path.join(ROOT, "var", "crawl", "report.json"), "w", encoding="utf-8") as f:
        json.dump(rep, f, ensure_ascii=False, indent=1)
    return notes, rep


if __name__ == "__main__":
    a = sys.argv
    main(dry="--dry" in a, pages=a[a.index("--pages") + 1] if "--pages" in a else PAGES, all_site="--all-site" in a)
