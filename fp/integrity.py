"""設定相依與格式檢查（主線 7，審查 T7：「只有 id 的文件核准後照樣生效」）。

設定是資料不是程式：一筆設定被刪掉或改壞，執行期多半不會報錯，而是悄悄答錯、或某些客戶整則 500。
0.27.43 之前實測：
  - 刪掉詞庫的「刷哪張」概念 → 「東京刷哪張」只回額度，主問題不見（沒有錯誤、沒有告警）
  - 刪掉商品 A（客戶手上還有這張卡）→ 持有這張卡的客戶每一句都回 500
  - 平台設定（例如 host 的回覆樣板）可以整份刪掉，或送一份只有 id 的內容
所以這裡做四件事：
  1. 參照表 REFS：誰用到誰（情境→詞庫、Agent→情境／工具／通路…）只定義在這裡；刪除前查「誰在用」
  2. 欄位型別：由種子資料自動推出每個集合、每個欄位的型別（清單、文字、數字…），送單時型別不對就擋
  3. 平台設定：只能改既有項目、不能刪、不能拿掉原本有的欄位
  4. 整份設定體檢 scan()：送單、核准、搬遷時比較「套用前／套用後」，只擋這張單新造成的問題
     （既有問題照列但不擋，避免一個舊問題讓所有人都送不了單）
新增會指到別的設定的欄位時，在 REFS 加一行（單元測試會掃種子資料確認沒有斷掉的參照）。
"""
import re

# 沒有在 policies 裡的集合也要有白話名稱（角色、模擬客戶）
NAMES = {"roles": "角色", "mock_customers": "模擬客戶", "users": "帳號"}
TYPE_NAMES = {"text": "文字", "list": "清單", "map": "對照表", "number": "數字", "yesno": "是／否", "none": "空白"}
# 種子資料沒有涵蓋到、但其他文件有固定格式的必要欄位（其他集合在 governance.validate 各自檢查）
REQUIRED = {"market": ("title", "date", "body"), "dictionary": ("term", "field", "source"), "ontology": ("name", "type"),
            "models": ("name", "provider"), "tools": ("title", "kind", "permission"), "offers": ("type",), "campaigns": ("status",)}


def _ids(v):
    if v in (None, ""):
        return []
    return [x for x in (v if isinstance(v, list) else [v]) if isinstance(x, str) and x]


def _settings(doc, sid, fn):
    return fn(doc) if doc.get("id") == sid else []


def _items(doc):
    return [v for v in ((doc.get("items") or {}).values() if isinstance(doc.get("items"), dict) else []) if isinstance(v, dict)]


