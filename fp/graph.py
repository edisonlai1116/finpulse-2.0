"""知識圖譜（Knowledge Graph）：把平台已經有的資料，照本體（Ontology）定義的關係連成一張圖。

本體說的是「有哪些種類的東西、彼此是什麼關係」（客戶持有信用卡、信用卡適用活動…）；
這裡把實際的資料填進去：哪一位客戶持有哪一張卡、哪一張卡適用哪一個活動、哪一篇筆記在說明它。

三個原則：
1. 圖是「導出」的，不是另一份要維護的資料。來源是商品、活動、知識筆記、詞庫、Persona 規則與客戶 360，
   那些資料改了（都要走覆核），圖就跟著變。所以圖上的每條關係都指得出來源。
2. 圖用來回答「關係」的問題：某張卡有什麼活動、某個活動適用哪張卡、兩張卡差在哪、某個等級刷某張卡多多少。
   這些答案散在不同筆記、甚至只存在商品資料裡，靠關鍵字找段落常常找錯；沿著關係走才找得到。
3. GNN 的位置是「圖上算出來的分數」。目前用隨機漫步（Personalized PageRank）當基準演算法，
   之後數據團隊用行內真實交易訓練的 GNN，從同一個接口（SCORER）換進來；規則、文案、覆核都不用動。
   這裡沒有訓練任何模型：模擬資料訓練出來的東西沒有意義。
"""
import re

from . import expr, knowledge

TYPES = [  # 顯示順序＝關聯圖由左到右的欄位
    ("customer", "客戶"), ("tier", "帳戶等級"), ("segment", "客群與標籤"), ("card", "信用卡"),
    ("campaign", "活動"), ("offer", "推薦"), ("region", "地區"), ("category", "消費類別"), ("note", "知識筆記"),
]
RELS = {  # 關係：顯示名稱、對應本體的哪條關係、算接近程度時的權重（愈能說明「為什麼適合」愈高）
    "holds": ("持有", "rel1", 0.15),  # 已經持有不是推薦別張卡的理由，所以權重低；客戶的行為（常消費、消費地區）才是
    "tier": ("等級", "rel5", 0.6), "segment": ("屬於", "rel5", 0.3),
    "spends": ("常消費", "rel6", 1.0), "visits": ("消費地區", "rel6", 1.0), "registered": ("已登錄", "rel7", 0.8),
    "applies": ("適用活動", "rel4", 1.0), "where": ("適用地區", "rel4", 0.8), "bonus": ("等級加碼", "rel5", 0.8),
    "reward": ("回饋", "rel9", 0.6), "part_of": ("屬於", "", 0.9), "based_on": ("依據", "rel8", 0.5),
    "described": ("說明在", "", 0.2), "links": ("連到", "", 0.2),
}


def _pct(v):
    return ("%.10g" % float(v)) + "%"


def _md(d):
    return expr.fmt_md(d) if d else ""


