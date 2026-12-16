"""評測：固定題目＋預期結果。

三個用途：
  1. 隨時重跑，確認改資料、規則、模型之後沒有改壞
  2. 核准變更前的「影響評估」：把變更套在副本上跑一次，列出哪些題目的結果會變
  3. 回覆審核發現的問題可以加進題庫，之後不會再犯
"""
import json
import re

from . import governance, guards, knowledge, llm, reco, runtime
from .store import now


def run_one(store, cfg, t, polish=False):
    if t.get("agent"):  # 指定給某個 Agent 的驗收題目：還沒上架的照「上架後」的設定跑（需求與驗收卡 fp/charter.py）
        from . import charter
        cfg = charter.as_published(cfg, t["agent"])
    session, res, lives = {}, None, []
    for text in t["turns"]:
        res = runtime.turn(store, t["customer"], text, channel=t.get("channel", "cust"), cfg=cfg, log=False, session=session, polish=polish)
        if res["trace"]["usage"].get("live"):
            lives.append(res["trace"]["usage"]["live"])
    reply = runtime.reply_text(res)
    missing_skill = [s for s in t.get("expect_skills", []) if s not in res["meta"]["skills"]]
    missing = [e for e in t.get("expect_contains", []) if e not in reply]
    forbidden = [e for e in t.get("expect_not", []) if e in reply]
    # 檢索與回答分開看：該有的內容，知識庫找到的段落裡有沒有？有 → 是回答時漏掉；沒有 → 是沒找對段落（或知識庫沒寫）
    got = _retrieved(cfg, res)
    lost = [e for e in t.get("expect_contains", []) if e not in got] if got else []
    why = []
    if missing_skill:
        why.append("情境未命中：" + "、".join(missing_skill))
    if missing:
        why.append("答案缺少「" + "、".join(missing) + "」" + (("（找到的段落裡沒有 → 檢索沒找對，或知識庫沒寫）" if any(e in lost for e in missing) else "（找到的段落裡有 → 回答時漏掉）") if got else ""))
    if forbidden:
        why.append("答案不應出現「" + "、".join(forbidden) + "」")
    kb_answer = "kb" in res["meta"]["skills"] and getattr_kb(res)
    checks = {"route": (not missing_skill) if t.get("expect_skills") else None,          # 選對情境
              "content": (not missing) if t.get("expect_contains") else None,            # 答案有該有的內容
              "forbidden": (not forbidden) if t.get("expect_not") else None,             # 沒有不該說的
              "retrieved": (not lost) if got and t.get("expect_contains") else None,       # 知識問答：找到的段落裡有該有的內容
              "cited": ("來源：" in reply) if kb_answer else None,                          # 引用知識庫時有附來源
              "wording": not llm.simplified_in(reply) and not any(guards._asserts(reply, w) for w in reco.banned_words(cfg))}  # 沒有簡體字與禁用詞
    return {"id": t["id"], "customer": t["customer"], "question": " → ".join(t["turns"]), "ok": not why, "why": "；".join(why), "reply": reply,
            "skills": res["meta"]["skills"], "live": lives, "checks": checks, "evidence": _evidence(res),
            "retrieval": (res["trace"].get("retrieval") or {}).get("passages", []),
            "plan": {k: (res["trace"].get("planner") or {}).get(k) for k in ("used", "why_not", "error")} if res["trace"].get("planner") else None}


def _retrieved(cfg, res):
    """這一題知識庫實際找到的段落全文（沒用到知識庫就是空字串）。"""
    out = []
    for nid, head in (res["trace"].get("retrieval") or {}).get("refs", []):
        n = cfg.get("notes", {}).get(nid)
        if n:
            out += [n["title"], head] + [l for h, body in knowledge.sections(n) if h == head for l in body]
    return "\n".join(out + list((res["trace"].get("retrieval") or {}).get("facts", [])))


def getattr_kb(res):
    return any(a.get("source") == "知識庫" and a.get("what") == "引用筆記" for a in res["trace"].get("accesses", []))


def _evidence(res):
    """這一題回答時實際取用的資料（工具查到的、知識庫引用的），給模型裁判判斷「有沒有自己加料」。"""
    return "\n".join(f"{a.get('source', '')}｜{a.get('what', '')}：{a.get('result', '')}" for a in res["trace"].get("accesses", []))[:1800]


DIMS = [("route", "選對情境"), ("content", "內容正確"), ("forbidden", "沒有不該說的"), ("retrieved", "找對段落"), ("cited", "引用有附來源"), ("wording", "用語")]


