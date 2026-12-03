"""核心系統合約測試：檢查一個照 FinPulse 介面規格實作的端點，平台能不能直接用。

    python tools/connector_check.py https://核心系統閘道 --cids T0001 T0002 --token-env CORE_TOKEN
    python tools/connector_check.py http://127.0.0.1:9100 --write-cid C003     # 也測寫入（會暫停再恢復一張卡）
    python tools/connector_check.py --openapi > finpulse-core-api.json          # 只輸出介面規格

檢查：欄位與型別、前後一致（帳單與交易的卡是客戶持有的卡、依月份篩選正確…）、查無此人回 404、每個查詢的 P95 在時間預算內；
加 --write-cid 再測寫入與 Idempotency-Key。全部通過時結束代碼 0，否則 1（可以放進行內 CI）。金鑰只從環境變數讀。
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fp import connectors, contract, seed  # noqa: E402
from fp.store import Store  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description="核心系統合約測試")
    ap.add_argument("url", nargs="?", default="")
    ap.add_argument("--cids", nargs="*", default=["C001", "C002", "C003"], help="測試客戶代號（行內請用測試環境的去識別化客戶）")
    ap.add_argument("--token-env", default="FP_CORE_TOKEN", help="服務帳號金鑰放在哪個環境變數")
    ap.add_argument("--month", default="", help="交易明細依月份篩選的測試值（YYYY-MM）")
    ap.add_argument("--since", default="", help="交易明細起日的測試值（YYYY-MM-DD）")
    ap.add_argument("--repeat", type=int, default=10)
    ap.add_argument("--write-cid", default="", help="也測寫入：會暫停再恢復這位測試客戶的一張卡")
    ap.add_argument("--json", action="store_true", help="輸出 JSON")
    ap.add_argument("--openapi", action="store_true", help="只輸出介面規格（OpenAPI 3）")
    a = ap.parse_args()
    if a.openapi:
        print(json.dumps(connectors.openapi(), ensure_ascii=False, indent=2))
        return 0
    if not a.url:
        ap.error("要給核心系統的網址")
    s = Store(":memory:")
    s.reset(seed.CONFIG)
    bank = connectors.HttpBank(s.snapshot(), base=a.url, token=os.environ.get(a.token_env, ""))
    r = contract.run(bank, a.cids, month=a.month or None, since=a.since or None, repeat=a.repeat, write_cid=a.write_cid or None)
    if a.json:
        print(json.dumps(r, ensure_ascii=False, indent=2))
    else:
        for x in r["rows"]:
            print(("✓ " if x["ok"] else "✗ ") + f"{x['system']}・{x['title']}　{x['check']}　{x['detail']}")
        print(f"\n{'全部通過' if r['ok'] else '有未通過'}：{r['passed']}／{r['total']}")
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