def build(cfg, channel="staff"):
    """由設定導出整張圖（不含客戶）。回傳 {"nodes": {id: 節點}, "edges": [關係]}。"""
    today = cfg["settings"]["business"]["today"]
    nodes, edges = {}, []

    def node(typ, key, name, src, **attrs):
        nid = f"{typ}:{key}"
        nodes.setdefault(nid, {"id": nid, "type": typ, "key": key, "name": name, "src": src, "attrs": attrs})
        return nid

    def edge(s, rel, t, label="", src="", w=None):
        if s in nodes and t in nodes and not any(e["s"] == s and e["t"] == t and e["rel"] == rel for e in edges):
            edges.append({"s": s, "rel": rel, "t": t, "label": label, "src": src, "w": RELS[rel][2] if w is None else w})

    for g in cfg.get("glossary", {}).values():
        if g.get("kind") == "地區" and g.get("value"):
            node("region", g["value"], g["name"].replace("海外消費", "") or "海外", "詞庫")
        elif g.get("kind") == "消費類別" and g.get("value"):
            node("category", g["value"], g["value"], "詞庫")
    node("region", "OV", "海外", "詞庫")
    for nid in [n for n in nodes if n.startswith("region:") and n != "region:OV"]:
        edge(nid, "part_of", "region:OV", "", "詞庫")
    node("category", "網購", "網購", "詞庫")
    node("tier", "大大", "大大", "DAWHO 分級制度")

    names = knowledge.by_name(cfg)
    for n in cfg.get("notes", {}).values():
        if knowledge.usable(n, today, channel):
            node("note", n["id"], n["title"], "知識庫", kind=n.get("type", ""), checked=n.get("checked", ""), level=n.get("source_level", ""))
    for n in cfg.get("notes", {}).values():
        for target in re.findall(r"\[\[([^\]|#]+)", n.get("text", "")):
            tid = names.get(target.strip().lower())
            if tid and tid != n["id"]:
                edge("note:" + n["id"], "links", "note:" + tid, "", "筆記裡的連結")

    for p in cfg.get("products", {}).values():
        if p.get("status") != "已發布":
            continue
        c = node("card", p["id"], p.get("short") or p["name"], "商品資料庫", full=p["name"], fee=p.get("fee", 0), fee_note=p.get("fee_note", ""),
                 domestic=p.get("domestic", 0), overseas=p.get("overseas", 0), online=p.get("online", 0), lounge=p.get("lounge", 0),
                 pickup=p.get("pickup", 0), reward=p.get("reward", ""), note=p.get("note", ""))
        edge(c, "described", "note:" + str(p.get("note")), "", "商品資料庫")
        edge(c, "reward", "region:OV", "國外 " + _pct(p.get("overseas", 0)), "商品資料庫", w=min(1.0, p.get("overseas", 0) / 3))
        edge(c, "reward", "category:網購", "網購 " + _pct(p.get("online", 0)), "商品資料庫", w=min(1.0, p.get("online", 0) / 3))
        for tier, b in (p.get("tier_bonus") or {}).items():
            t = node("tier", tier, tier, "DAWHO 分級制度")
            edge(t, "bonus", c, f"＋{_pct(b.get('add', 0))}，每期上限 {expr.fmt_nt(b.get('cap', 0))}", "商品資料庫")

    for k in cfg.get("campaigns", {}).values():
        live = k.get("status") == "已發布" and k.get("start", "") <= today <= k.get("end", "9999")
        if not live and channel != "staff":
            continue
        c = node("campaign", k["id"], k["name"], "活動資料庫", rate=k.get("rate", 0), start=k.get("start", ""), end=k.get("end", ""), live=live,
                 status=k.get("status", ""), task=k.get("task", "") if k.get("need_register") else "", cap=k.get("cap", 0), card=k.get("card", ""), note=k.get("note", ""))
        edge("card:" + str(k.get("card")), "applies", c, f"最高 {_pct(k.get('rate', 0))}" + ("" if live else "（未進行）"), "活動資料庫", w=1.0 if live else 0.0)
        if k.get("region"):
            edge(c, "where", "region:" + k["region"], "", "活動資料庫")
        edge(c, "described", "note:" + str(k.get("note")), "", "活動資料庫")

    for p in cfg.get("personas", {}).values():
        if p.get("enabled", True):
            node("segment", p["name"], p["name"], "Persona 規則", kind=p.get("kind", ""), desc=p.get("desc", ""))
    offers = cfg.get("offers", {})
    for r in cfg.get("rules", {}).values():
        o = offers.get(r.get("offer"))
        if not o or not r.get("enabled", True) or o.get("status") != "已核准":
            continue
        on = node("offer", o["id"], o["name"], "推薦規則＋文案", kind=o.get("type", ""))
        cond = " ".join(str(v) for v in [r.get("when", "")] + list((r.get("let") or {}).values()) + list((r.get("vars") or {}).values()))
        for pid in re.findall(r"has\[['\"](\w+)['\"]\]", cond):
            edge(on, "based_on", "card:" + pid, "規則 " + r["id"], "推薦規則")
        for pid in re.findall(r"(?:product_live|affinity)\(['\"](\w+)['\"]\)", cond):
            edge(on, "based_on", "card:" + pid, "規則 " + r["id"], "推薦規則")
        for kid in re.findall(r"campaign_\w+\(['\"](\w+)['\"]\)", cond):
            edge(on, "based_on", "campaign:" + kid, "規則 " + r["id"], "推薦規則")
    return {"nodes": nodes, "edges": edges}


