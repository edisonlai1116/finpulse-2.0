"""模擬客戶母體：一百萬位虛構客戶，仿商業銀行零售客群的客戶主檔。

範圍只到信用卡服務會用到的資料：
- 基本資料：性別、年齡、居住縣市、職業別、往來年資
- 往來：薪轉、數位帳戶等級、外幣帳戶、理專歸屬、行銷同意、偏好通路、房貸與信貸
- 資產：台幣活存與定存、外幣存款、基金、債券與保險（決定資產級距與客群）
- 信用卡：持卡、額度、月均刷卡、繳款型態、自動扣繳、電子帳單、近三個月是否有刷卡

兩層資料：
1. 主檔（master）：每位客戶一列，由客戶編號直接算出（同一個編號永遠是同一個人），一百萬列寫進獨立的索引檔，可搜尋、可統計。
2. 明細（build）：交易、帳單、回饋這些要看哪一位才當場產生，不落地。明細一定與主檔一致。

推薦名單人數要把客戶逐一跑過推薦引擎，一百萬位太慢，所以固定抽樣（每 50 位取 1 位，共兩萬位）計算後依比例放大，畫面標「推估」。

全部是虛構資料：姓氏加稱謂，沒有身分證字號、生日、地址、電話。分布是參考一般零售銀行的常見樣貌自行設定的（長尾的資產分布、
以都會區為主、多數人全額繳清），不是永豐銀行的實際數字，名單人數只能看相對大小。
"""
import bisect
import json
import math
import os
import random
import sqlite3
import subprocess
import sys
import threading
import time

# 雲端示範站（FP_HOSTED=1，Render 免費方案只有約十分之一顆 CPU、硬碟是暫時的，每次喚醒都要重建）預設 10 萬人：
# 一百萬人的索引要約 100 秒 CPU（雲端上 15 分鐘以上，整站跟著卡）、150 MB；10 萬人約十分之一。公司電腦與正式環境照舊一百萬，可用 FP_POP_N 指定。
_DEFAULT_N = "100000" if os.environ.get("FP_HOSTED") == "1" else "1000000"
N = max(1000, min(9_999_999, int(os.environ.get("FP_POP_N", _DEFAULT_N) or _DEFAULT_N)))
SEED = 20261128
SCHEMA = 4              # 主檔欄位或產生方式改了就加一，舊的索引檔會自動重建
SAMPLE_TARGET = 20000   # 推薦名單用多少人去推估
CHUNK = 50000
HELD_PRODUCTS = ("A", "B", "C", "D")  # master() 會發給客戶的卡片代號；這些商品被母體持有，不能刪除（fp/integrity.py）

SURNAMES = "陳林黃張李王吳劉蔡楊許鄭謝郭洪曾邱廖賴周徐蘇葉莊呂江何蕭羅高潘簡朱鍾游彭詹胡施沈余盧梁趙顏柯翁魏孫戴范方宋鄧杜傅侯曹薛丁卓阮馬董温唐藍石蔣古紀姚連馮歐程湯田康姜白汪鄒尤巫鐘黎涂龔嚴韓袁金童陸夏柳凃邵"

# 客群原型：(名稱, 佔比, 年齡, 資產範圍, 月刷卡範圍, 消費類別權重, 海外機率, 興趣)
MERCHANTS = {
    "網購": ["蝦皮", "momo", "PChome", "淘寶", "Amazon", "博客來"], "外送": ["Uber Eats", "foodpanda"], "餐飲": ["鼎泰豐", "瓦城", "星巴克", "路易莎", "王品", "壽司郎"],
    "交通": ["台灣高鐵", "台鐵", "捷運", "Uber"], "訂閱": ["Netflix", "Spotify", "YouTube Premium", "iCloud"], "超市": ["全聯", "家樂福", "好市多", "美廉社"],
    "運動": ["World Gym", "健身工廠", "迪卡儂"], "購物": ["新光三越", "SOGO", "UNIQLO", "IKEA", "誠品"], "加油": ["中油", "台塑"], "保險": ["壽險保費", "產險保費"],
    "旅遊": ["星宇航空", "長榮航空", "中華航空", "Agoda", "Booking.com", "雄獅旅遊", "KKday"], "休閒": ["高爾夫球場", "溫泉會館", "電影院"],
}
ABROAD = {"JP": ["東京藥妝店", "大阪百貨", "京都旅館", "ビックカメラ"], "KR": ["首爾明洞商店", "Olive Young"], "EU": ["巴黎百貨", "米蘭精品店"], "US": ["紐約百貨", "加州 Outlet"], "TH": ["曼谷百貨"]}
QUESTIONS = ["這期卡費多少？", "上個月刷了多少？", "額度還剩多少？可以調高嗎？", "有沒有更適合我的卡？", "幣倍卡機場貴賓室可以用幾次", "大戶Plus 要怎麼升級"]

