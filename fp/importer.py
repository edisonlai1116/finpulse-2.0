"""把業務手上的文件轉成知識筆記的草稿內容（Markdown）。

支援 Word（.docx）、PowerPoint（.pptx）、Excel（.xlsx）、CSV、網頁（.html）、Markdown、純文字，全部只用標準函式庫：
Office 檔其實是一包 XML。標題樣式／投影片標題／工作表名稱轉成小節（##），清單轉成「- 」，
表格轉成 Markdown 表格（整張保留在同一個小節，不會被切散）。沒有標題的文字檔會依「一、」「第一條」這類編號自動分段。
PDF：這台電腦有裝 pypdf（或 PyPDF2、PyMuPDF）才讀得到，沒裝就請使用者另存成 Word；掃描檔一律不支援。
這裡只做轉換、不儲存；存檔仍走知識庫的編輯與覆核流程。
"""
import csv
import datetime
import io
import re
import unicodedata
import zipfile
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
MAX_BYTES = 3 * 1024 * 1024


class Unsupported(ValueError):
    pass


def _text(el):
    out = []
    for n in el.iter():
        if n.tag == W + "t":
            out.append(n.text or "")
        elif n.tag in (W + "tab",):
            out.append(" ")
        elif n.tag in (W + "br", W + "cr"):
            out.append("\n")
    return "".join(out).strip()


def _level(p):
    st = p.find(f"{W}pPr/{W}pStyle")
    val = (st.get(W + "val") if st is not None else "") or ""
    if re.fullmatch(r"title|標題|a[0-9]?", val, flags=re.I) and "heading" not in val.lower():
        return -1  # 文件標題 → 筆記名稱
    m = re.search(r"(?:heading|標題)\s*([1-6])?", val, flags=re.I)
    if m:
        return int(m.group(1) or 1)
    return int(val) if val in ("1", "2", "3") else 0  # 中文版 Word 的標題樣式代號常是 1、2、3


def _docx(data):
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        info = z.getinfo("word/document.xml")
    except (zipfile.BadZipFile, KeyError):
        raise Unsupported("這不是有效的 Word（.docx）檔。舊版 .doc 請先另存成 .docx")
    if info.file_size > 20 * 1024 * 1024:
        raise Unsupported("文件內容太大，請拆成幾份再匯入")
    xml = z.read(info)
    if b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:
        raise Unsupported("文件含有不支援的內容")
    body = ET.fromstring(xml).find(W + "body")
    lines, warns = [], []
    for el in list(body) if body is not None else []:
        if el.tag == W + "p":
            t = _text(el)
            if not t:
                continue
            lv = _level(el)
            if lv == -1 and not any(l.startswith("# ") for l in lines):
                lines = ["# " + t.replace("\n", " "), ""] + lines
            elif lv:
                lines += ["", "#" * min(abs(lv) + 1, 4) + " " + t.replace("\n", " "), ""]  # 文件的標題 1 對應筆記的小節（##）
            elif el.find(f"{W}pPr/{W}numPr") is not None:
                lines.append("- " + t.replace("\n", " "))
            else:
                lines += [t, ""]
        elif el.tag == W + "tbl":
            rows = [[_text(c).replace("\n", " ").replace("|", "／") for c in r.findall(W + "tc")] for r in el.findall(W + "tr")]
            rows = [r for r in rows if any(r)]
            if rows:
                n = max(len(r) for r in rows)
                rows = [r + [""] * (n - len(r)) for r in rows]
                lines += ["", "| " + " | ".join(rows[0]) + " |", "|" + "---|" * n] + ["| " + " | ".join(r) + " |" for r in rows[1:]] + [""]
    if z.namelist() and any(n.startswith("word/media/") for n in z.namelist()):
        warns.append("文件裡的圖片沒有匯入；圖片上的文字請另外補上")
    return "\n".join(lines), warns


