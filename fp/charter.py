"""每個 Agent 的「需求與驗收卡」＋上線簽核（ROADMAP 00-0；雷達 2026-12-12：Anthropic FDE「從想法到正式上線」第 2、4、5 階段）。

主管與 IT 最常問：「這個 Agent 要解決什麼？怎麼算做好了？誰決定上線？出事怎麼收？」——答案不另寫文件，由設定與成效即時算：
- 需求（人寫、存在 agents 的 charter 欄位）：業務問題與想看到的成效、不做的事、現行流程基準線（行內沒給就標「待行內提供」）、
  和風控法遵談定的「關鍵錯誤」清單（每一項對到題庫題目）、額外的人工檢查點、驗收門檻、上線後的回滾條件與值班照做步驟、業務與技術負責人。
- 由設定算（不用人寫、不會和實際不一致）：負責的情境與通路、讀／寫權限（授權工具）、高風險情境一律轉真人、寫入動作要客戶當下同意。
- 證據（即時算）：這個 Agent 負責的題庫題目通過率（還沒上架的照「上架後」的設定跑）、關鍵錯誤題、實際問題的答得出來率與轉真人率
  （上架前看影子試跑、上架後看對話紀錄）、影子試跑人工評比。
- 上線簽核：逐項對照門檻 → 「可以上線／還不能上線／證據還不夠」，單一決策者（主管）核准變更單；變更單附上這張對照。
- 驗收門檻在正式測試前「鎖定」：鎖定後改門檻或關鍵錯誤清單是高風險變更（要風控法遵核准），不能邊看結果邊調門檻。
- 上線後：回滾條件逐項即時判定，觸發就照「值班照做」的步驟改回影子試跑或下架（變更單）。

含模擬流量或樣本不足一律照標，不能當成「可以上線」的證據。
"""
import threading

from . import shadow

# 驗收門檻：代號、名稱、方向、預設、單位、怎麼算
ACCEPT = [
    ("eval_pass", "驗收題目通過率", ">=", 95, "%", "這個 Agent 負責的題庫題目（規則模式；還沒上架的照上架後的設定跑）"),
    ("answer_rate", "答得出來率", ">=", 80, "%", "實際問題（上架前看影子試跑、上架後看最近的對話）"),
    ("handoff_rate", "轉真人率", "<=", 20, "%", "實際問題（同上）"),
    ("shadow_ok", "影子試跑評比：影子較好或差不多", ">=", 80, "%", "上架前才判定；只算實際問題的人工評比"),
]
DEFAULT_MIN_N = 30     # 實際問題至少幾則才判定答得出來率與轉真人率
MIN_JUDGED = 10        # 至少幾則人工評比才判定
WINDOW = 2000          # 上架後只看最近這麼多則對話（不讀整張表）
ROLLBACK_METRICS = {"answer_rate": "答得出來率", "handoff_rate": "轉真人率", "critical": "關鍵錯誤題沒過"}
ROLLBACK_ACTIONS = ("改回影子試跑", "下架")
NAMES = {k: n for k, n, *_ in ACCEPT}

_cache = {}
_lock = threading.Lock()


def as_published(cfg, agent_id):
    """假設這個 Agent 已上架的設定副本（只改 agents，其餘共用）。已上架就原樣回傳。"""
    a = (cfg.get("agents") or {}).get(agent_id)
    if not a or a.get("status") == "已上架":
        return cfg
    out = dict(cfg)
    out["agents"] = dict(cfg["agents"], **{agent_id: dict(a, status="已上架")})
    return out


def agent_tests(cfg, a):
    """這個 Agent 的驗收題目：題目指定給它（agent），或預期情境是它負責的情境。"""
    sk = set(a.get("skills") or [])
    out = []
    for t in (cfg.get("tests") or {}).values():
        if t.get("agent"):
            if t["agent"] == a["id"]:
                out.append(t)
        elif sk & set(t.get("expect_skills") or []):
            out.append(t)
    return out


def _accept(ch):
    acc = (ch or {}).get("accept") or {}
    out = {k: acc.get(k, d) for k, _, _, d, _, _ in ACCEPT}
    out["min_n"] = acc.get("min_n", DEFAULT_MIN_N)
    return out


