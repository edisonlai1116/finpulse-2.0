"""合約測試：任何一個連接器實作（模擬資料、HTTP 版、行內自己寫的）是否符合介面規格。

IT 接好真系統後跑 `python tools/connector_check.py https://核心系統閘道 --cids 測試客戶代號`，全部通過，平台就能直接用。
檢查四類：
- 欄位與型別：每個查詢的回應都符合規格（必填、型別、列舉值、日期格式）。
- 前後一致：帳單與交易的卡片是客戶持有的卡、到期點數不超過餘額、依月份篩選真的只回那個月…（錯了 Agent 會講錯話）。
- 錯誤處理：查不到的客戶回 404（不是 200 空資料、也不是 500）。
- 速度：每個查詢連打幾次，P95 要在時間預算內。
寫入（暫停／恢復卡片、電子帳單）只在指定 `write_cid` 時測，而且會恢復原狀；同一個 Idempotency-Key 重送只能辦一次。
"""
import re
import time
import uuid

from . import connectors

UNKNOWN_CID = "ZZ-NO-SUCH-CUSTOMER-0000"


def _row(op, check, ok, detail="", ms=None):
    o = connectors.OP.get(op) or {}
    return {"op": op, "system": connectors.SYSTEMS.get(o.get("system"), {}).get("name", ""), "title": o.get("title", op), "check": check,
            "ok": bool(ok), "detail": detail, "ms": ms}


def _consistency(op, val, held, q=None):
    """回傳問題清單。held：這位客戶持有的卡片代號。"""
    probs = []
    if op == "cards":
        ids = [k["id"] for k in val]
        if len(ids) != len(set(ids)):
            probs.append("同一張卡出現兩次")
        probs += [f"{k['id']} 額度或已用額度是負的" for k in val if k["limit"] < 0 or k["used"] < 0]
    elif op == "statement":
        if val["amount"] and val["card"] not in held:
            probs.append(f"帳單卡片 {val['card']} 不在客戶持有的卡裡")
        if val["min"] > val["amount"] + 0.001:
            probs.append("最低應繳大於應繳總額")
    elif op == "transactions":
        bad = [t for t in val if t["card"] not in held]
        if bad:
            probs.append(f"{len(bad)} 筆交易的卡片不在客戶持有的卡裡（例如 {bad[0]['card']}）")
        if q and q.get("month"):
            off = [t for t in val if not t["date"].startswith(q["month"])]
            if off:
                probs.append(f"指定 month={q['month']} 卻回了 {off[0]['date']} 的交易")
        if q and q.get("since"):
            off = [t for t in val if t["date"] < q["since"]]
            if off:
                probs.append(f"指定 since={q['since']} 卻回了 {off[0]['date']} 的交易")
    elif op == "benefits":
        r, fp = val["remaining"], val["fee_progress"]
        if any(v < 0 for v in r.values()):
            probs.append("權益剩餘次數是負的")
        if fp["done"] < 0 or fp["need"] < 0 or any(b["times"] < 0 or b["amount"] < 0 for b in fp.get("by_card") or []):
            probs.append("年費減免進度是負的")
        if any(not re.match(r"^\d{4}-\d{2}$", b["fee_month"]) for b in fp.get("by_card") or []):
            probs.append("年費減免的收年費月份應為 YYYY-MM")
    elif op == "campaigns":
        if len(val["registered"]) != len(set(val["registered"])):
            probs.append("同一個活動登錄了兩次")
        if val["reward"]["month"] < 0 or val["reward"]["cap"] < 0:
            probs.append("加碼回饋是負的")
    elif op == "points":
        if val["expiring"] > val["balance"]:
            probs.append("即將到期點數大於餘額")
    return probs