# (哪個集合, 欄位白話名稱, 取出參照的代號, 指到哪個集合)
REFS = [
    ("skills", "觸發概念", lambda d: _ids(d.get("triggers")), "glossary"),
    ("skills", "只在泛問時才算的觸發概念", lambda d: _ids(d.get("bare_triggers")), "glossary"),
    ("skills", "要有對象資訊才算的觸發概念", lambda d: _ids(d.get("entity_triggers")), "glossary"),
    ("skills", "步驟用到的工具", lambda d: [s.get("tool") for s in d.get("steps") or [] if isinstance(s, dict) and s.get("tool")], "tools"),
    ("skills", "命中時壓下的情境", lambda d: _ids(d.get("suppress")), "skills"),
    ("skills", "追問短稱對應的概念", lambda d: [v for v in (d.get("follow_map") or {}).values() if isinstance(v, str)] if isinstance(d.get("follow_map"), dict) else [], "glossary"),
    ("agents", "負責的情境", lambda d: _ids(d.get("skills")), "skills"),
    ("agents", "授權的工具", lambda d: _ids(d.get("tools")), "tools"),
    ("agents", "服務的通路", lambda d: _ids(d.get("channels")), "channels"),
    ("agents", "關鍵錯誤對到的題目", lambda d: [t for c in ((d.get("charter") or {}).get("critical") or []) if isinstance(c, dict) for t in _ids(c.get("tests"))], "tests"),
    ("tests", "指定的 Agent", lambda d: _ids(d.get("agent")), "agents"),
    ("tools", "可用的通路", lambda d: _ids(d.get("channels")), "channels"),
    ("rules", "推薦內容", lambda d: _ids(d.get("offer")), "offers"),
    ("skills", "回覆按鈕記成效的推薦內容", lambda d: [i.get("offer") for i in d.get("reply") or [] if isinstance(i, dict) and isinstance(i.get("offer"), str) and i.get("offer")], "offers"),
    ("rules", "適用情境", lambda d: _ids(d.get("contexts")), "skills"),
    ("nudges", "推薦內容", lambda d: _ids(d.get("offer")), "offers"),
    ("talks", "相關的推薦內容", lambda d: _ids(d.get("offer")), "offers"),
    ("rollouts", "只給的客群／Persona", lambda d: _ids(d.get("audience")) if d.get("status") == "灰度中" else [], "personas"),
    ("campaigns", "活動卡片", lambda d: _ids(d.get("card")), "products"),
    ("products", "對應的知識筆記", lambda d: _ids(d.get("note")), "notes"),
    ("campaigns", "對應的知識筆記", lambda d: _ids(d.get("note")), "notes"),
    ("ontology", "關係的兩端", lambda d: _ids(d.get("from")) + _ids(d.get("to")) if d.get("type") != "entity" else [], "ontology"),
    ("mock_customers", "持有的卡", lambda d: [c.get("id") for c in d.get("cards") or [] if isinstance(c, dict) and c.get("id")], "products"),
    ("api_clients", "可用的通路", lambda d: _ids(d.get("channels")), "channels"),
    ("api_clients", "MCP 用的 Agent", lambda d: _ids(d.get("mcp_agent")), "agents"),
    ("api_clients", "轉真人交接對象", lambda d: _ids(d.get("handoff_to")), "api_clients"),
    ("users", "角色", lambda d: _ids(d.get("role")), "roles"),
    ("roles", "可用的通路", lambda d: _ids(d.get("channels")), "channels"),
    ("tests", "測試客戶", lambda d: [c for c in _ids(d.get("customer")) if not re.fullmatch(r"S\d{7}", c)], "mock_customers"),  # S 開頭是模擬母體，由編號算出
    ("tests", "預期情境", lambda d: _ids(d.get("expect_skills")), "skills"),
    ("tests", "通路", lambda d: _ids(d.get("channel")), "channels"),
    ("settings", "代辦動作用的工具", lambda d: _settings(d, "actions", lambda x: [v.get("tool") for v in _items(x) if v.get("tool")]), "tools"),
    ("settings", "要交易驗證的通路", lambda d: _settings(d, "actions", lambda x: [c for v in _items(x) for c in _ids(v.get("verify_channels"))]), "channels"),
    ("settings", "口語提示對應的概念", lambda d: _settings(d, "semantic", lambda x: [v for v in (x.get("hints") or {}).values() if isinstance(v, str)] if isinstance(x.get("hints"), dict) else []), "glossary"),
    ("settings", "範圍外判斷的弱概念", lambda d: _settings(d, "host", lambda x: _ids(x.get("scope_weak_concepts"))), "glossary"),
    ("settings", "模型分工", lambda d: _settings(d, "model_routes", lambda x: [v for v in (x.get("routes") or {}).values() if isinstance(v, str)] if isinstance(x.get("routes"), dict) else []), "models"),
]


def held_products():
    """模擬母體由程式產生持卡（fp/population.py），用到的卡片代號寫在那裡。"""
    from . import population
    return set(population.HELD_PRODUCTS)


def coll_name(cfg, coll):
    return ((cfg.get("policies") or {}).get(coll) or {}).get("name") or NAMES.get(coll, coll)


SETTING_NAMES = {"business": "業務參數", "semantic": "語意層", "host": "對話主持（共用回覆）", "model_routes": "模型分工", "governance": "治理規則",
                 "actions": "代辦動作", "nudge": "主動提醒", "poc": "驗收門檻", "security": "登入與密碼政策", "eval": "評測", "planner": "模型規劃",
                 "learning": "AI 學習"}