def dims(rows):
    out = []
    for key, name in DIMS:
        vals = [r["checks"][key] for r in rows if r.get("checks") and r["checks"].get(key) is not None]
        out.append({"key": key, "name": name, "passed": sum(vals), "total": len(vals)})
    return out


def settings(cfg):
    e = cfg.get("settings", {}).get("eval") or {}
    return {"pass_rate_min": float(e.get("pass_rate_min", 0.85)), "guidelines": [g for g in e.get("guidelines", []) if str(g).strip()]}


JUDGE_SYSTEM = ("你是銀行對話服務的品質評審。請依「問題」「回覆」「依據資料」與「規範」逐項判斷，只輸出一行 JSON，不要其他文字：\n"
                '{"relevant":true或false,"faithful":true或false,"rules":[{"n":1,"ok":true或false}],"why":"不通過的原因，40 字內；全部通過就留空"}\n'
                "判斷標準：relevant＝回覆有回應客戶的問題（明白說不確定並轉客服也算有回應）。"
                "faithful＝回覆裡的事實與數字都能在依據資料或問題裡找到，沒有自行添加。"
                "rules＝規範每一條各判一次，n 是規範的編號。拿不準時判 false 並在 why 說明。")


def judge_one(provider, row, guidelines):
    user = ("規範：\n" + "\n".join(f"{i + 1}. {g}" for i, g in enumerate(guidelines)) + f"\n\n問題：{row['question']}\n\n回覆：{row['reply']}\n\n依據資料：\n{row.get('evidence') or '（這一題沒有取用資料）'}")
    data, _ = llm.ask_json(provider, JUDGE_SYSTEM, user)
    rules = {int(r.get("n", 0)): bool(r.get("ok")) for r in data.get("rules", []) if isinstance(r, dict)}
    broken = [i + 1 for i in range(len(guidelines)) if rules.get(i + 1) is False]
    out = {"relevant": bool(data.get("relevant")), "faithful": bool(data.get("faithful")), "broken": broken, "why": str(data.get("why") or "")[:80]}
    out["ok"] = out["relevant"] and out["faithful"] and not broken
    return out


def judge_run(store, user=None):
    """請模型當裁判，把題庫每一題目前的回覆評一次：切不切題、有沒有忠於資料、有沒有違反規範。花模型額度，所以是手動執行。"""
    cfg = store.snapshot()
    p = llm.CONN.resolve(force=True)
    if not p:
        raise ValueError("目前沒有連上任何模型，無法請模型當裁判")
    if p.source == "free":
        raise ValueError("免費線上模型的額度不夠當裁判（每 45 秒才能用一次）。請先填有金鑰的端點或地端模型")
    st, rows, errors = settings(cfg), [], 0
    for t in cfg.get("tests", {}).values():
        r = run_one(store, cfg, t, polish=True)
        try:
            r["judge"] = judge_one(p, r, st["guidelines"])
        except llm.LLMError as e:
            r["judge"], errors = {"error": str(e)[:120]}, errors + 1
        rows.append({k: r[k] for k in ("id", "question", "reply", "ok", "judge")})
    done = [r["judge"] for r in rows if "error" not in r["judge"]]
    summary = {"total": len(rows), "judged": len(done), "errors": errors, "ok": sum(j["ok"] for j in done), "relevant": sum(j["relevant"] for j in done), "faithful": sum(j["faithful"] for j in done),
               "rules_ok": sum(not j["broken"] for j in done), "guidelines": st["guidelines"], "model": f"{p.label} {p.model}"}
    store.x("INSERT INTO judgeruns(at,by,model,summary,rows) VALUES(?,?,?,?,?)", (now(), (user or {}).get("name", "system"), summary["model"], json.dumps(summary, ensure_ascii=False), json.dumps(rows, ensure_ascii=False)))
    if user:
        store.audit(user, "模型裁判評測", summary["model"], f"{summary['ok']}／{summary['judged']} 題全數通過；切題 {summary['relevant']}、忠於資料 {summary['faithful']}、符合規範 {summary['rules_ok']}" + (f"；{errors} 題裁判失敗" if errors else ""))
    return last_judge(store)


def last_judge(store):
    rows = store.q("SELECT * FROM judgeruns ORDER BY id DESC LIMIT 1")
    if not rows:
        return None
    r = rows[0]
    r["summary"], r["rows"] = json.loads(r["summary"]), json.loads(r["rows"])
    return r


