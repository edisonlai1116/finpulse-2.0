"""對任一部署環境做 HTTP 壓力測試（只用標準函式庫）。IT 可以在測試或正式環境自己重跑，數字不必相信我們的。

    # 用對外 API（建議，正式環境也能跑）：管理平台「對外 API」產生金鑰；App 後端用戶端要客戶身分權杖，
    # 給和伺服器相同的 FP_CUSTOMER_TOKEN_SECRET，這支程式會像 App 登入系統一樣替每位客戶簽短效權杖
    python tools/loadtest.py https://主機/ --key fp_xxx --token-secret <與伺服器相同> --users 20 --seconds 60

    # 示範模式（不需金鑰，走管理平台的對話 API）
    python tools/loadtest.py http://127.0.0.1:8080 --users 10 --seconds 20

輸出：每秒處理量、P50／P95／P99 回覆時間、錯誤率，最後一行是 JSON（方便貼進報告或比較）。
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from fp import httpbench, identity  # noqa: E402

def main():
    ap = argparse.ArgumentParser(description="FinPulse HTTP 壓力測試")
    ap.add_argument("base", help="網址，例如 http://127.0.0.1:8080")
    ap.add_argument("--key", help="對外 API 金鑰（有給就打 /v1/chat）")
    ap.add_argument("--token-secret", default=os.environ.get("FP_CUSTOMER_TOKEN_SECRET", ""),
                    help="模擬 App 登入系統簽客戶身分權杖用的金鑰（與伺服器的 FP_CUSTOMER_TOKEN_SECRET 相同）；用戶端要求權杖時必填")
    ap.add_argument("--users", type=int, default=10, help="同時對話的使用者數")
    ap.add_argument("--seconds", type=float, default=20)
    ap.add_argument("--customers", default="C001,C002,C003", help="輪流使用的客戶代號，逗號分隔；也可用 S0000001 這類模擬母體代號")
    a = ap.parse_args()
    base = a.base.rstrip("/")
    custs = [c.strip() for c in a.customers.split(",") if c.strip()]
    res = httpbench.http_load(base, users=a.users, seconds=a.seconds, key=a.key, token_secret=a.token_secret.encode(), customers=custs, identity=identity)
    codes = res["status_codes"]
    print(f"對象 {base}{res['api']}　同時 {a.users} 人　{res['seconds']} 秒")
    print(f"成功 {res['ok']} 則、錯誤 {res['errors']} 則（{res['error_rate_pct']}%）　每秒 {res['rps']} 則")
    print(f"回覆時間 P50 {res['p50_ms']} ms　P95 {res['p95_ms']} ms　P99 {res['p99_ms']} ms")
    if "429" in codes:
        print("注意：有 429（超過 API 用戶端的每分鐘上限），請在「對外 API」調高上限後再測")
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
