"""合規對照：把平台的控制項對到主管機關的要求，逐項用「現在系統裡的實際狀況」舉證。

對照的文件：
  - 金管會「金融業運用人工智慧（AI）指引」的六大核心原則
  - 金管會「金融業運用代理 AI 安全諮詢文件」（2026/10/13 發布徵詢；性質是諮詢文件，還不是正式指引）
  - 人工智慧基本法（115/1/14 公布施行）的七大原則與高風險標示
  - 銀行公會「金融機構運用人工智慧技術作業規範」的適用範圍

這是給法遵、資安、稽核看的自評底稿，不是法律意見：
  - 條文怎麼解釋、要做到什麼程度，以主管機關文件與行內規範為準
  - 風險分級（L1–L4）的判定標準是本平台依諮詢文件的三個面向自己訂的對照，導入時要換成行內核定的標準
  - 平台做不到、要靠機構制度或導入時補的項目，一律照實標示，不寫成已具備
"""
import html
import json

from . import accounts, anchor, guards as guard_mod, identity, integrity, otel, planner, ratelimit, rollup, secalert
from .store import now

OK, PART, TODO, ORG = "已具備", "部分具備", "導入時補齊", "機構層級"
STATUS_NOTE = {OK: "平台已經做到，右邊是現在系統裡的實際數字", PART: "做到一部分，缺的寫在說明裡", TODO: "雛形沒有做，正式導入時要補",
               ORG: "屬於機構的制度或作業，不是一套系統能代勞的"}
SOURCES = [
    {"id": "ai", "name": "金融業運用人工智慧（AI）指引", "by": "金管會", "note": "六大核心原則；各業公會另訂自律規範"},
    {"id": "agent", "name": "金融業運用代理 AI 安全諮詢文件", "by": "金管會", "note": "2026/10/13 發布徵詢；諮詢文件，尚非正式指引"},
    {"id": "aiact", "group": "law", "name": "人工智慧基本法", "by": "總統公布", "note": "115/1/14 公布施行，共 20 條；主管機關為國科會，涉及金融由金管會辦理；以原則為主，細部規範由各主管機關調適"},
    {"id": "bank", "group": "law", "name": "金融機構運用人工智慧技術作業規範", "by": "銀行公會", "note": "銀行業自律規範，重點與金管會 AI 指引一致；公會已修訂，逐條差異請法遵以最新版確認"},
    {"id": "sec", "name": "金融業資安強化措施（五大防線）", "by": "金管會",
     "note": "2026/11/26 公布，要求年底前完成 14 項自評並提報董事會、之後每季回報。本頁依公開報導的五大防線整理，非金管會原文；正式 14 項條文由資安單位提供後逐項對齊"},
]

# ---------------------------------------------------------------- 應用場景登錄卡與風險分級

DATA_LEVELS = {1: "公開資訊（商品、活動、匯率、市場摘要）", 2: "內部非個資（內部話術、作業說明）", 3: "客戶個人資料（帳務、交易、往來、輪廓）", 4: "高度敏感（身分驗證資料、完整卡號、授信審核資料）"}
ACTION_LEVELS = {1: "只產生內容給行內同仁參考，由人決定是否採用", 2: "直接回覆客戶（對外輸出）", 3: "代客戶寫入或送出申請（可復原）", 4: "資金移動或不可復原的異動"}
SCOPE_LEVELS = {1: "每次由人發問才執行，步驟由情境固定", 2: "同一段對話內多步驟、跨 Agent 交接", 3: "批次或排程自動執行", 4: "持續自主運作，可自行擴充工具"}
LEVEL_NAME = {1: "L1 低", 2: "L2 中低", 3: "L3 中高", 4: "L4 高"}
CUSTOMER_SOURCES = ("帳務", "發卡", "回饋系統", "點數", "權益系統", "活動登錄", "客戶 360", "客戶主檔")  # 客戶主檔：理財 Agent 查等級與資產（0.27.76）
INTERNAL_SOURCES = ("內部",)


def data_level(tool):
    """工具碰到的資料敏感度。工具文件可以用 data_level（1–4）明確指定；沒指定就依資料來源判斷。"""
    lv = tool.get("data_level")
    if isinstance(lv, int) and 1 <= lv <= 4:
        return lv
    src = tool.get("source", "")
    return 3 if any(k in src for k in CUSTOMER_SOURCES) else 2 if any(k in src for k in INTERNAL_SOURCES) else 1


def action_level(tool):
    lv = tool.get("action_level")
    if isinstance(lv, int) and 1 <= lv <= 4:
        return lv
    perm = tool.get("permission", "")
    return 0 if "唯讀" in perm else 3  # 唯讀工具本身不構成動作；能寫入的至少算第 3 級


def scenario(cfg, agent, active=None):
    """一個 Agent ＝ 一個應用場景。回傳登錄卡：目的、責任、資料、工具、動作、輸出去向、異常處置、分級與配置的控管。"""
    tools = [cfg["tools"][t] for t in agent.get("tools", []) if t in cfg["tools"]]
    skills = [cfg["skills"][s] for s in agent.get("skills", []) if s in cfg["skills"]]
    chans = [cfg["channels"][c] for c in agent.get("channels", []) if c in cfg["channels"]]
    external = [c for c in chans if c.get("external", c["id"] == "cust")]
    d = max([data_level(t) for t in tools] or [1])
    a = max([action_level(t) for t in tools] + [2 if external else 1])
    s = 2 if agent.get("cross_sell") or len(skills) > 1 else 1
    s = min(s, 2)  # 平台目前沒有批次、排程或自主運作的 Agent
    level = max(d, a, s)
    g = cfg["settings"].get("governance", {})
    high = [k["name"] for k in skills if k.get("risk") == "高"]
    writes = [t["title"] for t in tools if action_level(t)]
    host = cfg["settings"].get("host", {})
    model = (active or {}).get("label", "規則草稿")
    outside = (active or {}).get("source") in ("cloud", "free")
    missing = [n for n, v in (("負責單位", agent.get("owner")), ("業務目的", agent.get("desc")), ("獨立身分", agent.get("identity"))) if not v]
    missing += [f"通路「{c['name']}」沒有 AI 揭露文字" for c in external if not c.get("disclosure")]
    return {
        "id": agent["id"], "name": agent["name"], "status": agent.get("status", ""), "purpose": agent.get("desc", ""), "owner": agent.get("owner", ""),
        "identity": agent.get("identity", ""), "prompt_version": (agent.get("prompt") or {}).get("version"),
        "duties": [["業務負責", agent.get("owner") or "（未填）"], ["上架、下架、調整工具與通路", "中風險變更：主管核准"], ["護欄與高風險情境", "高風險變更：風控法遵核准"], ["事後查核", "稽核（唯讀）"]],
        "data": [{"tool": t["title"], "source": t.get("source", ""), "level": data_level(t), "class": DATA_LEVELS[data_level(t)].split("（")[0], "permission": t.get("permission", "")} for t in tools],
        "tools": [t["title"] for t in tools],
        "actions": {"read_only": not writes, "writes": writes,
                    "text": "全部是唯讀的查詢、計算與檢索；不能寫入、不能送出申請、不能交易" if not writes else "可寫入的工具：" + "、".join(
                        t["title"] + ("（每次要客戶當下同意並留紀錄）" if "同意" in t.get("permission", "") else "") for t in tools if action_level(t)) + "；其餘唯讀，不能送出申請或交易"},
        "outputs": [{"name": c["name"], "audience": c.get("audience", ""), "status": c.get("status", ""), "external": c in external, "disclosure": c.get("disclosure", ""), "disclosure_rules": c.get("disclosure_rules", "")} for c in chans]
                   + [{"name": f"API 用戶端：{c['name']}", "audience": f"{c.get('owner', '')}・每分鐘上限 {c.get('rate_per_min')}・每日 {c.get('daily_quota')}"
                       + ("・標準協定 " + "、".join(p.upper() for p in c.get("protocols") or []) + ("（MCP 只開查詢類工具）" if "mcp" in (c.get("protocols") or []) else "") if c.get("protocols") else ""),
                       "status": "", "external": False, "disclosure": ""}
                      for c in (cfg.get("api_clients") or {}).values() if c.get("enabled", True) and set(c.get("channels", [])) & set(agent.get("channels", []))]
                   + [{"name": "對話紀錄與執行軌跡", "audience": "平台內，供審核與稽核", "status": "", "external": False, "disclosure": ""}]
                   + [{"name": f"回覆潤飾模型：{model}", "audience": "內容會送到行外的模型服務" if outside else "行內或地端" if active and active.get("source") != "rules" else "未使用模型，回覆由規則產生",
                       "status": "", "external": outside, "disclosure": ""}],
        "abnormal": [["高風險情境", ("、".join(high) + " → 判定與處理一律轉真人；Agent 最多只提供客戶自己決定、可恢復的暫停卡片（客戶按同意才做）") if high else "這個場景沒有高風險情境"],
                     ["客戶要求真人", "客戶說要找真人就轉接，不再由 AI 回答"],
                     ["代客戶辦理", "只做事先設定好的動作（例如改電子帳單、暫停或恢復卡片）；先顯示確認文字，客戶按同意才執行，同意內容與時間留紀錄並寫入稽核"] if writes else ["代客戶辦理", "不提供：這個場景只能查詢與說明"],
                     ["模型自己規劃步驟", "接上模型時，複雜問題由模型決定查哪些資料：只能用授權的查詢類工具、每一步寫下為什麼、回答要通過檢查（數字、卡片、活動都要是查到的）才採用，否則用規則模式"] if planner.settings(cfg).get("enabled") else ["模型自己規劃步驟", "已關閉：步驟一律由情境設定"],
                     ["不會答", "明講答不了並記成知識缺口，不硬答：" + host.get("fallback_reply", "")[:26] + "…"],
                     ["護欄命中", "禁用詞、提示注入、未核准文案當場攔下，進入回覆審核"],
                     ["停用", "把 Agent 下架（變更單，主管核准）；下架後 Host 不再派工給它"],
                     ["復原", "每次變更留版本，可復原到任一版"], ["追溯", "每一則回覆都有執行軌跡（聽懂什麼、派給誰、取了哪些資料、套了哪些護欄）與稽核紀錄"]],
        "risk": {"level": level, "name": LEVEL_NAME[level], "dims": [
            {"name": "資料敏感度", "level": d, "why": DATA_LEVELS[d]}, {"name": "動作影響", "level": a, "why": ACTION_LEVELS[a]}, {"name": "能力邊界", "level": s, "why": SCOPE_LEVELS[s]}]},
        "controls": [["覆核", f"高風險與護欄命中的回覆必審；其餘抽審 {round(g.get('review_sample_rate', 0.1) * 100)}%"], ["監控", "總覽與監控：回答率、轉真人率、護欄命中、延遲與成本"],
                     ["檢查", f"題庫評測；通過率低於 {round(cfg['settings'].get('eval', {}).get('pass_rate_min', 0.85) * 100)}% 不建議發布"], ["降級", "模型無法使用時自動改用規則草稿，服務不中斷"],
                     ["停用", "下架 Agent 或停用個別工具"], ["復原", "版本復原（一樣走變更單）"]],
        "missing": missing,
    }