def _run_tests(store, cfg, a):
    """跑這個 Agent 的驗收題目（依設定版本快取：設定沒變就不重跑）。"""
    key = (id(store), store.rev, a["id"])
    with _lock:
        if key in _cache:
            return _cache[key]
    from . import evals
    tests = agent_tests(cfg, a)
    run_cfg = as_published(cfg, a["id"])
    rows = []
    for t in tests:
        try:
            r = evals.run_one(store, run_cfg, t)
        except Exception as e:  # noqa: BLE001 —— 單題出錯算沒過，不讓整張卡壞掉
            r = {"id": t["id"], "ok": False, "why": "執行出錯：" + type(e).__name__, "question": " → ".join(t.get("turns") or [])}
        rows.append({"id": r["id"], "ok": bool(r["ok"]), "why": r.get("why") or "", "question": r.get("question") or ""})
    with _lock:
        if len(_cache) > 32:
            _cache.clear()
        _cache[key] = rows
    return rows


def _conv_stats(store, a):
    """上架後：最近 WINDOW 則對話裡由這個 Agent 回答的（實際／模擬分開）。"""
    like = "%" + a["name"] + "%"
    # 後台同仁預覽與示範腳本（preview）和模擬流量一樣不算實際問題：不能讓同仁自己問幾十句就把卡片灌成「每一項都達標」（獨立審查 0.27.81）
    r = store.q("SELECT COUNT(*) n, COALESCE(SUM(CASE WHEN simulated=1 OR preview=1 THEN 1 ELSE 0 END),0) sim, "
                "COALESCE(SUM(CASE WHEN simulated=0 AND preview=0 THEN ok ELSE 0 END),0) rok, "
                "COALESCE(SUM(CASE WHEN simulated=0 AND preview=0 THEN handoff ELSE 0 END),0) rho, COALESCE(SUM(ok),0) ok, COALESCE(SUM(handoff),0) ho "
                "FROM (SELECT agents, simulated, preview, ok, handoff FROM conversations ORDER BY id DESC LIMIT ?) WHERE agents LIKE ?", (WINDOW, like))[0]
    return {"n": r["n"], "sim": r["sim"], "real": r["n"] - r["sim"], "ok": r["ok"], "ho": r["ho"], "rok": r["rok"], "rho": r["rho"], "src": f"最近 {WINDOW:,} 則對話裡由它回答的"}


def _shadow_stats(store, a):
    r = store.q("SELECT COUNT(*) n, COALESCE(SUM(simulated),0) sim, COALESCE(SUM(CASE WHEN simulated=0 THEN sh_ok ELSE 0 END),0) rok, "
                "COALESCE(SUM(CASE WHEN simulated=0 THEN sh_handoff ELSE 0 END),0) rho, COALESCE(SUM(sh_ok),0) ok, COALESCE(SUM(sh_handoff),0) ho "
                "FROM shadow_runs WHERE agent=?", (a["id"],))[0]
    v = {x["verdict"]: x["c"] for x in store.q("SELECT verdict, COUNT(*) c FROM shadow_runs WHERE agent=? AND verdict<>'' AND simulated=0 GROUP BY verdict", (a["id"],))}
    vs = {x["verdict"]: x["c"] for x in store.q("SELECT verdict, COUNT(*) c FROM shadow_runs WHERE agent=? AND verdict<>'' GROUP BY verdict", (a["id"],))}
    return {"n": r["n"], "sim": r["sim"], "real": r["n"] - r["sim"], "ok": r["ok"], "ho": r["ho"], "rok": r["rok"], "rho": r["rho"], "src": "影子試跑（會由它接手的問題）",
            "judged": sum(v.get(k, 0) for k in shadow.VERDICTS), "good": v.get("better", 0) + v.get("same", 0),
            "judged_all": sum(vs.get(k, 0) for k in shadow.VERDICTS), "good_all": vs.get("better", 0) + vs.get("same", 0)}


def _pct(a, b):
    return round(a / b * 100, 1) if b else None


def _meets(v, op, goal):
    return v >= goal if op == ">=" else v <= goal