# ---------------------------------------------------------------- 分布設定（都是自行設定的示意值）
AGE_BANDS = [(20, 24, 6), (25, 34, 24), (35, 44, 26), (45, 54, 21), (55, 64, 15), (65, 79, 8)]
COUNTIES = [("新北市", 17.0), ("臺北市", 12.0), ("臺中市", 12.2), ("高雄市", 11.6), ("桃園市", 10.0), ("臺南市", 7.9), ("彰化縣", 5.0), ("新竹縣", 2.6), ("新竹市", 2.0),
            ("屏東縣", 3.2), ("雲林縣", 2.6), ("苗栗縣", 2.2), ("嘉義縣", 1.9), ("嘉義市", 1.0), ("南投縣", 1.9), ("宜蘭縣", 1.9), ("基隆市", 1.5), ("花蓮縣", 1.3), ("臺東縣", 0.9),
            ("澎湖縣", 0.5), ("金門縣", 0.5), ("連江縣", 0.1)]
# 客群原型：資產中位數、資產離散度、月刷卡中位數、消費類別權重、出國機率、興趣、薪轉機率、房貸機率、信貸機率
ARCHETYPES = {
    "社會新鮮人": (15_000, 1.0, 9_000, {"外送": 22, "網購": 24, "餐飲": 16, "交通": 14, "訂閱": 10, "運動": 6, "購物": 8}, 0.06, ["遊戲", "追劇", "美食"], 0.35, 0.00, 0.05),
    "年輕小資": (45_000, 1.1, 16_000, {"網購": 30, "外送": 16, "餐飲": 14, "交通": 10, "訂閱": 6, "超市": 8, "運動": 6, "購物": 10}, 0.10, ["網購", "美食", "追劇"], 0.40, 0.03, 0.08),
    "薪轉上班族": (130_000, 1.15, 26_000, {"超市": 18, "餐飲": 18, "加油": 10, "交通": 10, "網購": 16, "外送": 8, "購物": 12, "訂閱": 4, "保險": 4}, 0.18, ["美食", "3C", "親子"], 0.85, 0.16, 0.08),
    "旅遊族": (220_000, 1.15, 38_000, {"旅遊": 28, "餐飲": 16, "購物": 14, "網購": 12, "交通": 10, "超市": 8, "外送": 6, "訂閱": 6}, 0.75, ["旅遊", "攝影", "美食"], 0.25, 0.12, 0.05),
    "家庭主力": (320_000, 1.2, 45_000, {"超市": 24, "保險": 12, "加油": 10, "餐飲": 14, "購物": 14, "網購": 12, "交通": 6, "旅遊": 8}, 0.25, ["親子", "居家", "旅遊"], 0.30, 0.30, 0.06),
    "樂齡族": (600_000, 1.25, 18_000, {"超市": 26, "餐飲": 18, "保險": 12, "加油": 8, "旅遊": 14, "購物": 12, "休閒": 10}, 0.20, ["旅遊", "養生", "園藝"], 0.05, 0.06, 0.01),
    "高資產": (20_000_000, 0.55, 120_000, {"餐飲": 20, "休閒": 18, "旅遊": 22, "購物": 20, "保險": 10, "超市": 6, "加油": 4}, 0.60, ["高爾夫", "精品", "旅遊"], 0.10, 0.20, 0.00),
}
# 每個年齡層裡各原型的比例
BY_AGE = [
    {"社會新鮮人": 55, "年輕小資": 40, "旅遊族": 5},
    {"年輕小資": 45, "薪轉上班族": 30, "旅遊族": 15, "社會新鮮人": 5, "家庭主力": 4.8, "高資產": 0.2},
    {"薪轉上班族": 40, "家庭主力": 33, "旅遊族": 15, "年輕小資": 11.2, "高資產": 0.8},
    {"家庭主力": 45, "薪轉上班族": 30, "旅遊族": 12, "樂齡族": 11.6, "高資產": 1.4},
    {"樂齡族": 45, "家庭主力": 35, "薪轉上班族": 10, "旅遊族": 8.5, "高資產": 1.5},
    {"樂齡族": 88, "家庭主力": 10, "高資產": 2},
]
JOBS = {
    "社會新鮮人": {"一般企業": 40, "服務業": 35, "學生": 25},
    "年輕小資": {"一般企業": 45, "服務業": 28, "科技業": 12, "自由工作者": 10, "軍公教": 5},
    "薪轉上班族": {"一般企業": 42, "科技業": 22, "軍公教": 16, "服務業": 14, "醫療": 6},
    "旅遊族": {"一般企業": 35, "科技業": 18, "自營商": 17, "自由工作者": 12, "專業人士": 10, "服務業": 8},
    "家庭主力": {"一般企業": 34, "科技業": 14, "軍公教": 14, "自營商": 14, "家管": 14, "服務業": 10},
    "樂齡族": {"退休": 62, "家管": 14, "自營商": 12, "一般企業": 8, "軍公教": 4},
    "高資產": {"企業主": 38, "專業人士": 26, "自營商": 14, "退休": 14, "科技業": 8},
}
BANDS = [(100_000, "未滿 10 萬"), (1_000_000, "10–100 萬"), (3_000_000, "100–300 萬"), (10_000_000, "300–1,000 萬"), (30_000_000, "1,000–3,000 萬"), (10 ** 12, "3,000 萬以上")]