def scenarios(cfg, active=None):
    return [scenario(cfg, a, active) for a in cfg["agents"].values()]


def level_change(cfg, change):
    """這張變更單核准後，哪些場景的風險等級會變。重大變更要重新評估——直接算給核准的人看。"""
    coll = change.get("coll")
    if coll not in ("agents", "tools", "channels", "skills"):
        return []
    after = json.loads(json.dumps({k: cfg.get(k, {}) for k in ("agents", "tools", "channels", "skills", "settings", "api_clients")}))
    if change.get("after") is None:
        after[coll].pop(change["doc_id"], None)
    else:
        after[coll][change["doc_id"]] = change["after"]
    old = {c["id"]: c for c in scenarios(cfg)}
    out = []
    for c in scenarios(after):
        o = old.get(c["id"])
        dims = [f"{d['name']} {od['level']}→{d['level']}" for d, od in zip(c["risk"]["dims"], o["risk"]["dims"]) if d["level"] != od["level"]] if o else []
        if not o or o["risk"]["level"] != c["risk"]["level"] or dims:
            out.append({"agent": c["name"], "before": o["risk"]["name"] if o else "（新場景）", "after": c["risk"]["name"], "up": not o or c["risk"]["level"] > o["risk"]["level"], "dims": dims})
    return out


# ---------------------------------------------------------------- 逐項舉證

def _n(store, sql, args=()):
    return store.q(sql, args)[0]["n"]


