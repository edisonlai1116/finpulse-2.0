"""把目前的版本打包成一個 zip，給公司電腦用（不含 .git、var、快取）。

    python make_package.py [輸出資料夾]
"""
import os
import subprocess
import sys
import zipfile

from fp import __version__

ROOT = os.path.dirname(os.path.abspath(__file__))
SKIP = (".gitignore", ".dockerignore", "Dockerfile", "render.yaml", "DEPLOY.md", "make_package.py", "standalone/")


def main():
    out_dir = sys.argv[1] if len(sys.argv) > 1 else ROOT
    files = subprocess.run(["git", "-c", "core.quotepath=off", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.splitlines()
    files = [f for f in files if not f.startswith(SKIP)]
    dst = os.path.join(out_dir, f"FinPulse_AgentPlatform_公司電腦版_v{__version__}.zip")
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for f in files:
            z.write(os.path.join(ROOT, f), "FinPulse_AgentPlatform/" + f)
    print(dst, len(files), "個檔案", os.path.getsize(dst) // 1024, "KB")


if __name__ == "__main__":
    main()
