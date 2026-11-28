"""把業務手上的文件轉成知識筆記的草稿內容（Markdown）。

支援 Word（.docx）、Markdown（.md）、純文字（.txt）。只用標準函式庫：.docx 其實是一包 XML，
標題樣式轉成 #／##，清單轉成「- 」，表格轉成 Markdown 表格（表格整張保留在同一個小節，不會被切散）。
不支援 PDF 與掃描檔：請先另存成 Word 或文字。這裡只做轉換、不儲存；存檔仍走知識庫的編輯與覆核流程。
"""
import io
import re
import zipfile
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


def convert(name, data):
    """回傳 {title, text, warnings, sections}。data 是檔案內容（bytes）。"""
    if len(data) > MAX_BYTES:
        raise Unsupported("檔案超過 3 MB，請拆成幾份再匯入")
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    warns = []
    if ext == "docx":
        text, warns = _docx(data)
    elif ext in ("md", "markdown", "txt"):
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                text = data.decode("cp950")  # 舊的記事本存檔常是 Big5
                warns.append("檔案不是 UTF-8，已用 Big5 讀取；請檢查有沒有亂碼")
            except UnicodeDecodeError:
                raise Unsupported("讀不出這個文字檔的編碼，請另存成 UTF-8")
        text = re.sub(r"\A---\n.*?\n---\n", "", text.replace("\r\n", "\n"), flags=re.S)  # 已有的 frontmatter 不帶進內文
    elif ext == "pdf":
        raise Unsupported("不支援 PDF。請用 Word 開啟後另存成 .docx，或把文字貼進編輯器（掃描檔要先轉成文字）")
    else:
        raise Unsupported("只支援 Word（.docx）、Markdown（.md）、純文字（.txt）")
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        raise Unsupported("文件裡沒有讀到文字（可能是掃描的圖片）")
    title = re.sub(r"\.[A-Za-z0-9]+$", "", name).strip()[:40]
    m = re.match(r"#\s+(.+)", text)
    if m:
        title = m.group(1).strip()[:40]
    elif not re.search(r"^##\s", text, flags=re.M):
        warns.append("文件沒有標題樣式，整份會是一個小節；建議用「## 小標」分段，檢索才會準")
    heads = re.findall(r"^##\s+(.+)$", text, flags=re.M)
    if not text.startswith("# "):
        text = f"# {title}\n\n" + text
    return {"title": title, "text": text, "warnings": warns, "sections": heads, "chars": len(text)}