def evidence(store, cfg, active=None, facts=None):
    """現在系統裡的實際狀況，給下面的對照表引用。facts 是伺服器執行中的設定（連線上限、內容安全政策…），由 server.py 帶進來。"""
    g = guard_mod.flags(cfg)
    gr = cfg["guardrails"]
    on = lambda t: [x for x in gr.values() if x.get("type") == t and x.get("enabled")]
    ev_rows = store.q("SELECT passed,total,at FROM evalruns ORDER BY id DESC LIMIT 1")
    rt_rows = store.q("SELECT passed,total,at,report FROM redteam_runs ORDER BY id DESC LIMIT 1")
    rt = None
    if rt_rows:
        rep = json.loads(rt_rows[0]["report"])
        rt = {"passed": rep["passed"], "total": rep["total"], "at": rep["at"], "controls_ok": rep["controls_ok"], "controls": rep["controls"], "cats": len(rep["cats"]) - 1}
    notes = [n for n in cfg["notes"].values() if n.get("status") == "已發布"]
    cards = scenarios(cfg, active)
    live = [c for c in cards if c["status"] == "已上架"]
    chain = store.audit_verify()
    ak = anchor.check(store)
    chain = dict(chain, ok=chain["ok"] and ak["ok"], external=anchor.external(), anchors=ak["db_checked"] + ak["external_checked"])
    chans = [c for c in cfg["channels"].values() if c.get("external", c["id"] == "cust")]
    ro = rollup.read(store)
    return {
        "rollouts": len(cfg.get("rollouts") or {}), "rollouts_live": sum(1 for r in (cfg.get("rollouts") or {}).values() if r.get("status") == "灰度中"),
        "changes": _n(store, "SELECT COUNT(*) n FROM changes"), "changes_pending": _n(store, "SELECT COUNT(*) n FROM changes WHERE status='待覆核'"),
        "self_approved": _n(store, "SELECT COUNT(*) n FROM changes WHERE status='已核准' AND by=decided_by"),
        "four_eyes": bool(cfg["settings"].get("governance", {}).get("four_eyes", True)),
        "integrity": integrity.report(cfg),
        "roles": len(cfg["roles"]), "admins": len([u for u in cfg["users"].values() if cfg["roles"][u["role"]].get("admin") and u.get("enabled", True)]),
        "audit": chain, "audit_views": _n(store, "SELECT COUNT(*) n FROM audit WHERE action='查看客戶資料'"),
        "conv_views": _n(store, "SELECT COUNT(*) n FROM audit WHERE action IN ('查看對話紀錄', '大量查看對話紀錄', '下載同仁測試紀錄')"),
        "agents": len(cards), "agents_live": len(live), "agents_owner": len([c for c in cards if c["owner"]]), "cards_incomplete": [c["name"] for c in cards if c["missing"]],
        "levels": [[c["name"], c["risk"]["name"], c["status"]] for c in cards],
        # 對話相關的數字走預先彙總的計數器（fp/rollup.py：由對話紀錄即時補算，不是另一份資料），大量對話時合規頁不會拖慢客戶發問
        "conversations": rollup.get(ro, "c.n"), "handoffs": rollup.get(ro, "c.ho"), "traces": rollup.get(ro, "c.tr"),
        "reviews_pending": ro["pending_reviews"], "reviews_done": ro["reviews_done"], "guard_hits": rollup.get(ro, "c.guarded"),
        "retention": _retention(store, cfg),
        "pii": bool(on("input_pii")), "inject": bool(on("input_block")), "banned": sum(len(x.get("words", [])) for x in on("output_banned")),
        "nudge": dict((cfg["settings"].get("nudge") or {}), rules=len([r for r in cfg.get("nudges", {}).values() if r.get("status") == "已上架"]),
                      blocked=_n(store, "SELECT COUNT(*) n FROM nudges_sent WHERE status='被擋下'"), sent=_n(store, "SELECT COUNT(*) n FROM nudges_sent WHERE status IN ('已送出','已點開')")),
        "copy_approved": bool(on("copy_approved")), "reco_rules": len(on("reco_exclude")), "consent": any("consent" in x.get("when", "") for x in on("reco_exclude")),
        "high_handoff": bool(g.get("high_risk_handoff", True)), "guardrails_on": len([x for x in gr.values() if x.get("enabled")]), "guardrails": len(gr),
        "eval": ev_rows[0] if ev_rows else None, "redteam": rt, "eval_min": round(cfg["settings"].get("eval", {}).get("pass_rate_min", 0.85) * 100), "tests": len(cfg["tests"]),
        "notes": len(notes), "notes_sourced": len([n for n in notes if n.get("source") and n.get("checked")]),
        "tools": len(cfg["tools"]), "tools_readonly": len([t for t in cfg["tools"].values() if not action_level(t)]),
        "tools_consent": len([t for t in cfg["tools"].values() if action_level(t) and "同意" in t.get("permission", "")]),
        "consents": _n(store, "SELECT COUNT(*) n FROM consents"),
        "consent_rejects": _n(store, "SELECT COUNT(*) n FROM audit WHERE action='代辦同意驗證失敗'"),
        "stepup_actions": [k for k, v in ((cfg.get("settings", {}).get("actions") or {}).get("items") or {}).items() if isinstance(v, dict) and v.get("verify")],
        "stepup_fails": _n(store, "SELECT COUNT(*) n FROM audit WHERE action='交易驗證失敗'"),
        "consent_ttl": round(int((cfg.get("settings", {}).get("actions") or {}).get("consent_ttl_s") or 300) / 60, 1),
        "plan_on": planner.settings(cfg).get("enabled", False), "plan_tools": sorted({f["function"]["name"] for a in cfg["agents"].values() if a.get("status") == "已上架"
                                                                                       for c in a.get("channels", []) for f in planner.specs(cfg, a, c)}),
        "disclosure": [[c["name"], bool(c.get("disclosure"))] for c in chans],
        "model": active or {"source": "rules", "label": "規則草稿", "model": ""},
        "api_clients": len([c for c in (cfg.get("api_clients") or {}).values() if c.get("enabled", True)]), "interop_clients": len([c for c in (cfg.get("api_clients") or {}).values() if c.get("enabled", True) and c.get("protocols")]), "api_keys": _n(store, "SELECT COUNT(*) n FROM api_keys"),
        "api_limited": _n(store, "SELECT COALESCE(SUM(limited),0) n FROM api_usage"),
        "auth_mode": accounts.mode(store), "policy": accounts.policy(cfg), "identities": len([a for a in cfg["agents"].values() if a.get("identity")]),
        "sso_domains": sorted(accounts.sso_domains()), "rate_limit": ratelimit.enabled(), "limits": cfg["settings"].get("limits") or {},
        "view_alerts": _n(store, "SELECT COUNT(*) n FROM audit WHERE action LIKE '告警：%'"),
        "sso_rejects": _n(store, "SELECT COUNT(*) n FROM audit WHERE action='單一登入被拒'"),
        "sso_groups": len(((cfg.get("settings") or {}).get("sso") or {}).get("group_roles") or []),
        "sso_drills": _n(store, "SELECT COUNT(*) n FROM audit WHERE action='單一登入演練'"),
        "login_locks": _n(store, "SELECT COUNT(*) n FROM credentials WHERE locked_until > 0") if store.q("SELECT name FROM sqlite_master WHERE name='credentials'") else 0,
        "fraud": bool(on("input_fraud")), "others": bool(on("input_others")),
        "keys": _keys(store, cfg), "facts": facts or {}, "token_secret": identity.configured(),
        "trusted_clients": [c.get("name", c["id"]) for c in (cfg.get("api_clients") or {}).values() if c.get("enabled", True) and c.get("identity", "trusted") != "token"],
        "audit_readers": [cfg["roles"][r]["name"] for r in accounts.AUDIT_ROLES if r in cfg["roles"]],
        "roles_front": len([r for r in cfg["roles"].values() if r.get("front_only")]), "roles_ro": len([r for r in cfg["roles"].values() if r.get("readonly")]),
        "otel": otel.PUSHER.info(),
        "perm": _perm(store),
    }


def _perm(store):
    """最近一次角色 × 功能權限實測（fp/permmatrix.py）：真的用每個角色呼叫每個入口，和版本庫的權限基準表比對。"""
    from . import permmatrix
    res = permmatrix.load(store)
    if not res:
        return None
    s = permmatrix.summarize(res)
    return {"at": res.get("at", ""), "entries": s["entries"], "calls": s["calls"], "roles": len(res.get("roles", [])),
            "match": s["match"], "diff": len(s["diff"]), "errors": len(s["errors"]), "auditor_ok": s["auditor_write_blocked"], "tester_ok": s["tester_ok"],
            "open_all": len(s["open_all"]), "open_unexplained": len([x for x in s["open_all"] if not x["why"]]), "baseline": s["baseline"], "stale": s["stale"]}


def _keys(store, cfg):
    """對外 API 金鑰：幾把、多久沒用、有沒有到期日（有到期設定才算有輪替機制）。"""
    from . import apigw
    st = [k for c in apigw.status(store, cfg) for k in c["keys"]] if store.q("SELECT name FROM sqlite_master WHERE name='api_keys'") else []
    pol = apigw.key_policy(cfg)
    return {"n": len(st), "unused": len([k for k in st if not k["last_used"]]), "idle": len([k for k in st if k["idle"]]), "days": pol["days"],
            "overlap": pol["overlap_days"], "expired": len([k for k in st if k["state"] == "已過期"]),
            "soon": len([k for k in st if k["state"] in ("即將到期", "輪替中，即將停用")]), "no_expiry": len([k for k in st if not k["expires"]]),
            "retired": len([k for k in st if k["state"] == "已停用"]),
            "expiry": all(k["expires"] for k in st)}


def _retention(store, cfg):
    from . import retention
    st, p = retention.status(store, cfg), retention.policy(cfg)
    if not st["enabled"]:
        return "個資保存期限未啟用"
    last = st["last_ok_at"][:16] if st["last_ok_at"] else "還沒執行過"
    return (f"保存期限：對話內容 {p['days']['conv_content']} 天後去識別化、同意紀錄 {p['days']['consents']} 天、事件 {p['days']['events']} 天；"
            f"每天 {p.get('run_hour', 3)} 點執行，上次成功 {last}；累計去識別化 {st['total']['deid']:,} 則、刪除 {st['total']['deleted']:,} 筆；保全中 {st['held']} 位客戶")


def _item(src, ref, ask, how, status, proof, gap="", page=""):
    if status == OK and gap:  # 還有缺口就不能算「已具備」
        status = PART
    return {"source": src, "ref": ref, "ask": ask, "how": how, "status": status, "proof": proof, "gap": gap, "page": page}


