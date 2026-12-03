"""照 FinPulse 核心系統介面規格提供端點的「模擬核心系統」（只用模擬資料）。

    python tools/mock_core.py --port 9100                    # 起一個模擬核心系統
    FP_CORE_URL=http://127.0.0.1:9100 python server.py       # 平台改走 HTTP 連接器：對話、代辦都經過它
    python tools/connector_check.py http://127.0.0.1:9100 --write-cid C003   # 合約測試（含寫入）

    python tools/mock_core.py --port 9100 --fault benefits=down --fault billing=slow   # 故障演練

故障種類：down（回 503）、error（回 500）、slow（等 --slow 秒才回，預設 3）、bad（回不合規格的內容）。
執行中也可以改：POST /_faults {"faults": {"benefits": "down"}}。給行內核心系統團隊當參考實作看：路徑、欄位、
錯誤碼、Idempotency-Key 的行為都在 fp/coremock.py。
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fp import coremock, connectors  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description="模擬核心系統（照 FinPulse 介面規格）")
    ap.add_argument("--port", type=int, default=9100)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--token-env", default="", help="要求 Authorization: Bearer <這個環境變數的值>")
    ap.add_argument("--fault", action="append", default=[], help="系統=故障，例如 benefits=down")
    ap.add_argument("--slow", type=float, default=3.0)
    a = ap.parse_args()
    token = os.environ.get(a.token_env, "") if a.token_env else ""
    srv, core, base = coremock.serve(a.port, a.host, token)
    core.slow_s = a.slow
    for f in a.fault:
        k, _, v = f.partition("=")
        if k not in connectors.SYSTEMS or v not in coremock.FAULTS:
            sys.exit(f"不認得的故障：{f}（系統：{'、'.join(connectors.SYSTEMS)}；故障：down／error／slow／bad）")
        core.faults[k] = v
    print(f"模擬核心系統：{base}　故障：{core.faults or '無'}　（Ctrl+C 結束）")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    main()