def doc_name(doc, did=""):
    doc = doc or {}
    return str(doc.get("name") or doc.get("title") or doc.get("term") or SETTING_NAMES.get(doc.get("id") or did) or doc.get("id") or did)


def used_by(cfg, coll, doc_id):
    """哪些設定用到這一份：[{coll, id, name, field, coll_name}]。"""
    out = []
    for src, label, get, dst in REFS:
        if dst != coll:
            continue
        for d in (cfg.get(src) or {}).values():
            if src == coll and d.get("id") == doc_id:
                continue
            try:
                hit = doc_id in get(d)
            except Exception:
                hit = False
            if hit:
                out.append({"coll": src, "id": d.get("id"), "name": doc_name(d), "field": label, "coll_name": coll_name(cfg, src)})
    for r in (cfg.get("rollouts") or {}).values():  # 試用中的分批上線指到這一份
        if r.get("coll") == coll and r.get("target") == doc_id and r.get("status") == "灰度中":
            out.append({"coll": "rollouts", "id": r.get("id"), "name": doc_name(r), "field": "試用對象", "coll_name": coll_name(cfg, "rollouts")})
    if coll == "products" and doc_id in held_products():
        out.append({"coll": "population", "id": "", "name": "模擬客戶母體", "field": "持有的卡", "coll_name": "模擬母體"})
    return out


def scan(cfg):
    """整份設定的斷掉參照：[{key, coll, id, name, field, target_coll, target, text}]（key 用來比較套用前後）。"""
    out = []
    for src, label, get, dst in REFS:
        have = cfg.get(dst) or {}
        for d in (cfg.get(src) or {}).values():
            try:
                refs = get(d)
            except Exception:
                refs = []
            for t in refs:
                if t not in have:
                    out.append({"key": f"{src}/{d.get('id')}/{label}/{t}", "coll": src, "id": d.get("id"), "name": doc_name(d), "field": label,
                                "target_coll": dst, "target": t,
                                "text": f"{coll_name(cfg, src)}「{doc_name(d)}」的{label}指到不存在的{coll_name(cfg, dst)}「{t}」"})
    for a in (cfg.get("agents") or {}).values():  # 上架中的 Agent：負責的情境用到的工具都要授權給它（改情境加工具、改 Agent 拿掉工具兩個方向都算）
        if a.get("status") not in ("已上架", "影子試跑"):
            continue
        granted = set(_ids(a.get("tools")))
        for sid in _ids(a.get("skills")):
            sk = (cfg.get("skills") or {}).get(sid) or {}
            for st in sk.get("steps") or []:
                t = st.get("tool") if isinstance(st, dict) else None
                if t and t not in granted:
                    out.append({"key": f"agent_tool/{a.get('id')}/{sid}/{t}", "coll": "skills", "id": sid, "name": doc_name(sk), "field": "步驟用到的工具",
                                "target_coll": "agents", "target": t,
                                "text": f"情境「{doc_name(sk)}」用到工具「{doc_name((cfg.get('tools') or {}).get(t), t)}」，但負責它的 Agent「{doc_name(a)}」沒有這個工具的授權（客戶會被轉客服）"})
    for r in (cfg.get("rollouts") or {}).values():
        if r.get("status") == "灰度中" and r.get("target") not in (cfg.get(r.get("coll")) or {}):
            out.append({"key": f"rollouts/{r.get('id')}/target", "coll": "rollouts", "id": r.get("id"), "name": doc_name(r), "field": "試用對象",
                        "target_coll": r.get("coll"), "target": r.get("target"),
                        "text": f"分批上線「{doc_name(r)}」的試用對象「{r.get('target')}」已經不存在"})
    from . import seed  # 平台設定少了種子裡的項目（被刪掉）：執行期會找不到回覆樣板與門檻
    for s in seed.CONFIG.get("settings", []):
        if s["id"] not in (cfg.get("settings") or {}):
            out.append({"key": f"settings/{s['id']}/missing", "coll": "settings", "id": s["id"], "name": doc_name(s), "field": "整份", "target_coll": "settings",
                        "target": s["id"], "text": f"平台設定「{doc_name(s)}」不見了"})
    return out