def run(store, cfg=None, user=None, save=True, polish=False, progress=None, label=None):
    """polish=True：實際呼叫目前連線的模型來跑題庫（用來評估一個模型能不能用），結果不覆蓋基準紀錄。
    progress(已跑, 總數)：每跑完一題回報一次（背景工作顯示進度用）。"""
    cfg = cfg or store.snapshot()
    tests = list(cfg.get("tests", {}).values())
    rows = []
    for t in tests:
        rows.append(run_one(store, cfg, t, polish))
        if progress:
            progress(len(rows), len(tests))
    out = {"passed": sum(r["ok"] for r in rows), "total": len(rows), "rows": rows, "at": now(), "dims": dims(rows)}
    if polish:
        lives = [l for r in rows for l in r["live"]]
        good = [l for l in lives if "error" not in l]
        out["model"] = {"calls": len(lives), "errors": len(lives) - len(good), "blocks": sum(l["total"] for l in good), "accepted": sum(l["accepted"] for l in good),
                        "avg_ms": int(sum(l["ms"] for l in good) / len(good)) if good else 0, "label": good[0]["label"] if good else "", "name": good[0]["model"] if good else "",
                        "reasons": sorted({r["why"] for l in good for r in l["rejected"]})}
        out["model"]["planned"] = sum(1 for l in good if l.get("planned"))
        tried = [r["plan"] for r in rows if r.get("plan")]  # 模型規劃：嘗試、採用、未採用（檢查沒過）、模型失敗各幾題
        out["model"]["plan"] = {"tried": len(tried), "used": sum(1 for x in tried if x["used"]), "rejected": sum(1 for x in tried if not x["used"] and not x["error"]),
                                "errors": sum(1 for x in tried if x["error"]), "reasons": sorted({x["why_not"] or x["error"] for x in tried if not x["used"]})}
        # 同一份題庫用規則模式再跑一次（不花模型額度），列出兩種模式結果不同的題目
        base = {r["id"]: r for r in (run_one(store, cfg, t) for t in cfg.get("tests", {}).values())}
        out["rules_passed"] = sum(r["ok"] for r in base.values())
        out["diff"] = [{"id": r["id"], "question": r["question"], "rules_ok": base[r["id"]]["ok"], "model_ok": r["ok"], "planned": any(l.get("planned") for l in r["live"]),
                        "rules": base[r["id"]]["reply"], "model": r["reply"], "why": r["why"] or base[r["id"]]["why"]}
                       for r in rows if r["id"] in base and (base[r["id"]]["ok"] != r["ok"] or any(l.get("planned") for l in r["live"]))]
        save = False
        if user:
            store.audit(user, "用題庫評測模型", out["model"]["name"] or "未連上模型", f"{out['passed']}／{out['total']} 通過（規則模式 {out['rules_passed']}）；模型規劃 嘗試 {out['model']['plan']['tried']} 題、採用 {out['model']['plan']['used']} 題；改寫採用 {out['model']['accepted']}／{out['model']['blocks']} 段")
    if save:
        store.x("INSERT INTO evalruns(at,by,passed,total,rows) VALUES(?,?,?,?,?)",
                (out["at"], label or (user or {}).get("name", "system"), out["passed"], out["total"], json.dumps(rows, ensure_ascii=False)))
        if user:
            store.audit(user, "執行評測", f"{out['passed']}／{out['total']} 通過")
    return out


def last(store):
    rows = store.q("SELECT * FROM evalruns ORDER BY id DESC LIMIT 1")
    if not rows:
        return None
    r = rows[0]
    r["rows"] = json.loads(r["rows"])
    return r


def stale_mentions(cfg, before, after):
    """改了金額（例如活動上限 NT$800 → NT$1,000）：其他核准文案、主動提醒、知識筆記裡還寫著舊數字的地方列出來，
    核准者才知道要一起改（題庫只看答案，抓不到推薦文案裡寫死的數字）。只看同一張卡或同一個活動的內容，避免把無關的同額數字列進來。"""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return []
    if before.get("id") == "wealth" and isinstance(before.get("levels"), list):
        return _stale_wealth(cfg, before, after)
    keys = [before.get("name")] + [x for x in [(cfg.get("products", {}).get(before.get("card") or before.get("id") or "", {}) or {}).get("short")] if x]
    keys = [k for k in keys if k]
    out = []
    for f, v in before.items():
        nv = after.get(f)
        if v == nv or isinstance(v, bool) or not isinstance(v, (int, float)) or v < 100:
            continue
        old = f"NT${v:,.0f}"
        for coll in ("offers", "nudges", "notes"):
            for d in (cfg.get(coll) or {}).values():
                txt = json.dumps(d, ensure_ascii=False)
                if old in txt and any(k in txt for k in keys):
                    out.append({"coll": coll, "id": d.get("id"), "name": d.get("name") or d.get("title") or d.get("id"), "field": f, "old": old,
                                "new": f"NT${nv:,.0f}" if isinstance(nv, (int, float)) and not isinstance(nv, bool) else str(nv)})
    return out