def add_customer(g, cfg, bank, cid, f=None):
    """把一位客戶接到圖上：持有哪些卡、什麼等級、屬於哪些客群、錢主要花在哪。f 是 reco.features 的結果（沒給就自己算）。"""
    from . import reco
    c = bank.customer(cid)
    f = f or reco.features(cfg, bank, cid)
    me = f"customer:{cid}"
    g["nodes"][me] = {"id": me, "type": "customer", "key": cid, "name": c["name"], "src": "客戶 360（模擬）", "attrs": {}}

    def edge(rel, t, label="", src="客戶 360", w=None):
        if t in g["nodes"]:
            g["edges"].append({"s": me, "rel": rel, "t": t, "label": label, "src": src, "w": RELS[rel][2] if w is None else w})

    for pid in f["cards"]:
        edge("holds", "card:" + pid, "", "發卡系統")
    edge("tier", "tier:" + f.get("tier", "大大"))
    for name in ([f["segment"]] if f.get("segment") else []) + list(f.get("personas", [])):
        edge("segment", "segment:" + name, "", "Persona 規則")
    for kid in c.get("registered", []):
        edge("registered", "campaign:" + kid, "", "活動登錄系統")
    for cat, share in sorted(f.get("share", {}).items(), key=lambda kv: -kv[1])[:3]:
        if share >= 0.08:
            g["nodes"].setdefault("category:" + cat, {"id": "category:" + cat, "type": "category", "key": cat, "name": cat, "src": "交易明細", "attrs": {}})
            edge("spends", "category:" + cat, f"近兩個月占 {round(share * 100)}%", "交易明細", w=share)
    by_region, total = {}, 0
    for t in c.get("tx", []):
        total += t["amount"]
        if t.get("region"):
            by_region[t["region"]] = by_region.get(t["region"], 0) + t["amount"]
    for code, amt in by_region.items():
        if total and amt / total >= 0.05:
            edge("visits", "region:" + (code if "region:" + code in g["nodes"] else "OV"), f"占消費 {round(amt / total * 100)}%", "交易明細", w=amt / total)
    return g


# ---------------------------------------------------------------- 走圖
def neighbors(g, nid):
    """這個節點連出去與連進來的關係。回傳 [(關係, 另一端節點, 方向)]，方向 "out"＝從這個節點出發。"""
    out = []
    for e in g["edges"]:
        if e["s"] == nid and e["t"] in g["nodes"]:
            out.append((e, g["nodes"][e["t"]], "out"))
        elif e["t"] == nid and e["s"] in g["nodes"]:
            out.append((e, g["nodes"][e["s"]], "in"))
    return out


def best_path(g, a, b, hops=3):
    """a 到 b 之間最有力的一條路（不分方向，最多 hops 步；每步權重相乘，愈直接的關係愈高）。回傳 [(節點, 走到這裡用的關係或 None)]。"""
    best = (0, None)

    def walk(cur, seen, trail, score):
        nonlocal best
        if cur == b:
            if score > best[0]:
                best = (score, list(trail))
            return
        if len(trail) > hops:
            return
        for e, other, _ in neighbors(g, cur):
            if other["id"] not in seen and e["w"] > 0:
                walk(other["id"], seen | {other["id"]}, trail + [(other, e)], score * e["w"] * 0.8)

    if a in g["nodes"] and b in g["nodes"]:
        walk(a, {a}, [(g["nodes"][a], None)], 1.0)
    return best[1] or []


def path_text(path):
    out = ""
    for node, e in path:
        out += (f" —{RELS[e['rel']][0]}{('（' + e['label'] + '）') if e['label'] else ''}→ " if e else "") + node["name"]
    return out


def ppr(g, start, alpha=0.25, iters=40):
    """Personalized PageRank：從 start 出發隨機漫步，每一步有 alpha 的機率跳回起點。分數＝停在每個節點的機率，
    愈高代表在圖上愈「接近」start。這是基準演算法，不需要訓練；換成 GNN 時維持同樣的輸入輸出。"""
    adj = {n: [] for n in g["nodes"]}
    for e in g["edges"]:
        if e["w"] > 0 and e["s"] in adj and e["t"] in adj:
            adj[e["s"]].append((e["t"], e["w"]))
            adj[e["t"]].append((e["s"], e["w"]))
    score = {n: 0.0 for n in g["nodes"]}
    score[start] = 1.0
    for _ in range(iters):
        nxt = {n: 0.0 for n in g["nodes"]}
        for n, s in score.items():
            if not s:
                continue
            total = sum(w for _, w in adj[n])
            if not total:
                nxt[start] += s
                continue
            for m, w in adj[n]:
                nxt[m] += (1 - alpha) * s * w / total
            nxt[start] += alpha * s
        score = nxt
    return score


SCORER = ppr  # 更換點：之後接 GNN（或行內算好的分數表）時換掉這個函式，其餘不動
SCORER_NAME = "隨機漫步（Personalized PageRank，基準演算法）"


