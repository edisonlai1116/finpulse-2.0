"""公司電腦版打包（fp/package.py）：zip 裡一定要有 start.bat 這些啟動檔；雲端示範站的「下載公司電腦版」是從容器裡的檔案打包，
所以 Dockerfile 要把打包會用到的檔案都複製進去（踩過：Dockerfile 只複製程式，使用者下載的 zip 沒有 start.bat）。"""
import io
import os
import shutil
import sys
import tempfile
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from fp import package  # noqa: E402


class PackageTest(unittest.TestCase):
    def test_zip_has_launchers(self):
        names = zipfile.ZipFile(io.BytesIO(package.zip_bytes(ROOT))).namelist()
        for f in package.NEEDED:
            self.assertIn(f"{package.TOP}/{f}", names)

    def test_dockerfile_copies_everything_the_package_needs(self):
        """示範站的下載連結從容器裡打包：package.FILES 與 DIRS 都要被 Dockerfile 複製進去。"""
        copied = set()
        for line in open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8"):
            parts = line.split()
            if parts[:1] == ["COPY"] and not any(p.startswith("--") for p in parts):
                copied.update(p.rstrip("/") for p in parts[1:-1])
        lack = [f for f in package.FILES + package.DIRS if os.path.exists(os.path.join(ROOT, f)) and f not in copied]
        self.assertEqual(lack, [], "Dockerfile 沒有複製這些檔案，示範站下載的公司電腦版會少：" + "、".join(lack))
        ignored = [x.strip().rstrip("/") for x in open(os.path.join(ROOT, ".dockerignore"), encoding="utf-8") if x.strip() and not x.startswith("#")]
        self.assertFalse(set(ignored) & set(package.FILES + package.DIRS), ".dockerignore 排除了打包要用的檔案")

    def test_incomplete_environment_refuses_to_pack(self):
        tmp = tempfile.mkdtemp()
        try:
            for d in ("fp", "web", "knowledge"):
                os.makedirs(os.path.join(tmp, d))
            shutil.copy(os.path.join(ROOT, "server.py"), tmp)
            self.assertIn("start.bat", package.missing(tmp))
            with self.assertRaises(FileNotFoundError):
                package.zip_bytes(tmp)
        finally:
            shutil.rmtree(tmp)


if __name__ == "__main__":
    unittest.main()
