"""個人化：客戶特徵、Persona、交叉銷售推薦（Next Best Offer）。

規則、Persona、文案都是設定。這裡只負責：算出客戶特徵 → 逐條規則判斷 →
套用排除型護欄 → 依優先序排序。每個推薦都帶著「為什麼推」，被排除的也說明原因。
"""
from . import expr, funnel


class Features(dict):
    """客戶特徵；某個行內系統查不到時，由它算出的特徵讀到就丟 Unavailable（規則用到才算「這條先不推」，沒用到的照常）。"""

    def __init__(self, data, down=None):
        super().__init__(data)
        self.down = dict(down or {})  # 特徵 -> Unavailable

    def __getitem__(self, k):
        if k in self.down:
            raise self.down[k]
        return dict.__getitem__(self, k)

    def get(self, k, default=None):
        if k in self.down:
            raise self.down[k]
        return dict.get(self, k, default)

    def systems(self):
        """查不到的系統代號（不重複，依出現順序）。"""
        out = []
        for e in self.down.values():
            if e.system not in out:
                out.append(e.system)
        return out


# 由帳務系統（交易明細、帳單）算出的特徵；帳務查不到時這幾個是「不知道」，不是 0
BILLING_FEATURES = ("by", "total", "share", "last_jp", "travel_soon", "big_txn", "bill_amt", "overseas_spend")


def features(cfg, bank, cid):
    """客戶主檔、發卡系統查不到就整個不算（不知道行銷同意與已持有哪些卡，不能推）；
    帳務、權益查不到時，那幾個特徵標成查不到，用到它們的規則與 Persona 跳過。"""
    from .connectors import Unavailable
    c = bank.customer(cid)
    biz = cfg["settings"]["business"]
    down = {}
    f = {"name": c["name"], "tone": c.get("tone", "簡潔"), "consent": bool(c.get("consent")),
         "aum": sum(c["assets"].values()), "rm": c.get("rm") or "", "has_rm": bool(c.get("rm")),
         "fx_account": bool(c.get("fx_account")), "salary": bool(c.get("salary")), "years": c.get("years", 0), "tier": c.get("tier", "大大")}
    cards = bank.cards(cid)
    f.update({"has": {k["id"]: True for k in cards}, "cards": [k["id"] for k in cards]})
    try:
        recent = bank.transactions(cid, since=biz["recent_since"])
        total = sum(t["amount"] for t in recent) or 1
        by = {}
        for t in recent:
            by[t["category"]] = by.get(t["category"], 0) + t["amount"]
        f.update({"by": by, "total": total, "share": {k: v / total for k, v in by.items()},
                  "last_jp": sum(t["amount"] for t in c["tx"] if t.get("region") == "JP"),
                  "travel_soon": any(t["category"] == "旅遊" and t["date"].startswith(biz["this_month"]) for t in recent),
                  "big_txn": max([t["amount"] for t in recent] or [0]), "bill_amt": c["bill"]["amount"],
                  "overseas_spend": sum(t["amount"] for t in c["tx"] if t.get("region"))})
    except Unavailable as e:
        down.update({k: e for k in BILLING_FEATURES})
    try:
        f["benefits"] = dict(c.get("benefits") or {})  # 權益系統：今年各項權益剩幾次（機場接送、貴賓室）
    except Unavailable as e:
        down["benefits"] = e
    f = Features(f, down)
    env = {"f": f, "p": biz["params"]}
    personas = sorted(cfg.get("personas", {}).values(), key=lambda p: p.get("order", 99))
    f["segment"] = ""
    f["personas"] = []
    for p in personas:
        if not p.get("enabled", True):
            continue
        try:
            hit = expr.evaluate(p["when"], env)
        except Unavailable:  # 要用到查不到的資料：這個 Persona 先不判斷
            continue
        if hit:
            if p.get("kind") == "segment":
                if not f["segment"]:
                    f["segment"] = p["name"]
                    env["f"] = f
            else:
                f["personas"].append(p["name"])
    return f


def banned_words(cfg):
    words = []
    for g in cfg.get("guardrails", {}).values():
        if g.get("type") == "output_banned" and g.get("enabled"):
            words += g.get("words", [])
    return words


def wealth_vars(cfg):
    """推薦文案可用的 DAWHO 等級規則數字（settings/wealth）：{fx_min}＝最低一級的換匯任務單筆金額、{fx_min_plus}＝最高一級的。
    文案引用這裡，PM 改等級規則後推薦跟著變，不會助理說 NT$3,000、首頁推薦還寫 NT$5,000。"""
    lv = [l for l in (((cfg.get("settings") or {}).get("wealth") or {}).get("levels") or []) if isinstance(l, dict) and isinstance(l.get("fx_min"), (int, float)) and not isinstance(l.get("fx_min"), bool)]
    return {"fx_min": lv[0]["fx_min"] if lv else None, "fx_min_plus": lv[-1]["fx_min"] if lv else None}


def copy_issues(cfg, offer):
    bad = []
    for text in offer.get("copy", {}).values():
        for w in banned_words(cfg):
            if w in text and w not in bad:
                bad.append(w)
    return bad