def new_problems(before_cfg, after_cfg):
    old = {p["key"] for p in scan(before_cfg)}
    return [p for p in scan(after_cfg) if p["key"] not in old]


# ---------------------------------------------------------------- 欄位型別（由種子資料推出）

def _kind(v):
    if v is None:
        return "none"
    if isinstance(v, bool):
        return "yesno"
    if isinstance(v, (int, float)):
        return "number"
    if isinstance(v, str):
        return "text"
    if isinstance(v, list):
        return "list"
    if isinstance(v, dict):
        return "map"
    return type(v).__name__


_TYPES = {}


def types():
    """{集合: {欄位: {型別}}}；平台設定以 settings/<id> 分開記。只推一次。"""
    if not _TYPES:
        from . import seed
        for coll, docs in seed.CONFIG.items():
            for d in docs:
                key = f"settings/{d['id']}" if coll == "settings" else coll
                t = _TYPES.setdefault(key, {})
                for k, v in d.items():
                    t.setdefault(k, set()).add(_kind(v))
    return _TYPES


def check_shape(cfg, coll, body, before=None):
    """回傳第一個問題的白話說明；沒問題回 None。"""
    key = f"settings/{body.get('id')}" if coll == "settings" else coll
    if coll == "settings":
        from . import seed
        base = next((s for s in seed.CONFIG["settings"] if s["id"] == body.get("id")), None)
        if base is None and before is None:
            return "平台設定只能修改既有的項目，不能新增"
        gone = [k for k in (before or {}) if k in (base or {}) and body.get(k) is None and before.get(k) is not None]  # 拿掉或設成空白（null）都算
        if gone:
            return f"平台設定「{doc_name(before)}」不能拿掉原本有的欄位：{'、'.join(gone[:5])}（執行期會找不到）"
        empty = [k for k, v in (base or {}).items() if k in body and isinstance(v, (str, dict)) and v and body[k] in ("", {})]
        if empty:
            return f"平台設定「{doc_name(before or base)}」的 {'、'.join(empty[:5])} 不能是空的（回覆樣板、日期、對照表空了，客戶會收到空白或錯誤）"
    for k in REQUIRED.get(coll, ()):
        if body.get(k) in (None, "", [], {}):
            return f"缺少必要欄位「{k}」"
    known = types().get(key) or {}
    for k, v in body.items():
        want = known.get(k)
        if not want:
            continue  # 種子沒有的欄位（新功能、選填）：不擋
        got = _kind(v)
        if got in want or (got == "number" and "number" in want):
            continue
        if got == "none" and k not in REQUIRED.get(coll, ()):  # 留空＝拿掉這個選填欄位
            continue
        return f"欄位「{k}」應該是{'或'.join(TYPE_NAMES.get(w, w) for w in sorted(want) if w != 'none')}，收到的是{TYPE_NAMES.get(got, got)}"
    return None


def delete_block(cfg, coll, doc_id):
    """刪除前的檢查：回傳擋下的白話原因；可以刪回 None。"""
    if coll == "settings":
        return "平台設定不能刪除（執行期一定會用到）；要調整請修改內容"
    users = used_by(cfg, coll, doc_id)
    if not users:
        return None
    name = doc_name((cfg.get(coll) or {}).get(doc_id), doc_id)
    lst = "、".join(f"{u['coll_name']}「{u['name']}」（{u['field']}）" if u["name"] else f"{u['coll_name']}（{u['field']}）" for u in users[:6])
    more = f"等 {len(users)} 處" if len(users) > 6 else ""
    hint = "；要停止銷售請把狀態改成「已下架」" if coll == "products" else "；要停用請改狀態或把開關關掉" if coll in ("agents", "rules", "nudges", "personas", "guardrails", "tools") else ""
    return f"{coll_name(cfg, coll)}「{name}」還被 {lst}{more} 用到，刪了會讓它們找不到。請先改掉這些地方再刪{hint}"


