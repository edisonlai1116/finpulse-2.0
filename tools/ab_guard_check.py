"""分批上線「自動改回原版」的可靠度驗證（只用標準函式庫，幾秒跑完）。

用平台實際的判斷規則（fp/rollout.py 的門檻），模擬一則文案試用期間每 20 則對話檢查一次：
  1. 誤觸發率：新舊兩版其實一樣（轉真人 10%、不滿意 5%、回答率 85%），一路看到 2 萬則對話，有幾次會被誤判「變差」而自動改回。
  2. 抓得到的比例：新版真的讓轉真人率高 8 個百分點，4,000 則對話內有幾次會被抓到。

    python tools/ab_guard_check.py [模擬次數]
"""
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fp.rollout import DEFAULT_AB, STOP_MIN_CONV, Z_SAFE, Z_STOP, _z  # noqa: E402


def run(seed, n, new_handoff, pct=0.10, every=20):
    r = random.Random(seed)
    c = {"A": [0, 0, 0, 0], "B": [0, 0, 0, 0]}  # 對話數、轉真人、不滿意、答得出來
    harm = DEFAULT_AB["min_harm_pp"]
    for i in range(1, n + 1):
        a = "B" if r.random() < pct else "A"
        x = c[a]
        x[0] += 1
        x[1] += r.random() < (new_handoff if a == "B" else 0.10)
        x[2] += r.random() < 0.05
        x[3] += r.random() < 0.85
        b, o = c["B"], c["A"]
        if i % every or min(b[0], o[0]) < max(STOP_MIN_CONV, DEFAULT_AB["conv_min_per_arm"]):
            continue
        for k, sign in ((1, 1), (2, 1), (3, -1)):
            z = _z(b[k], b[0], o[k], o[0]) * sign
            gap = (b[k] / b[0] - o[k] / o[0]) * 100 * sign
            if z >= max(Z_SAFE, Z_STOP) and gap >= harm:
                return i
    return None


if __name__ == "__main__":
    times = int(sys.argv[1]) if len(sys.argv) > 1 else 300
    fp = sum(run(s, 20000, 0.10) is not None for s in range(times)) / times
    power = sum(run(s, 4000, 0.18) is not None for s in range(times)) / times
    print(f"門檻：z ≥ {Z_STOP}、差距 ≥ {DEFAULT_AB['min_harm_pp']} 個百分點、每組至少 {STOP_MIN_CONV} 則對話；新版占 10%，每 20 則檢查一次")
    print(f"兩版相同，2 萬則對話內誤觸發：{fp:.1%}（{times} 次模擬）")
    print(f"新版轉真人率高 8 個百分點，4,000 則對話內抓到：{power:.1%}")