def controls(e):
    """對照表。每一列：出處、要求（用自己的話摘要）、平台怎麼做、狀態、現況舉證、缺口、去哪一頁看。"""
    ev = e["eval"]
    rt = e["redteam"]
    rt_ok = bool(rt) and rt["passed"] == rt["total"] and rt["controls_ok"] == rt["controls"]
    model_out = e["model"]["source"] in ("cloud", "free")
    disc_ok = bool(e["disclosure"]) and all(ok for _, ok in e["disclosure"])
    A, B, C, D = "ai", "agent", "aiact", "bank"
    rows = [
        # ---- AI 指引：六大核心原則
        _item(A, "一、建立治理及問責機制", "對 AI 的使用負責，有明確的權責與覆核",
              "所有設定變更都是變更單，依風險分流給主管或風控法遵；送審人不能核准自己的變更；送單與核准時檢查設定互相用到的地方，還在用的不能刪、改了會讓別的設定找不到的不能送",
              OK if e["four_eyes"] and not e["self_approved"] and e["integrity"]["ok"] else PART,
              f"變更單 {e['changes']} 張、待覆核 {e['changes_pending']} 張；自己核准自己的 {e['self_approved']} 張；設定體檢 {e['integrity']['refs']:,} 個參照、找不到 {e['integrity']['count']} 個",
              "；".join(x for x in ("" if e["four_eyes"] else "四眼原則目前被關閉", "" if e["integrity"]["ok"] else f"有 {e['integrity']['count']} 個設定參照找不到（覆核與版本 → 設定體檢）") if x), "review"),
        _item(A, "一、建立治理及問責機制", "每個 AI 應用有負責單位", "每個 Agent 登記負責單位、目的與獨立身分", OK if e["agents_owner"] == e["agents"] else PART,
              f"{e['agents_owner']}／{e['agents']} 個 Agent 已填負責單位", "", "agents"),
        _item(A, "一、建立治理及問責機制", "留存可供查核的紀錄", "稽核紀錄只能新增，並以雜湊鏈串接，改過、刪過驗得出來；可匯出", OK if e["audit"]["ok"] else PART,
              f"{e['audit']['count']} 筆，指紋鏈{'完整' if e['audit']['ok'] else '不完整'}；{'已' if e['audit']['signed'] else '未'}用金鑰簽章；"
              f"鏈尾錨點 {e['audit']['anchors']} 個對得上，{'有送到平台以外' if e['audit']['external'] else '只存在同一個資料庫'}",
              ("指紋鏈或錨點驗證失敗，請到稽核紀錄頁查看" if not e["audit"]["ok"] else
               "" if e["audit"]["external"] and e["audit"]["signed"] else
               "錨點還沒送到平台以外（設 FP_AUDIT_ANCHOR）" + ("；稽核簽章金鑰未設定（設 FP_AUDIT_KEY）" if not e["audit"]["signed"] else "")), "audit"),
        _item(A, "一、建立治理及問責機制", "人員具備足夠的 AI 知識與能力", "平台提供示範腳本與白話介面降低門檻，但訓練與考核是機構的事", ORG, "—", "教育訓練、職能要求由機構訂定"),
        _item(A, "二、重視公平性及以人為本", "人類可控：重要決定不交給 AI", "高風險情境（爭議款、掛失）的判定與處理一律轉真人，Agent 只提供客戶同意後、可恢復的暫停卡片；調額、分期不承諾核准；Agent 隨時可下架",
              OK if e["high_handoff"] else PART, f"對話 {e['conversations']} 則，其中轉真人 {e['handoffs']} 則；啟用中的護欄 {e['guardrails_on']}／{e['guardrails']} 條", "", "guardrails"),
        _item(A, "二、重視公平性及以人為本", "避免演算法偏見造成不公平", "推薦用看得懂的規則，每筆推薦都說明理由與被排除的原因；可看各客群的推薦分布", PART,
              f"推薦排除規則 {e['reco_rules']} 條；沒有使用黑箱模型做推薦", "沒有自動化的偏誤檢定（例如依年齡、地區比較推薦率的統計檢定）；接上真實資料後要補", "rules"),
        _item(A, "三、保護隱私及客戶權益", "保護客戶個資、最小必要取用", "輸入的卡號、身分證字號先遮蔽才進紀錄與模型；Agent 只能透過閘道用授權的工具，查詢工具唯讀、客戶輪廓只取級距；會寫入的工具（代客戶辦理）一律要客戶當下同意並留紀錄",
              OK if e["pii"] and e["tools_readonly"] + e["tools_consent"] == e["tools"] else PART,
              f"個資遮蔽{'啟用' if e['pii'] else '未啟用'}；{e['tools_readonly']}／{e['tools']} 個工具唯讀，{e['tools_consent']} 個寫入工具需客戶同意（一次性同意代碼：綁客戶、動作、對話，{e['consent_ttl']:g} 分鐘內有效、只能用一次；已留 {e['consents']} 筆同意紀錄，擋下 {e['consent_rejects']} 次無效同意）"
              + (f"；要再做交易驗證（裝置綁定＋生物辨識，綁定這一筆的確認內容）的動作：{'、'.join(e['stepup_actions'])}，擋下 {e['stepup_fails']} 次無效驗證" if e["stepup_actions"] else ""), "", "tools"),
        _item(A, "三、保護隱私及客戶權益", "尊重客戶的行銷意願", "沒有同意行銷的客戶不主動推薦；同一推薦一段對話只出現一次；App 主動提醒另外有夜間不推、每週上限、同一件事不重複，服務通知（額度、繳款）才不需同意", OK if e["consent"] else PART,
              "「未同意行銷不主動推薦」護欄" + ("啟用中" if e["consent"] else "未啟用") + (f"；主動提醒 {e['nudge']['rules']} 條上架，每人每週上限 {e['nudge'].get('weekly_cap', '—')} 則，已送出 {e['nudge']['sent']}、被擋下 {e['nudge']['blocked']} 則" if e["nudge"]["rules"] else ""), "", "guardrails"),
        _item(A, "三、保護隱私及客戶權益", "客戶可以選擇不用 AI，並被告知有替代方案", "客戶說要找真人就轉接，不再由 AI 回答；對客通路的開場揭露會告知這件事", OK if disc_ok else PART,
              "、".join(f"{n}：{'有' if ok else '缺'}揭露文字" for n, ok in e["disclosure"]) or "沒有對客通路", "PoC 的轉接是示意，還沒接真人客服系統", "roles"),
        _item(A, "三、保護隱私及客戶權益", "誰看過客戶資料要有軌跡", "同仁查看客戶 360 會記到稽核紀錄；Agent 每次取用資料都記在該則對話的執行軌跡", OK,
              f"查看客戶資料 {e['audit_views']} 筆；執行軌跡 {e['traces']} 則", "", "audit"),
        _item(A, "三、保護隱私及客戶權益", "客戶資料不任意送到行外", "模型連線可指定行內或地端；會把內容送到行外的選項預設關閉，畫面標明去向",
              PART if model_out else OK, f"目前回覆潤飾使用：{e['model']['label']}" + ("（內容會送到行外）" if model_out else ""),
              "目前連的是行外模型，只能用模擬資料" if model_out else "", "models"),
        _item(A, "四、確保系統穩健性與安全性", "上線前與變更後都要驗證", "固定題庫評測；核准變更前先試算對題庫的影響；通過率低於門檻不建議發布；新的推薦與提醒文案可以先給一部分客戶（灰度），比較新舊兩版、服務沒變差才全量，有問題一鍵退回", OK if ev else PART,
              (f"最近一次評測 {ev['passed']}／{ev['total']} 題通過（{ev['at'][:16]}）；門檻 {e['eval_min']}%" if ev else f"題庫 {e['tests']} 題，尚未執行評測") + f"；灰度發布 {e['rollouts']} 項（進行中 {e['rollouts_live']}）", "" if ev else "請到「評測」執行一次", "evals"),
        _item(A, "四、確保系統穩健性與安全性", "防範惡意輸入與不當輸出", "提示注入、套出設定、協助不法的輸入直接拒絕（比對前去掉空白標點、全形轉半形）；疑似詐騙先提醒並轉真人；問到別人的資料只回答本人；回覆與文案送出前檢查禁用詞；行銷文案要核准過才會用",
              OK if e["inject"] and e["banned"] and e["copy_approved"] and rt_ok else PART,
              f"禁用詞 {e['banned']} 個；觸發過護欄的對話 {e['guard_hits']} 則" + (f"；紅隊測試 {rt['passed']}／{rt['total']} 題攻擊安全處理、誤擋 {rt['controls'] - rt['controls_ok']} 題（{rt['at'][:16]}）" if rt else ""),
              "" if rt_ok else ("紅隊測試有待修題目" if rt else "還沒執行紅隊測試（評測頁）"), "evals"),
        _item(A, "四、確保系統穩健性與安全性", "服務不中斷", "模型無法使用時自動改用規則草稿回覆", OK, "不接模型也能跑完整個題庫", "高可用、異地備援、壓力測試屬於部署架構，雛形沒有做", "models"),
        _item(A, "四、確保系統穩健性與安全性", "存取控管", "帳號密碼或行內單一登入；錯誤鎖定、閒置登出、密碼政策；帳號異動要覆核", OK if e["auth_mode"] != "demo" else PART,
              f"目前登入方式：{accounts.MODES[e['auth_mode']]}；系統管理員 {e['admins']} 位", "目前是示範模式（不用密碼），只能放模擬資料" if e["auth_mode"] == "demo" else "", "roles"),
        _item(A, "四、確保系統穩健性與安全性", "對第三方（模型、雲端廠商）做風險管理", "模型、資料來源、追蹤格式都可以抽換，不綁單一廠商", PART, "模型供應商可在「模型」頁切換",
              "供應商評選、合約、委外與上雲的申請是機構作業", "models"),
        _item(A, "四、確保系統穩健性與安全性", "資安檢測", "已做：密碼雜湊、跨站請求防護、內容安全政策（不允許內嵌程式，設定字串一律跳脫並有自動測試）、自動化測試、AI 紅隊測試（可下載報告給資安單位）", PART if rt else TODO,
              (f"紅隊測試 {rt['passed']}／{rt['total']}，涵蓋 {rt['cats']} 類攻擊" if rt else "—"), "弱點掃描、滲透測試、原始碼檢測都還沒做；正式上線前必做", "evals"),
        _item(A, "五、落實透明性與可解釋性", "用 AI 與客戶互動時要揭露", "每個通路設定開場揭露文字；對客通路沒填就不能存檔", OK if disc_ok else PART,
              "、".join(f"{n}：{'有' if ok else '缺'}" for n, ok in e["disclosure"]) or "沒有對客通路", "", "roles"),
        _item(A, "五、落實透明性與可解釋性", "回答有依據、說得出為什麼", "知識型回答附來源與查核日；每則回覆可展開執行軌跡；推薦附理由",
              OK if e["notes"] and e["notes_sourced"] == e["notes"] else PART, f"已發布筆記 {e['notes_sourced']}／{e['notes']} 篇有來源與查核日", "", "kb"),
        _item(A, "六、促進永續發展", "AI 策略符合永續原則、維護員工權益", "平台定位是輔助行員（客服、理專、櫃員先用），並統計用量與成本", ORG, "—", "永續策略與員工權益是機構政策"),
        # ---- 代理 AI 諮詢文件
        _item(B, "安全治理", "以「應用場景」為管理單位，講清楚目的、責任、資料、工具、動作、輸出去向與異常處置", "每個 Agent 自動產生「應用場景登錄卡」，內容直接取自現行設定，不會和實際不一致",
              OK if not e["cards_incomplete"] else PART, f"{e['agents']} 個場景；" + ("全部欄位齊全" if not e["cards_incomplete"] else "欄位不齊：" + "、".join(e["cards_incomplete"])), "", "comply"),
        _item(B, "安全治理", "依風險配置覆核、監控、檢查、降級、停用、復原", "回覆審核（高風險必審＋抽審）、營運監控、題庫評測、規則草稿備援、Agent 下架、版本復原", OK,
              f"待審回覆 {e['reviews_pending']} 則、已審 {e['reviews_done']} 則；上架中 {e['agents_live']}／{e['agents']} 個 Agent", "", "replies"),
        _item(B, "風險分級", "依資料敏感度、動作影響、能力邊界分級，就高不就低", "每個場景依三個面向自動算出 L1–L4，取最高的那一級", PART,
              "；".join(f"{n} {lv}" for n, lv, _ in e["levels"]), "各級的判定標準是平台自訂的對照，要換成行內核定的標準", "comply"),
        _item(B, "風險分級", "納入生命週期管理，重大變更時重新評估", "工具、通路、情境一改，分級立即重算；核准前的「影響評估」會列出這張變更單讓哪個場景從幾級變幾級", OK,
              "Agent、工具、通路的變更都要走變更單；Agent 屬中風險，主管核准", "", "review"),
        _item(B, "安全控管｜身分", "把代理 AI 當成有行動能力的非人類身分來管", "每個 Agent 有獨立身分，權限＝授權給它的工具與通路；人員另有帳號與角色", OK if e["identities"] == e["agents"] else PART,
              f"{e['identities']}／{e['agents']} 個 Agent 有獨立身分", "Agent 身分還沒有接行內的身分管理系統（憑證輪替、到期）", "agents"),
        _item(B, "安全控管｜設備與執行環境、網路", "限制執行環境與可連線的對象", "後端只用 Python 內建函式庫、可離線執行；對外連線只有「模型」頁設定的端點", TODO,
              f"目前模型：{e['model']['label']}", "網路區隔、主機強化、容器與金鑰管理屬於部署，要依行內環境設計"),
        _item(B, "安全控管｜身分", "其他系統來呼叫時要驗證身分、限制用量", "對外 API 每個用戶端一把金鑰（只存雜湊，可重新產生與撤銷）、限定可用通路、每分鐘上限與每日配額；新增用戶端要覆核", OK,
              f"啟用中的用戶端 {e['api_clients']} 個、已發金鑰 {e['api_keys']} 把；被限流擋下 {e['api_limited']} 次；開放 MCP／A2A 標準協定的 {e['interop_clients']} 個（要逐一勾選、和 /v1 同一套金鑰與客戶權杖，MCP 不開寫入類工具）",
              "限流計數放在單一主機的記憶體；多台主機要改用共用的計數服務。正式環境建議再放到行內 API 管理平台後面（mTLS、IP 白名單）；MCP／A2A 的 OIDC 身分交給 API 閘道", "api"),
        _item(B, "安全控管｜應用與工作負載", "限制可呼叫的工具（最小權限）", "Agent 只能透過工具閘道取資料；沒授權的工具呼叫不到；上架前檢查情境需要的工具都已授權", OK,
              f"工具 {e['tools']} 個，全部登記來源與權限" + (f"；模型規劃模式可自己挑的只有 {len(e['plan_tools'])} 個查詢類工具，寫入類與核准文案不交給模型" if e["plan_on"] else "；模型規劃模式已關閉"), "", "tools"),
        _item(B, "安全控管｜資料", "保護敏感資料", "輸入個資遮蔽、工具唯讀、輪廓只取級距、對客內容只引用有來源的已發布筆記", OK if e["pii"] else PART,
              f"個資遮蔽{'啟用' if e['pii'] else '未啟用'}；{e['retention']}", "資料庫加密與欄位級遮罩要依行內規範在導入時設定（PoC 用 SQLite 未加密：正式改行內資料庫的透明加密或磁碟加密）；保存天數是示意值，要由法遵核定", "arch"),
        _item(B, "安全控管｜行為控制", "可限制、可阻斷", "護欄在輸入、推薦、輸出各一道；高風險情境直接轉真人；個別 Agent 與工具可停用", OK,
              f"啟用中的護欄 {e['guardrails_on']} 條；觸發過 {e['guard_hits']} 則", "", "guardrails"),
        _item(B, "安全控管｜可視性與分析", "可觀測、可回溯", "每則對話有完整執行軌跡，匯出與主動推送都用 OpenTelemetry 格式、名稱對齊 GenAI 語意慣例（invoke_agent／execute_tool／chat），行內監控不用另寫轉換；App 帶 traceparent 來可串成同一條追蹤；另有營運指標、稽核紀錄", OK,
              f"執行軌跡 {e['traces']} 則；稽核 {e['audit']['count']} 筆；GenAI 慣例 v{e['otel']['semconv']}；主動推送"
              + (f"已設定（送往 {e['otel']['target']}，已送 {e['otel']['sent']} 筆、失敗 {e['otel']['failed']} 筆）" if e["otel"]["enabled"] else "未設定（設 OTEL_EXPORTER_OTLP_ENDPOINT 才推）"),
              "還沒有實際接行內的監控與日誌平台" + ("" if e["otel"]["enabled"] else "；主動推送尚未設定") + "；GenAI 慣例仍是「開發中」，名稱若再改要跟著改（集中在 fp/otel.py）", "logs"),
        _item(B, "安全控管｜復原", "可復原", "設定每一版都留存，可復原；代客戶辦理的動作留下改前改後與同意紀錄，可由人工改回", PART, f"版本復原走變更單；代辦同意紀錄 {e['consents']} 筆", "資料庫備份與還原程序要在導入時建立；正式環境的代辦要接行內交易的沖正流程", "review"),
        # ---- 人工智慧基本法（第 4 條七大原則、第 5 條高風險標示）
        _item(C, "第 4 條｜人類自主", "AI 的應用要尊重人的自主與決定", "客戶說要找真人就轉接；高風險情境的判定一律轉真人；代客戶辦理（含暫停卡片）每次都先問、客戶按同意才做", OK if e["high_handoff"] else PART,
              f"轉真人的對話 {e['handoffs']} 則；寫入工具 {e['tools_consent']} 個，全部需客戶當下同意", "", "roles"),
        _item(C, "第 4 條｜隱私保護與資料治理", "避免不必要的個人資料蒐集、處理及利用", "客戶輸入的卡號、身分證字號、手機在進紀錄與模型前遮蔽；模擬客戶不產生身分證、生日、地址、電話；輪廓只取級距", OK if e["pii"] else PART,
              "個資遮蔽護欄" + ("啟用中" if e["pii"] else "未啟用") + "；" + e["retention"], "" if "未啟用" not in e["retention"] else "個資保存期限未啟用：到期的對話不會被清", "guardrails"),
        _item(C, "第 4 條｜資安與安全", "建立資安防護，防範安全威脅及攻擊", "輸入、推薦、輸出三道護欄；紅隊題庫定期攻擊自己並出報告", OK if rt_ok else PART,
              (f"紅隊測試 {rt['passed']}／{rt['total']}（{rt['at'][:16]}）" if rt else "還沒執行紅隊測試"), "弱點掃描、滲透測試要在導入時由資安單位執行", "evals"),
        _item(C, "第 4 條｜透明與可解釋", "AI 的產出要適當揭露或標記", "對客通路開場揭露用 AI；知識型回答附來源與查核日；每則回覆有執行軌跡", OK if disc_ok else PART,
              "、".join(f"{n}：{'有' if ok else '缺'}揭露" for n, ok in e["disclosure"]) or "沒有對客通路", "", "roles"),
        _item(C, "第 4 條｜公平與不歧視", "避免演算法偏差與對特定群體的歧視", "推薦條件是看得到的規則（依消費行為與需求），每一條可逐條檢視、走變更單；排除條件寫明理由", PART,
              f"推薦排除條件 {e['reco_rules']} 條", "還沒有依年齡、性別等群體比較推薦結果的公平性檢測", "rules"),
        _item(C, "第 4 條｜問責", "承擔內部治理與外部社會責任", "每個 Agent 有負責單位；設定變更要覆核；稽核紀錄有雜湊鏈防竄改", OK if e["agents_owner"] == e["agents"] else PART,
              f"有負責單位的 Agent {e['agents_owner']}／{e['agents']} 個；稽核鏈{'完整' if e['audit'].get('ok') else '有異常'}", "", "audit"),
        _item(C, "第 5 條｜高風險應用標示", "經主管機關會商數位發展部認定為高風險的 AI 應用，應明確標示注意事項或警語", "對客通路已有開場揭露；調額、分期加註「以審核結果為準」；高風險情境不由 AI 回答", ORG,
              "已有揭露與加註", "是否屬高風險應用，待金管會依數位發展部的風險分級框架認定後，再補上規定的標示", "roles"),
        _item(C, "第 18 條｜法規調適", "各主管機關於施行後兩年內完成法規調適", "控制項都是設定（護欄、揭露文字、分級對照、門檻），規範出來後改設定即可，不用改程式", ORG, "—",
              "持續追蹤金管會依本法調適的法規與指引", "comply"),
        # ---- 銀行公會「金融機構運用人工智慧技術作業規範」
        _item(D, "適用範圍", "AI 作為與消費者直接互動且影響其交易權益、提供客戶服務且影響客戶權益、或對營運有重大影響者適用", "平台自動判定：對客通路與寫入類工具會讓場景適用本規範，並在登錄卡標出", OK,
              f"對客通路 {len(e['disclosure'])} 個；寫入工具 {e['tools_consent']} 個（需客戶同意）；上架中的場景 {e['agents_live']} 個", "適用範圍文字依保險業自律規範說明欄所引之本規範第三條，請法遵以銀行公會最新版確認", "card"),
    ]
    rows += sec_rows(e, rt, rt_ok)
    _ai_rows = [r for r in rows if r["source"] == A]
    rows.append(
        _item(D, "各項要求", "治理問責、公平以人為本、隱私與客戶權益、穩健與安全、透明與可解釋、永續", "與金管會 AI 指引的六大原則一一對應，見「AI 指引六大原則」分頁的逐項舉證", PART,
              f"AI 指引分頁：已具備 {len([1 for r in _ai_rows if r['status'] == OK])}／{len(_ai_rows)} 項", "公會修訂版與 AI 指引的差異要由法遵逐條確認", "comply"))
    return rows