def report(cfg):
    """給畫面與交接包：整份設定體檢。"""
    probs = scan(cfg)
    n_refs = 0
    for src, label, get, dst in REFS:
        for d in (cfg.get(src) or {}).values():
            try:
                n_refs += len(get(d))
            except Exception:
                pass
    return {"ok": not probs, "problems": [{k: p[k] for k in ("coll", "id", "name", "field", "target", "text")} for p in probs[:200]],
            "count": len(probs), "refs": n_refs, "kinds": len(REFS),
            "docs": sum(len(v) for k, v in cfg.items() if isinstance(v, dict) and k not in ("mock_customers",)),
            "rules": [{"from": coll_name(cfg, s), "field": label, "to": coll_name(cfg, d)} for s, label, _g, d in REFS], "not_covered": NOT_COVERED}


# ---------------------------------------------------------------- 演練：如果沒擋，會怎樣

import copy as _copy
import threading as _threading
import time

_LAST = 0.0

_DRILL = _threading.Lock()


def _scenarios(cfg):
    """幾個「看起來無害、其實會讓服務壞掉」的變更。每一個都標明是哪一道檢查擋下的。"""
    out = []
    g = cfg.get("glossary") or {}
    if "BEST_CARD" in g:
        out.append({"what": f"刪掉詞庫的「{doc_name(g['BEST_CARD'])}」概念（覺得用不到）", "coll": "glossary", "id": "BEST_CARD", "after": None,
                    "ask": ("C001", "下週去東京，刷哪張卡最划算？額度夠嗎？"), "layer": "刪除前查誰在用", "new": True})
    p = cfg.get("products") or {}
    if "A" in p:
        out.append({"what": f"刪掉商品「{doc_name(p['A'])}」（以為已經不賣了）", "coll": "products", "id": "A", "after": None,
                    "ask": ("C001", "下週去東京，刷哪張卡最划算？"), "layer": "刪除前查誰在用（含模擬母體持卡）", "new": True})
    s = cfg.get("settings") or {}
    if "host" in s:
        out.append({"what": "平台設定「對話主持（共用回覆）」只送一份只有代號的內容（表單沒填完就送出）", "coll": "settings", "id": "host", "after": {"id": "host"},
                    "ask": ("C001", "今天天氣如何"), "layer": "平台設定不能拿掉欄位", "new": True})
    sk = (cfg.get("skills") or {}).get("overseas")
    if sk and sk.get("triggers"):
        bad = dict(sk, triggers=[t + "S" if i == 0 else t for i, t in enumerate(sk["triggers"])])
        out.append({"what": f"情境「{doc_name(sk)}」的觸發概念代號多打一個字", "coll": "skills", "id": "overseas", "after": bad,
                    "ask": ("C001", "下週去東京，刷哪張卡最划算？"), "layer": "情境的觸發概念要在詞庫裡", "new": False})
    a = (cfg.get("agents") or {}).get("credit_card")
    if a and "check_limit" in (a.get("tools") or []):
        out.append({"what": f"把「{doc_name(a)}」授權的工具「查可用額度」拿掉（縮減權限）", "coll": "agents", "id": "credit_card",
                    "after": dict(a, tools=[t for t in a["tools"] if t != "check_limit"]),
                    "ask": ("C001", "我的額度還剩多少？"), "layer": "上架中的 Agent 要有情境用到的工具", "new": False})
    lim = (cfg.get("skills") or {}).get("limit")
    if a and lim and "fx_quote" in (cfg.get("tools") or {}) and "fx_quote" not in (a.get("tools") or []):
        out.append({"what": f"反過來：在情境「{doc_name(lim)}」多加一個 Agent 沒有授權的工具「{doc_name(cfg['tools']['fx_quote'])}」", "coll": "skills", "id": "limit",
                    "after": dict(lim, steps=[{"tool": "fx_quote", "as": "fxq"}] + list(lim.get("steps") or [])),
                    "ask": ("C001", "我的額度還剩多少？"), "layer": "整份設定參照比對（Agent 授權 ↔ 情境用到的工具）", "new": True})
    if a and a.get("prompt"):
        out.append({"what": f"「{doc_name(a)}」的角色說明被清空（欄位留空送出）", "coll": "agents", "id": "credit_card", "after": dict(a, prompt=None),
                    "ask": ("C002", "我這期帳單多少？"), "layer": "送單前試跑代表性對話", "new": True})
    return out


