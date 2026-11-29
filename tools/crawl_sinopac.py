"""爬永豐銀行官網（bank.sinopac.com 整個網域）裡和信用卡有關的公開頁面，存成結構化資料。

    python tools/crawl_sinopac.py               # 抓取並存到 var/crawl/pages.json（快取在 var/crawl/html/，重跑只抓新的）
    python tools/crawl_sinopac.py --refresh     # 不用快取，全部重抓

做法：
  - 先讀 robots.txt（目前全站允許），從 sitemap.xml、首頁、「刷卡享優惠」清單（list.do，sitemap 沒列齊）出發，
    沿著站內連結走遍整個 bank.sinopac.com；每一頁都看內容判斷是不是和信用卡有關，有關的才留下。
    信用卡區（/personal/credit-card/）一律留；其他區（官網活動頁 /webevents/、常見問題、理財文章、公告、舊站 /bsp/、/mma8/ 說明頁）
    要正文裡信用卡相關的詞夠多才留。
  - 新聞中心（/news-center/ 的新聞稿）不抓：新聞稿是當時的宣傳，條件以活動頁為準，而且多半已經結束。
  - 每 0.5 秒最多一個請求，帶清楚的 User-Agent；不送表單、不登入、不碰網銀交易頁與其他網域，PDF 與圖片不抓。
  - 有些頁面的內容是瀏覽器端程式畫出來的（權益總覽、名店清單…），直接抓只拿到空殼。裝了 playwright 與 Chrome 時，
    正文太少的頁面會再用無頭瀏覽器打開一次取畫好的內容（選用；沒裝就略過，報告會列出來）。
  - 只取頁面正文：有 #mainArea 的只取那一塊並把分頁標題變成「##」小標；其他頁面略過選單、頁首頁尾、表單與圖片。
只抓公開頁面，不含任何客戶資料。抓下來的內容要經 tools/web_to_notes.py 轉成知識筆記，並走平台的覆核才會被引用。
"""
import hashlib
import html
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fp import importer  # noqa: E402

HOST = "bank.sinopac.com"
BASE = "https://" + HOST
CC = "/sinopacBT/personal/credit-card/"
UA = "FinPulse-PoC-research/0.1 (internal knowledge base prototype; low rate)"
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "var", "crawl")
DELAY = 0.5  # 兩個請求之間至少隔多久（三條連線共用這個間隔，整體每秒最多兩個請求）
WORKERS = 3
_gate, _last = threading.Lock(), [0.0]
MAX_PAGES = 5000
NOT_PAGE = re.compile(r"\.(pdf|jpe?g|png|gif|svg|webp|zip|rar|docx?|xlsx?|pptx?|mp4|mp3|css|js|ico|json|xml|txt)$", re.I)
SKIP_PATH = re.compile(r"(?i)(/news-center/|/sinopacbt/en/|/english/|/gcsdsp/|/docdownload/|/searchmb/|logout|login|/sinocard/|/mmaapi|/api/|/servlet/|\.aspx?$)")
# 信用卡區的分類（網址開頭 → 類別）；其他區看網址特徵
CC_KINDS = [("introduction/bankcard/", "卡片"), ("introduction/co-brand/", "卡片"), ("introduction/mobile/", "行動支付"), ("introduction/business/", "商務卡"),
            ("introduction/debit/", "簽帳金融卡"), ("introduction/cash/", "卡片"), ("discount/installment", "分期"), ("discount/", "活動"),
            ("card-right/", "卡友服務"), ("right/", "國際組織"), ("bonus/", "紅利"), ("manage/", "分期"), ("online-apply/", "辦卡"),
            ("news/", "公告"), ("fraud-prevention/", "卡友服務")]
WORDS = ("信用卡", "刷卡", "卡友", "持卡人", "正卡", "附卡", "年費", "刷卡金", "豐點", "紅利", "現金回饋", "海外消費", "分期", "預借現金", "循環信用",
         "帳單", "繳卡費", "Apple Pay", "Google Pay", "Samsung Pay", "Garmin Pay", "大咖", "DACARD", "核卡", "辦卡", "簽帳金融卡", "Visa", "Mastercard", "JCB")


def norm(url, base=None):
    url = html.unescape(urllib.parse.urljoin(base or BASE + "/", url.strip()))
    p = urllib.parse.urlsplit(url)
    if p.path.lower().endswith("/rwd.html"):  # 站內的「電腦版／手機版」轉址頁：取它指向的電腦版網址
        w = urllib.parse.parse_qs(p.query).get("w")
        if w:
            return norm(w[0])
    path = re.sub(r"(?i)^/sinopacbt/", "/sinopacBT/", p.path or "/")
    q = "&".join(x for x in p.query.split("&") if x and not x.lower().startswith(("utm_", "openapp", "openexternal", "fbclid", "gclid")))
    return urllib.parse.urlunsplit(("https", p.netloc.lower(), path, q, ""))


def in_scope(url):
    p = urllib.parse.urlsplit(url)
    if p.netloc != HOST or NOT_PAGE.search(p.path) or SKIP_PATH.search(p.path):
        return False
    return not (p.query and not p.path.endswith("list.do"))  # 有查詢參數的多半是搜尋或表單結果，不抓