def _xml(z, name, limit=30 * 1024 * 1024):
    """從 Office 壓縮包讀一個 XML 檔並解析；擋掉過大的內容與 DTD（避免實體展開）。"""
    try:
        info = z.getinfo(name)
    except KeyError:
        return None
    if info.file_size > limit:
        raise Unsupported("文件內容太大，請拆成幾份再匯入")
    xml = z.read(info)
    if b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:
        raise Unsupported("文件含有不支援的內容")
    return ET.fromstring(xml)


def _table(rows):
    """二維陣列 → Markdown 表格（第一列當表頭）。空的列與尾端空欄會拿掉。"""
    rows = [[str(c).replace("\n", " ").replace("|", "／").strip() for c in r] for r in rows]
    rows = [r for r in rows if any(r)]
    if not rows:
        return []
    n = max(max((i + 1 for i, c in enumerate(r) if c), default=0) for r in rows)
    rows = [(r + [""] * n)[:n] for r in rows]
    return ["", "| " + " | ".join(rows[0]) + " |", "|" + "---|" * n] + ["| " + " | ".join(r) + " |" for r in rows[1:]] + [""]


def _rels(z, path):
    """讀 .rels 檔，回傳 {關聯 id: 目標路徑}。"""
    root = _xml(z, path)
    return {} if root is None else {r.get("Id"): r.get("Target", "") for r in root}


# ---------- Excel
S_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
R_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
MAX_ROWS = 300


def _num(v, kind):
    """Excel 存的是原始數字：百分比存成 0.015、日期存成序號。依儲存格格式還原成人看到的樣子。"""
    try:
        f = float(v)
    except ValueError:
        return v
    if kind == "pct":
        return "%.10g%%" % round(f * 100, 6)
    if kind == "date" and 1 <= f < 2958466:
        d = datetime.datetime(1899, 12, 30) + datetime.timedelta(days=f)
        return d.strftime("%Y-%m-%d") if f == int(f) else d.strftime("%Y-%m-%d %H:%M")
    return "%.10g" % f


def _xlsx(data):
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        wb = _xml(z, "xl/workbook.xml")
    except zipfile.BadZipFile:
        wb = None
    if wb is None:
        raise Unsupported("這不是有效的 Excel（.xlsx）檔。舊版 .xls 請先另存成 .xlsx")
    shared = []
    sst = _xml(z, "xl/sharedStrings.xml")
    for si in (sst if sst is not None else []):  # 字串可能拆成多段（部分粗體等）；注音標記（rPh）不算內容
        shared.append("".join(t.text or "" for r in si if r.tag != S_NS + "rPh" for t in ([r] if r.tag == S_NS + "t" else r.iter(S_NS + "t"))))
    kinds = []  # 每個儲存格樣式是百分比、日期還是一般數字
    st = _xml(z, "xl/styles.xml")
    if st is not None:
        custom = {n.get("numFmtId"): n.get("formatCode", "") for n in st.iter(S_NS + "numFmt")}
        xfs = st.find(S_NS + "cellXfs")
        for xf in (xfs if xfs is not None else []):
            fid = xf.get("numFmtId", "0")
            code = re.sub(r'"[^"]*"|\[[^\]]*\]', "", custom.get(fid, ""))
            kinds.append("pct" if fid in ("9", "10") or "%" in code else
                         "date" if fid in ("14", "15", "16", "17", "22") or (code and re.search(r"[ymd]", code, flags=re.I) and not re.search(r"[0#]", code)) else "")
    rels = _rels(z, "xl/_rels/workbook.xml.rels")
    lines, warns, formulas = [], [], 0
    sheets = wb.find(S_NS + "sheets")
    for sh in (sheets if sheets is not None else []):
        if sh.get("state") in ("hidden", "veryHidden"):
            continue
        target = rels.get(sh.get(R_ID), "")
        root = _xml(z, target.lstrip("/") if target.startswith("/") else "xl/" + target)
        if root is None:
            continue
        rows = []
        for row in root.iter(S_NS + "row"):
            cells = {}
            for c in row.findall(S_NS + "c"):
                col = 0
                for ch in re.sub(r"[^A-Z]", "", c.get("r", "A").upper()):
                    col = col * 26 + ord(ch) - 64
                v, t = c.findtext(S_NS + "v"), c.get("t")
                formulas += c.find(S_NS + "f") is not None
                if t == "s" and v is not None:
                    val = shared[int(v)] if v.isdigit() and int(v) < len(shared) else ""
                elif t == "inlineStr":
                    val = "".join(x.text or "" for x in c.iter(S_NS + "t"))
                elif t == "b":
                    val = "是" if v == "1" else "否"
                elif v is None:
                    val = ""
                elif t in ("str", "e"):
                    val = v
                else:
                    si = int(c.get("s", "0") or 0)
                    val = _num(v, kinds[si] if si < len(kinds) else "")
                if val != "" and col <= 60:
                    cells[max(col, 1) - 1] = val
            if cells:
                rows.append([cells.get(i, "") for i in range(max(cells) + 1)])
        if not rows:
            continue
        if len(rows) > MAX_ROWS:
            warns.append(f"工作表「{sh.get('name')}」有 {len(rows)} 列，只匯入前 {MAX_ROWS} 列")
            rows = rows[:MAX_ROWS]
        lines += ["", "## " + (sh.get("name") or "工作表")] + _table(rows)
    if not lines:
        raise Unsupported("這個 Excel 檔裡沒有讀到資料")
    warns.append("每個工作表轉成一個小節、第一列當表頭；合併儲存格與多層表頭請對照原檔檢查")
    if formulas:
        warns.append("公式匯入的是存檔當下算好的值")
    return "\n".join(lines), warns