# 這套檢查管不到的：照實列出（和紅隊測試一樣，不讓人以為全部都擋得住）
NOT_COVERED = ["內容本身寫錯（數字、日期打錯但格式正確）：靠變更單的「影響評估」重跑題庫抓退步，再由覆核者判斷",
               "試跑只涵蓋 13 句代表性問題與三位示範客戶的首頁推薦：其他問法才會走到的設定欄位被清空，要靠題庫與上線後的錯誤監控（500 告警）",
               "知識筆記內文裡的 [[連結]]、模擬客戶已登錄的活動、保全名單裡的客戶代號：不在參照清單",
               "直接改資料庫或用程式寫入（不走變更單）：不受管制；正式環境資料庫帳號只給平台程式"]


def _answer(store, cfg, cid, text):
    from . import connectors, runtime
    try:
        r = runtime.turn(store, cid, text, cfg=cfg, log=False, review=False, bank=connectors.MockBank(cfg, drill=False))
        blocks = [b.get("text") or "" for b in (r.get("reply") or {}).get("blocks") or [] if b.get("text")]
        txt = re.sub(r"\*\*|\n", "", "｜".join(blocks))
        return {"ok": True, "text": txt[:160] + ("…" if len(txt) > 160 else "")}
    except Exception as e:  # 這正是要讓人看見的後果：客戶那邊會收到錯誤
        return {"ok": False, "text": "這一句回不出來（伺服器錯誤 500，客戶只看到一個錯誤代碼）", "error": type(e).__name__}


def drill(store):
    """在設定副本上試幾個危險的變更：送單時被哪一道擋下、如果沒擋客戶會看到什麼。不寫入任何設定與對話。"""
    from . import governance
    global _LAST
    if not _DRILL.acquire(blocking=False):
        raise governance.Invalid("演練進行中，請稍候")
    if time.time() - _LAST < 5:  # 每次在伺服器上跑二十幾句對話：5 秒內不重複跑
        _DRILL.release()
        raise governance.Invalid("剛演練過，請過幾秒再試")
    try:
        _LAST = time.time()
        cfg = store.snapshot()
        rows = []
        for sc in _scenarios(cfg):
            try:
                governance.precheck(cfg, sc["coll"], sc["id"], sc["after"], store=store)
                blocked = None
            except governance.Invalid as e:
                blocked = str(e)
            cand = {k: dict(v) if isinstance(v, dict) else v for k, v in cfg.items()}
            cand[sc["coll"]] = dict(cfg.get(sc["coll"]) or {})
            if sc["after"] is None:
                cand[sc["coll"]].pop(sc["id"], None)
            else:
                cand[sc["coll"]][sc["id"]] = sc["after"]
            cid, q = sc["ask"]
            now_a, then_a = _answer(store, cfg, cid, q), _answer(store, cand, cid, q)
            rows.append({"what": sc["what"], "layer": sc["layer"], "new": sc.get("new", True), "blocked": bool(blocked), "reason": blocked or "沒有被擋下",
                         "customer": doc_name((cfg.get("mock_customers") or {}).get(cid), cid), "question": q,
                         "now": now_a, "if_applied": then_a, "differs": now_a["text"] != then_a["text"] or now_a["ok"] != then_a["ok"]})
        return {"rows": rows, "all_blocked": all(r["blocked"] for r in rows), "harmful": sum(1 for r in rows if r["differs"]),
                "note": "在設定副本上試，不會改到任何設定，也不會留下對話紀錄", "not_covered": NOT_COVERED}
    finally:
        _DRILL.release()


# ---------------------------------------------------------------- 送單前試跑：套用後幾句代表性的對話會不會出錯

