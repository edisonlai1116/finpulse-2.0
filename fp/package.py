"""把目前這份程式打包給公司電腦用。伺服器的下載連結與 make_package.py 共用這一段。

兩種形式：
- zip：解開後雙擊 start.bat。
- 安裝檔：一個純文字的 .py，裡面帶著同一份 zip。Email 會擋含 .bat／.js 的壓縮檔，文字檔通常不會；
  在公司電腦執行它就會解出同樣的資料夾。
"""
import base64
import io
import os
import zipfile

from . import __version__

FILES = ("server.py", "start.bat", "start.sh", "check.bat", "公司電腦使用說明.txt", "README.md", "CLAUDE.md", "PROGRESS.md")
DIRS = ("fp", "web", "knowledge", "tests", "docs", "tools")  # tools：官網擷取（要能連外網才跑得動）
TOP = "FinPulse_AgentPlatform"
NEEDED = ("server.py", "start.bat", "start.sh", "check.bat", "公司電腦使用說明.txt")  # 少了任何一個，公司電腦就啟動不了：不出貨


def missing(root):
    """打包前檢查：公司電腦一定要有的檔案與資料夾，缺哪些（例如部署時沒把 start.bat 複製進容器）。"""
    out = [f for f in NEEDED if not os.path.isfile(os.path.join(root, f))]
    return out + [d + "/" for d in ("fp", "web", "knowledge") if not os.path.isdir(os.path.join(root, d))]


def names(root):
    out = [f for f in FILES if os.path.isfile(os.path.join(root, f))]
    for d in DIRS:
        for cur, dirs, files in os.walk(os.path.join(root, d)):
            dirs[:] = sorted(x for x in dirs if x != "__pycache__" and not x.startswith("."))
            for f in sorted(files):
                if not f.endswith((".pyc", ".pyo")) and not f.startswith("."):
                    out.append(os.path.relpath(os.path.join(cur, f), root).replace(os.sep, "/"))
    return out


def zip_bytes(root):
    lack = missing(root)
    if lack:
        raise FileNotFoundError("打包少了：" + "、".join(lack))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for f in names(root):
            z.write(os.path.join(root, f), f"{TOP}/{f}")
    return buf.getvalue()


def zip_name():
    return f"FinPulse_AgentPlatform_公司電腦版_v{__version__}.zip"


def installer_name():
    return f"FinPulse_install_v{__version__}.py"


def installer_text(root):
    data = base64.b64encode(zip_bytes(root)).decode()
    lines = "\n".join(data[i:i + 100] for i in range(0, len(data), 100))
    return f'''# -*- coding: utf-8 -*-
"""FinPulse Agent Platform 公司電腦版 v{__version__}｜安裝檔（單一文字檔）

用法：在公司電腦上執行  python {installer_name()}
     （或直接雙擊這個檔案）。它會在同一個資料夾解出 {TOP}，
     接著雙擊裡面的 start.bat 就能啟動。需要 Python 3.7 以上，不用連網。

這個檔案只做一件事：把下面那一大段文字還原成資料夾。不會連網、不會改動其他地方。
"""
import base64
import io
import os
import sys
import zipfile

DATA = """
{lines}
"""


def main():
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    here = os.path.dirname(os.path.abspath(__file__))
    target = os.path.join(here, "{TOP}")
    again = os.path.isdir(target)
    zipfile.ZipFile(io.BytesIO(base64.b64decode(DATA))).extractall(here)
    print("OK - extracted to:", target)
    print("已解開到上面的資料夾。" + ("（原本就有這個資料夾：程式已更新，var 裡的資料沒有動）" if again else ""))
    print("下一步：開啟資料夾，雙擊 start.bat。說明在「公司電腦使用說明.txt」。")


if __name__ == "__main__":
    main()
    try:
        input("Press Enter to close / 按 Enter 關閉")
    except EOFError:
        pass
'''
