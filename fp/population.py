"""模擬客戶母體：一萬位虛構客戶。

每位客戶的完整資料（資產、持卡、兩個月交易、帳單）都是「客戶編號」的純函式：同一個編號永遠產生同一位客戶，
所以不需要把一萬份明細存進資料庫，要看哪一位就當場算出來。資料庫只存一張可搜尋、可統計的索引表。

全部是虛構資料：姓氏加稱謂、沒有身分證字號或聯絡方式，分布是為了示範而設計，不代表任何真實客群。
"""
import random
import threading

N = 10000
SEED = 20261128
SURNAMES = "陳林黃張李王吳劉蔡楊許鄭謝郭洪曾邱廖賴周徐蘇葉莊呂江何蕭羅高潘簡朱鍾游彭詹胡施沈余盧梁趙顏柯翁魏孫戴范方宋鄧杜傅侯曹薛丁卓阮馬董温唐藍石蔣古紀姚連馮歐程湯田康姜白汪鄒尤巫鐘黎涂龔嚴韓袁金童陸夏柳凃邵"

# 客群原型：(名稱, 佔比, 年齡, 資產範圍, 月刷卡範圍, 消費類別權重, 海外機率, 興趣)
ARCHETYPES = [
    ("年輕小資", 0.24, (22, 32), (20_000, 400_000), (8_000, 30_000), {"網購": 30, "外送": 16, "餐飲": 14, "交通": 10, "訂閱": 6, "超市": 8, "運動": 6, "購物": 10}, 0.10, ["網購", "美食", "追劇"]),
    ("薪轉上班族", 0.26, (28, 45), (150_000, 1_500_000), (15_000, 45_000), {"超市": 18, "餐飲": 18, "加油": 10, "交通": 10, "網購": 16, "外送": 8, "購物": 12, "訂閱": 4, "保險": 4}, 0.18, ["美食", "3C", "親子"]),
    ("旅遊族", 0.14, (26, 50), (300_000, 3_000_000), (20_000, 70_000), {"旅遊": 28, "餐飲": 16, "購物": 14, "網購": 12, "交通": 10, "超市": 8, "外送": 6, "訂閱": 6}, 0.75, ["旅遊", "攝影", "美食"]),
    ("家庭主力", 0.16, (35, 55), (500_000, 5_000_000), (25_000, 80_000), {"超市": 24, "保險": 12, "加油": 10, "餐飲": 14, "購物": 14, "網購": 12, "交通": 6, "旅遊": 8}, 0.25, ["親子", "居家", "旅遊"]),
    ("高資產", 0.07, (42, 68), (10_000_000, 60_000_000), (60_000, 250_000), {"餐飲": 20, "休閒": 18, "旅遊": 22, "購物": 20, "保險": 10, "超市": 6, "加油": 4}, 0.60, ["高爾夫", "精品", "旅遊"]),
    ("樂齡族", 0.08, (58, 78), (800_000, 12_000_000), (8_000, 35_000), {"超市": 26, "餐飲": 18, "保險": 12, "加油": 8, "旅遊": 14, "購物": 12, "休閒": 10}, 0.20, ["旅遊", "養生", "園藝"]),
    ("社會新鮮人", 0.05, (20, 26), (5_000, 120_000), (4_000, 16_000), {"外送": 22, "網購": 24, "餐飲": 16, "交通": 14, "訂閱": 10, "運動": 6, "購物": 8}, 0.06, ["遊戲", "追劇", "美食"]),
]
MERCHANTS = {
    "網購": ["蝦皮", "momo", "PChome", "淘寶", "Amazon", "博客來"], "外送": ["Uber Eats", "foodpanda"], "餐飲": ["鼎泰豐", "瓦城", "星巴克", "路易莎", "王品", "壽司郎"],
    "交通": ["台灣高鐵", "台鐵", "捷運", "Uber"], "訂閱": ["Netflix", "Spotify", "YouTube Premium", "iCloud"], "超市": ["全聯", "家樂福", "好市多", "美廉社"],
    "運動": ["World Gym", "健身工廠", "迪卡儂"], "購物": ["新光三越", "SOGO", "UNIQLO", "IKEA", "誠品"], "加油": ["中油", "台塑"], "保險": ["壽險保費", "產險保費"],
    "旅遊": ["星宇航空", "長榮航空", "中華航空", "Agoda", "Booking.com", "雄獅旅遊", "KKday"], "休閒": ["高爾夫球場", "溫泉會館", "電影院"],
}
ABROAD = {"JP": ["東京藥妝店", "大阪百貨", "京都旅館", "ビックカメラ"], "KR": ["首爾明洞商店", "Olive Young"], "EU": ["巴黎百貨", "米蘭精品店"], "US": ["紐約百貨", "加州 Outlet"], "TH": ["曼谷百貨"]}
QUESTIONS = ["這期卡費多少？", "上個月刷了多少？", "額度還剩多少？可以調高嗎？", "有沒有更適合我的卡？", "幣倍卡機場貴賓室可以用幾次", "大戶Plus 要怎麼升級"]


