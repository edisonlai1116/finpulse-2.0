"""斷線影響範圍：每個行內系統單獨斷線時，代表性問題各會怎麼回答。

IT 會問「核心系統掛了一個，Agent 會整個不能用嗎？」。這裡逐一讓每個系統「斷線」，
用同一組代表性問題（＋App 首頁推薦）實際跑一次對話引擎，把每一格分成四種：

  照常        完全不需要這個系統
  照常・少一項  答得出來，只是少了一項輔助資料（例如申辦時查不到持卡，改說「如果已持有就不用再申辦」）
  部分查不到    同一則裡，用到它的那一段說查不到，其他段照常（例如個人回饋累積查不到、公開的回饋規則照講）
  改說查不到    整則照實說查不到、給轉專員（盜刷、遺失給 24 小時專線），不猜、不當成 0
  引擎出錯     對話引擎丟出錯誤、客戶看到系統錯誤（不該發生；單元測試要求每一格都不是）
注意：這裡檢查的是「會不會當掉、會不會照實說查不到」，不是每一句內容都對；內容由題庫與審查把關。

只用模擬資料、在設定的唯讀快照上跑、不寫對話紀錄；斷線只加在這一次演練自己的連接器上
（`connectors.MockBank(down=...)`），不會影響正在服務客戶的對話，也不會打到行內系統。
"""
import threading
import time

from . import connectors

# (客戶, 問題, 白話主題)：涵蓋每個系統至少兩題、加上完全不需要客戶資料的題目
QUESTIONS = [
    ("C001", "下週去東京，刷哪張卡最划算？", "出國刷哪張"),
    ("C001", "我的額度還有多少", "可用額度"),
    ("C002", "我這期帳單多少？", "本期帳單"),
    ("C002", "卡費扣款失敗怎麼辦", "卡費扣款失敗"),
    ("C001", "我的卡現在能刷嗎", "卡片能不能刷"),
    ("C003", "上個月刷了多少？", "上月消費"),
    ("C001", "這個月回饋多少", "本期回饋"),
    ("C001", "機場貴賓室還可以用幾次", "貴賓室次數"),
    ("C002", "點數快到期了嗎", "紅利點數"),
    ("C001", "這筆不是我刷的", "盜刷（急事）"),
    ("C001", "我的卡不見了", "卡片遺失（急事）"),
    ("C003", "推薦我一張卡", "推薦辦卡"),
    ("C002", "我要申請幣倍卡", "申辦入口"),
    ("C003", "幣倍卡年費多少", "年費（公開資訊）"),
    ("C001", "年費減免還差幾筆", "年費減免進度"),
    ("C001", "我的卡有機場停車嗎", "其他卡片權益"),
    ("C002", "我的卡有什麼權益", "持卡權益總覽"),
    ("C001", "大戶卡回饋多少", "回饋規則（公開資訊）"),
    ("C002", "我是什麼等級？", "DAWHO 等級（理財 Agent）"),
    ("C001", "去日本刷卡還是換日圓划算", "刷卡還是換匯"),
    ("C001", "今天天氣如何", "範圍外"),
]
HOME = "C001"  # App 首頁「為您推薦」用這位客戶

OK, PARTIAL, MIXED, DOWN, ERROR = "ok", "partial", "mixed", "down", "error"
LABEL = {OK: "照常", PARTIAL: "照常・少一項", MIXED: "部分查不到", DOWN: "改說查不到", ERROR: "引擎出錯"}

_LOCK = threading.Lock()
LAST = {}  # 最近一次結果（這個程序的記憶體；依設定版本判斷是否過期）