def _cum(weights):
    keys, acc, total = list(weights), [], 0.0
    for k in keys:
        total += weights[k]
        acc.append(total)
    return keys, [a / total for a in acc]


_AGE = _cum({i: w for i, (_, _, w) in enumerate(AGE_BANDS)})
_COUNTY = _cum(dict(COUNTIES))
_ARCH = [_cum(w) for w in BY_AGE]
_JOB = {k: _cum(v) for k, v in JOBS.items()}
_M64 = (1 << 64) - 1


def _pickc(c, u):
    return c[0][min(bisect.bisect_right(c[1], u), len(c[0]) - 1)]


def band(aum):
    for top, name in BANDS:
        if aum < top:
            return name
    return BANDS[-1][1]


def cid_of(n):
    return f"S{int(n):07d}"


def norm(cid):
    """把「s42」「42」「S0000042」都整理成標準編號；不是母體的編號就回 None。"""
    t = str(cid or "").strip().upper()
    t = t[1:] if t.startswith("S") else t
    return cid_of(t) if t.isdigit() and len(t) <= 7 and 1 <= int(t) <= N else None


def valid(cid):
    return isinstance(cid, str) and norm(cid) == cid


def master(n):
    """第 n 位客戶的主檔。只由編號決定：不靠順序、不靠亂數產生器的狀態，所以一百萬位可以分批算、隨時重算，結果都一樣。"""
    u, base = [], (n + SEED * 1000003) * 8
    for j in range(8):  # 每位客戶 32 個 0–1 之間的數
        x = ((base + j) * 0x9E3779B97F4A7C15 + 0x632BE59BD9B4E019) & _M64
        x ^= x >> 30
        x = (x * 0xBF58476D1CE4E5B9) & _M64
        x ^= x >> 27
        x = (x * 0x94D049BB133111EB) & _M64
        x ^= x >> 31
        u += [(x & 0xFFFF) / 65536.0, ((x >> 16) & 0xFFFF) / 65536.0, ((x >> 32) & 0xFFFF) / 65536.0, (x >> 48) / 65536.0]
    gender = "女" if u[0] < 0.52 else "男"
    ab = _pickc(_AGE, u[1])
    lo, hi, _ = AGE_BANDS[ab]
    age = lo + int(u[2] * (hi - lo + 1))
    arch = _pickc(_ARCH[ab], u[3])
    med, sig, spend_med, cats, p_abroad, interests, p_sal, p_mort, p_loan = ARCHETYPES[arch]
    z = (u[4] + u[5] + u[6] + u[7] - 2.0) * 1.7320508  # 四個均勻數相加，近似常態；資產取對數常態，才會有長尾
    aum = int(med * math.exp(sig * z) / 1000) * 1000
    aum = max(aum, 10_000_000 + int(u[8] * 2_000_000)) if arch == "高資產" else max(aum, 1000)
    fx_task = u[9] < (0.55 if aum >= 1_000_000 else 0.12)
    tier = "大戶Plus" if aum >= 1_000_000 and fx_task else "大戶" if aum >= 300_000 or fx_task or u[10] < 0.06 else "大大"
    abroad = u[11] < p_abroad
    held = ["A"] if u[12] < 0.74 else []
    if abroad and u[13] < 0.55:
        held.insert(0, "B")
    if cats.get("網購", 0) >= 16 and u[14] < 0.24:
        held.append("C")
    if cats.get("運動", 0) and u[15] < 0.30:
        held.append("D")
    if not held:
        held = ["A" if u[15] < 0.34 else "C" if u[15] < 0.67 else "D"]
    active = u[16] < (0.80 if age < 60 else 0.62)   # 近三個月有沒有刷卡
    z2 = (u[17] + u[18] + u[19] - 1.5) * 2.0
    monthly = int(spend_med * math.exp(0.5 * z2) / 100) * 100 if active else 0
    limit = int(min(1_000_000, max(30_000, spend_med * (2.5 + 2.5 * u[20]) + aum * 0.01)) / 10000) * 10000
    risk = 0.30 if aum < 100_000 else 0.14 if aum < 1_000_000 else 0.04   # 資產愈低，愈可能沒有全額繳清
    pay = "未使用" if not active else "使用循環" if u[21] < risk * 0.4 else "部分繳款" if u[21] < risk * 0.8 else "分期中" if u[21] < risk else "全額繳清"
    salary = u[22] < p_sal
    loans = (["房貸"] if u[23] < p_mort else []) + (["信貸"] if u[24] < p_loan else [])
    fx_account = "B" in held or fx_task or u[25] < 0.15
    rm = aum >= 3_000_000 and u[26] < 0.7
    years = max(1, min(35, int((age - 18) * u[27] ** 1.4) + 1))
    surname = SURNAMES[int(u[28] * len(SURNAMES))]
    return {"n": n, "id": cid_of(n), "name": surname + ("小姐" if gender == "女" else "先生"), "gender": gender, "age": age, "county": _pickc(_COUNTY, u[29]),
            "job": _pickc(_JOB[arch], u[30]), "archetype": arch, "aum": aum, "band": band(aum), "tier": tier, "fx_task": fx_task, "abroad": abroad, "held": held,
            "active": active, "monthly": monthly, "limit": limit, "pay": pay, "salary": salary, "loans": loans, "fx_account": fx_account, "rm": rm, "years": years,
            "consent": u[31] < 0.78, "autopay": u[21] > 0.2 and u[26] < (0.70 if salary else 0.48), "ebill": u[27] < (0.74 if age < 45 else 0.46), "interests": interests}