def kind_of(url, title, text):
    path = urllib.parse.urlsplit(url).path
    if path.startswith(CC):
        rest = path[len(CC):]
        for prefix, kind in CC_KINDS:
            if rest.startswith(prefix):
                return kind
        return "信用卡其他"
    if "/webevents/" in path:
        return "官網活動頁"
    if "/faq/" in path.lower() or "常見問題" in title:
        return "常見問題"
    if "/article/" in path:
        return "理財文章"
    if "announcement" in path or "/news" in path:
        return "站內公告"
    return "其他"


def score(title, text):
    """信用卡相關程度：標題提到卡片很有力；正文看關鍵詞出現次數。"""
    t = title + " " + text[:20000]
    hits = sum(t.count(w) for w in WORDS)
    return hits + (10 if re.search(r"卡|刷", title) else 0)


def relevant(kind, title, text):
    if kind in ("卡片", "行動支付", "商務卡", "簽帳金融卡", "活動", "分期", "卡友服務", "國際組織", "紅利", "辦卡", "公告", "信用卡其他"):
        return True
    return score(title, text) >= (6 if kind in ("官網活動頁", "常見問題", "理財文章") else 12)


def fetch(url, refresh=False):
    os.makedirs(os.path.join(OUT, "html"), exist_ok=True)
    path = os.path.join(OUT, "html", hashlib.sha1(url.encode()).hexdigest()[:16] + ".html")
    if not refresh and os.path.exists(path):
        with open(path, "rb") as f:
            return f.read(), True
    with _gate:
        wait = _last[0] + DELAY - time.time()
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.time()
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "zh-TW"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            if "html" not in (r.headers.get("Content-Type") or "text/html"):
                return None, "不是網頁"
            data = r.read(3_000_000)
    except urllib.error.HTTPError as e:
        return None, f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001  網路錯誤記下來，不中斷整批
        return None, str(e)[:80]
    with open(path, "wb") as f:
        f.write(data)
    return data, False


def text_of(data):
    try:
        return importer._decode(data, data[:4096])[0]
    except importer.Unsupported:  # 不是網頁（例如 PDF、圖片）：當成沒有內容
        return ""


def periods(page):
    """「刷卡享優惠」清單上每個活動的期間（data-period="開始-結束"）。"""
    out = {}
    for m in re.finditer(r'<a href="([^"]+)">\s*<img[^>]*data-period="(\d{14})-(\d{14})"', page):
        a, b = m.group(2), m.group(3)
        out[norm(m.group(1), BASE + CC + "discount/list.html")] = (f"{a[:4]}-{a[4:6]}-{a[6:8]}", f"{b[:4]}-{b[4:6]}-{b[6:8]}")
    return out


def main_html(page):
    """有 #mainArea 的只留那一塊，分頁標題換成 h2、分頁裡原本的 h2 降成 h3；沒有就回傳整頁（轉換器會略過選單與頁首頁尾）。"""
    i = page.find('id="mainArea"')
    if i < 0:
        i = page.find('class="mainArea"')
    if i < 0:
        return page, False
    j = page.find('class="footer', i)
    body = page[page.rfind("<", 0, i):j if j > 0 else None]
    tabs = dict((m.group(1), re.sub(r"<[^>]+>|\s+", " ", m.group(2)).strip())
                for m in re.finditer(r'<a[^>]*href="#list(\d+)"[^>]*>(.*?)</a>', body, re.S))
    body = re.sub(r'<div class="tab-lv2[^"]*"[^>]*>.*?</div>', "", body, count=1, flags=re.S)
    body = re.sub(r"<(/?)h2(\W)", r"<\1h3\2", body)
    body = re.sub(r"<img\b[^>]*>", "〔圖片〕", body)  # 圖片留一個記號：活動的回饋率表常是圖片，轉筆記時要標出「這裡有圖、文字沒收到」
    body = re.sub(r'<div class="tab-box[^"]*" data-list="(\d+)"[^>]*>', lambda m: f'<div><h2>{html.escape(tabs.get(m.group(1), ""))}</h2>' if tabs.get(m.group(1)) else "<div>", body)
    return body, True


def to_markdown(page):
    body, ok = main_html(page)
    p = importer._Html()
    p.feed(body)
    p.close()
    p.flush()
    md = re.sub(r"\n{3,}", "\n\n", "\n".join(p.lines)).strip()
    return md, ok


def title_of(page):
    m = re.search(r"<title>(.*?)</title>", page, re.S | re.I)
    t = html.unescape(re.sub(r"\s+", " ", m.group(1))).strip() if m else ""
    return re.sub(r"\s*[–—|｜-]\s*永豐銀行\s*$", "", t)