def _cell(store, cfg, cid, q, down):
    from . import runtime
    bank = connectors.MockBank(cfg, drill=False, down=down)
    try:
        r = runtime.turn(store, cid, q, cfg=cfg, log=False, review=False, rollout=False, bank=bank)
    except connectors.NotFound:
        return {"kind": DOWN, "text": "查無此客戶"}
    except Exception as e:  # noqa: BLE001 —— 這裡就是要抓「引擎出錯」，只回類別名稱給畫面上的工程備註，不回例外內容
        return {"kind": ERROR, "text": "對話引擎出錯（" + type(e).__name__ + "）"}
    text = runtime.reply_text(r).replace("\n", " ").strip()
    blocks = r["reply"].get("blocks") or []
    hit = [b for b in blocks if b.get("core_down")]
    rest = [b for b in blocks if not b.get("core_down") and b.get("kind") != "greet" and (b.get("text") or "").strip()]
    trace_down = [x["system"] for x in (r["trace"].get("core_down") or [])]
    if hit and rest:
        kind = MIXED
    elif hit or (not r["meta"]["ok"] and trace_down):
        kind = DOWN
    elif r["trace"].get("degraded"):  # 回答本身少了一項輔助資料（回覆有另外說明）
        kind = PARTIAL
    else:
        kind = OK
    out = {"kind": kind, "text": text[:90] + ("…" if len(text) > 90 else ""), "handoff": bool(r["meta"]["handoff"])}
    if (r["trace"].get("reco") or {}).get("down"):
        out["note"] = "下方推薦：要用到查不到資料的規則先跳過"
    return out


def _home(store, cfg, down):
    from . import reco
    bank = connectors.MockBank(cfg, drill=False, down=down)
    try:
        rec = reco.recommend(cfg, bank, HOME, {}, ())
    except connectors.Unavailable:
        return {"kind": DOWN, "text": "首頁先不放推薦（不知道行銷同意或已持有哪些卡，不用半套資料推）"}
    except Exception as e:  # noqa: BLE001
        return {"kind": ERROR, "text": "推薦出錯（" + type(e).__name__ + "）"}
    top = rec["list"][0]["offer"] if rec["list"] else ""
    if rec.get("down"):
        return {"kind": PARTIAL, "text": f"推「{top}」" if top else "這次沒有推薦", "note": "要用到查不到資料的規則先跳過"}
    return {"kind": OK, "text": f"推「{top}」" if top else "這次沒有推薦"}


def run(store):
    """跑一次完整的影響範圍（每個系統斷線＋全部正常的對照）。同一時間只跑一份。"""
    if not _LOCK.acquire(blocking=False):
        raise RuntimeError("busy")
    try:
        t0 = time.perf_counter()
        cfg = store.snapshot()
        custs = cfg.get("mock_customers") or {}
        qs = [(c, q, t) for c, q, t in QUESTIONS if c in custs]
        if not qs:
            raise LookupError("沒有示範客戶可以演練（這個環境的設定裡沒有模擬客戶）")
        cols = [("", "全部正常")] + [(k, v["name"]) for k, v in connectors.SYSTEMS.items()]
        rows = []
        for cid, q, topic in qs:
            cells = {}
            for sid, _ in cols:
                cells[sid or "none"] = _cell(store, cfg, cid, q, {sid: "斷線"} if sid else None)
            rows.append({"topic": topic, "customer": (custs.get(cid) or {}).get("name", cid), "question": q, "cells": cells})
        if HOME in custs:
            rows.append({"topic": "App 首頁推薦", "customer": custs[HOME].get("name", HOME), "question": "（打開 App 首頁）",
                         "cells": {(sid or "none"): _home(store, cfg, {sid: "斷線"} if sid else None) for sid, _ in cols}})
        summary = []
        for sid, name in cols[1:]:
            n = {k: sum(1 for r in rows if r["cells"][sid]["kind"] == k) for k in LABEL}
            summary.append({"system": sid, "name": name, "what": connectors.SYSTEMS[sid]["what"], "counts": n, "total": len(rows),
                            "still": n[OK] + n[PARTIAL], "answered": n[OK] + n[PARTIAL] + n[MIXED]})
        out = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "rev": getattr(store, "rev", None), "ms": round((time.perf_counter() - t0) * 1000),
               "columns": [{"id": sid or "none", "name": name} for sid, name in cols], "rows": rows, "summary": summary, "labels": LABEL,
               "errors": sum(s["counts"][ERROR] for s in summary), "cells": len(rows) * (len(cols) - 1),
               "note": "只用模擬資料、在設定快照上跑，不寫對話紀錄；斷線只加在這次演練自己的連接器上，不影響正在服務的客戶，也不打行內系統。"
                       "檢查的是會不會當掉、會不會照實說查不到，不是每一句內容都對（內容由題庫與審查把關）"}
        LAST.clear()
        LAST.update(out)
        return out
    finally:
        _LOCK.release()


def last(store):
    """最近一次的結果；設定改過就標「過期」（題目的答案可能變了）。"""
    if not LAST:
        return None
    return dict(LAST, stale=LAST.get("rev") != getattr(store, "rev", None))