_cache, _lock = {}, threading.Lock()


def build(cid, biz):
    """一位客戶的完整資料（結構與 seed.CUSTOMERS 相同）：主檔＋當場產生的資產明細、卡片、兩個月交易、帳單。"""
    key = (cid, biz["today"])
    with _lock:
        if key in _cache:
            return _cache[key]
    m = master(int(cid[1:]))
    r = random.Random(SEED * 100003 + m["n"])
    arch, aum, held = m["archetype"], m["aum"], m["held"]
    cats = ARCHETYPES[arch][3]
    # 資產怎麼分：資產少的幾乎都是活存；資產多了才有定存、基金、保險
    left = aum
    demand = int(aum * (r.uniform(0.7, 1.0) if aum < 300_000 else r.uniform(0.3, 0.6) if aum < 3_000_000 else r.uniform(0.12, 0.3)) / 1000) * 1000
    assets = {"台幣存款": demand}
    left -= demand
    for name, ok, lo, hi in (("台幣定存", aum >= 500_000 and r.random() < 0.45, 0.25, 0.5), ("外幣存款", m["fx_account"] and left > 20_000, 0.15, 0.4),
                             ("基金", aum >= 100_000 and r.random() < 0.55, 0.4, 0.8)):
        if ok and left > 10_000:
            part = int(left * r.uniform(lo, hi) / 1000) * 1000
            assets[name] = part
            left -= part
    if left > 0:
        assets["債券・保險" if aum >= 3_000_000 else "台幣存款"] = assets.get("債券・保險" if aum >= 3_000_000 else "台幣存款", 0) + left
    loans = {}
    if "房貸" in m["loans"]:
        loans["房貸"] = r.randint(200, 1500) * 10000
    if "信貸" in m["loans"]:
        loans["信貸"] = r.randint(10, 90) * 10000
    cards = []
    for i, k in enumerate(held):
        lim = m["limit"] if i == 0 else max(30_000, m["limit"] // 2)
        heavy = m["pay"] in ("使用循環", "部分繳款")
        cards.append({"id": k, "limit": lim, "used": int(lim * (r.uniform(0.55, 0.95) if heavy else r.uniform(0.03, 0.6) if m["active"] else 0) // 100 * 100)})
    months, tx = [biz["last_month"], biz["this_month"]], []
    for mon in months:
        budget, spent = m["monthly"] * r.uniform(0.7, 1.3), 0
        while spent < budget:
            cat = r.choices(list(cats), list(cats.values()))[0]
            amt = {"旅遊": r.randint(3000, 28000), "保險": r.randint(3000, 30000), "休閒": r.randint(1500, 18000), "購物": r.randint(500, 9000)}.get(cat, r.randint(120, 3200))
            if arch == "高資產":
                amt = int(amt * r.uniform(1.5, 4))
            day = r.randint(1, 28 if mon != biz["this_month"] else min(28, int(biz["today"][-2:])))
            tx.append({"date": f"{mon}-{day:02d}", "merchant": r.choice(MERCHANTS[cat]), "category": cat, "amount": amt, "card": r.choice(held) if cat != "旅遊" else held[0]})
            spent += amt
    if m["abroad"]:
        region = r.choices(["JP", "KR", "EU", "US", "TH"], [50, 18, 12, 10, 10])[0]
        mon = r.choice(["2026-03", "2026-05", "2026-07", "2026-08", biz["last_month"]])
        for _ in range(r.randint(2, 5)):
            tx.append({"date": f"{mon}-{r.randint(1, 28):02d}", "merchant": r.choice(ABROAD[region]), "category": "海外消費", "amount": r.randint(2000, 30000) * (3 if arch == "高資產" else 1),
                       "card": held[0], "region": region})
    tx.sort(key=lambda t: t["date"])
    bill_amt = int(sum(t["amount"] for t in tx if t["date"].startswith(biz["last_month"]) and t["card"] == held[0]))
    cap = {"大戶": 400, "大戶Plus": 1000}.get(m["tier"], 0)
    c = {"id": cid, "name": m["name"], "gender": m["gender"], "age": m["age"], "county": m["county"], "job": m["job"], "tone": r.choice(["簡潔", "親切"]), "consent": m["consent"],
         "rm": (r.choice(SURNAMES) + "專員") if m["rm"] else "", "years": m["years"], "salary": m["salary"], "fx_account": m["fx_account"], "tier": m["tier"],
         "archetype": arch, "band": m["band"], "channel_pref": "理專／電話" if aum >= 10_000_000 else "分行／電話" if m["age"] >= 62 and r.random() < 0.45 else "App 推播",
         "interests": r.sample(m["interests"], 2), "assets": assets, "loans": loans, "cards": cards, "active": m["active"], "pay_type": m["pay"], "monthly": m["monthly"], "ebill": m["ebill"],
         "registered": ["K1"] if "B" in held and m["autopay"] and r.random() < 0.45 else [],
         "bill": {"card": held[0], "amount": bill_amt, "min": max(100, bill_amt // 10) if bill_amt else 0, "due": "2026-12-%02d" % r.randint(15, 25), "autopay": m["autopay"]},
         "reward": {"month": int(min(cap, bill_amt * 0.025)) if cap else 0, "cap": cap}, "points": (lambda bal: {"balance": bal, "expiring": min(bal, r.choice([0, 0, 500, 2000]))})(r.randint(0, 30000)),  # 快到期的不會比總點數多
         "fee_progress": {"done": 0, "need": 0}, "benefits": {"pickup": 0, "lounge": r.randint(0, 4) if "B" in held else 0},
         "samples": QUESTIONS, "tx": tx, "simulated": True}
    # 各卡下次收年費的月份：收年費前 12 個月的起點落在有交易明細的月份（上個月或這個月），累計次數才和明細一致；放在最後抽，不影響前面的值
    c["fee_months"] = {k: "%04d-%s" % (int(mon[:4]) + 1, mon[5:7]) for k, mon in ((k, r.choice(months)) for k in held)}
    with _lock:
        if len(_cache) > 400:
            _cache.clear()
        _cache[key] = c
    return c


# ---------------------------------------------------------------- 索引檔（獨立的 SQLite；可搜尋、可統計）
DDL = """
CREATE TABLE IF NOT EXISTS population(n INTEGER PRIMARY KEY, id TEXT, name TEXT, gender TEXT, age INTEGER, county TEXT, job TEXT, archetype TEXT, tier TEXT, segment TEXT,
  aum INTEGER, band TEXT, cards TEXT, monthly INTEGER, pay TEXT, loan TEXT, salary INTEGER, consent INTEGER, active INTEGER, years INTEGER, personas TEXT, offer TEXT);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
"""
POP = {"path": None, "mem": None, "proc": None, "thread": None}
IDLE = {"ready": False, "done": 0, "total": N, "seconds": 0.0, "building": False, "phase": ""}


def attach(store):
    """索引檔放在主資料庫旁邊（finpulse.db.pop）；主資料庫在記憶體時，索引也放記憶體。"""
    POP["path"] = None if store.path == ":memory:" else store.path + ".pop"
    return POP["path"]


def _open(write=False):
    if POP["path"] is None:
        if POP["mem"] is None:
            POP["mem"] = sqlite3.connect(":memory:", check_same_thread=False)
            POP["mem"].executescript(DDL)
        return POP["mem"]
    if not write and not os.path.isfile(POP["path"]):
        return None
    db = sqlite3.connect(POP["path"], timeout=5, check_same_thread=False)
    if write:
        db.execute("PRAGMA journal_mode=WAL")  # 建立索引時，主程式仍然讀得到已經寫好的部分
        db.execute("PRAGMA synchronous=OFF")
        db.executescript(DDL)
    return db


def _q(sql, args=()):
    db = _open()
    if db is None:
        return []
    try:
        cur = db.execute(sql, args)
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    except sqlite3.Error:
        return []
    finally:
        if db is not POP["mem"]:
            db.close()


def _meta(db, k, v=None):
    if v is None:
        r = db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return json.loads(r[0]) if r else None
    db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (k, json.dumps(v, ensure_ascii=False)))
    db.commit()


def signature(cfg, n):
    """主檔那一百萬列取決於什麼：人數、產生方式、以及客群（segment）的定義。這些沒變就不用重算主檔。"""
    seg = [(p["id"], p["name"], p.get("order"), p.get("when"), p.get("enabled", True)) for p in cfg.get("personas", {}).values() if p.get("kind") == "segment"]
    return json.dumps([n, SEED, SCHEMA, sorted(seg, key=str), cfg["settings"]["business"].get("params")], ensure_ascii=False, sort_keys=True)


def _segmenter(cfg):
    from . import expr
    rules = sorted((p for p in cfg.get("personas", {}).values() if p.get("kind") == "segment" and p.get("enabled", True)), key=lambda p: p.get("order", 99))
    params = cfg["settings"]["business"].get("params", {})

    def seg(m):
        f = {"aum": m["aum"], "tier": m["tier"], "salary": m["salary"], "years": m["years"], "has_rm": m["rm"], "fx_account": m["fx_account"],
             "has": {k: True for k in m["held"]}, "cards": m["held"], "age": m["age"]}
        env = {"f": f, "p": params}
        for p in rules:
            if expr.evaluate(p["when"], env):
                return p["name"]
        return ""
    return seg


def build_index(cfg, n=None, force=False, db=None):
    """建立（或更新）索引。主檔沒變就只重算抽樣的那一部分：推薦規則與 Persona 改了以後，名單人數要跟著變。"""
    from . import reco
    from .connectors import MockBank
    n = n or N
    own = db is None
    db = db if db is not None else _open(write=True)
    t0, sig = time.time(), signature(cfg, n)
    state = dict(IDLE, total=n, building=True, phase="主檔")
    try:
        have = db.execute("SELECT COUNT(*) FROM population").fetchone()[0]
        if force or _meta(db, "signature") != sig or have != n:
            db.execute("DELETE FROM population")
            _meta(db, "signature", "")
            db.execute("DELETE FROM meta WHERE k='stats'")
            _meta(db, "state", state)
            seg = _segmenter(cfg)
            for start in range(1, n + 1, CHUNK):
                rows = []
                for i in range(start, min(start + CHUNK, n + 1)):
                    m = master(i)
                    rows.append((i, m["id"], m["name"], m["gender"], m["age"], m["county"], m["job"], m["archetype"], m["tier"], seg(m), m["aum"], m["band"], "、".join(m["held"]),
                                 m["monthly"], m["pay"], "、".join(m["loans"]), int(m["salary"]), int(m["consent"]), int(m["active"]), m["years"], None, None))
                db.executemany("INSERT INTO population VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
                state["done"] = min(start + CHUNK - 1, n)
                _meta(db, "state", state)
            _meta(db, "signature", sig)
        # 抽樣跑推薦引擎：行為標籤與首選推薦
        every = max(1, n // SAMPLE_TARGET)
        state.update(phase="推薦名單", done=n)
        _meta(db, "state", state)
        bank, upd = MockBank(cfg), []
        db.execute("UPDATE population SET personas=NULL, offer=NULL WHERE offer IS NOT NULL OR personas IS NOT NULL")
        for i in range(every, n + 1, every):
            rec = reco.recommend(cfg, bank, cid_of(i), {}, ())
            upd.append(("、".join(rec["features"]["personas"]), rec["list"][0]["offer"] if rec["list"] else "", i))
        db.executemany("UPDATE population SET personas=?, offer=? WHERE n=?", upd)
        db.commit()
        _meta(db, "stats", _stats(db, n, every))
        state.update(ready=True, building=False, phase="", seconds=round(time.time() - t0, 1))
        _meta(db, "state", state)
    except Exception:
        state.update(building=False, phase="失敗")
        try:
            _meta(db, "state", state)
        except sqlite3.Error:
            pass
        raise
    finally:
        if own and db is not POP["mem"]:
            db.close()
    return state


def _stats(db, n, every):
    def group(sql, scale=1):
        return [{"name": r[0] if r[0] not in (None, "") else "（無）", "n": r[1] * scale} for r in db.execute(sql).fetchall()]
    order = "CASE band " + " ".join(f"WHEN '{name}' THEN {i}" for i, (_, name) in enumerate(BANDS)) + " END"
    ages = "CASE WHEN age<25 THEN '20–24' WHEN age<35 THEN '25–34' WHEN age<45 THEN '35–44' WHEN age<55 THEN '45–54' WHEN age<65 THEN '55–64' ELSE '65 以上' END"
    cards = {}
    for combo, cnt in db.execute("SELECT cards, COUNT(*) FROM population GROUP BY cards").fetchall():
        for k in combo.split("、"):
            cards[k] = cards.get(k, 0) + cnt
    one = lambda sql: db.execute(sql).fetchone()[0] or 0  # noqa: E731
    sample = one("SELECT COUNT(*) FROM population WHERE offer IS NOT NULL")
    tags = {}
    for combo, cnt in db.execute("SELECT personas, COUNT(*) FROM population WHERE personas IS NOT NULL GROUP BY personas").fetchall():
        for k in filter(None, combo.split("、")):
            tags[k] = tags.get(k, 0) + cnt * every
    return {"total": n, "sample": {"every": every, "size": sample},
            "by_tier": group("SELECT tier, COUNT(*) c FROM population GROUP BY tier ORDER BY c DESC"),
            "by_segment": group("SELECT segment, COUNT(*) c FROM population GROUP BY segment ORDER BY c DESC"),
            "by_band": group(f"SELECT band, COUNT(*) FROM population GROUP BY band ORDER BY {order}"),
            "by_age": group(f"SELECT {ages} a, COUNT(*) FROM population GROUP BY a ORDER BY a"),
            "by_county": group("SELECT county, COUNT(*) c FROM population GROUP BY county ORDER BY c DESC"),
            "by_gender": group("SELECT gender, COUNT(*) c FROM population GROUP BY gender ORDER BY c DESC"),
            "by_job": group("SELECT job, COUNT(*) c FROM population GROUP BY job ORDER BY c DESC"),
            "by_archetype": group("SELECT archetype, COUNT(*) c FROM population GROUP BY archetype ORDER BY c DESC"),
            "by_pay": group("SELECT pay, COUNT(*) c FROM population GROUP BY pay ORDER BY c DESC"),
            "by_loan": group("SELECT loan, COUNT(*) c FROM population GROUP BY loan ORDER BY c DESC"),
            "by_ncards": group("SELECT ((LENGTH(cards) + 1) / 2) || ' 張' k, COUNT(*) FROM population GROUP BY k ORDER BY k"),
            "by_card": [{"name": k, "n": v} for k, v in sorted(cards.items(), key=lambda e: -e[1])],
            "by_offer": group("SELECT offer, COUNT(*) c FROM population WHERE offer IS NOT NULL GROUP BY offer ORDER BY c DESC", every),
            "by_persona": [{"name": k, "n": v} for k, v in sorted(tags.items(), key=lambda e: -e[1])],
            "consent": one("SELECT COUNT(*) FROM population WHERE consent=1"), "active": one("SELECT COUNT(*) FROM population WHERE active=1"),
            "salary": one("SELECT COUNT(*) FROM population WHERE salary=1"), "aum_total": one("SELECT SUM(aum) FROM population"),
            "aum_median": one(f"SELECT aum FROM population ORDER BY aum LIMIT 1 OFFSET {n // 2}"), "monthly_total": one("SELECT SUM(monthly) FROM population")}


def index(store, cfg=None, n=None, force=False):
    """同步建立索引（測試與記憶體資料庫用）。"""
    attach(store)
    return build_index(cfg or store.snapshot(), n, force)


def index_async(store, force=False):
    """背景建立索引。主資料庫是檔案時另開一個程序去算，網站不會因此變慢；開不了程序就退回用背景執行緒。"""
    attach(store)
    cfg = store.snapshot()
    if busy():
        return False
    if POP["path"]:
        tmp = POP["path"] + ".cfg.json"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False)
            POP["proc"] = subprocess.Popen([sys.executable, "-m", "fp.population", POP["path"], tmp, str(N), "force" if force else "auto"],
                                           cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except OSError:
            POP["proc"] = None
    POP["thread"] = threading.Thread(target=build_index, args=(cfg, None, force), daemon=True)
    POP["thread"].start()
    return True


def busy():
    p, t = POP["proc"], POP["thread"]
    return bool((p is not None and p.poll() is None) or (t is not None and t.is_alive()))


def state():
    r = _q("SELECT v FROM meta WHERE k='state'")
    s = dict(IDLE, **(json.loads(r[0]["v"]) if r else {}))
    if s["building"] and not busy():  # 上次沒建完就被關掉
        s["building"] = False
    elif busy() and not s["building"]:
        s.update(building=True, ready=False if not r else s["ready"])
    return s


def stats(store=None):
    r = _q("SELECT v FROM meta WHERE k='stats'")
    s = json.loads(r[0]["v"]) if r else {}
    st = state()
    if not s:
        have = _q("SELECT COUNT(*) AS c FROM population")
        s = {"total": have[0]["c"] if have else 0, "sample": {"every": max(1, st["total"] // SAMPLE_TARGET), "size": 0}}
        for k in ("by_tier", "by_segment", "by_band", "by_age", "by_county", "by_gender", "by_job", "by_archetype", "by_pay", "by_loan", "by_ncards", "by_card", "by_offer", "by_persona"):
            s[k] = []
    return dict(s, state=st, target=N)


def search(store=None, q="", tier="", segment="", card="", offer="", band="", county="", limit=30):
    where, args = [], []
    q = (q or "").strip()
    if q:
        cid = norm(q)
        if cid:
            where.append("n=?")
            args.append(int(cid[1:]))
        else:
            where.append("name LIKE ?")
            args.append(f"{q}%")
    for col, v in (("tier", tier), ("segment", segment), ("offer", offer), ("band", band), ("county", county)):
        if v:
            where.append(f"{col}=?")
            args.append("" if v == "（無）" else v)
    if card:
        where.append("cards LIKE ?")
        args.append(f"%{card}%")
    sql = "FROM population" + (" WHERE " + " AND ".join(where) if where else "")
    n = _q("SELECT COUNT(*) AS n " + sql, tuple(args))
    every = max(1, (state()["total"] or N) // SAMPLE_TARGET)
    return {"count": n[0]["n"] if n else 0, "sampled": bool(offer) and every > 1, "every": every if offer else 1,
            "items": _q("SELECT * " + sql + " ORDER BY n LIMIT ?", tuple(args) + (max(1, min(200, int(limit))),))}


if __name__ == "__main__":  # python -m fp.population <索引檔> <設定快照.json> <人數> <auto|force>
    try:
        os.nice(19)  # 最低優先：和網站搶 CPU 時讓網站先（雲端只有一小顆 CPU，不降優先整站會卡）
    except (AttributeError, OSError):
        pass
    POP["path"] = sys.argv[1]
    with open(sys.argv[2], encoding="utf-8") as fh:
        _cfg = json.load(fh)
    try:
        os.remove(sys.argv[2])
    except OSError:
        pass
    build_index(_cfg, int(sys.argv[3]), sys.argv[4] == "force")