def affinity(cfg, bank, cid, f=None, channel="staff"):
    """這位客戶在圖上最接近哪些「還沒持有的卡」與「還沒登錄的進行中活動」。回傳依分數排序的清單，每項附一條說明用的路徑。"""
    g = add_customer(build(cfg, channel), cfg, bank, cid, f)
    me = f"customer:{cid}"
    score = SCORER(g, me)
    mine = {other["id"] for e, other, d in neighbors(g, me) if e["rel"] in ("holds", "registered")}
    cands = [n for n in g["nodes"].values() if n["id"] not in mine and (n["type"] == "card" or (n["type"] == "campaign" and n["attrs"].get("live")))]
    top = max([score[n["id"]] for n in cands] or [0]) or 1
    out = []
    for n in sorted(cands, key=lambda n: -score[n["id"]]):
        p = best_path(g, me, n["id"])
        if score[n["id"]] > 0 and p:
            out.append({"id": n["id"], "type": n["type"], "key": n["key"], "name": n["name"], "score": round(score[n["id"]] / top, 2), "path": path_text(p)})
    return out


# ---------------------------------------------------------------- 用圖回答關係型的問題
CUE_CAMP = re.compile(r"活動|加碼|優惠")
CUE_WHICH = re.compile(r"哪[一]?張|哪些卡|什麼卡|適用.{0,6}卡|可以用.{0,4}卡")
CUE_DIFF = re.compile(r"差在哪|差別|差異|不同|比較|哪[一個張]+.{0,2}好|vs", re.I)
CUE_REL = re.compile(r"有關|相關|關聯|還有(什麼|哪些)")
CUE_RATE = re.compile(r"回饋|加碼|多少|幾趴|幾%")


def _entities(cfg, g, text, channel):
    """問題裡點名了哪些活動、卡、等級。卡與活動用它們的說明筆記（名稱與別名）來認。
    先認活動、再認卡、最後認等級，認到的名稱就從句子拿掉：免得「幣倍卡精選通路加碼」被當成又提到幣倍卡、「大戶卡」被當成等級「大戶」。"""
    notes = cfg["notes"]
    by_note = {}
    for n in g["nodes"].values():
        if n["type"] in ("card", "campaign") and n["attrs"].get("note") and (n["type"] == "card" or n["attrs"].get("live")):
            by_note.setdefault(n["attrs"]["note"], []).append(n)
    low = text.lower().replace(" ", "")

    def take(kind, node_type):
        nonlocal low
        found = []
        for nid in knowledge.mentions(cfg, low, channel):
            if notes[nid].get("type") != kind:
                continue
            found += [n for n in by_note.get(nid, []) if n["type"] == node_type]
            for name in sorted([notes[nid]["title"]] + list(notes[nid].get("aliases", [])), key=len, reverse=True):
                low = low.replace(name.lower().replace(" ", ""), "　")
        return found

    camps = take("活動", "campaign")
    cards = take("信用卡", "card")
    tiers = []
    for t in sorted((n for n in g["nodes"].values() if n["type"] == "tier"), key=lambda n: -len(n["name"])):
        if t["name"].lower() in low:
            tiers.append(t)
            low = low.replace(t["name"].lower(), "　")
    return cards, camps, tiers


def _result(cfg, note_id, heading, lines, path, extra=None):
    """包成和知識庫搜尋一樣的格式，後面的引用來源、模型改寫、評測都照舊。"""
    n = cfg["notes"][note_id]
    title = extra or n["title"]
    answer = "\n".join(lines)
    return {"found": True, "via": "graph", "vscore": None, "nearest": None, "path": path,
            "top": {"id": n["id"], "title": title, "heading": heading, "answer": answer, "source": n.get("source", ""),
                    "checked": n.get("checked", ""), "level": n.get("source_level", ""), "score": 0},
            "also": [], "passages": [{"id": n["id"], "title": title, "heading": heading, "text": answer}]}


def _camp_line(k):
    a = k["attrs"]
    return f"・{k['name']}：最高 {_pct(a['rate'])}，{_md(a['start'])} 到 {_md(a['end'])}" + (f"。要先完成：{a['task']}" if a.get("task") else "")