def _funcs(cfg, bank, cid, today):
    held = {k["id"] for k in bank.cards(cid) if not k.get("frozen")}  # 暫停交易中的卡不推它的活動（客戶現在刷不過）
    reg_ = []

    def unreg_campaign(region=None, date=None):
        d = date or today
        if not reg_:  # 活動登錄系統：規則用到才查（查不到就丟 Unavailable，這條規則先不推）
            reg_.append(bank.registered(cid))
        reg = reg_[0]
        for k in cfg["campaigns"].values():
            if (k["status"] == "已發布" and k.get("region") and k.get("need_register") and k["card"] in held
                    and k["id"] not in reg and k["start"] <= d <= k["end"] and (not region or k["region"] in (region, "OV"))):
                return dict(k, end_md=expr.fmt_md(k["end"]))
        return None

    def campaign_live(kid):
        k = cfg["campaigns"].get(kid)
        return bool(k and k["status"] == "已發布" and k["end"] >= today)

    def product_live(pid):
        p = cfg["products"].get(pid)
        return bool(p and p["status"] == "已發布")

    def campaign_end(kid):
        k = cfg["campaigns"].get(kid)
        return expr.fmt_md(k["end"]) if k else ""

    scores = {}

    def affinity(key):
        """這位客戶在關聯圖上和某張卡（或活動）的接近程度，0 到 1。規則用到才算；之後換成 GNN 分數，規則不用改。"""
        if not scores:
            from . import graph
            scores.update({a["key"]: a["score"] for a in graph.affinity(cfg, bank, cid)} or {"": 0})
        return scores.get(key, 0)

    return {"unreg_campaign": unreg_campaign, "campaign_live": campaign_live, "product_live": product_live, "campaign_end": campaign_end, "affinity": affinity}


RULE_FUNCS = ("unreg_campaign", "campaign_live", "product_live", "campaign_end", "affinity")


def recommend(cfg, bank, cid, x=None, shown=()):
    """回傳 {list, excluded, features, down, missing}。down＝因為查不到而有規則被跳過的系統；missing＝這次查不到的系統（不一定有規則用到）。"""
    from .connectors import Unavailable
    x = dict(x or {})
    x.setdefault("skills", [])
    today = cfg["settings"]["business"]["today"]
    f = features(cfg, bank, cid)
    funcs = _funcs(cfg, bank, cid, today)
    guards = [g for g in cfg.get("guardrails", {}).values() if g.get("enabled")]
    out, excluded, down = [], [], []
    for r in sorted(cfg.get("rules", {}).values(), key=lambda r: -r.get("priority", 0)):
        offer = cfg["offers"].get(r["offer"])
        if not offer:
            continue
        if not r.get("enabled", True):
            excluded.append({"rule": r["name"], "offer": offer["name"], "reason": "規則已停用", "silent": True})
            continue
        try:
            item = _one(cfg, r, offer, f, x, funcs, guards, shown)
        except Unavailable as e:  # 這條規則（或它的排除條件）要用到查不到的資料：先不推，不用半套資料判斷
            from .connectors import SYSTEMS
            if e.system not in down:
                down.append(e.system)
            excluded.append({"rule": r["name"], "offer": offer["name"], "reason": f"需要的{SYSTEMS.get(e.system, {}).get('name', '行內系統')}資料查不到，這條先不推",
                             "system": e.system, "type": offer.get("type", "")})
            continue
        if item is None:
            continue
        if "reason" in item:
            excluded.append(item)
            continue
        out.append(item)
    out.sort(key=lambda i: -i["score"])
    return {"list": out, "excluded": excluded, "features": f, "down": down, "missing": f.systems()}


def _one(cfg, r, offer, f, x, funcs, guards, shown):
    """一條規則：沒命中回 None；被護欄排除回 {rule, offer, reason}；推得出來回推薦項目。"""
    env = {"f": f, "x": x, "p": cfg["settings"]["business"]["params"]}
    for k, src in (r.get("let") or {}).items():
        env[k] = expr.evaluate(src, env, funcs)
    if not expr.evaluate(r["when"], env, funcs):
        return None
    genv = dict(env, rule=r, offer=offer)
    reason = None
    for g in guards:
        if g["type"] == "reco_exclude" and expr.evaluate(g["when"], genv, funcs):
            reason = f"{g['id']} {g['name']}"
        elif g["type"] == "copy_approved" and (offer.get("status") != "已核准" or copy_issues(cfg, offer)):
            reason = f"{g['id']} 文案" + ("尚未核准" if offer.get("status") != "已核准" else "含禁用詞")
        elif g["type"] == "freq_cap" and offer["id"] in shown:
            reason = f"{g['id']} 本段對話已出現過"
        if reason:
            break
    if reason:
        return {"rule": r["name"], "offer": offer["name"], "reason": reason}
    vars_ = dict(wealth_vars(cfg), name=f["name"], rm=f["rm"])
    for k, src in (r.get("vars") or {}).items():
        vars_[k] = expr.evaluate(src, env, funcs)
    tpl = offer["copy"].get(f["tone"]) or next(iter(offer["copy"].values()))
    return {
        "rule_id": r["id"], "rule": r["name"], "offer_id": offer["id"], "offer": offer["name"], "type": offer["type"], "goal": funnel.goal(offer),
        "cta": offer["cta"], "text": expr.render(tpl, vars_), "why": expr.render(r.get("why", ""), dict(env, **vars_), funcs),
        "contexts": r.get("contexts", []),
        "score": r.get("priority", 0) + (100 if set(x["skills"]) & set(r.get("contexts", [])) else 0),
    }