# 涵蓋主要情境（海外、帳單、消費、回饋、權益、年費、範圍外、申辦、遺失、推薦、點數、換匯）與三位示範客戶
PROBES = [("C001", "下週去東京，刷哪張卡最划算？額度夠嗎？"), ("C002", "我是什麼等級？"), ("C002", "我這期帳單多少？"), ("C003", "上個月刷了多少？"), ("C001", "這個月回饋多少"),
          ("C002", "機場貴賓室可以用幾次"), ("C003", "年費多少"), ("C001", "今天天氣如何"), ("C002", "我要申請幣倍卡"), ("C001", "我的卡不見了"),
          ("C003", "推薦我一張卡"), ("C002", "點數快到期了嗎"), ("C001", "可以換日圓嗎"), ("C003", "這筆不是我刷的"),
          ("C002", "卡費扣款失敗怎麼辦"), ("C001", "幣倍卡能刷嗎"), ("C001", "Apple Pay 有什麼優惠"), ("C002", "房貸利率現在多少"), ("C001", "我的卡有機場停車嗎"), ("C001", "去日本刷卡還是換日圓划算"), ("C002", "我的卡有什麼權益"), ("C003", "有什麼優惠")]
NO_RUNTIME = ("tests", "users", "api_clients", "roles", "policies", "rollouts")  # 不影響對話內容的集合（分批上線另由它自己的檢查把關）
_SMOKE = {}
_SMOKE_LOCK = _threading.Lock()


def _smoke_run(store, cfg):
    from . import connectors, reco, runtime
    bad = []
    custs = cfg.get("mock_customers") or {}
    for cid, q in PROBES:
        if cid not in custs:
            continue
        try:
            runtime.turn(store, cid, q, cfg=cfg, log=False, review=False, bank=connectors.MockBank(cfg, drill=False))
        except connectors.NotFound:
            pass
        except Exception:
            bad.append((cid, q))
    for cid in custs:  # App 首頁的推薦（推薦規則、Persona、文案）
        try:
            reco.recommend(cfg, connectors.MockBank(cfg, drill=False), cid, {}, ())
        except Exception:
            bad.append((cid, "（App 首頁推薦）"))
    return bad


def smoke(store, cfg, cand, coll=None):
    """回傳「現在沒事、套用後出錯」的對話 [(客戶, 問題)]。現在這份設定的結果依設定版本快取。"""
    if coll in NO_RUNTIME:
        return []
    key = getattr(store, "rev", None)
    with _SMOKE_LOCK:
        now = _SMOKE.get(key) if key is not None else None
    if now is None:
        now = _smoke_run(store, cfg)
        with _SMOKE_LOCK:
            _SMOKE.clear()
            _SMOKE[key] = now
    return [x for x in _smoke_run(store, cand) if x not in now]


def ask_check(store, cand, skill_id, before=None):
    """情境的「您也可以問」（回覆的 ask 項目）：新加的每一句，示範客戶在套用後的設定上問了都要答得出來（不是知識缺口、不是範圍外）。
    回傳第一個答不出來的 (客戶, 那句話)，都答得出來回 None。"""
    from . import connectors, runtime
    sk = (cand.get("skills") or {}).get(skill_id) or {}
    old = {it.get("ask") for it in ((before or {}).get("reply") or [])}
    asks = [it["ask"] for it in sk.get("reply") or [] if it.get("ask") and "{" not in it["ask"] and it["ask"] not in old]
    custs = list((cand.get("mock_customers") or {}))[:3]
    for q in dict.fromkeys(asks):
        for cid in custs:
            try:
                r = runtime.turn(store, cid, q, cfg=cand, log=False, review=False, bank=connectors.MockBank(cand, drill=False))
            except Exception:
                return cid, q
            # 要真的由某個情境回答：答不出來、範圍外、寒暄都不算（獨立審查：「今天天氣如何」原本會被放行）
            if not r["meta"].get("ok") or not r["meta"].get("skills") or r["meta"].get("out_of_scope") or "沒有把握答對" in runtime.reply_text(r):
                return cid, q
    return None


def smoke_text(cfg, bad):
    custs = cfg.get("mock_customers") or {}
    return "套用後這些對話會出錯：" + "、".join(f"{doc_name(custs.get(c), c)}問「{q}」" for c, q in bad[:3]) + (f"（共 {len(bad)} 句）" if len(bad) > 3 else "") + "。請檢查是不是有欄位被清空或格式不對"