# ---------- PowerPoint
A_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
P_NS = "{http://schemas.openxmlformats.org/presentationml/2006/main}"


def _pptx(data):
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        pres = _xml(z, "ppt/presentation.xml")
    except zipfile.BadZipFile:
        pres = None
    if pres is None:
        raise Unsupported("這不是有效的 PowerPoint（.pptx）檔。舊版 .ppt 請先另存成 .pptx")
    rels = _rels(z, "ppt/_rels/presentation.xml.rels")
    order = ["ppt/" + rels[s.get(R_ID)].lstrip("/") for s in pres.iter(P_NS + "sldId") if rels.get(s.get(R_ID))]
    order = order or sorted((n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)), key=lambda n: int(re.findall(r"\d+", n)[-1]))
    para = lambda p: "".join((r.text or "") if r.tag == A_NS + "t" else "\n" for r in p.iter() if r.tag in (A_NS + "t", A_NS + "br")).strip()  # noqa: E731
    lines, title0 = [], ""
    for i, name in enumerate(order, 1):
        root = _xml(z, name)
        if root is None:
            continue
        title, body = "", []
        for el in root.iter():
            if el.tag == P_NS + "sp":
                ph = el.find(f"{P_NS}nvSpPr/{P_NS}nvPr/{P_NS}ph")
                kind = ph.get("type", "body") if ph is not None else ""
                texts = [t for t in (para(p) for p in el.iter(A_NS + "p")) if t]
                if kind in ("title", "ctrTitle") and texts and not title:
                    title = " ".join(texts).replace("\n", " ")
                elif kind not in ("sldNum", "dt", "ftr"):
                    body += ["- " + t.replace("\n", " ") for t in texts]
            elif el.tag == A_NS + "tbl":
                body += _table([[" ".join(t for t in (para(p) for p in c.iter(A_NS + "p")) if t) for c in r.findall(A_NS + "tc")] for r in el.findall(A_NS + "tr")])
        if i == 1 and title and not body:
            title0 = title  # 只有標題的第一頁＝封面 → 筆記名稱
            continue
        if title or body:
            lines += ["", "## " + (title or f"第 {i} 頁"), ""] + body
    if not lines and not title0:
        raise Unsupported("這份簡報裡沒有讀到文字（可能整頁都是圖片）")
    warns = ["每頁投影片轉成一個小節；圖片、圖表與備忘稿沒有匯入，圖上的文字請另外補上"]
    return ("# " + title0 + "\n" if title0 else "") + "\n".join(lines), warns