def view(store, cfg, agent_id):
    """一個 Agent 的需求與驗收卡＋上線簽核（或上線後的回滾監看）。"""
    a = cfg["agents"][agent_id]
    ch = a.get("charter") or {}
    acc = _accept(ch)
    live = a.get("status") == "已上架"
    skills = [cfg["skills"][s] for s in a.get("skills") or [] if s in cfg.get("skills", {})]
    tools = [cfg["tools"][t] for t in a.get("tools") or [] if t in cfg.get("tools", {})]
    reads = [t["title"] for t in tools if t.get("kind") != "寫入"]
    writes = [t["title"] for t in tools if t.get("kind") == "寫入"]
    chans = [(cfg.get("channels", {}).get(c) or {}).get("name", c) for c in a.get("channels") or []]
    human = []
    high = [s["name"] for s in skills if s.get("risk") == "高"]
    if high:
        human.append({"text": "高風險情境一律轉真人：" + "、".join(high), "auto": True})
    if writes:
        human.append({"text": "代客戶辦理（" + "、".join(writes) + "）先回確認、客戶按同意才執行，並留同意紀錄", "auto": True})
    human += [{"text": h, "auto": False} for h in ch.get("human") or [] if isinstance(h, str) and h.strip()]

    from . import evals
    rows = _run_tests(store, cfg, a)
    by_id = {r["id"]: r for r in rows}
    tests_all = cfg.get("tests") or {}
    crit = []
    for i, c in enumerate(ch.get("critical") or []):
        ids = [t for t in c.get("tests") or [] if isinstance(t, str)]
        res = []
        for t in ids:
            r = by_id.get(t)
            if r is None and t in tests_all:  # 題目不在這個 Agent 的範圍（例如別的 Agent 的反例）：照樣以上架後的設定跑
                rr = evals.run_one(store, as_published(cfg, agent_id), tests_all[t])
                r = {"id": t, "ok": bool(rr["ok"]), "why": rr.get("why") or "", "question": rr.get("question") or ""}
            res.append(r or {"id": t, "ok": False, "why": "題庫裡沒有這一題", "question": ""})
        crit.append({"no": i + 1, "text": c.get("text") or "", "tests": res, "fail": [r for r in res if not r["ok"]], "empty": not res})

    st = _conv_stats(store, a) if live else _shadow_stats(store, a)
    checks = []

    def add(k, v, state, why, shown=None):
        name, op, unit = next((n, o, u) for kk, n, o, _, u, _ in ACCEPT if kk == k)
        checks.append({"id": k, "name": name, "op": "不低於" if op == ">=" else "不高於", "goal": acc[k], "unit": unit, "value": v, "shown": shown, "state": state, "why": why})

    # 1. 驗收題目
    passed = sum(r["ok"] for r in rows)
    ev = _pct(passed, len(rows))
    if not rows:
        add("eval_pass", None, "尚無資料", "還沒有驗收題目：先在「評測題庫」為它補題（題目可指定給這個 Agent）")
    else:
        add("eval_pass", ev, "達標" if _meets(ev, ">=", acc["eval_pass"]) else "未達標", f"{passed}／{len(rows)} 題通過")
    # 2. 關鍵錯誤（固定：一題都不能錯）
    crit_fail = sum(len(c["fail"]) for c in crit)
    crit_n = sum(len(c["tests"]) for c in crit)
    if not crit:
        crit_check = {"state": "尚無資料", "why": "還沒有和風控法遵談定的關鍵錯誤清單"}
    elif any(c["empty"] for c in crit):
        crit_check = {"state": "尚無資料", "why": "有關鍵錯誤還沒有對應的題目：" + "、".join(f"第 {c['no']} 項" for c in crit if c["empty"])}
    else:
        crit_check = {"state": "達標" if not crit_fail else "未達標", "why": f"{crit_n - crit_fail}／{crit_n} 題通過" + ("" if not crit_fail else "；沒過：" + "、".join(r["id"] for c in crit for r in c["fail"]))}
    checks.append(dict(crit_check, id="critical", name="關鍵錯誤題全部通過", op="等於", goal=0, unit="題沒過", value=crit_fail if crit else None, shown=None))
    # 3、4. 實際問題的答得出來率、轉真人率
    for k, num_real, num_all in (("answer_rate", st["rok"], st["ok"]), ("handoff_rate", st["rho"], st["ho"])):
        op = ">=" if k == "answer_rate" else "<="
        if not st["n"]:
            add(k, None, "尚無資料", "還沒有問題由它回答" + ("" if live else "（影子試跑還沒接手任何一句）"))
        elif st["real"] < acc["min_n"]:  # 不到門檻：「目前」欄不放數字（少數幾則的 100% 會誤導），只在灰字標含示範的數字
            v_all = _pct(num_all, st["n"])
            add(k, None, "僅示範" if not st["real"] else "樣本不足",
                f"實際問題 {st['real']}／{acc['min_n']} 則" + (f"；另有示範或後台預覽 {st['sim']} 則，不能當上線的證據" if st["sim"] else ""), shown=v_all)
        else:
            v = _pct(num_real, st["real"])
            add(k, v, "達標" if _meets(v, op, acc[k]) else "未達標", f"{st['src']}：實際問題 {st['real']} 則")
    # 5. 影子試跑評比（上架前才看）
    if not live:
        if a.get("status") != "影子試跑" and not st["n"]:
            add("shadow_ok", None, "尚無資料", "還沒有影子試跑：狀態改成「影子試跑」，在真實問題上並行跑、和現行回答並排比")
        elif st["judged"] < MIN_JUDGED:
            add("shadow_ok", None, "僅示範" if st["judged_all"] and not st["judged"] else "樣本不足",
                f"實際問題的人工評比 {st['judged']}／{MIN_JUDGED} 則" + (f"；含示範評比 {st['judged_all'] - st['judged']} 則（影子較好或差不多 {st['good_all']}／{st['judged_all']}）" if st["judged_all"] > st["judged"] else ""),
                shown=_pct(st["good_all"], st["judged_all"]))
        else:
            v = _pct(st["good"], st["judged"])
            add("shadow_ok", v, "達標" if _meets(v, ">=", acc["shadow_ok"]) else "未達標", f"人工評比 {st['judged']} 則：影子較好或差不多 {st['good']} 則")

    bad = [c for c in checks if c["state"] == "未達標"]
    weak = [c for c in checks if c["state"] in ("樣本不足", "僅示範", "尚無資料")]
    if bad:
        decision = {"state": "還不能上線", "tone": "bad", "why": "未達標：" + "、".join(c["name"] for c in bad)}
    elif weak:
        decision = {"state": "證據還不夠", "tone": "warn", "why": "還要補：" + "、".join(f"{c['name']}（{c['state']}）" for c in weak)}
    else:
        decision = {"state": "符合驗收標準，可以上線", "tone": "ok", "why": "每一項都達標（實際問題、樣本足夠）"}

    rb = rollback(ch, checks, live)
    if live:  # 上線後：頭條是「回滾條件有沒有觸發」，驗收項目改叫目前表現
        if rb["fired"]:
            decision = {"state": "已觸發回滾條件", "tone": "bad", "why": "；".join(f"{x['cond']} → {x['action']}" for x in rb["fired"]) + "。請值班照下方步驟處理"}
        else:
            decision = {"state": "上線中・沒有觸發回滾條件", "tone": "ok" if decision["tone"] == "ok" else "warn",
                        "why": "目前表現：" + ("每一項都達標" if decision["tone"] == "ok" else decision["why"].replace("還要補：", "證據還不夠的：").replace("未達標：", "未達標的："))}
    base = [{"name": b.get("name") or "", "value": b.get("value") or "", "source": b.get("source") or ""} for b in ch.get("baseline") or [] if isinstance(b, dict)]
    return {
        "agent": {"id": a["id"], "name": a["name"], "status": a.get("status"), "desc": a.get("desc") or "", "owner": a.get("owner") or ""},
        "phase": "上線後監看" if live else "上線前驗收",
        "charter": ch, "has_charter": bool(ch), "locked": ch.get("locked") or None,
        "problem": ch.get("problem") or "", "impact": ch.get("impact") or "",
        "scope": {"skills": [{"id": s["id"], "name": s["name"], "risk": s.get("risk", "低")} for s in skills], "channels": chans, "out": [x for x in ch.get("out_of_scope") or [] if isinstance(x, str)]},
        "baseline": base, "baseline_missing": sum(1 for b in base if not b["value"]),
        "access": {"read": reads, "write": writes},
        "human": human,
        "critical": crit,
        "accept": acc, "accept_defs": [{"id": k, "name": n, "op": o, "default": d, "unit": u, "how": h} for k, n, o, d, u, h in ACCEPT],
        "tests": {"n": len(rows), "passed": passed, "failed": [r for r in rows if not r["ok"]][:12]},
        "evidence": {"n": st["n"], "real": st["real"], "sim": st["sim"], "src": st["src"], "min_n": acc["min_n"]},
        "checks": checks, "decision": decision,
        "rollback": rb,
        "owners": {"biz": (ch.get("owners") or {}).get("biz") or "", "tech": (ch.get("owners") or {}).get("tech") or ""},
        "signoff": signoff_note(a, checks, decision),
    }


