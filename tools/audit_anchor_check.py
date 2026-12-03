"""稽核紀錄離線比對：稽核單位拿「日誌平台匯出的錨點」對「平台資料庫」，不用信任平台自己說的。

    FP_AUDIT_KEY=<同一把金鑰> python tools/audit_anchor_check.py finpulse.db 錨點匯出.log
    python tools/audit_anchor_check.py finpulse.db 錨點匯出.log --json

錨點檔：日誌平台查 type=finpulse.audit_anchor 匯出的文字檔，每行一筆（前面有時間、主機等前綴也可以）。
資料庫只用唯讀方式開啟。檢查：
1. 整條指紋鏈（中間被改、被刪、被插入）；有設 FP_AUDIT_KEY 就用金鑰驗（沒有金鑰的人重算不出來）。
2. 每個錨點：記過的那一筆還在、指紋相同、到那一筆為止的筆數相同（鏈尾被刪、整條重算、整條換掉都對不上）。
3. 錨點簽章（有設 FP_AUDIT_KEY 時）。
全部一致時結束代碼 0，否則 1。
"""
import argparse
import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fp import anchor  # noqa: E402
from fp.store import Store  # noqa: E402


def run(db_path, anchor_path, allow_reset=False):
    db = sqlite3.connect(f"file:{os.path.abspath(db_path)}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    rows = [dict(r) for r in db.execute("SELECT * FROM audit ORDER BY id")]
    bad = anchor._verify_rows(rows, rows[0]["prev"] if rows else "", Store._digest) if rows else None
    by_id = {r["id"]: r for r in rows}
    cur = {"seq": rows[-1]["id"] if rows else 0, "head": rows[-1]["hash"] if rows else "", "count": len(rows), "genesis": rows[0]["hash"] if rows else ""}
    with open(anchor_path, encoding="utf-8", errors="replace") as f:
        anchors = [a for a in (anchor.parse_line(x) for x in f) if a]
    ids = sorted(by_id)

    def count_upto(seq):
        import bisect
        return bisect.bisect_right(ids, seq)
    probs, checked, explained = anchor.check_anchors(by_id.get, cur, anchors, count_upto)
    key_hint = bool(bad) and bad[0] == (rows[0]["id"] if rows else None) and not os.environ.get("FP_AUDIT_KEY")
    return {"ok": not bad and not probs and bool(anchors) and (allow_reset or not explained), "needs_review": bool(explained) and not allow_reset,
            "key_hint": key_hint, "rows": len(rows), "signed_check": bool(os.environ.get("FP_AUDIT_KEY")),
            "chain": {"ok": not bad, "broken_at": bad[0] if bad else None, "reason": bad[1] if bad else ""},
            "anchors": len(anchors), "checked": checked, "explained": explained, "problems": probs,
            "last_anchor": ({k: anchors[-1].get(k) for k in ("at", "seq", "count", "event", "host")} if anchors else None)}


def main():
    ap = argparse.ArgumentParser(description="稽核紀錄離線比對（資料庫 × 日誌平台的錨點）")
    ap.add_argument("db")
    ap.add_argument("anchors")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--allow-reset", action="store_true", help="示範／測試環境：有簽章的「重置」錨點算說得通（正式環境不要加）")
    a = ap.parse_args()
    r = run(a.db, a.anchors, a.allow_reset)
    if a.json:
        print(json.dumps(r, ensure_ascii=False, indent=2))
    else:
        print(f"稽核紀錄 {r['rows']} 筆；指紋鏈{'完整' if r['chain']['ok'] else '在第 ' + str(r['chain']['broken_at']) + ' 筆斷掉：' + r['chain']['reason']}"
              f"（{'用金鑰驗' if r['signed_check'] else '沒有金鑰：只驗一般雜湊，有資料庫權限的人重算得出來'}）")
        print(f"錨點 {r['anchors']} 個（其中 {r['explained']} 個是示範重置前的舊紀錄）" + (f"，最後一個 {r['last_anchor']['at']} 第 {r['last_anchor']['seq']} 筆" if r["last_anchor"] else "：檔案裡找不到錨點"))
        if r["key_hint"]:
            print("  ！第 1 筆就對不上：這個資料庫多半是用金鑰簽的，請設 FP_AUDIT_KEY 再跑一次（不一定是被竄改）")
        if r["needs_review"]:
            print("  ！有「重置」錨點：重置前的紀錄已被清空。正式環境不應該發生，請人工確認重置是誰、為什麼做的（示範環境可加 --allow-reset）")
        for p in r["problems"]:
            print(f"  ✗ {p['at']} 的錨點：{p['what']}")
        print("結論：" + ("一致" if r["ok"] else "不一致或無法比對"))
    sys.exit(0 if r["ok"] else 1)


if __name__ == "__main__":
    main()