def _stale_wealth(cfg, before, after):
    """DAWHO 等級規則改了資產門檻或換匯單筆門檻：推薦文案、主動提醒、知識筆記裡還寫著舊數字（NT$5,000、100 萬）而且講到這個等級的，列出來一起改。"""
    new = {lv.get("tier"): lv for lv in (after.get("levels") or []) if isinstance(lv, dict)}
    out, seen = [], set()
    for lv in reversed(before["levels"]):  # 高的等級先比（「大戶Plus」也含「大戶」兩個字）
        if not isinstance(lv, dict) or lv.get("tier") not in new:
            continue
        nv, tier = new[lv["tier"]], lv["tier"]
        for f, label in (("fx_min", "換匯單筆門檻"), ("aum", "資產門檻")):
            v, w = lv.get(f), nv.get(f)
            if v == w or not isinstance(v, (int, float)) or isinstance(v, bool) or v < 1000:
                continue
            olds = [f"NT${v:,.0f}"] + ([f"{v / 10000:g} 萬", f"{v / 10000:g}萬"] if v >= 10000 else [])
            fmt = (lambda x: f"{x / 10000:g} 萬") if f == "aum" else (lambda x: f"NT${x:,.0f}")
            for coll in ("offers", "nudges", "notes"):
                for d in (cfg.get(coll) or {}).values():
                    txt = json.dumps(d, ensure_ascii=False)
                    # 舊數字前後 40 字內要講到這個等級或換匯任務，而且不是「30 萬點」「30 萬元」這類別的數量（獨立審查：限量 30 萬點被列進來）
                    hit = next((o for o in olds for m in re.finditer(re.escape(o), txt)
                                if not re.match(r"\s*(點|人|名|份|筆|次)", txt[m.end():m.end() + 2])
                                and (tier in txt[max(0, m.start() - 40):m.end() + 40] or (f == "fx_min" and "換匯" in txt[max(0, m.start() - 40):m.end() + 40]))), None)
                    if hit and tier in txt and (coll, d.get("id"), f) not in seen:
                        seen.add((coll, d.get("id"), f))
                        out.append({"coll": coll, "id": d.get("id"), "name": d.get("name") or d.get("title") or d.get("id"), "field": f"{tier}{label}", "old": hit,
                                    "new": fmt(w) if isinstance(w, (int, float)) and not isinstance(w, bool) else str(w)})
    return out


def impact(store, change_id):
    """核准前影響評估：比較變更前後，哪些題目的通過與否或答案內容會變。"""
    ch = governance.get_change(store, change_id)
    key = getattr(store, "rev", None)
    base = run(store, save=getattr(store, "_impact_saved", None) != key, label="影響評估（目前上線的設定）")  # 同一版設定只記一次，打開影響評估不會一直灌評測紀錄
    store._impact_saved = key  # 記在 store 物件上（用 id(store) 當鍵，舊物件回收後新物件可能拿到同一個 id）  # 變更前就是目前上線的設定：結果記成一次評測，成效報告的題庫通過率才有資料（審查 U10）
    cand = run(store, cfg=governance.candidate_cfg(store, ch), save=False)
    changed = []
    for b, c in zip(base["rows"], cand["rows"]):
        if b["reply"] != c["reply"] or b["ok"] != c["ok"]:
            changed.append({"id": b["id"], "question": b["question"], "before_ok": b["ok"], "after_ok": c["ok"],
                            "before": b["reply"], "after": c["reply"], "why": c["why"]})
    gate = settings(store.snapshot())["pass_rate_min"]
    rate = cand["passed"] / cand["total"] if cand["total"] else 1.0
    return {"change_id": change_id, "before_passed": base["passed"], "after_passed": cand["passed"], "total": base["total"],
            "changed": changed, "regressions": sum(1 for c in changed if c["before_ok"] and not c["after_ok"]),
            "gate": {"min": gate, "rate": round(rate, 4), "ok": rate >= gate},
            "stale": stale_mentions(store.snapshot(), ch.get("before"), ch.get("after"))}