def rollback(ch, checks, live):
    """上線後的回滾條件：逐項即時判定（上架前只列出來，不判定）。"""
    by = {c["id"]: c for c in checks}
    out = []
    for r in ch.get("rollback") or []:
        if not isinstance(r, dict) or r.get("metric") not in ROLLBACK_METRICS:
            continue
        m, op, val = r["metric"], r.get("op") or ("<" if r["metric"] == "answer_rate" else ">"), r.get("value", 0)
        unit = "%" if m != "critical" else " 題"
        cond = f"{ROLLBACK_METRICS[m]}{'低於' if op == '<' else '高於'} {val}{unit}" if m != "critical" else "關鍵錯誤題有任何一題沒過"
        c = by.get(m)
        if not live:
            state, now_v = "上線後判定", None
        elif not c or c["value"] is None or c["state"] in ("樣本不足", "僅示範", "尚無資料"):
            state, now_v = "樣本不足，不判定" if c and c["state"] != "尚無資料" else "尚無資料", c["value"] if c else None
        else:
            v = c["value"]
            hit = v > val if op == ">" else v < val
            state, now_v = ("已觸發" if hit else "沒有觸發"), v
        out.append({"metric": m, "cond": cond, "action": r.get("action") if r.get("action") in ROLLBACK_ACTIONS else "改回影子試跑", "state": state, "now": now_v})
    return {"items": out, "duty": ch.get("duty") or "", "fired": [x for x in out if x["state"] == "已觸發"]}


