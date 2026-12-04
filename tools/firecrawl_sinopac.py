"""用自架的 Firecrawl 抓永豐銀行官網全站（含 PDF、用瀏覽器才畫得出來的頁面），轉成 tools/web_to_notes.py 吃的格式。

    python tools/firecrawl_sinopac.py                           # 叫本機的 Firecrawl（預設 http://localhost:3002）抓全站
    python tools/firecrawl_sinopac.py --api http://10.0.0.5:3002 --limit 8000
    python tools/firecrawl_sinopac.py --from var/crawl/firecrawl_raw.json   # 不重抓，只把上次抓到的原始結果重新轉換
    python tools/web_to_notes.py --pages var/crawl/pages_firecrawl.json --all-site   # 轉成知識筆記（全站）

為什麼有這支：tools/crawl_sinopac.py 只用標準函式庫，抓不到兩種內容——用瀏覽器端程式畫出來的頁面（權益總覽、名店清單），
以及 PDF（產品說明書、權益手冊、約定條款）。Firecrawl 是開源的網站擷取服務（AGPL-3.0），會用瀏覽器打開頁面、解析 PDF、
輸出乾淨的 Markdown。

界線：
  - Firecrawl 是「在能上網的電腦上另外跑的工具」，不是平台的相依套件：這支只用標準函式庫呼叫它的 HTTP 介面，
    平台本身與公司電腦版完全不需要它。使用者決定自架（2026-12-04），抓到的內容不經過第三方雲端。
  - 只抓 bank.sinopac.com 的公開頁面：遵守 robots.txt、每次只開少量連線並隔一段時間；不登入、不送表單；
    新聞稿、英文站、網銀交易與下載區不抓（同 crawl_sinopac.SKIP_PATH）。
  - 自架版通常不需要金鑰（USE_DB_AUTHENTICATION=false）；若有設，用環境變數 FIRECRAWL_API_KEY 帶入，不寫進任何檔案。
  - 產出的每一頁都標「信用卡」或其他業務（存款外匯、貸款…）。非信用卡的頁面由 web_to_notes.py --all-site 收成「草稿」，
    要有人在知識庫按「發布」才會被 Agent 引用（會影響對客內容的一律由人決定）。

Firecrawl 介面（v2，自架版也有）：POST /v2/crawl 開工作 → GET /v2/crawl/{id} 看進度，資料超過一頁時跟著 next 往下拿。
舊版只有 /v1 的也接得上（v2 回 404 時自動改用 v1）。不認得的參數（舊版自架）回 400 時，改用最少參數重送一次。
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import crawl_sinopac as crawl  # noqa: E402

OUT = os.path.join(ROOT, "var", "crawl")
RAW = os.path.join(OUT, "firecrawl_raw.json")
PAGES = os.path.join(OUT, "pages_firecrawl.json")
API = os.environ.get("FIRECRAWL_URL", "http://localhost:3002")
START = crawl.BASE + "/sinopacBT/index.html"
EXCLUDE = [r".*/news-center/.*", r".*/sinopacBT/en/.*", r".*/english/.*", r".*/gcsdsp/.*", r".*/searchmb/.*", r".*/mmaapi.*", r".*/api/.*",
           r".*/servlet/.*", r".*log(in|out).*", r".*/sinocard/.*", r".*\.aspx?$"]
# 非信用卡的頁面歸到哪個業務（網址特徵 → 業務名稱）；只用來分類與標籤，不影響信用卡頁面的判斷
AREAS = [(r"/personal/(deposit|foreign|exchange|fx|currency)|外匯|存款", "存款外匯"), (r"/personal/(loan|mortgage|credit-loan)|貸款", "貸款"),
         (r"/personal/(wealth|trust|fund|invest|insurance)|財富|信託|基金|保險", "財富管理"), (r"/(digital|dawho|mma|app)", "數位帳戶與 App"),
         (r"/(business|corporate|sme|company)", "企業金融"), (r"/(about|ir|esg|csr|recruit)", "關於永豐")]


def _req(method, url, body=None, key=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json", "Accept": "application/json"}
    if key:
        h["Authorization"] = "Bearer " + key
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _body(limit, full=True):
    """full=False：最少參數（舊版自架不認得新參數時用）。"""
    scrape = {"formats": ["markdown"], "onlyMainContent": True}
    if not full:
        return {"url": START, "limit": limit, "scrapeOptions": scrape}
    return {"url": START, "limit": limit, "sitemap": "include", "crawlEntireDomain": True, "allowSubdomains": False, "allowExternalLinks": False,
            "excludePaths": EXCLUDE, "maxConcurrency": 2, "delay": 0.5, "ignoreQueryParameters": True,
            "scrapeOptions": dict(scrape, parsers=["pdf"], waitFor=1500, timeout=45000, blockAds=True)}


def start(api, limit, key=None, log=print):
    """開一個擷取工作。回傳 (版本路徑, 工作代號)。"""
    last = None
    for ver in ("v2", "v1"):
        for full in (True, False):
            try:
                r = _req("POST", f"{api.rstrip('/')}/{ver}/crawl", _body(limit, full and ver == "v2"), key)
            except urllib.error.HTTPError as e:
                last = f"{ver} 回 {e.code}"
                if e.code == 400 and full:
                    log(f"  Firecrawl {ver} 不認得部分參數，改用最少參數重送")
                    continue
                if e.code == 404:
                    break  # 這一版沒有，換下一版
                if e.code == 401:
                    raise SystemExit("Firecrawl 要求金鑰：請設環境變數 FIRECRAWL_API_KEY（自架版可把 USE_DB_AUTHENTICATION 設成 false）")
                raise
            if not r.get("id"):
                raise SystemExit(f"Firecrawl 沒有回工作代號：{json.dumps(r, ensure_ascii=False)[:300]}")
            return ver, r["id"]
    raise SystemExit(f"連不到 Firecrawl 的擷取介面（{last}）。請確認自架服務已啟動：{api}")


def wait(api, ver, job, key=None, every=5, log=print, max_wait=6 * 3600):
    """等工作做完，把每一頁收齊（資料多時跟著 next 一頁一頁拿）。"""
    url, t0 = f"{api.rstrip('/')}/{ver}/crawl/{job}", time.time()
    while True:
        r = _req("GET", url, key=key)
        st = r.get("status")
        log(f"  {st}：{r.get('completed', 0)}／{r.get('total', 0)} 頁（{int(time.time() - t0)} 秒）", flush=True)
        if st in ("completed", "failed", "cancelled"):
            break
        if time.time() - t0 > max_wait:
            raise SystemExit("等太久了，工作還沒做完；可稍後用 --job 繼續拿結果")
        time.sleep(every)
    if st != "completed":
        raise SystemExit(f"Firecrawl 擷取失敗（{st}）：{r.get('error', '')}")
    docs, nxt = list(r.get("data") or []), r.get("next")
    while nxt:
        nxt = urllib.parse.urljoin(api.rstrip("/") + "/", nxt)  # next 可能是完整網址，也可能是相對路徑
        if urllib.parse.urlsplit(nxt).netloc != urllib.parse.urlsplit(api).netloc:  # 只跟著回到同一台 Firecrawl
            nxt = urllib.parse.urlunsplit(urllib.parse.urlsplit(api)[:2] + urllib.parse.urlsplit(nxt)[2:])
        r = _req("GET", nxt, key=key)
        docs += r.get("data") or []
        nxt = r.get("next")
    return docs


def area_of(url, title):
    s = urllib.parse.urlsplit(url).path + " " + title
    for rx, name in AREAS:
        if re.search(rx, s, re.I):
            return name
    return "其他"


def convert(docs, at=None):
    """Firecrawl 的結果 → crawl_sinopac 的 pages 格式（web_to_notes.py 直接吃），每頁多一個 area（信用卡或其他業務）。"""
    pages, skipped, seen = [], [], set()
    for d in docs:
        meta = d.get("metadata") or {}
        raw = meta.get("sourceURL") or meta.get("url") or d.get("url") or ""
        url = crawl.norm(raw) if raw else ""
        md = (d.get("markdown") or "").strip()
        if not url or urllib.parse.urlsplit(url).netloc != crawl.HOST:
            skipped.append({"url": raw, "why": "不是永豐銀行官網"})
            continue
        if crawl.SKIP_PATH.search(urllib.parse.urlsplit(url).path):
            skipped.append({"url": url, "why": "不抓的區域（新聞稿、英文站、網銀）"})
            continue
        if url in seen:
            continue
        seen.add(url)
        code = meta.get("statusCode")
        if code and int(code) >= 400:
            skipped.append({"url": url, "why": f"官網回 {code}"})
            continue
        title = meta.get("title") or meta.get("ogTitle") or ""
        if isinstance(title, list):
            title = title[0] if title else ""
        pdf = url.lower().endswith(".pdf") or "pdf" in str(meta.get("contentType", "")).lower()
        if pdf and not title:
            title = urllib.parse.unquote(url.rsplit("/", 1)[-1])[:-4]
        md = _clean(md)
        kind = crawl.kind_of(url, title, md)
        card = crawl.relevant(kind, title, md)
        pages.append({"url": url, "kind": kind, "title": title.strip(), "markdown": md, "main": True, "chars": len(md), "score": crawl.score(title, md),
                      "period": None, "area": "信用卡" if card else area_of(url, title), "pdf": pdf, "via": "firecrawl"})
    by = {}
    for p in pages:
        by[p["area"]] = by.get(p["area"], 0) + 1
    return {"at": at or time.strftime("%Y-%m-%d %H:%M"), "visited": len(docs), "skipped": len(skipped), "left": 0, "pages": pages,
            "errors": [], "skipped_detail": skipped, "areas": by, "via": "firecrawl", "list_periods": {}}


_IMG = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]*)\]\((?:[^()]|\([^)]*\))*\)")


def _clean(md):
    """拿掉圖片與連結網址（只留連結文字）、壓掉多餘空行；檢索看的是文字。"""
    md = _IMG.sub("", md)
    md = _LINK.sub(lambda m: m.group(1), md)
    return re.sub(r"\n{3,}", "\n\n", md).strip()


def main(argv):
    def opt(name, default=None):
        return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else default
    os.makedirs(OUT, exist_ok=True)
    key = os.environ.get("FIRECRAWL_API_KEY") or None
    if "--from" in argv:
        with open(opt("--from"), encoding="utf-8") as f:
            raw = json.load(f)
        docs = raw.get("data", raw) if isinstance(raw, dict) else raw
    else:
        api, limit = opt("--api", API), int(opt("--limit", 8000))
        if "--job" in argv:
            ver, job = opt("--ver", "v2"), opt("--job")
        else:
            print(f"請 Firecrawl（{api}）抓 {crawl.BASE} 全站，最多 {limit} 頁…")
            ver, job = start(api, limit, key)
            print(f"  工作代號 {job}（{ver}）；中斷的話可用 --job {job} 繼續拿結果")
        docs = wait(api, ver, job, key)
        with open(RAW, "w", encoding="utf-8") as f:
            json.dump({"at": time.strftime("%Y-%m-%d %H:%M"), "data": docs}, f, ensure_ascii=False)
    out = convert(docs)
    with open(PAGES, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"收到 {out['visited']} 頁 → 留下 {len(out['pages'])} 頁（" + "、".join(f"{k} {v}" for k, v in sorted(out["areas"].items(), key=lambda kv: -kv[1]))
          + f"），其中 PDF {sum(1 for p in out['pages'] if p['pdf'])} 份；略過 {out['skipped']} 頁")
    print(f"下一步：python tools/web_to_notes.py --pages {os.path.relpath(PAGES, ROOT)}" + (" --all-site" if "--card-only" not in argv else ""))
    return out


if __name__ == "__main__":
    main(sys.argv[1:])