# ---------- 網頁
class _Html(HTMLParser):
    SKIP = {"script", "style", "noscript", "nav", "header", "footer", "aside", "form", "svg", "button", "select", "iframe", "template"}
    BLOCK = {"p", "div", "section", "article", "main", "ul", "ol", "dl", "dd", "dt", "blockquote", "pre", "figure", "figcaption", "body"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.lines, self.buf, self.skip, self.title, self.in_title = [], [], 0, "", False
        self.head, self.li, self.table, self.row, self.cell = 0, False, None, None, None

    def flush(self):
        t = re.sub(r"\s+", " ", "".join(self.buf)).strip()
        self.buf = []
        if not t:
            return
        if self.head:
            self.lines += ["", "#" * self.head + " " + t, ""]
        elif self.li:
            self.lines.append("- " + t)
        else:
            self.lines += [t, ""]

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        if self.skip:
            return
        if tag == "title":
            self.in_title = True
        elif tag == "br" and self.cell is None:
            self.flush()
        elif re.fullmatch(r"h[1-6]", tag):
            self.flush()
            n = int(tag[1])
            self.head = 1 if n == 1 and not any(l.startswith("# ") for l in self.lines) else min(max(n, 2), 4)
        elif tag == "li":
            self.flush()
            self.li = True
        elif tag == "table":
            self.flush()
            self.table = []
        elif tag == "tr" and self.table is not None:
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []
        elif tag in self.BLOCK:
            self.flush()

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag == "title":
            self.in_title = False
        elif re.fullmatch(r"h[1-6]", tag):
            self.flush()
            self.head = 0
        elif tag == "li":
            self.flush()
            self.li = False
        elif tag in ("td", "th") and self.cell is not None:
            self.row.append(re.sub(r"\s+", " ", "".join(self.cell)).strip())
            self.cell = None
        elif tag == "tr" and self.row is not None and self.table is not None:
            self.table.append(self.row)
            self.row = None
        elif tag == "table" and self.table is not None:
            self.lines += _table(self.table)
            self.table = None
        elif tag in self.BLOCK:
            self.flush()

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        elif not self.skip:
            (self.cell if self.cell is not None else self.buf).append(data)


def _decode(data, hint=b""):
    """文字檔的編碼：先試 UTF-8，再看網頁自己宣告的編碼，最後試 Big5。回傳（文字，是否不是 UTF-8）。"""
    try:
        return data.decode("utf-8-sig"), False
    except UnicodeDecodeError:
        pass
    m = re.search(rb"charset=[\"']?([A-Za-z0-9_\-]+)", hint)
    for enc in ([m.group(1).decode("ascii")] if m else []) + ["cp950"]:
        try:
            return data.decode(enc), True
        except (UnicodeDecodeError, LookupError):
            continue
    raise Unsupported("讀不出這個檔案的文字編碼，請另存成 UTF-8")


def _html(data):
    text, _ = _decode(data, data[:4096])
    p = _Html()
    p.feed(text)
    p.close()
    p.flush()
    title = re.sub(r"\s+", " ", p.title).strip()
    title = re.split(r"\s*[|｜\-–—_]\s*", title)[0][:40] if title else ""  # 「產品名｜永豐銀行」只留前半
    body = "\n".join(p.lines)
    if title and not re.search(r"^# ", body, flags=re.M):
        body = "# " + title + "\n\n" + body
    return body, ["網頁的選單、頁首頁尾與表單已略過，圖片沒有匯入；請檢查留下來的是不是正文，並在「來源」填上網址"]


# ---------- CSV
def _csv(data):
    text, odd = _decode(data)
    try:
        dialect = csv.Sniffer().sniff(text[:4000], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows = [r for r in csv.reader(io.StringIO(text), dialect) if any(c.strip() for c in r)]
    if not rows:
        raise Unsupported("這個 CSV 檔裡沒有讀到資料")
    warns = ["檔案不是 UTF-8，已用 Big5 讀取；請檢查有沒有亂碼"] if odd else []
    if len(rows) > MAX_ROWS:
        warns.append(f"共 {len(rows)} 列，只匯入前 {MAX_ROWS} 列")
    return "\n".join(_table(rows[:MAX_ROWS])), warns + ["第一列當表頭；請在表格上方補一個「## 小標」說明這張表在講什麼"]


# ---------- PDF（選用：有裝套件才支援）
def _pdf_pages(data):
    try:
        try:
            from pypdf import PdfReader
        except ImportError:
            from PyPDF2 import PdfReader
    except ImportError:
        PdfReader = None
    if PdfReader is not None:
        try:
            r = PdfReader(io.BytesIO(data))
            if getattr(r, "is_encrypted", False):
                raise Unsupported("這份 PDF 有加密或設了密碼，請先解除保護再匯入")
            return [(pg.extract_text() or "") for pg in r.pages]
        except Unsupported:
            raise
        except Exception:
            raise Unsupported("這份 PDF 讀不出來。請用 Word 開啟後另存成 .docx 再匯入")
    try:
        import fitz  # PyMuPDF
    except ImportError:
        raise Unsupported("這台電腦沒有安裝讀 PDF 的套件（pypdf）。請用 Word 開啟 PDF 後另存成 .docx 再匯入，或把文字貼進編輯器；"
                          "要直接匯入 PDF，請資訊人員執行 pip install pypdf")
    try:
        with fitz.open(stream=data, filetype="pdf") as doc:
            return [pg.get_text() for pg in doc]
    except Exception:
        raise Unsupported("這份 PDF 讀不出來。請用 Word 開啟後另存成 .docx 再匯入")


END = "。！？；：.!?;:」）)】"


def _cjk(text):
    """PDF 常把「行、用、人、一」存成長得一樣的部首字元（康熙部首區），看起來正常但搜尋不到 → 換回一般的字。"""
    return re.sub(r"[\u2e80-\u2fdf\uf900-\ufaff]", lambda m: unicodedata.normalize("NFKC", m.group(0)), text)


def _pdf(data):
    pages = [_cjk(p.replace("\r", "")) for p in _pdf_pages(data)]
    lines = [l.strip() for p in pages for l in p.split("\n")]
    lines = [l for l in lines if l and not re.fullmatch(r"[-–—\s]*(第\s*)?\d+\s*(頁|/\s*\d+|of\s+\d+)?[-–—\s]*|page\s*\d+(\s*of\s*\d+)?", l, flags=re.I)]
    if not lines:
        return "", []
    # PDF 的文字是照版面一行一行存的：一行排滿又不是句尾，多半是同一段被折行 → 接回去
    width = sorted(len(l) for l in lines)[int(len(lines) * 0.9)] if len(lines) >= 5 else 0
    out = []
    for l in lines:
        prev = out[-1] if out else ""
        if prev and width >= 12 and len(prev) >= width * 0.85 and prev[-1] not in END and not HEAD.match(l) and not re.match(r"[-•·・●○▪◆*]\s*", l):
            out[-1] = prev + ("" if ord(prev[-1]) > 0x2E7F or ord(l[0]) > 0x2E7F else " ") + l
        else:
            out.append(l)
    out = [re.sub(r"^[•·・●○▪◆]\s*", "- ", l) for l in out]
    return "\n\n".join(out).replace("\n\n- ", "\n- "), [f"PDF 共 {len(pages)} 頁：段落是依版面推測接回來的，表格會變成一行一行的文字，數字與條件請對照原檔檢查"]


# ---------- 沒有標題的文字：依編號自動分段
HEAD = re.compile(r"^(第\s*[一二三四五六七八九十百零〇\d]+\s*[條章節篇]|[一二三四五六七八九十]{1,3}\s*[、．.]|[壹貳參肆伍陸柒捌玖拾]{1,3}\s*[、．.])\s*(.*)$")


def auto_headings(text):
    """文件沒有 ## 小標時，把「一、申請資格」「第三條 年費」這類獨立成行的編號標題當成小節。回傳（文字，轉了幾個）。"""
    out, n = [], 0
    for line in text.split("\n"):
        m = HEAD.match(line.strip())
        t = line.strip()
        if m and len(t) <= 28 and m.group(2) and t[-1] not in "。；，,;":
            out += ["", "## " + t, ""]
            n += 1
        else:
            out.append(line)
    return ("\n".join(out), n) if n >= 2 else (text, 0)


FORMATS = "Word（.docx）、PowerPoint（.pptx）、Excel（.xlsx）、CSV、網頁（.html）、PDF、Markdown（.md）、純文字（.txt）"


def convert(name, data):
    """回傳 {title, text, warnings, sections}。data 是檔案內容（bytes）。"""
    if len(data) > MAX_BYTES:
        raise Unsupported("檔案超過 3 MB，請拆成幾份再匯入")
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    warns = []
    if ext == "docx":
        text, warns = _docx(data)
    elif ext == "pptx":
        text, warns = _pptx(data)
    elif ext == "xlsx":
        text, warns = _xlsx(data)
    elif ext == "csv":
        text, warns = _csv(data)
    elif ext in ("html", "htm"):
        text, warns = _html(data)
    elif ext == "pdf":
        text, warns = _pdf(data)
    elif ext in ("md", "markdown", "txt"):
        text, odd = _decode(data)  # 舊的記事本存檔常是 Big5
        if odd:
            warns.append("檔案不是 UTF-8，已用 Big5 讀取；請檢查有沒有亂碼")
        text = re.sub(r"\A---\n.*?\n---\n", "", text.replace("\r\n", "\n"), flags=re.S)  # 已有的 frontmatter 不帶進內文
    elif ext in ("doc", "ppt", "xls"):
        raise Unsupported(f"不支援舊版 Office 格式（.{ext}）。請用 Office 開啟後另存成 .{ext}x 再匯入")
    else:
        raise Unsupported("支援的格式：" + FORMATS)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        raise Unsupported("文件裡沒有讀到文字（可能是掃描的圖片）")
    if ext in ("txt", "pdf") and not text.startswith("# "):
        first, _, rest = text.partition("\n")
        if rest.strip() and len(first.strip()) <= 30 and first.strip()[-1] not in "。；，,;：:" and not HEAD.match(first.strip()) and not first.startswith(("-", "|", "#")):
            text = "# " + first.strip() + "\n\n" + rest.lstrip("\n")  # 第一行是短短一句、後面才是內文 → 當成文件標題
    if ext in ("txt", "pdf", "html", "htm") and not re.search(r"^##\s", text, flags=re.M):
        text, n = auto_headings(text)
        if n:
            text = re.sub(r"\n{3,}", "\n\n", text).strip()
            warns.append(f"文件沒有標題樣式，已依「一、」「第一條」這類編號分成 {n} 個小節，請檢查分得對不對")
    title = re.sub(r"\.[A-Za-z0-9]+$", "", name).strip()[:40]
    m = re.match(r"#\s+(.+)", text)
    if m:
        title = m.group(1).strip()[:40]
    if ext != "csv" and not re.search(r"^##\s", text, flags=re.M) and len(text) > 300:
        warns.append("文件沒有標題樣式，整份會是一個小節；建議用「## 小標」分段，檢索才會準")
    heads = re.findall(r"^##\s+(.+)$", text, flags=re.M)
    if not text.startswith("# "):
        text = f"# {title}\n\n" + text
    return {"title": title, "text": text, "warnings": warns, "sections": heads, "chars": len(text)}