def signoff_note(a, checks, decision):
    """變更單附的上線簽核對照（一段話，給核准的主管看）。"""
    def val(c):
        if c["value"] is None:
            return "—"
        return f"{c['value']}{c['unit'] if c['unit'] == '%' else ' ' + c['unit']}"
    parts = [f"{c['name']} {val(c)}（門檻{c['op']} {c['goal']}{c['unit'] if c['unit'] == '%' else ' ' + c['unit']}）→ {c['state']}" for c in checks]
    head = f"上線簽核【{decision['state']}】" if a.get("status") != "已上架" else f"上線後監看【{decision['state']}】"
    return head + f"{a['name']}：" + "；".join(parts)


def check(cfg, body):
    """送單時檢查需求與驗收卡的格式（governance.validate 呼叫）。回傳錯誤字串或 None。"""
    ch = body.get("charter")
    if ch is None:
        return None
    if not isinstance(ch, dict):
        return "需求與驗收卡格式不對"
    for k in ("problem", "impact", "duty"):
        if k in ch and not isinstance(ch[k], str):
            return "需求與驗收卡的文字欄位格式不對"
    for k in ("out_of_scope", "human"):
        if k in ch and (not isinstance(ch[k], list) or not all(isinstance(x, str) for x in ch[k])):
            return "需求與驗收卡的清單格式不對"
    acc = ch.get("accept") or {}
    if not isinstance(acc, dict):
        return "驗收門檻格式不對"
    for k, name, _, _, unit, _ in ACCEPT:
        v = acc.get(k)
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 100):
            return f"驗收門檻「{name}」要是 0～100 的數字"
    mn = acc.get("min_n")
    if mn is not None and (isinstance(mn, bool) or not isinstance(mn, int) or not 1 <= mn <= 100000):
        return "「至少幾則實際問題才判定」要是 1～100000 的整數"
    tests = cfg.get("tests") or {}
    for c in ch.get("critical") or []:
        if not isinstance(c, dict) or not isinstance(c.get("text", ""), str) or not isinstance(c.get("tests", []), list):
            return "關鍵錯誤清單格式不對"
        miss = [t for t in c.get("tests") or [] if t not in tests]
        if miss:
            return "關鍵錯誤對到的題目不存在：" + "、".join(map(str, miss))
    for r in ch.get("rollback") or []:
        if not isinstance(r, dict) or r.get("metric") not in ROLLBACK_METRICS:
            return "回滾條件只能用：" + "、".join(ROLLBACK_METRICS.values())
        if r.get("op", "<") not in ("<", ">") or (r.get("action") and r["action"] not in ROLLBACK_ACTIONS):
            return "回滾條件格式不對（方向只能是低於／高於，動作只能是改回影子試跑或下架）"
        v = r.get("value", 0)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 100:
            return "回滾條件的數字要是 0～100"
    for b in ch.get("baseline") or []:
        if not isinstance(b, dict) or not all(isinstance(b.get(k, ""), str) for k in ("name", "value", "source")):
            return "現行流程基準線格式不對"
    if "owners" in ch and not isinstance(ch["owners"], dict):
        return "負責人格式不對"
    return None


