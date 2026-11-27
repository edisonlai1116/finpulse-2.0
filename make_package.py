"""把目前的版本打包給公司電腦用：一個 zip，加上一個可以用 Email 寄的單一文字安裝檔。

    python make_package.py [輸出資料夾]

線上版登入後也可以直接下載：/download/package（zip）、/download/installer（安裝檔）。
"""
import os
import sys

from fp import package

ROOT = os.path.dirname(os.path.abspath(__file__))


def main():
    out_dir = sys.argv[1] if len(sys.argv) > 1 else ROOT
    z = os.path.join(out_dir, package.zip_name())
    open(z, "wb").write(package.zip_bytes(ROOT))
    i = os.path.join(out_dir, package.installer_name())
    open(i, "w", encoding="utf-8", newline="\n").write(package.installer_text(ROOT))
    print(z, os.path.getsize(z) // 1024, "KB")
    print(i, os.path.getsize(i) // 1024, "KB")


if __name__ == "__main__":
    main()
