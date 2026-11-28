"""資料連接器。

工具不直接讀資料表，一律透過連接器。PoC 只有 MockBank（示意資料）。
之後接行內系統時，實作同樣的方法（或包成 MCP Server）即可，工具與情境都不用改。
"""


from . import expr, population


class MockBank:
    """模擬的核心系統：發卡、帳務、活動登錄、客戶 360。資料全部是示意的。"""

    name = "mock"

    def __init__(self, cfg):
        self.cfg = cfg
        expr.CARD_NAMES.update({p["id"]: p.get("short") or p["name"] for p in cfg.get("products", {}).values()})

    def customer(self, cid):
        c = self.cfg.get("mock_customers", {}).get(cid)
        sid = None if c else population.norm(cid)
        if sid:  # 模擬母體：由客戶編號當場產生，不存明細
            c = population.build(sid, self.cfg["settings"]["business"])
        if not c:
            raise KeyError(f"找不到客戶 {cid}")
        return c

    def customers(self):
        return list(self.cfg.get("mock_customers", {}).values())

    def cards(self, cid):
        out = []
        for k in self.customer(cid)["cards"]:
            p = self.cfg["products"].get(k["id"], {})
            out.append({"id": k["id"], "name": p.get("name", k["id"]), "limit": k["limit"], "used": k["used"], "avail": k["limit"] - k["used"]})
        return out

    def statement(self, cid):
        return dict(self.customer(cid)["bill"])

    def transactions(self, cid, since=None, month=None):
        tx = self.customer(cid)["tx"]
        if month:
            tx = [t for t in tx if t["date"].startswith(month)]
        if since:
            tx = [t for t in tx if t["date"] >= since]
        return tx

    def registered(self, cid):
        return list(self.customer(cid).get("registered", []))

    def profile(self, cid):
        c = self.customer(cid)
        return {k: c.get(k) for k in ("id", "name", "age", "tone", "consent", "rm", "years", "salary", "fx_account", "channel_pref", "interests", "assets", "tier",
                                           "gender", "county", "job", "band", "loans", "pay_type", "monthly", "ebill", "active")}

    def rewards(self, cid):
        return dict(self.customer(cid)["reward"])

    def points(self, cid):
        return dict(self.customer(cid)["points"])

    def fee_progress(self, cid):
        return dict(self.customer(cid)["fee_progress"])

    def benefits(self, cid):
        return dict(self.customer(cid)["benefits"])