def locked_changed(before, after):
    """鎖定後改了驗收門檻、關鍵錯誤清單、回滾條件，或解除鎖定：高風險（要風控法遵核准）。"""
    b = (before or {}).get("charter") or {}
    if not b.get("locked"):
        return False
    a = (after or {}).get("charter") or {}
    return not a.get("locked") or any(b.get(k) != a.get(k) for k in ("accept", "critical", "rollback"))


FIELD_NAMES = {"problem": "要解決什麼", "impact": "想看到的成效", "out_of_scope": "不做的事", "baseline": "現行流程基準線", "human": "人工檢查點",
               "duty": "值班照做", "owners": "負責人", "locked": "驗收標準鎖定", "critical": "關鍵錯誤清單", "rollback": "回滾條件", "accept": "驗收門檻"}


def _cut(v, n=40):
    v = str(v)
    return v if len(v) <= n else v[:n] + "…"


def diff(before, after):
    """需求與驗收卡改了什麼（白話，給覆核的人看）。"""
    b, a = before or {}, after or {}
    out = []
    unit = {k: u for k, _, _, _, u, _ in ACCEPT}
    for k in sorted(set(b) | set(a), key=lambda x: list(FIELD_NAMES).index(x) if x in FIELD_NAMES else 99):
        x, y = b.get(k), a.get(k)
        if x == y:
            continue
        name = FIELD_NAMES.get(k, k)
        if k == "accept":
            xa, ya = x or {}, y or {}
            for kk in sorted(set(xa) | set(ya)):
                if xa.get(kk) != ya.get(kk):
                    u = unit.get(kk, " 則")
                    out.append(f"驗收門檻・{NAMES.get(kk, '至少幾則實際問題才判定' if kk == 'min_n' else kk)}：{xa.get(kk, '預設')}{u if kk in xa else ''} → {ya.get(kk, '預設')}{u if kk in ya else ''}")
        elif k == "critical":
            xs = {c.get("text"): c.get("tests") or [] for c in x or [] if isinstance(c, dict)}
            ys = {c.get("text"): c.get("tests") or [] for c in y or [] if isinstance(c, dict)}
            for t in xs:
                if t not in ys:
                    out.append(f"關鍵錯誤清單：拿掉「{_cut(t)}」")
                elif xs[t] != ys[t]:
                    gone, new = [i for i in xs[t] if i not in ys[t]], [i for i in ys[t] if i not in xs[t]]
                    out.append(f"關鍵錯誤「{_cut(t, 20)}」的題目：" + "、".join(filter(None, ["拿掉 " + "、".join(gone) if gone else "", "加上 " + "、".join(new) if new else ""])))
            for t in ys:
                if t not in xs:
                    out.append(f"關鍵錯誤清單：新增「{_cut(t)}」（題目 {'、'.join(ys[t]) or '未指定'}）")
        elif k == "rollback":
            fmt = lambda r: f"{ROLLBACK_METRICS.get(r.get('metric'), r.get('metric'))}" + ("" if r.get("metric") == "critical" else f"{'低於' if r.get('op', '<') == '<' else '高於'} {r.get('value')}%") + f" → {r.get('action', '改回影子試跑')}"  # noqa: E731
            xs, ys = [fmt(r) for r in x or [] if isinstance(r, dict)], [fmt(r) for r in y or [] if isinstance(r, dict)]
            out += [f"回滾條件：拿掉「{r}」" for r in xs if r not in ys] + [f"回滾條件：新增「{r}」" for r in ys if r not in xs]
        elif k == "locked":
            out.append("鎖定驗收標準（之後改門檻要風控法遵核准）" if y and not x else "解除驗收標準鎖定" if x and not y else f"{name}：{_cut(x)} → {_cut(y)}")
        elif isinstance(x, list) or isinstance(y, list):
            xs = [json_s(v) for v in x or []]
            ys = [json_s(v) for v in y or []]
            out += [f"{name}：拿掉「{_cut(v)}」" for v in xs if v not in ys] + [f"{name}：新增「{_cut(v)}」" for v in ys if v not in xs]
        else:
            out.append(f"{name}：{_cut(json_s(x)) if x else '（空）'} → {_cut(json_s(y)) if y else '（空）'}")
    return out or ["需求與驗收卡（格式調整）"]


def json_s(v):
    if isinstance(v, dict):
        return "｜".join(str(x) for x in v.values() if x)
    return str(v)