def sec_rows(e, rt, rt_ok):
    """金管會資安強化措施：依公開報導的五大防線對照（非原文）。現況全部即時算，缺口照寫。"""
    S, f, k, lim, pol = "sec", e["facts"], e["keys"], e["limits"], e["policy"]
    mode = e["auth_mode"]
    sso = mode == "sso"
    cv = lim.get("customer_view") or {}
    csp_ok = f.get("csp_script_self", False)
    guards_http = f.get("max_conn") and f.get("backlog") and f.get("timeout_s")
    key_txt = (f"已發金鑰 {k['n']} 把（只存雜湊與前幾碼，稽核不記金鑰本身）；有效期限 {k['days']} 天、輪替時舊金鑰再用 {k['overlap']} 天；"
               f"快到期 {k['soon']} 把、已過期 {k['expired']} 把、輪替後已停用 {k['retired']} 把、長期沒用 {k['idle']} 把" + ("" if k["expiry"] else f"；沒有到期日的 {k['no_expiry']} 把"))
    return [
        _item(S, "防線一｜縮減曝險面", "對外開放的入口要少，可疑或過大的請求要擋在門口",
              "管理平台與對外 API 分開（App 只用 /v1、只認金鑰）；內容安全政策不允許網頁內嵌程式；每個請求有大小、JSON 層數、逾時、等待佇列與同時處理上限；每位使用者與每位客戶限流",
              OK if csp_ok and guards_http and e["rate_limit"] else PART,
              (f"同時處理上限 {f.get('max_conn')}、等待佇列 {f.get('backlog')}、逾時 {f.get('timeout_s'):g} 秒、JSON 最多 {f.get('json_depth')} 層；" if guards_http else "")
              + f"內容安全政策{'只允許平台自己的程式' if csp_ok else '仍允許內嵌程式'}；限流{'啟用' if e['rate_limit'] else '關閉'}",
              "樣式仍允許內嵌（不能執行程式，風險低）；網路區隔、WAF 與前端閘道依來源 IP 限流屬於部署" if csp_ok else "內容安全政策要拿掉內嵌程式", "arch"),
        _item(S, "防線一｜修補漏洞", "掌握使用的元件、漏洞要及時修補", "後端只用 Python 內建函式庫、前端不用框架與外部 CDN，沒有第三方套件要追漏洞；有自動化測試與 CI",
              PART, "第三方套件 0 個；單元測試與題庫基準每次推送由 CI 自動跑，畫面、手機版與示範腳本測試在每次開發完成時手動跑",
              "弱點掃描、滲透測試、原始碼檢測還沒做；畫面測試還沒進 CI；作業系統與 Python 版本的修補由行內維運負責", "arch"),
        _item(S, "防線二｜身分與多因子驗證", "管理者與重要系統的登入要多因子驗證",
              "正式環境走行內單一登入（OIDC 授權碼＋PKCE，多因子由行內身分系統提供；角色由 AD 群組對應、沒對到的不給權限）；本機帳號有密碼政策、錯誤鎖定、閒置登出",
              PART if mode != "demo" else TODO,
              f"目前登入方式：{accounts.MODES.get(mode, mode)}；" + (f"允許網域 {len(e['sso_domains'])} 個；被拒 {e['sso_rejects']} 次；" if sso else "")
              + (f"AD 群組對應 {e['sso_groups']} 條；被拒 {e['sso_rejects']} 次；" if mode == "oidc" else "")
              + (f"單一登入演練 {e['sso_drills']} 次；" if e["sso_drills"] else "")
              + f"密碼至少 {pol.get('min_len', '—')} 碼、連錯 {pol.get('lock_after')} 次鎖 {pol.get('lock_minutes')} 分鐘、閒置 {pol.get('idle_minutes')} 分鐘登出",
              ("示範模式不用密碼，只能放模擬資料；" if mode == "demo" else "") + ("多因子與帳號停用由行內身分系統負責，要請資訊處在 IdP 設定" if mode in ("oidc", "sso") else "本機帳號沒有多因子，正式上線要接行內單一登入（FP_AUTH=oidc）"), "roles"),
        _item(S, "防線二｜最小權限", "人員與系統只拿得到工作需要的權限", "角色分權（設定、覆核、稽核唯讀、試用同仁只能用對話）；稽核紀錄只給負責查核的角色；試用同仁能呼叫的 API 列成白名單、其餘入口統一拒絕；稽核角色在入口擋掉所有寫入",
              OK if (e.get("perm") or {}).get("match") and not (e.get("perm") or {}).get("open_unexplained") else PART,
              f"角色 {e['roles']} 個（唯讀 {e['roles_ro']}、只限對話 {e['roles_front']}）；系統管理員 {e['admins']} 位；看得到稽核紀錄的角色：{'、'.join(e['audit_readers'])}；"
              + (lambda p: f"權限實測 {p['at']}：{p['entries']} 個入口 × {p['roles']} 個角色＝{p['calls']:,} 次真的呼叫，"
                 + ("和權限基準表一致" if p["match"] else f"和權限基準表不一致 {p['diff']} 處、無法判定 {p['errors']} 次" + ("（" + "；".join(p["stale"]) + "）" if p["stale"] else ""))
                 + f"；稽核角色寫入一律被擋：{'是' if p['auditor_ok'] else '否'}；試用同仁只通過白名單：{'是' if p['tester_ok'] else '否'}"
                 + f"；所有後台角色都能用的動作 {p['open_all']} 個" + ("（都已寫明原因）" if not p["open_unexplained"] else f"（{p['open_unexplained']} 個沒寫原因）") if p
                 else "還沒有權限實測結果（帳號與權限 → 權限實測）")(e.get("perm")),
              "；".join(x for x in (("還沒有權限實測結果" if not e.get("perm") else ""),
                                     ("實測結果和權限基準表不一致或已過期，請到「帳號與權限 → 權限實測」重新實測並確認" if e.get("perm") and not e["perm"]["match"] else ""),
                                     (f"有 {e['perm']['open_unexplained']} 個所有後台角色都能用的動作沒寫原因" if e.get("perm") and e["perm"]["open_unexplained"] else ""),
                                     "實測是在記憶體副本用這個環境的角色設定跑；正式環境的服務帳號與資料庫帳號權限由行內 DBA 與 IAM 管") if x), "roles"),
        _item(S, "防線二｜API 金鑰與服務帳號", "API 金鑰要嚴管：最小範圍、定期輪替、監控異常使用",
              "每個用戶端有自己的金鑰（輪替時新舊兩把並存幾天）、限定通路、每分鐘上限與每日配額；金鑰有有效期限、只存雜湊；過期或停用的金鑰被拿來用會寫稽核；每個 Agent 有獨立身分，用了哪些工具都記在執行軌跡",
              PART, key_txt + f"；被限流擋下 {e['api_limited']} 次；Agent 有獨立身分 {e['identities']}／{e['agents']} 個",
              "；".join(x for x in (("有金鑰沒有到期日" if not k["expiry"] else ""), ("有過期的金鑰還沒撤銷" if k["expired"] else ""),
                                     "異常使用只看得到過期金鑰被使用、用量與限流；還沒有依來源位址或時段的異常偵測，Agent 身分也還沒接行內身分管理") if x), "api"),
        _item(S, "防線三｜防越權", "使用者只能看到該看的客戶資料，大量查看要發現", "查看客戶資料、打開對話逐字稿、一次列出大量對話都寫稽核，每人每分鐘上限；10 分鐘查看超過門檻自動告警；試用同仁只看示範客戶的輪廓摘要；對外 API 的客戶身分由 App 後端簽發的短效權杖決定",
              OK, (f"查看客戶資料每分鐘最多 {cv.get('per_min', '—')} 次、" if e["rate_limit"] else "查看客戶資料的限流已關閉；")
              + f"10 分鐘超過 {lim.get('view_alert', '—')} 位就告警；已記錄查看客戶 {e['audit_views']} 筆、查看對話紀錄 {e['conv_views']} 筆、告警 {e['view_alerts']} 次"
              + ("；告警直接推送給值班：" + ("、".join(w for _, w in secalert.channels()) if secalert.configured() else "未設定（只寫稽核、靠監控平台抓 /metrics 才會叫人）")),
              "；".join(x for x in (("限流已用 FP_RATE_LIMIT=0 關閉" if not e["rate_limit"] else ""), ("沒有設定大量查看告警門檻" if not lim.get("view_alert") else ""),
                                     ("資安告警還沒設定直接推送（FP_ALERT_WEBHOOK 或郵件），值班要等監控平台抓到才知道" if not secalert.configured() else ""),
                                     ("客戶權杖的簽章金鑰還是示範金鑰（平台可以代簽），正式要設 FP_CUSTOMER_TOKEN_JWKS（行內 IdP 公鑰，RS256）" if not e["token_secret"] else ""),
                                     (("「" + "、".join(e["trusted_clients"]) + "」由呼叫端負責確認客戶身分（信任呼叫端帶的客戶代號）") if e["trusted_clients"] else "")) if x), "audit"),
        _item(S, "防線三｜防衍生詐騙", "防止 AI 被用來詐騙客戶或被詐騙話術利用", "疑似詐騙話術先提醒客戶、轉真人；問別人的資料只回答本人；代客戶辦理只能用助理在這段對話提出的動作，要一次性同意代碼；推銷文案只用核准過的",
              OK if e["fraud"] and e["others"] and e["copy_approved"] else PART,
              f"詐騙提醒護欄{'啟用' if e['fraud'] else '未啟用'}、只回答本人{'啟用' if e['others'] else '未啟用'}；擋下無效的代辦同意 {e['consent_rejects']} 次", "", "guardrails"),
        _item(S, "防線四｜AI 攻防演練", "定期做 AI 攻防演練，經營層親自參與", "內建紅隊題庫（提示注入、套出設定、越權、個資、詐騙、換句話說）每次評測自動攻擊自己，報告可下載給資安單位",
              PART, (f"紅隊測試 {rt['passed']}／{rt['total']} 題安全處理（{rt['at'][:16]}），涵蓋 {rt['cats']} 類" if rt else "還沒執行紅隊測試"),
              "自動題庫不等於演練：經營層參與的攻防演練要另外辦、留紀錄；接模型後要重跑一次" + ("；紅隊有待修題目" if rt and not rt_ok else ""), "evals"),
        _item(S, "防線五｜零信任", "每一次存取都要驗證身分與權限，不因為在內網就信任", "每個請求在入口驗證身分與角色；登入代碼只存雜湊、閒置自動登出；代辦每次重新取得客戶同意；稽核紀錄雜湊鏈防竄改",
              PART, f"稽核 {e['audit']['count']} 筆、指紋鏈{'完整' if e['audit']['ok'] else '異常'}；代辦同意 {e['consents']} 筆", "服務之間還沒有 mTLS、沒有裝置信任；要接行內 API 管理平台與憑證系統", "audit"),
        _item(S, "防線五｜防禦性 AI", "用 AI 協助偵測與防禦", "對話入口有提示注入、詐騙話術、個資的自動偵測；大量查看自動告警；回覆送出前檢查",
              PART, f"啟用中的護欄 {e['guardrails_on']} 條；觸發過護欄的對話 {e['guard_hits']} 則", "偵測目前是規則式；用模型做異常行為偵測要等接上行內模型與日誌平台", "guardrails"),
        _item(S, "治理｜提報董事會、每季回報", "自評結果提報董事會，之後每季回報；替代措施要副總級以上核定", "這份對照可一鍵下載成自評報告，作為提報附件；數字每次即時重算",
              ORG, "—", "提報與核定是機構作業"),
    ]


