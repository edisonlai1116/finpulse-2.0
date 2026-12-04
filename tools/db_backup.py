"""資料庫備份與還原（給 IT 在主機上用；只用 Python 標準函式庫）。

  python tools/db_backup.py backup  --db finpulse.db --to /backup/finpulse   線上備份（服務不用停）
  python tools/db_backup.py verify  /backup/finpulse/finpulse-20261204-020000.db   還原演練：指紋、完整性、稽核鏈、筆數、試答一題
  python tools/db_backup.py restore /backup/finpulse/finpulse-20261204-020000.db --to /data/finpulse-restored.db
                                     先做完演練、全部通過才複製；不覆蓋既有檔案。之後停服務、把 --db 指到新檔再啟動。

結束代碼：0＝成功；1＝檢查沒過；2＝用法錯誤。
"""
import argparse
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fp import dbbackup  # noqa: E402


def _print(v):
    for s in v["steps"]:
        print(("  ✓ " if s["ok"] else "  ✗ ") + s["what"] + "：" + s["detail"] + f"（{s['ms']:,} 毫秒）")
    print(("還原演練通過" if v["ok"] else "還原演練沒過") + f"，共 {v['rto_ms']:,} 毫秒")


def main(argv=None):
    ap = argparse.ArgumentParser(description="FinPulse 資料庫備份與還原")
    sub = ap.add_subparsers(dest="cmd")
    b = sub.add_parser("backup")
    b.add_argument("--db", required=True)
    b.add_argument("--to", required=True)
    b.add_argument("--keep", type=int, default=0, help="只留最近幾份（0＝不刪）")
    v = sub.add_parser("verify")
    v.add_argument("file")
    r = sub.add_parser("restore")
    r.add_argument("file")
    r.add_argument("--to", required=True)
    a = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    if a.cmd == "backup":
        if not os.path.isfile(a.db):
            print("找不到資料庫：" + a.db)
            return 2
        from fp.store import Store
        s = Store.__new__(Store)  # 不建表、不升級：只拿路徑給備份用
        s.path = a.db
        m = dbbackup.backup(s, a.to)
        print(f"已備份：{m['path']}（{m['size'] / 1048576:.1f} MB、{m['ms']:,} 毫秒、完整性 ok、指紋 {m['sha256'][:16]}…）")
        if a.keep:
            gone = dbbackup.prune(a.to, a.keep)
            if gone:
                print("刪掉舊備份：" + "、".join(gone))
        return 0
    if a.cmd == "verify":
        res = dbbackup.verify(a.file)
        _print(res)
        return 0 if res["ok"] else 1
    if a.cmd == "restore":
        side = [p for p in (a.to, a.to + "-wal", a.to + "-shm", a.to + "-journal") if os.path.exists(p)]
        if side:  # 旁邊殘留的 -wal 會在打開時被重播、蓋掉還原的內容（獨立審查實測）
            print("目的地已經有檔案，不覆蓋：" + "、".join(side))
            return 2
        res = dbbackup.verify(a.file)
        _print(res)
        if not res["ok"]:
            print("演練沒過，不複製。")
            return 1
        tmp = a.to + ".restoring"
        shutil.copyfile(a.file, tmp)
        os.chmod(tmp, 0o600)
        if dbbackup._sha(tmp) != (res.get("manifest") or {}).get("sha256"):  # 複製過去的那份也要和備份當時一致
            os.remove(tmp)
            print("複製後的檔案和備份指紋不一致（磁碟或網路有問題），沒有還原。")
            return 1
        os.replace(tmp, a.to)
        print(f"已還原到 {a.to}（指紋與備份一致）。停掉服務、把啟動參數 --db 指到這個檔案再啟動。")
        return 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