def answer(cfg, text, channel="cust", skills=()):
    """問題在問「關係」而且圖上有答案時，沿著關係回答。回傳：
    - 和 knowledge.search 相同格式的結果（via="graph"，多一個 path 說明走過哪些關係），或
    - {"redirect": 筆記 id, "path": …}：圖上找到該看哪一篇，內容仍由知識庫那一篇來答
      （heading／focus：指定小節與要留下的行；search：在那篇裡用問題挑段落；fallback：一般檢索找不到時才用），或
    - None：不是關係型的問題，或圖上沒有這條關係（不代表「沒有」，交回一般檢索）。
    """
    g = build(cfg, channel)
    cards, camps, tiers = _entities(cfg, g, text, channel)
    notes = cfg["notes"]
    has_note = lambda n: n["attrs"].get("note") in notes and "note:" + n["attrs"]["note"] in g["nodes"]  # noqa: E731

    # 1 兩張卡差在哪：把兩個節點的屬性並排
    if len(cards) >= 2 and CUE_DIFF.search(text) and all(has_note(c) for c in cards[:2]):
        a, b = cards[0], cards[1]
        A, B = a["attrs"], b["attrs"]
        fee = lambda x: (expr.fmt_nt(x["fee"]) + (f"（{x['fee_note']}）" if x.get("fee_note") else "")) if x["fee"] else (x.get("fee_note") or "免年費")  # noqa: E731
        bonus = lambda c: ("有（" + "、".join(o["name"] for e, o, d in neighbors(g, c["id"]) if e["rel"] == "bonus") + "；條件與上限見該卡的回饋說明）") if any(e["rel"] == "bonus" for e, o, d in neighbors(g, c["id"])) else "無"  # noqa: E731
        acts = lambda c: "、".join(f"{o['name']}（{e['label']}）" for e, o, d in neighbors(g, c["id"]) if e["rel"] == "applies" and o["attrs"].get("live")) or "目前沒有登記"  # noqa: E731
        lines = [f"**{a['name']}** 和 **{b['name']}** 的差別：",
                 f"・回饋方式：{A['reward']}／{B['reward']}",
                 f"・國內一般消費：{_pct(A['domestic'])}／{_pct(B['domestic'])}",
                 f"・國外一般消費：{_pct(A['overseas'])}／{_pct(B['overseas'])}",
                 f"・年費：{fee(A)}／{fee(B)}"]
        if A["lounge"] or B["lounge"]:
            lines.append("・機場貴賓室：" + "／".join(f"一年 {x['lounge']} 次" if x["lounge"] else "無" for x in (A, B)))
        if bonus(a) != "無" or bonus(b) != "無":
            lines.append(f"・帳戶等級加碼：{bonus(a)}／{bonus(b)}")
        lines.append(f"・進行中的活動：{acts(a)}／{acts(b)}")
        checked = min(notes[A["note"]].get("checked", ""), notes[B["note"]].get("checked", ""))
        r = _result(cfg, A["note"], "商品比較", lines, f"{a['name']} ↔ {b['name']}（比對兩張卡的商品資料與關係）", extra=f"{a['attrs']['full']}、{b['attrs']['full']}")
        r["top"]["checked"], r["ambiguous"] = checked, True  # 同時在講兩張卡：下一句的「那…呢」不知道指哪一張，不承接
        return r

    # 2 某個等級刷某張卡：等級 —加碼→ 卡。加碼的條件寫在卡片筆記的〈回饋〉，所以圖只負責指到那一段、挑出那個等級的幾行
    if tiers and len(cards) == 1 and CUE_RATE.search(text) and has_note(cards[0]):
        c, t = cards[0], tiers[0]
        if any(e["rel"] == "bonus" for e, o, d in neighbors(g, c["id"])):
            others = [n["name"] for n in g["nodes"].values() if n["type"] == "tier" and n["name"] != t["name"]]
            linked = any(e["rel"] == "bonus" and o["id"] == t["id"] for e, o, d in neighbors(g, c["id"]))
            return {"redirect": c["attrs"]["note"], "heading": "回饋", "focus": (t["name"], [o for o in others if t["name"] not in o]),
                    "path": f"{t['name']} —{'等級加碼' if linked else '沒有登記加碼'}→ {c['name']} —說明在→ 《{notes[c['attrs']['note']]['title']}》〈回饋〉"}

    # 3 某個活動適用哪張卡：活動 ←適用— 卡
    if camps and not cards and CUE_WHICH.search(text) and has_note(camps[0]):
        k = camps[0]
        who = [o for e, o, d in neighbors(g, k["id"]) if e["rel"] == "applies"]
        if who:
            lines = [f"**{k['name']}** 適用 **{'、'.join(o['attrs'].get('full', o['name']) for o in who)}**。", _camp_line(k)]
            return _result(cfg, k["attrs"]["note"], "適用卡片", lines, " ／ ".join(f"{o['name']} —適用活動→ {k['name']}" for o in who))

    # 4 某張卡有什麼活動：卡 —適用→ 活動 —說明在→ 筆記
    if len(cards) == 1 and not camps and not tiers and CUE_CAMP.search(text) and not CUE_REL.search(text):
        c = cards[0]
        acts = [o for e, o, d in neighbors(g, c["id"]) if e["rel"] == "applies" and o["attrs"].get("live")]
        own = [k for k in acts if has_note(k) and k["attrs"]["note"] != c["attrs"].get("note")]
        if own:  # 活動有自己的說明筆記 → 圖負責指到那一篇，再由檢索在那篇裡挑最對得上問題的段落
            k = own[0]
            return {"redirect": k["attrs"]["note"], "search": CUE_CAMP.sub("", re.sub(r"有(什麼|哪些|沒有)?|嗎", "", text)),
                    "path": f"{c['name']} —適用活動→ {k['name']} —說明在→ 《{notes[k['attrs']['note']]['title']}》"}
        if acts and has_note(c):  # 活動寫在卡片自己的筆記裡 → 一般檢索找不到時才用圖指回那一篇
            return {"redirect": c["attrs"]["note"], "fallback": True, "path": f"{c['name']} —適用活動→ {acts[0]['name']} —說明在→ 《{notes[c['attrs']['note']]['title']}》"}

    # 5 跟某個東西有關的還有什麼：列出鄰居
    ents = cards + camps
    if len(ents) == 1 and CUE_REL.search(text) and has_note(ents[0]):
        x = ents[0]
        groups = {}
        for e, o, d in neighbors(g, x["id"]) + neighbors(g, "note:" + x["attrs"]["note"]):
            if o["id"] in (x["id"], "note:" + x["attrs"]["note"]) or o["type"] in ("offer", "customer") or (o["type"] == "campaign" and not o["attrs"].get("live")):
                continue
            kind = {"campaign": "活動", "card": "信用卡", "tier": "帳戶等級", "note": "相關說明", "region": "", "category": ""}.get(o["type"], "")
            if kind == "相關說明" and any(o["name"].startswith(x.split("（")[0]) for x in groups.get("活動", [])):
                continue  # 活動已經列了，它的說明筆記不用再列一次
            if kind and not any(v.split("（")[0] == o["name"] for v in groups.setdefault(kind, [])):
                groups[kind].append(o["name"] + (f"（{e['label']}）" if e["label"] and o["type"] != "note" else ""))
        if groups:
            lines = [f"和 **{x['name']}** 有關的："] + [f"・{k}：{'、'.join(v)}" for k, v in groups.items()] + ["想知道哪一項，直接問我就可以。"]
            return _result(cfg, x["attrs"]["note"], "相關內容", lines, f"{x['name']} 的直接關係（{sum(len(v) for v in groups.values())} 項）")
    return None


