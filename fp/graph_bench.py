"""圖演算法擂台：用「藏一張卡、看誰猜得回來」比較推薦方法，決定要不要換掉圖上的評分方式（SCORER）。

做法參考圖機器學習的標準評估（連結預測）：
  - 從模擬母體抽客戶，持有兩張以上的人，藏起其中一張卡（連帶把交易上的卡別改掉，避免資料外洩）
  - 每個方法只看藏卡之後的資料，替還沒持有的卡排名；看藏起來那張排第幾
  - 指標：第 1 名命中率、平均名次、平均倒數排名（MRR）；卡只有幾張，所以不用「前 3 名命中率」（幾乎都會中）
  - 一定要和簡單基準比（熱門度）：贏不了基準的複雜方法不值得上線
  - 圖上的方法和規則推薦並列，另附「混合」（圖＋相似客戶），對應「向量／規則＋圖」分階段導入的建議

限制（畫面要寫清楚）：模擬母體的持卡是依規則產生的（出國→幣倍卡、網購多→DAWAY…），
所以結果只證明「評估流程可以運作」，不代表真實成效；正式導入時用行內真實持卡資料、
以「開卡日期」做時間切分（用過去預測後來新辦的卡），而不是隨機藏卡。
"""
import math
import time

from . import graph, population, reco
from .connectors import MockBank
from .store import now

METHODS = [
    ("pop", "熱門度（基準）", "依持有人數排名，不看客戶本人"),
    ("rule", "規則推薦（目前上線）", "推薦規則的排序，對應到卡"),
    ("ppr", "圖：隨機漫步（目前的 SCORER）", "從客戶出發沿消費類別、地區、等級走到卡"),
    ("knn", "相似客戶（鄰居聚合）", "找消費結構最像的 30 位客戶，看他們持有什麼卡；等於 GNN 訊息傳遞的一層、未訓練"),
    ("mix", "混合（圖＋相似客戶）", "兩種排名平均"),
]
LAST = {}


class _Hidden(MockBank):
    """藏起一張卡的客戶：卡片清單拿掉，交易上標的卡別改成其他持有的卡（不然從交易就看得出來）。"""

    def __init__(self, cfg, hide):
        super().__init__(cfg)
        self.hide = hide  # {cid: 藏起的卡}

    def customer(self, cid):
        c = super().customer(cid)
        h = self.hide.get(cid)
        if not h:
            return c
        keep = [k for k in c["cards"] if k["id"] != h]
        first = keep[0]["id"]
        c = dict(c, cards=keep, tx=[dict(t, card=first) if t.get("card") == h else t for t in c["tx"]],
                 bill=dict(c["bill"], card=first if c["bill"]["card"] == h else c["bill"]["card"]))
        return c


def _vec(f):
    v = {"cat:" + k: s for k, s in f["share"].items()}
    v["tier:" + f["tier"]] = 0.5
    if f.get("overseas_spend"):
        v["abroad"] = 0.6
    n = math.sqrt(sum(x * x for x in v.values())) or 1
    return {k: x / n for k, x in v.items()}


def _cos(a, b):
    return sum(x * b.get(k, 0) for k, x in a.items())


def _rank(scores, cands):
    order = sorted(cands, key=lambda k: (-scores.get(k, 0), k))
    return order


