"""題庫基準檢查：通過題數不能比基準少（CI 與排程開發都用這支）。

    python tools/eval_baseline.py            # 印出 通過／總題數，低於 BASELINE 就以錯誤結束
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402
from fp import evals  # noqa: E402

BASELINE = 131  # t05 依設計不過；新增題目答對後把這個數字往上調


def main():
    s = server.make_store(":memory:", reset=True)
    r = evals.run(s, s.snapshot())
    fails = [x for x in r["rows"] if not x.get("ok", x.get("pass"))]
    print(f"題庫 {r['passed']}／{r['total']}（基準 {BASELINE}）")
    for x in fails:
        print("  沒過：", x.get("id"), x.get("why") or "")
    if r["passed"] < BASELINE:
        print("比基準少，有題目退步了")
        sys.exit(1)


if __name__ == "__main__":
    main()