# ---------------------------------------------------------------- 給管理介面
def view(cfg, bank=None, cid=None):
    """關聯圖頁用的資料：節點、關係、各類型數量、沒有任何關係的節點、（選了客戶時）圖上最接近的商品與活動。"""
    g = build(cfg, "staff")
    aff = []
    if bank is not None and cid:
        add_customer(g, cfg, bank, cid)
        aff = affinity(cfg, bank, cid)
    linked = {e["s"] for e in g["edges"]} | {e["t"] for e in g["edges"]}
    notes = cfg.get("notes", {})
    auto = lambda n: n["type"] == "note" and n["id"][5:].startswith("web-") and knowledge.AUTO in notes.get(n["id"][5:], {}).get("tags", [])  # noqa: E731
    hidden = [n for n in g["nodes"].values() if auto(n) and n["id"] not in linked]  # 官網全文擷取的筆記多半沒有關聯，畫出來只是一堆孤點
    nodes = sorted((n for n in g["nodes"].values() if n not in hidden), key=lambda n: ([t for t, _ in TYPES].index(n["type"]), n["name"]))
    return {"nodes": nodes, "edges": [dict(e, name=RELS[e["rel"]][0], onto=RELS[e["rel"]][1]) for e in g["edges"]],
            "types": [{"id": t, "name": name, "count": sum(1 for n in nodes if n["type"] == t)} for t, name in TYPES],
            "orphans": [n["name"] for n in nodes if n["id"] not in linked and n["type"] in ("note", "campaign", "card")],
            "affinity": aff, "scorer": SCORER_NAME, "hidden_auto": len(hidden)}