def render_thin(pages, refresh=False, log=print):
    """正文太少的頁面用無頭瀏覽器再開一次（選用，需要 playwright）。回傳補到內容的頁數。"""
    thin = [p for p in pages if p["chars"] < 300]
    if not thin:
        return 0
    try:
        import asyncio
        from playwright.async_api import async_playwright
    except ImportError:
        log(f"  {len(thin)} 頁正文太少；沒有安裝 playwright，略過瀏覽器補抓")
        return 0
    exe = next((x for x in ("/usr/bin/google-chrome", "/usr/bin/chromium") if os.path.exists(x)), None)

    async def run():
        got = 0
        async with async_playwright() as pw:
            b = await pw.chromium.launch(**({"executable_path": exe} if exe else {}))
            pg = await b.new_page(user_agent=UA, locale="zh-TW")
            for p in thin:
                path = os.path.join(OUT, "html", hashlib.sha1(p["url"].encode()).hexdigest()[:16] + ".r.html")
                if refresh or not os.path.exists(path):
                    try:
                        await pg.goto(p["url"], wait_until="networkidle", timeout=45000)
                        await pg.wait_for_timeout(800)
                        html_ = await pg.content()
                    except Exception as e:  # noqa: BLE001
                        log(f"  瀏覽器開不了 {p['url']}：{str(e)[:60]}")
                        continue
                    with open(path, "w", encoding="utf-8") as f:
                        f.write(html_)
                    time.sleep(DELAY)
                with open(path, encoding="utf-8") as f:
                    md, main = to_markdown(f.read())
                if len(md) > p["chars"] + 100:
                    p.update(markdown=md, main=main, chars=len(md), rendered=True)
                    got += 1
            await b.close()
        return got
    return asyncio.run(run())


def crawl(refresh=False, max_pages=MAX_PAGES, log=print):
    rp = urllib.robotparser.RobotFileParser(BASE + "/robots.txt")
    rp.read()
    sm, _ = fetch(BASE + "/sitemap.xml", refresh)
    seeds = [BASE + "/sinopacBT/index.html", BASE + "/sinopacBT/personal.html", BASE + "/sinopacBT/footer/sitemap.html"]
    seeds += [norm(u) for u in re.findall(r"<loc>\s*(.*?)\s*</loc>", text_of(sm))]
    lst, _ = fetch(BASE + CC + "discount/list.do", True)  # 活動清單每次都重抓
    period = periods(text_of(lst))
    seeds = list(period) + seeds
    queue, seen, pages, errors, skipped = [u for u in dict.fromkeys(seeds) if in_scope(u)], set(), [], [], 0
    started, fetched = time.time(), 0
    pool = ThreadPoolExecutor(WORKERS)
    while queue and fetched < max_pages:
        batch = []
        while queue and len(batch) < WORKERS * 4:
            url = queue.pop(0)
            if url not in seen and rp.can_fetch(UA, url):
                seen.add(url)
                batch.append(url)
        for url, (data, info) in zip(batch, pool.map(lambda u: fetch(u, refresh), batch)):
            fetched += 1
            if fetched % 200 == 0:
                log(f"  已看 {fetched} 頁（{int(time.time() - started)} 秒），信用卡相關 {len(pages)} 頁，佇列還有 {len(queue)}", flush=True)
            skipped += _handle(url, data, info, period, seen, queue, pages, errors)
    pool.shutdown()
    rendered = render_thin(pages, refresh, log)
    if rendered:
        log(f"  用瀏覽器補到 {rendered} 頁的內容")
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "pages.json"), "w", encoding="utf-8") as f:
        json.dump({"at": time.strftime("%Y-%m-%d %H:%M"), "visited": fetched, "skipped": skipped, "left": len(queue), "pages": pages, "errors": errors,
                   "list_periods": {k: list(v) for k, v in period.items()}}, f, ensure_ascii=False, indent=1)
    return pages, errors, fetched


def _handle(url, data, info, period, seen, queue, pages, errors):
    """處理一頁：收集站內連結、判斷是否和信用卡有關。回傳 1 表示看過但不相關。"""
    if True:
        if data is None:
            errors.append({"url": url, "error": info})
            return 0
        page = text_of(data)
        if "<html" not in page[:5000].lower():
            return 0
        for href in re.findall(r'href\s*=\s*["\']([^"\']+)["\']', page):
            if href.startswith(("javascript:", "mailto:", "tel:", "#")):
                continue
            nxt = norm(href, url)
            if nxt not in seen and in_scope(nxt):
                queue.append(nxt)
        title = title_of(page)
        md, main = to_markdown(page)
        kind = kind_of(url, title, md)
        if not relevant(kind, title, md):
            return 1
        pages.append({"url": url, "kind": kind, "title": title, "markdown": md, "main": main, "chars": len(md), "score": score(title, md),
                      "period": period.get(url) or period.get(url.replace("_H.html", ".html"))})
        return 0


if __name__ == "__main__":
    ps, errs, n = crawl(refresh="--refresh" in sys.argv)
    by = {}
    for p in ps:
        by[p["kind"]] = by.get(p["kind"], 0) + 1
    print(f"看過 {n} 頁，信用卡相關 {len(ps)} 頁：" + "、".join(f"{k} {v}" for k, v in sorted(by.items(), key=lambda kv: -kv[1])) + f"；失敗 {len(errs)} 頁")