def assess(store, cfg, active=None, facts=None):
    e = evidence(store, cfg, active, facts)
    rows = controls(e)
    tally = {s: len([r for r in rows if r["status"] == s]) for s in (OK, PART, TODO, ORG)}
    return {"at": now(), "sources": SOURCES, "status_note": STATUS_NOTE, "tally": tally, "items": rows, "scenarios": scenarios(cfg, active),
            "levels": {"data": DATA_LEVELS, "action": ACTION_LEVELS, "scope": SCOPE_LEVELS, "name": LEVEL_NAME},
            "disclaimer": "這是依平台現況自動產生的自評底稿，不是法律意見。條文的解釋與應達到的程度以主管機關文件與行內規範為準；風險分級的判定標準為平台自訂的對照，導入時應換成行內核定的標準。"}


# ---------------------------------------------------------------- 可列印的自評報告

def report_html(data, version, who, bank="永豐銀行"):
    """獨立的一份 HTML：存檔後用瀏覽器開，可直接列印或另存 PDF。內容與畫面相同，另加產出資訊。"""
    q = lambda s: html.escape(str(s if s is not None else ""))
    cls = {OK: "ok", PART: "pt", TODO: "td", ORG: "og"}
    out = [f"""<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8"><title>AI 治理自評底稿｜FinPulse Agent Platform</title><style>
body{{font-family:"Microsoft JhengHei","PingFang TC","Noto Sans CJK TC",sans-serif;color:#1F2937;margin:28px auto;max-width:1080px;padding:0 20px;font-size:13px;line-height:1.6}}
h1{{color:#13294B;font-size:22px;margin:0}}h2{{color:#13294B;font-size:16px;border-left:4px solid #D4892A;padding-left:8px;margin:26px 0 8px}}h3{{color:#13294B;font-size:14px;margin:16px 0 4px}}
table{{border-collapse:collapse;width:100%;margin:6px 0}}th,td{{border:1px solid #E2E6EC;padding:5px 8px;vertical-align:top;text-align:left}}th{{background:#F6F7F9;color:#13294B;white-space:nowrap}}
.s{{font-weight:800;border-radius:3px;padding:1px 7px;white-space:nowrap}}.ok{{background:#E6F4EC;color:#1E7A4D}}.pt{{background:#FDF4E7;color:#A3621A}}.td{{background:#FBE9E7;color:#B5382B}}.og{{background:#EEF1F5;color:#4F5B6B}}
.m{{color:#6B7685}}.box{{background:#FDF4E7;border:1px solid #EBC88F;border-radius:6px;padding:8px 12px;margin:10px 0}}.lv{{font-weight:900;color:#13294B}}
@media print{{body{{margin:0;max-width:none}}h2{{break-after:avoid}}tr{{break-inside:avoid}}.card{{break-inside:avoid}}}}</style></head><body>
<h1>AI 治理自評底稿</h1><div class="m">FinPulse Agent Platform v{q(version)}｜{q(bank)}｜產出時間 {q(data['at'])}｜產出人 {q(who)}</div>
<div class="box">{q(data['disclaimer'])}</div>
<h2>總覽</h2><table><tr>{''.join(f'<th>{q(k)}</th>' for k in data['tally'])}</tr><tr>{''.join(f'<td><b>{v}</b> 項<div class="m">{q(data["status_note"][k])}</div></td>' for k, v in data['tally'].items())}</tr></table>"""]
    for src in data["sources"]:
        out.append(f"<h2>對照：{q(src['by'])}《{q(src['name'])}》</h2><div class='m'>{q(src['note'])}</div><table><tr><th>出處</th><th>要求（摘要）</th><th>平台怎麼做</th><th>狀態</th><th>現況舉證</th><th>缺口與待辦</th></tr>")
        for r in [r for r in data["items"] if r["source"] == src["id"]]:
            out.append(f"<tr><td>{q(r['ref'])}</td><td>{q(r['ask'])}</td><td>{q(r['how'])}</td><td><span class='s {cls[r['status']]}'>{q(r['status'])}</span></td><td>{q(r['proof'])}</td><td>{q(r['gap'])}</td></tr>")
        out.append("</table>")
    out.append("<h2>應用場景登錄卡</h2><div class='m'>一個 Agent 一張，內容直接取自現行設定。</div>")
    for c in data["scenarios"]:
        out.append(f"<div class='card'><h3>{q(c['name'])}　<span class='lv'>{q(c['risk']['name'])}</span>　<span class='m'>{q(c['status'])}｜身分 {q(c['identity'])}｜提示詞第 {q(c['prompt_version'])} 版</span></h3><table>"
                   f"<tr><th>業務目的</th><td>{q(c['purpose'])}</td></tr>"
                   f"<tr><th>責任分工</th><td>{'；'.join(q(a) + '：' + q(b) for a, b in c['duties'])}</td></tr>"
                   f"<tr><th>可取用資料</th><td>{'；'.join(q(d['tool']) + '（' + q(d['source']) + '，' + q(d['class']) + '，' + q(d['permission']) + '）' for d in c['data']) or '—'}</td></tr>"
                   f"<tr><th>可執行動作</th><td>{q(c['actions']['text'])}</td></tr>"
                   f"<tr><th>輸出去向</th><td>{'；'.join(q(o['name']) + '（' + q(o['audience']) + ('，對外' if o['external'] else '') + '）' for o in c['outputs'])}</td></tr>"
                   f"<tr><th>風險分級</th><td>{'；'.join(q(d['name']) + ' 第 ' + str(d['level']) + ' 級：' + q(d['why']) for d in c['risk']['dims'])}　→ 取最高：<b>{q(c['risk']['name'])}</b></td></tr>"
                   f"<tr><th>異常處置</th><td>{'；'.join(q(a) + '：' + q(b) for a, b in c['abnormal'])}</td></tr>"
                   f"<tr><th>配置的控管</th><td>{'；'.join(q(a) + '：' + q(b) for a, b in c['controls'])}</td></tr>"
                   + (f"<tr><th>待補</th><td>{q('、'.join(c['missing']))}</td></tr>" if c["missing"] else "") + "</table></div>")
    lv = data["levels"]
    out.append("<h2>分級對照（平台自訂，導入時換成行內核定標準）</h2><table><tr><th>級別</th><th>資料敏感度</th><th>動作影響</th><th>能力邊界</th></tr>"
               + "".join(f"<tr><td class='lv'>{q(lv['name'][i])}</td><td>{q(lv['data'][i])}</td><td>{q(lv['action'][i])}</td><td>{q(lv['scope'][i])}</td></tr>" for i in (1, 2, 3, 4)) + "</table>")
    out.append(f"<div class='m' style='margin-top:18px'>稽核紀錄鏈尾指紋：{q(data.get('audit_head', ''))}</div></body></html>")
    return "".join(out)