def run(cfg, n=1200, seed=7, k=30):
    """抽 n 位模擬客戶跑一次。回傳各方法的指標與說明。"""
    t0 = time.time()
    cards = sorted(p["id"] for p in cfg.get("products", {}).values())
    total = population.N if hasattr(population, "N") else 30000
    step = max(1, total // n)
    sids = [population.cid_of(1 + (i * step + seed) % total) for i in range(n)]
    plain = MockBank(cfg)
    held = {s: [c["id"] for c in plain.customer(s)["cards"]] for s in sids}
    test = [s for s in sids if len(held[s]) >= 2]
    hide = {s: held[s][int(s[1:]) % len(held[s])] for s in test}  # 由編號決定藏哪張，每次結果相同
    bank = _Hidden(cfg, hide)
    feats = {s: reco.features(cfg, bank, s) for s in sids}
    vecs = {s: _vec(feats[s]) for s in sids}
    have = {s: set(feats[s]["cards"]) for s in sids}  # 藏卡之後看得到的持卡
    popc = {c: sum(c in have[s] for s in sids) for c in cards}
    names = {p["id"]: (p.get("short") or p["name"]) for p in cfg["products"].values()}
    offer_card = {}
    for o in cfg.get("offers", {}).values():
        for c, nm in names.items():
            if nm and nm.replace("永豐", "").replace("卡", "") and nm.replace("永豐", "").replace("卡", "") in o["name"]:
                offer_card[o["id"]] = c
    res = {m: {"hit1": 0, "rank": 0, "rr": 0.0, "each": []} for m, _, _ in METHODS}
    examples = []
    for s in test:
        truth, cands = hide[s], [c for c in cards if c not in have[s]]
        sc = {"pop": popc}
        rec = reco.recommend(cfg, bank, s, {}, ())
        rule = {}
        for i, o in enumerate(rec["list"]):
            c = offer_card.get(o.get("id") or o.get("offer", ""))
            if c and c not in rule:
                rule[c] = 100 - i
        sc["rule"] = rule
        sc["ppr"] = {a["key"]: a["score"] for a in graph.affinity(cfg, bank, s, feats[s]) if a["type"] == "card"}
        near = sorted((t for t in sids if t != s), key=lambda t: -_cos(vecs[s], vecs[t]))[:k]
        sc["knn"] = {c: sum(_cos(vecs[s], vecs[t]) for t in near if c in have[t]) for c in cands}
        ranks = {}
        for m in ("pop", "rule", "ppr", "knn"):
            order = _rank(sc[m], cands)
            ranks[m] = {c: i for i, c in enumerate(order)}
        sc["mix"] = {c: -(ranks["ppr"][c] + ranks["knn"][c]) / 2 for c in cands}
        ranks["mix"] = {c: i for i, c in enumerate(_rank(sc["mix"], cands))}
        for m in res:
            r = ranks[m][truth] + 1
            res[m]["hit1"] += r == 1
            res[m]["rank"] += r
            res[m]["rr"] += 1 / r
            res[m]["each"].append(1 / r)
        if len(examples) < 6:
            examples.append({"customer": s, "hidden": names.get(truth, truth), "seen": [names.get(c, c) for c in sorted(have[s])],
                             "top": {m: names.get(min(ranks[m], key=ranks[m].get), "") for m in res}})
    m_n = len(test) or 1
    rows = [{"id": m, "name": nm, "how": how, "hit1": round(res[m]["hit1"] / m_n * 100, 1), "avg_rank": round(res[m]["rank"] / m_n, 2),
             "mrr": round(res[m]["rr"] / m_n, 3)} for m, nm, how in METHODS]
    base = next(r for r in rows if r["id"] == "pop")
    for r in rows:  # 和基準逐人相減，算差距的 95% 信賴區間；區間不含 0 才算「真的比較好／比較差」
        d = [a - b for a, b in zip(res[r["id"]]["each"], res["pop"]["each"])]
        mean = sum(d) / m_n
        se = math.sqrt(sum((x - mean) ** 2 for x in d) / max(1, m_n - 1) / m_n)
        r["vs_base"], r["ci"] = round(mean, 3), [round(mean - 1.96 * se, 3), round(mean + 1.96 * se, 3)]
        r["sig"] = "較好" if r["ci"][0] > 0 else "較差" if r["ci"][1] < 0 else "差不多"
    best = max(rows, key=lambda r: r["mrr"])
    cur = next(r for r in rows if r["id"] == "ppr")
    LAST["run"] = rep = {
        "at": now(), "sampled": len(sids), "tested": len(test), "cands": len(cards), "secs": round(time.time() - t0, 1), "rows": rows, "examples": examples,
        "best": best["name"], "scorer": graph.SCORER_NAME,
        "verdict": (f"目前的圖評分（隨機漫步）和熱門度基準相比：{cur['sig']}（MRR {cur['mrr']} 對 {base['mrr']}）"
                    + ("" if cur["sig"] == "較好" else "，不該單靠它排序")
                    + ("。規則推薦分數最高，但模擬母體的持卡本來就是照類似規則產生的，這個領先不能當真" if best["id"] == "rule" else
                       f"。{best['name']}最好（{best['sig']}於基準），可列為下一個候選，但要在真實資料上再贏一次才換" if best["id"] not in ("ppr", "pop") else "")),
        "method": ["和基準逐人比較，算差距的 95% 信賴區間：區間不含 0 才算較好或較差", "持有兩張以上的客戶，每人藏一張卡（由客戶編號決定，結果可重現）", "藏卡後重算特徵：交易上的卡別一併改掉，避免從交易看出答案",
                   "候選＝這位客戶還沒持有的所有卡；看藏起來那張排第幾", "相似客戶只用別的客戶，不含自己"],
        "caveat": "模擬母體的持卡依規則產生，結果只證明評估流程可以運作，不代表真實成效。正式導入請用行內持卡資料、以開卡日期做時間切分。",
    }
    return rep