def run(bank, cids, month=None, since=None, repeat=5, write_cid=None):
    """對一個連接器跑合約測試。bank 要有 spec_read(op, cid, **q)；測寫入時要有 write(op, cid, card, key)。"""
    rows = []
    reads = [o for o in connectors.OPS if o["kind"] == "read"]
    for cid in cids:
        held = []
        for o in reads:
            q = {"month": month, "since": since} if o["id"] == "transactions" else {}
            q = {k: v for k, v in q.items() if v}
            t0 = time.perf_counter()
            try:
                val = bank.spec_read(o["id"], cid, **q)
                ms = round((time.perf_counter() - t0) * 1000, 1)
            except connectors.NotFound:
                rows.append(_row(o["id"], f"{cid}：查得到", False, "回 404：測試客戶在這個系統查不到"))
                continue
            except Exception as e:  # noqa: BLE001 — 合約測試要把任何錯誤都列出來
                rows.append(_row(o["id"], f"{cid}：欄位與型別", False, f"{type(e).__name__}：{str(e)[:120]}"))
                continue
            probs = connectors.validate(o["returns"], val)
            rows.append(_row(o["id"], f"{cid}：欄位與型別", not probs, "；".join(probs[:3]) or "符合規格", ms))
            if probs:
                continue
            if o["id"] == "cards":
                held = [k["id"] for k in val]
            if o["id"] != "profile":
                c = _consistency(o["id"], val, held, q)
                rows.append(_row(o["id"], f"{cid}：前後一致", not c, "；".join(c[:3]) or "一致", None))
            if o["id"] == "profile" and val.get("id") not in (None, cid):
                rows.append(_row("profile", f"{cid}：前後一致", False, f"回的是 {val.get('id')}，不是要查的 {cid}"))
    # 錯誤處理：查不到的客戶要回 404
    for o in reads:
        try:
            bank.spec_read(o["id"], UNKNOWN_CID)
            rows.append(_row(o["id"], "查無此客戶回 404", False, "沒有回 404（回了資料）：Agent 會把空資料當成「沒有」來回答"))
        except connectors.NotFound:
            rows.append(_row(o["id"], "查無此客戶回 404", True, "404"))
        except Exception as e:  # noqa: BLE001
            rows.append(_row(o["id"], "查無此客戶回 404", False, f"回了 {type(e).__name__}：{str(e)[:80]}"))
    # 速度
    if cids and repeat:
        for o in reads:
            lat = []
            for _ in range(repeat):
                t0 = time.perf_counter()
                try:
                    bank.spec_read(o["id"], cids[0])
                except Exception:  # noqa: BLE001
                    lat = []
                    break
                lat.append((time.perf_counter() - t0) * 1000)
                if hasattr(bank, "_cache"):
                    bank._cache.clear()  # HTTP 版同一個物件會快取：清掉才是真的再打一次
            if lat:
                lat.sort()
                p95 = lat[min(len(lat) - 1, int(len(lat) * 0.95))]
                rows.append(_row(o["id"], f"速度（{repeat} 次 P95）", p95 <= o["budget_ms"], f"{p95:.0f} ms／預算 {o['budget_ms']} ms", round(p95, 1)))
    if write_cid:
        rows += _writes(bank, write_cid)
    ok = sum(1 for r in rows if r["ok"])
    return {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "connector": getattr(bank, "name", type(bank).__name__), "cids": list(cids),
            "rows": rows, "passed": ok, "total": len(rows), "ok": ok == len(rows)}


def _writes(bank, cid):
    rows = []
    if not hasattr(bank, "write"):
        return [_row("freeze", "寫入", False, "這個連接器沒有 write()")]
    clear = lambda: bank._cache.clear() if hasattr(bank, "_cache") else None
    cards = bank.spec_read("cards", cid)
    card = next((k["id"] for k in cards if k.get("status") != "暫停"), None)
    if not card:
        return [_row("freeze", "寫入", False, "測試客戶沒有可以暫停的卡")]
    key = "contract-" + uuid.uuid4().hex
    try:
        r1 = bank.write("freeze", cid, card, key)
        clear()
        st = next(k["status"] for k in bank.spec_read("cards", cid) if k["id"] == card)
        rows.append(_row("freeze", "暫停後狀態變成「暫停」", st == "暫停", f"{card}：{st}"))
        r2 = bank.write("freeze", cid, card, key)  # 同一個鍵重送：回第一次的結果，不能回「已經暫停」的錯
        rows.append(_row("freeze", "同一個 Idempotency-Key 重送只辦一次", r2 == r1, "回第一次的結果" if r2 == r1 else f"第二次回 {str(r2)[:60]}"))
    except connectors.ConnectorError as e:
        rows.append(_row("freeze", "暫停卡片", False, str(e)[:100]))
    try:
        bank.write("unfreeze", cid, card, "contract-" + uuid.uuid4().hex)
        clear()
        st = next(k["status"] for k in bank.spec_read("cards", cid) if k["id"] == card)
        rows.append(_row("unfreeze", "恢復後回到「正常」（測試完恢復原狀）", st == "正常", f"{card}：{st}"))
    except connectors.ConnectorError as e:
        rows.append(_row("unfreeze", "恢復卡片", False, str(e)[:100]))
    try:
        bank.write("freeze", cid, card, "contract-" + uuid.uuid4().hex)
        try:
            bank.write("freeze", cid, card, "contract-" + uuid.uuid4().hex)
            rows.append(_row("freeze", "已經暫停再暫停回 409", False, "沒有回 409"))
        except connectors.NotFound:
            rows.append(_row("freeze", "已經暫停再暫停回 409", False, "回了 404"))
        except connectors.Unavailable as e:
            rows.append(_row("freeze", "已經暫停再暫停回 409", False, str(e)[:80]))
        except connectors.ConnectorError:
            rows.append(_row("freeze", "已經暫停再暫停回 409", True, "409"))
        bank.write("unfreeze", cid, card, "contract-" + uuid.uuid4().hex)
    except connectors.ConnectorError as e:
        rows.append(_row("freeze", "已經暫停再暫停回 409", False, str(e)[:80]))
    return rows


class SpecMock(connectors.MockBank):
    """讓模擬資料也能被合約測試（平台內建按鈕用）：直接用 spec_read，寫入不測。"""
    name = "模擬資料"