def valid(cid):
    return isinstance(cid, str) and len(cid) == 6 and cid[0] == "S" and cid[1:].isdigit() and 1 <= int(cid[1:]) <= N


def cid_of(n):
    return f"S{n:05d}"


def _pick(r, weights):
    keys = list(weights)
    return r.choices(keys, [weights[k] for k in keys])[0]


_cache, _lock = {}, threading.Lock()


def build(cid, biz):
    """由客戶編號產生完整的客戶資料（結構與 seed.CUSTOMERS 相同）。"""
    key = (cid, biz["today"])
    with _lock:
        if key in _cache:
            return _cache[key]
    n = int(cid[1:])
    r = random.Random(SEED * 100003 + n)
    name, _, ages, aum_rng, spend_rng, cats, p_abroad, interests = r.choices(ARCHETYPES, [a[1] for a in ARCHETYPES])[0]
    age = r.randint(*ages)
    aum = int(round(r.triangular(aum_rng[0], aum_rng[1], aum_rng[0] + (aum_rng[1] - aum_rng[0]) * 0.25), -3))
    assets = {"台幣存款": int(aum * r.uniform(0.35, 1.0)) if aum < 1_000_000 else int(aum * r.uniform(0.2, 0.5))}
    rest = aum - assets["台幣存款"]
    if rest > 50_000:
        fund = int(rest * r.uniform(0.4, 0.8))
        assets["基金"] = fund
        if rest - fund > 100_000:
            assets["債券・保險" if aum >= 3_000_000 else "外幣存款"] = rest - fund
    aum = sum(assets.values())
    fx_task = r.random() < (0.55 if aum >= 1_000_000 else 0.12)
    tier = "大戶Plus" if aum >= 1_000_000 and fx_task else "大戶" if aum >= 300_000 or fx_task or r.random() < 0.06 else "大大"
    abroad = r.random() < p_abroad
    held = ["A"] if r.random() < 0.78 else []
    if abroad and r.random() < 0.55:
        held.insert(0, "B")
    if cats.get("網購", 0) >= 16 and r.random() < 0.22:
        held.append("C")
    if cats.get("運動", 0) and r.random() < 0.30:
        held.append("D")
    if not held:
        held = [r.choice(["A", "C", "D"])]
    monthly = r.uniform(*spend_rng)
    limit_base = max(30_000, int(round(monthly * r.uniform(2.5, 5) + aum * 0.01, -4)))
    cards = []
    for i, k in enumerate(held):
        lim = min(limit_base if i == 0 else max(30_000, limit_base // 2), 1_000_000)
        cards.append({"id": k, "limit": lim, "used": int(lim * r.uniform(0.05, 0.85) // 100 * 100)})
    months = [biz["last_month"], biz["this_month"]]
    tx = []
    for m in months:
        budget, spent = monthly * r.uniform(0.7, 1.3), 0
        while spent < budget:
            cat = _pick(r, cats)
            amt = {"旅遊": r.randint(3000, 28000), "保險": r.randint(3000, 30000), "休閒": r.randint(1500, 18000), "購物": r.randint(500, 9000)}.get(cat, r.randint(120, 3200))
            if name == "高資產":
                amt = int(amt * r.uniform(1.5, 4))
            day = r.randint(1, 28 if m != biz["this_month"] else min(28, int(biz["today"][-2:])))
            tx.append({"date": f"{m}-{day:02d}", "merchant": r.choice(MERCHANTS[cat]), "category": cat, "amount": amt, "card": r.choice(held) if cat != "旅遊" else held[0]})
            spent += amt
    if abroad:
        region = r.choices(["JP", "KR", "EU", "US", "TH"], [50, 18, 12, 10, 10])[0]
        mon = r.choice(["2026-03", "2026-05", "2026-07", "2026-08", biz["last_month"]])
        for _ in range(r.randint(2, 5)):
            tx.append({"date": f"{mon}-{r.randint(1, 28):02d}", "merchant": r.choice(ABROAD[region]), "category": "海外消費", "amount": r.randint(2000, 30000) * (3 if name == "高資產" else 1),
                       "card": held[0], "region": region})
    tx.sort(key=lambda t: t["date"])
    bill_amt = int(sum(t["amount"] for t in tx if t["date"].startswith(biz["last_month"]) and t["card"] == held[0]) or r.randint(800, 6000))
    autopay = r.random() < 0.6
    cap = {"大戶": 400, "大戶Plus": 1000}.get(tier, 0)
    c = {"id": cid, "name": r.choice(SURNAMES) + r.choice(["先生", "小姐"]), "age": age, "tone": r.choice(["簡潔", "親切"]), "consent": r.random() < 0.82,
         "rm": (r.choice(SURNAMES) + "專員") if aum >= 3_000_000 and r.random() < 0.7 else "", "years": max(1, min(age - 20, r.randint(1, 25))),
         "salary": name in ("薪轉上班族", "年輕小資", "家庭主力", "社會新鮮人") and r.random() < 0.7, "fx_account": "B" in held or fx_task or r.random() < 0.15, "tier": tier,
         "archetype": name, "channel_pref": "理專／電話" if aum >= 10_000_000 else "App 推播", "interests": r.sample(interests, 2),
         "assets": assets, "cards": cards, "registered": ["K1"] if "B" in held and autopay and r.random() < 0.45 else [],
         "bill": {"card": held[0], "amount": bill_amt, "min": max(100, bill_amt // 10), "due": "2026-12-%02d" % r.randint(15, 25), "autopay": autopay},
         "reward": {"month": int(min(cap, bill_amt * 0.025)) if cap else 0, "cap": cap}, "points": {"balance": r.randint(0, 30000), "expiring": r.choice([0, 0, 500, 2000])},
         "fee_progress": {"done": 0, "need": 0}, "benefits": {"pickup": 0, "lounge": r.randint(0, 4) if "B" in held else 0},
         "samples": QUESTIONS, "tx": tx, "simulated": True}
    with _lock:
        if len(_cache) > 400:
            _cache.clear()
        _cache[key] = c
    return c


# ---------------------------------------------------------------- 索引（可搜尋、可統計）

STATE = {"ready": False, "done": 0, "total": N, "seconds": 0.0, "building": False}


def index(store, cfg=None, n=N):
    """把母體跑過一次推薦引擎，寫成索引表：每位客戶的等級、客群、持卡、以及「首頁會看到的第一則推薦」。
    推薦規則或 Persona 改了以後要重建，名單人數才會跟著變。"""
    import time
    from . import reco
    from .connectors import MockBank
    cfg = cfg or store.snapshot()
    bank, t0, rows = MockBank(cfg), time.time(), []
    STATE.update(ready=False, done=0, total=n, building=True)
    try:
        for i in range(1, n + 1):
            cid = cid_of(i)
            c = bank.customer(cid)
            rec = reco.recommend(cfg, bank, cid, {}, ())
            f = rec["features"]
            rows.append((cid, c["name"], c["age"], c["archetype"], c["tier"], f["segment"], f["aum"], "、".join(k["id"] for k in c["cards"]),
                         "、".join(f["personas"]), rec["list"][0]["offer"] if rec["list"] else "", int(c["consent"])))
            if i % 500 == 0:
                STATE["done"] = i
        with store.lock:
            store.db.execute("DELETE FROM population")
            store.db.executemany("INSERT INTO population VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows)
            store.db.commit()
        STATE.update(ready=True, done=n, seconds=round(time.time() - t0, 1))
    finally:
        STATE["building"] = False
    return STATE


def index_async(store):
    if not STATE["building"]:
        threading.Thread(target=index, args=(store,), daemon=True).start()


def stats(store):
    def group(col):
        return [{"name": r["k"] or "（無）", "n": r["n"]} for r in store.q(f"SELECT {col} AS k, COUNT(*) AS n FROM population GROUP BY {col} ORDER BY n DESC")]
    total = store.q("SELECT COUNT(*) AS n FROM population")[0]["n"]
    cards = {}
    for r in store.q("SELECT cards, COUNT(*) AS n FROM population GROUP BY cards"):
        for k in r["cards"].split("、"):
            cards[k] = cards.get(k, 0) + r["n"]
    return {"state": dict(STATE), "total": total, "by_tier": group("tier"), "by_segment": group("segment"), "by_archetype": group("archetype"), "by_offer": group("offer"),
            "by_card": [{"name": k, "n": v} for k, v in sorted(cards.items(), key=lambda e: -e[1])],
            "consent": store.q("SELECT COUNT(*) AS n FROM population WHERE consent=1")[0]["n"]}


def search(store, q="", tier="", segment="", card="", offer="", limit=30):
    where, args = [], []
    if q:
        where.append("(id LIKE ? OR name LIKE ?)")
        args += [f"%{q.upper()}%", f"%{q}%"]
    for col, v in (("tier", tier), ("segment", segment), ("offer", offer)):
        if v:
            where.append(f"{col}=?")
            args.append(v)
    if card:
        where.append("cards LIKE ?")
        args.append(f"%{card}%")
    sql = "SELECT * FROM population" + (" WHERE " + " AND ".join(where) if where else "")
    n = store.q(f"SELECT COUNT(*) AS n FROM ({sql})", tuple(args))[0]["n"]
    return {"count": n, "items": store.q(sql + " ORDER BY id LIMIT ?", tuple(args) + (max(1, min(200, int(limit))),))}
