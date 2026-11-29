"""個人化：客戶特徵、Persona、交叉銷售推薦（Next Best Offer）。

規則、Persona、文案都是設定。這裡只負責：算出客戶特徵 → 逐條規則判斷 →
套用排除型護欄 → 依優先序排序。每個推薦都帶著「為什麼推」，被排除的也說明原因。
"""
from . import expr


def features(cfg, bank, cid):
    c = bank.customer(cid)
    biz = cfg["settings"]["business"]
    recent = bank.transactions(cid, since=biz["recent_since"])
    total = sum(t["amount"] for t in recent) or 1
    by = {}
    for t in recent:
        by[t["category"]] = by.get(t["category"], 0) + t["amount"]
    cards = bank.cards(cid)
    f = {
        "name": c["name"], "tone": c.get("tone", "簡潔"), "consent": bool(c.get("consent")),
        "aum": sum(c["assets"].values()), "by": by, "total": total,
        "share": {k: v / total for k, v in by.items()},
        "last_jp": sum(t["amount"] for t in c["tx"] if t.get("region") == "JP"),
        "travel_soon": any(t["category"] == "旅遊" and t["date"].startswith(biz["this_month"]) for t in recent),
        "has": {k["id"]: True for k in cards}, "cards": [k["id"] for k in cards],
        "big_txn": max([t["amount"] for t in recent] or [0]),
        "bill_amt": c["bill"]["amount"], "rm": c.get("rm") or "", "has_rm": bool(c.get("rm")),
        "fx_account": bool(c.get("fx_account")), "salary": bool(c.get("salary")), "years": c.get("years", 0),
        "overseas_spend": sum(t["amount"] for t in c["tx"] if t.get("region")),
        "tier": c.get("tier", "大大"),
        "benefits": dict(c.get("benefits") or {}),  # 權益系統：今年各項權益剩幾次（機場接送、貴賓室）
    }
    env = {"f": f, "p": biz["params"]}
    personas = sorted(cfg.get("personas", {}).values(), key=lambda p: p.get("order", 99))
    f["segment"] = ""
    f["personas"] = []
    for p in personas:
        if not p.get("enabled", True):
            continue
        if expr.evaluate(p["when"], env):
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


def copy_issues(cfg, offer):
    bad = []
    for text in offer.get("copy", {}).values():
        for w in banned_words(cfg):
            if w in text and w not in bad:
                bad.append(w)
    return bad


def _funcs(cfg, bank, cid, today):
    reg = bank.registered(cid)
    held = {k["id"] for k in bank.cards(cid)}

    def unreg_campaign(region=None, date=None):
        d = date or today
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
    x = dict(x or {})
    x.setdefault("skills", [])
    today = cfg["settings"]["business"]["today"]
    f = features(cfg, bank, cid)
    funcs = _funcs(cfg, bank, cid, today)
    guards = [g for g in cfg.get("guardrails", {}).values() if g.get("enabled")]
    out, excluded = [], []
    for r in sorted(cfg.get("rules", {}).values(), key=lambda r: -r.get("priority", 0)):
        offer = cfg["offers"].get(r["offer"])
        if not offer:
            continue
        if not r.get("enabled", True):
            excluded.append({"rule": r["name"], "offer": offer["name"], "reason": "規則已停用", "silent": True})
            continue
        env = {"f": f, "x": x, "p": cfg["settings"]["business"]["params"]}
        for k, src in (r.get("let") or {}).items():
            env[k] = expr.evaluate(src, env, funcs)
        if not expr.evaluate(r["when"], env, funcs):
            continue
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
            excluded.append({"rule": r["name"], "offer": offer["name"], "reason": reason})
            continue
        vars_ = {"name": f["name"], "rm": f["rm"]}
        for k, src in (r.get("vars") or {}).items():
            vars_[k] = expr.evaluate(src, env, funcs)
        tpl = offer["copy"].get(f["tone"]) or next(iter(offer["copy"].values()))
        out.append({
            "rule_id": r["id"], "rule": r["name"], "offer_id": offer["id"], "offer": offer["name"], "type": offer["type"],
            "cta": offer["cta"], "text": expr.render(tpl, vars_), "why": expr.render(r.get("why", ""), dict(env, **vars_), funcs),
            "contexts": r.get("contexts", []),
            "score": r.get("priority", 0) + (100 if set(x["skills"]) & set(r.get("contexts", [])) else 0),
        })
    out.sort(key=lambda i: -i["score"])
    return {"list": out, "excluded": excluded, "features": f}
