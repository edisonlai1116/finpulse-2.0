"""治理：身分與權限、變更單與覆核、版本復原、稽核。

原則：
  - 任何設定變更都是一張變更單，不能直接改正式設定
  - 依風險分流：低風險自動生效；中風險主管覆核；高風險風控法遵覆核
  - 四眼原則：送審人不能核准自己的變更
  - 存檔前先驗證（運算式、樣板、禁用詞、參照的工具與情境是否存在）
  - 每個動作都寫稽核紀錄；每個版本都留存，可復原
"""
import json
import re

from . import accounts, charter, expr, integrity, reco, report, tools
from .store import now


class Forbidden(Exception):
    pass


class Invalid(Exception):
    pass


def user_of(store, uid, strict=False):
    """strict=False 是示範模式：認不得的代號就當成第一位使用者。正式登入一定要 strict。"""
    cfg = store.snapshot()
    u = cfg["users"].get(uid)
    if u is None:
        if strict:
            raise Forbidden("沒有這個帳號")
        u = next(iter(cfg["users"].values()))
    r = cfg["roles"][u["role"]]
    return {"id": u["id"], "name": u["name"], "role": r["id"], "role_name": r["name"], "approve": r.get("approve", []), "review": bool(r.get("review")),
            "admin": bool(r.get("admin")), "readonly": bool(r.get("readonly")), "front_only": bool(r.get("front_only")), "dept": u.get("dept", ""), "enabled": u.get("enabled", True),
            "channels": list(r.get("channels") or [])}


def editors_of(pol, coll, doc_id):
    """誰能改：一般看集合的政策；登入與密碼政策（settings/security）只有系統管理員能改；
    資料保存期限與保全名單由系統管理員或數據團隊送出（風控法遵核准）。"""
    if coll == "settings" and doc_id in ("security", "sso"):
        return ["admin"]
    if coll == "settings" and doc_id in ("retention", "legal_hold"):
        return ["admin", "data"]
    if coll == "settings" and doc_id in ("business", "wealth"):  # 業務參數（個人化話題門檻、高資產門檻、點數換算）、DAWHO 等級規則（官網改了照改）：PM 也能送單（主管核准）
        return sorted(set(pol["editors"]) | {"pm"})
    return pol["editors"]


def policy(cfg, coll):
    p = cfg["policies"].get(coll)
    if not p:
        raise Forbidden(f"集合 {coll} 不開放在後台維護")
    return p


def risk_of(cfg, coll, before, after):
    risk = policy(cfg, coll)["risk"]
    doc = after or before or {}
    if coll == "skills" and "高" in ((before or {}).get("risk"), (after or {}).get("risk")):
        risk = "高"
    if coll == "glossary" and before is None:
        risk = "低"
    if coll == "glossary" and "權益" in ((before or {}).get("kind"), (after or {}).get("kind")):
        risk = "中"  # 權益種類的「怎麼用」會直接講給客戶聽：和商品內容一樣要主管覆核
    if coll == "settings" and doc.get("id") in ("governance", "security", "sso", "limits", "retention", "legal_hold"):  # 限流門檻放寬等於拿掉一道防護；保存期限縮短＝提早刪資料、保全名單拿掉人＝讓他的資料可以被清
        risk = "高"
    if coll == "settings" and doc.get("id") == "actions" and _weaker_verify(before, after):  # 拿掉或降低交易驗證＝少一道防護
        risk = "高"
    if coll == "rollouts" and after and after.get("status") == "已退回" and (before or {}).get("status") == "灰度中":
        risk = "低"  # 退回是「止血」：讓所有客戶回到核准過的原版，立即生效、不必等覆核（仍留稽核）
    if coll == "agents" and charter.locked_changed(before, after):  # 驗收標準鎖定後改門檻、關鍵錯誤清單或解鎖：不能邊看結果邊調門檻
        risk = "高"
    if coll == "users":  # 只能用對話體驗的試用帳號，新增、停用不必覆核；一旦牽涉到其他角色（含把試用帳號升級）仍是高風險
        fo = lambda d: d is None or bool(cfg["roles"].get(d.get("role"), {}).get("front_only"))
        if fo(before) and fo(after):
            risk = "低"
    return risk


def _weaker_verify(before, after):
    """改前改後比「每個動作、每個通路」實際要求的交易驗證等級，以及「每個工具、每個通路」最低的等級
    （新增一個指到恢復卡片工具、卻沒寫 verify 的動作，或把工具換掉、把通路拿掉，都算降低）。"""
    from . import actions as _act
    rank = {"": 0, "otp": 1, "device": 2}
    chans = ("cust", "staff")

    def levels(doc):
        items = (doc or {}).get("items") or {}
        cfg = {"settings": {"actions": {"items": items}}}
        per = {(k, ch): rank.get(_act.level(cfg, k, ch), 0) for k in items for ch in chans}
        tool = {}
        for k, v in items.items():
            for ch in chans:
                key = ((v or {}).get("tool"), ch)
                tool[key] = min(tool.get(key, 9), per[(k, ch)])
        return per, tool

    bp, bt = levels(before)
    ap, at = levels(after)
    return any(ap.get(k, 0) < v for k, v in bp.items() if k in ap) or any(at.get(k, 0) < v for k, v in bt.items() if v and k in at)


# ---------------------------------------------------------------- 驗證

def _need(body, *keys):
    for k in keys:
        if body.get(k) in (None, "", []):
            raise Invalid(f"缺少必要欄位「{k}」")


def _not_in_rollout(cfg, coll, body):
    from . import rollout as _ro
    bad = _ro.locked(cfg, coll, body["id"], body)
    if bad:
        raise Invalid(bad)


_CUR = object()
FIELD_NAMES = {"how": "怎麼用、共通條件", "others": "其他適用卡別", "cust": "客戶 App 看到的說法", "ask": "客戶點了會問助理的話", "say": "建議開場白", "text": "說法", "name": "名稱", "body": "內容", "title": "標題", "desc": "說明"}  # 擋下時用白話欄位名
INJECT_SETTINGS = ("wealth",)  # 平台設定裡會講給客戶聽的（DAWHO 等級規則的權益說明）
INJECT_SCAN = ("market", "products", "campaigns", "offers", "nudges", "talks", "skills", "personas")  # 知識筆記另外以段落為單位檢查


def validate(cfg, coll, body, before=_CUR):
    """before：改前的內容（預設取 cfg 裡現在那份；環境搬遷要傳原環境的，因為 cfg 已經換成新包）。"""
    if not isinstance(body, dict) or not body.get("id"):
        raise Invalid("文件必須有 id")
    if not re.fullmatch(r"[A-Za-z0-9_\-]+", str(body["id"])):
        raise Invalid("id 只能用英數字、底線與連字號")
    bad = integrity.check_shape(cfg, coll, body, (cfg.get(coll) or {}).get(body["id"]) if before is _CUR else before)  # 欄位型別由種子資料推出；平台設定不能新增項目、不能拿掉欄位（審查 T7）
    if bad:
        raise Invalid(bad)
    if (coll in INJECT_SCAN or (coll == "settings" and body.get("id") in INJECT_SETTINGS)) and body.get("enabled", True) is not False:  # 間接注入（G14）：這些文字會交給模型或直接給客戶看
        from . import guards as _g
        hit = _g.doc_inject(cfg, body, skip=("id", "when", "let", "vars", "apply_url") if coll != "market" else ("id",))
        if hit:
            field = FIELD_NAMES.get(hit[0], hit[0])
            raise Invalid(f"「{field}」裡有像是給 AI 的指令「{hit[1]}」，不能送出（模型讀到可能照做）；請確認來源有沒有被竄改，改寫這段再送")
    for k in ("date", "start", "end", "checked", "valid_from", "valid_to"):  # 日期欄位一律是 YYYY-MM-DD（審查：市場資訊的日期被塞過 HTML）
        if body.get(k) not in (None, "") and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(body[k])):
            raise Invalid(f"「{k}」要是 YYYY-MM-DD 格式的日期")
    try:
        if coll == "users":
            _need(body, "name", "role")
            if body["role"] not in cfg["roles"]:
                raise Invalid(f"角色 {body['role']} 不存在")
            if not isinstance(body.get("enabled", True), bool):
                raise Invalid("「啟用」只能是 是／否")
            if body.get("identity", "trusted") not in ("token", "trusted"):
                raise Invalid("「客戶身分」只能是 token（App 簽章權杖）或 trusted（呼叫端負責驗證）")
            if body.get("handoff_to") and body["handoff_to"] not in cfg.get("api_clients", {}):
                raise Invalid(f"交接對象 {body['handoff_to']} 不是已登錄的 API 用戶端")
            others = [u for u in cfg["users"].values() if u["id"] != body["id"] and u.get("enabled", True) and cfg["roles"][u["role"]].get("admin")]
            if not others and not (body.get("enabled", True) and cfg["roles"][body["role"]].get("admin")):
                raise Invalid("至少要保留一位啟用中的系統管理員，否則沒有人能管理帳號")
        elif coll == "settings" and body["id"] == "wealth":  # 換匯門檻（fx_min）和講給客戶聽的任務說明要一致：外匯與理財 Agent 才不會各說各話
            lvs = body.get("levels")
            if not isinstance(lvs, list) or not lvs or not all(isinstance(lv, dict) and str(lv.get("tier") or "").strip() for lv in lvs):
                raise Invalid("等級至少要有一級，每一級都要有名稱")
            prev = -1
            for lv in lvs:
                a = lv.get("aum")
                if isinstance(a, bool) or not isinstance(a, (int, float)) or a < 0:
                    raise Invalid(f"「{lv['tier']}」的資產門檻要是 0 或正數")
                if a <= prev:
                    raise Invalid(f"「{lv['tier']}」的資產門檻要比上一級高（由低到高排）")
                prev = a
                if lv.get("need", "") not in ("", "any", "all"):
                    raise Invalid(f"「{lv['tier']}」的升級條件只能是：只看資產、資產或任務擇一、資產而且完成任務")
                if lv.get("need") and not str(lv.get("task") or "").strip():
                    raise Invalid(f"「{lv['tier']}」要完成任務才能升級，請寫任務說明（會講給客戶聽）")
            for lv in lvs:
                if lv.get("fx_min") is None and lv.get("need") and "換匯" in str(lv.get("task") or "") and re.search(r"NT\$\s*[\d,]+", str(lv.get("task") or "")):
                    raise Invalid(f"「{lv['tier']}」的換匯任務金額空白，但任務說明寫了換匯金額：請填上金額，外匯 Agent 才算得出換多少算進升級")
            if body.get("checked") and body.get("until") and str(body["until"]) < str(body["checked"]):
                raise Invalid("優惠到期日比查核日還早：請確認官網這一期的優惠期間")
            for k, nm in (("checked", "查核日"), ("until", "優惠到期日")):
                if body.get(k) and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(body[k])):
                    raise Invalid(f"「{nm}」格式是 2026-12-31")
            if body.get("src") and not str(body["src"]).startswith("https://"):
                raise Invalid("出處要是官網網址（https://）")
            for lv in body.get("levels") or []:
                fm = lv.get("fx_min") if isinstance(lv, dict) else None
                if fm is None:
                    continue
                if isinstance(fm, bool) or not isinstance(fm, (int, float)) or fm <= 0:
                    raise Invalid(f"「{lv.get('tier')}」的換匯單筆門檻要是正數")
                nums = [int(x.replace(",", "")) for x in re.findall(r"NT\$\s*([\d,]+)", str(lv.get("task") or ""))]
                if nums and int(fm) not in nums:
                    raise Invalid(f"「{lv.get('tier')}」的換匯單筆門檻是 NT${int(fm):,}，但任務說明寫 NT${nums[0]:,}：請一起改，外匯與理財 Agent 才不會各說各話")
        elif coll == "settings" and body["id"] == "security":
            bad = accounts.check_policy(body)
            if bad:
                raise Invalid(bad)
        elif coll == "settings" and body["id"] == "actions":
            for k, v in (body.get("items") or {}).items():
                if isinstance(v, dict) and str(v.get("verify") or "") not in ("", "device", "otp"):
                    raise Invalid(f"代辦「{k}」的交易驗證只能是 device（裝置綁定＋生物辨識）、otp（動態密碼）或不要求")
                vc = (v or {}).get("verify_channels") if isinstance(v, dict) else None
                if vc is not None and (not isinstance(vc, list) or not vc or any(c not in cfg.get("channels", {}) for c in vc)):
                    raise Invalid(f"代辦「{k}」要交易驗證的通路要是已登錄的通路，而且至少一個（不要求就把 verify 拿掉，會走高風險覆核）")
        elif coll == "settings" and body["id"] == "sso":
            from . import oidc as _oidc
            bad = _oidc.check_mapping(cfg, body)
            if bad:
                raise Invalid(bad)
        elif coll == "settings" and body["id"] == "planner":
            if body.get("when", "complex") not in ("complex", "always"):
                raise Invalid("模型規劃的使用時機只能是「複雜問題」或「每一題」")
            for k, lo, hi, label in (("max_calls", 1, 10, "最多查幾次"), ("max_rounds", 1, 6, "最多幾輪"), ("budget_s", 5, 60, "整題時間上限")):
                if not isinstance(body.get(k, lo), int) or not lo <= body.get(k, lo) <= hi:
                    raise Invalid(f"「{label}」要是 {lo} 到 {hi} 的整數")
        elif coll == "settings" and body["id"] == "limits":
            from . import ratelimit as _rl
            for k in _rl.DEFAULTS:
                if k not in body and k not in ("chat", "act", "v1_customer"):
                    continue  # 後來新增的種類：舊設定沒有就用預設值
                v = body.get(k) or {}
                for f, lo, hi in (("per_min", 1, 600), ("burst", 1, 200)):
                    if not isinstance(v.get(f), int) or not lo <= v[f] <= hi:
                        raise Invalid(f"限流「{k}」的 {f} 要是 {lo} 到 {hi} 的整數")
            from . import apigw as _gw
            bad = _gw.check_key_policy(body.get("api_keys"))
            if bad:
                raise Invalid(bad)
        elif coll == "settings" and body["id"] in ("retention", "legal_hold"):
            from . import retention as _ret
            bad = _ret.check(body) if body["id"] == "retention" else _ret.check_hold(body)
            if bad:
                raise Invalid(bad)
        elif coll == "settings" and body["id"] == "poc":
            bad = report.check_targets(body)
            if bad:
                raise Invalid(bad)
        elif coll == "api_clients":
            _need(body, "name", "owner", "channels")
            for c in body["channels"]:
                if c not in cfg["channels"]:
                    raise Invalid(f"通路 {c} 不存在")
            for k, lo, hi, label in (("rate_per_min", 1, 6000, "每分鐘上限"), ("daily_quota", 1, 10000000, "每日配額")):
                v = body.get(k)
                if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
                    raise Invalid(f"「{label}」要是 {lo}～{hi} 的整數")
            if not isinstance(body.get("enabled", True), bool):
                raise Invalid("「啟用」只能是 是／否")
            if body.get("identity", "trusted") not in ("token", "trusted"):
                raise Invalid("「客戶身分」只能是 token（App 簽章權杖）或 trusted（呼叫端負責驗證）")
            if not isinstance(body.get("protocols", []), list) or any(p not in ("mcp", "a2a") for p in body.get("protocols", [])):
                raise Invalid("「標準協定」只能選 MCP、A2A")
            if body.get("mcp_agent") and body["mcp_agent"] not in cfg.get("agents", {}):
                raise Invalid(f"MCP 用的 Agent {body['mcp_agent']} 不存在")
            if body.get("handoff_to") and body["handoff_to"] not in cfg.get("api_clients", {}):
                raise Invalid(f"交接對象 {body['handoff_to']} 不是已登錄的 API 用戶端")
        elif coll == "channels":
            _need(body, "name", "audience")
            if body.get("external") and not str(body.get("disclosure", "")).strip():
                raise Invalid("對客通路一定要有 AI 揭露文字：以 AI 與客戶直接互動時要讓客戶知道對方是 AI，並告知可以改找真人")
        elif coll == "skills":
            _need(body, "name", "risk", "reply")
            _not_in_rollout(cfg, coll, body)  # 回覆正在分批試用：先全面上線或改回原版再改
            if not body.get("triggers") and not body.get("trigger_kinds"):
                raise Invalid("缺少必要欄位「觸發概念」")
            if body["risk"] not in ("低", "中", "高"):
                raise Invalid("風險必須是 低／中／高")
            for t in body["triggers"]:
                if t not in cfg["glossary"]:
                    raise Invalid(f"觸發概念 {t} 不在詞庫裡")
            for k, nm in (("bare_triggers", "只在泛問時才算的觸發概念"), ("entity_triggers", "要有對象資訊才算的觸發概念")):
                if any(t not in (body.get("triggers") or []) for t in (body.get(k) or [])):
                    raise Invalid(f"「{nm}」要是這個情境的觸發概念之一")
            if not isinstance(body.get("carry", []), list) or any(k not in tools.CARRY_KINDS for k in body.get("carry", [])):
                raise Invalid("「接手時沿用」只能選：" + "、".join(tools.CARRY_KINDS.values()))
            for s in body.get("steps", []):
                if s["tool"] not in tools.REGISTRY:
                    raise Invalid(f"工具 {s['tool']} 不存在")
                if s.get("when"):
                    expr.validate(s["when"])
            for it in body["reply"]:
                if it.get("when"):
                    expr.validate(it["when"])
                if it.get("each"):
                    if " in " not in it["each"]:
                        raise Invalid("each 的寫法是「變數 in 清單」")
                    expr.validate(it["each"].split(" in ", 1)[1])
                for k in ("text", "action", "guard", "ask"):
                    if it.get(k):
                        expr.validate_template(it[k])
                bad = [w for w in reco.banned_words(cfg) if w in (it.get("text") or "") + (it.get("ask") or "")]
                if bad:
                    raise Invalid("回覆樣板含禁用詞「" + "、".join(bad) + "」")
        elif coll == "rules":
            _need(body, "name", "offer", "when")
            if body["offer"] not in cfg["offers"]:
                raise Invalid(f"推薦內容 {body['offer']} 不存在")
            for src in list((body.get("let") or {}).values()) + [body["when"]] + list((body.get("vars") or {}).values()):
                expr.validate(src, reco.RULE_FUNCS)
            expr.validate_template(body.get("why", ""), reco.RULE_FUNCS)
        elif coll == "personas":
            _need(body, "name", "when")
            expr.validate(body["when"])
        elif coll == "offers":
            _need(body, "name", "cta", "copy")
            _not_in_rollout(cfg, coll, body)
            for text in body["copy"].values():
                expr.validate_template(text)
            bad = reco.copy_issues(cfg, body)
            if bad:
                raise Invalid("文案含禁用詞「" + "、".join(bad) + "」，無法送出覆核")
        elif coll == "guardrails":
            _need(body, "name", "type")
            if body["type"] == "reco_exclude":
                expr.validate(body.get("when", ""), reco.RULE_FUNCS)
            for p in body.get("patterns", []):
                re.compile(p["regex"])
        elif coll == "agents":
            _need(body, "name", "status", "channels")
            if body["status"] not in ("草稿", "影子試跑", "已上架", "已下架"):
                raise Invalid("狀態必須是 草稿／影子試跑／已上架／已下架")
            for s in body.get("skills", []):
                if s not in cfg["skills"]:
                    raise Invalid(f"情境 {s} 不存在")
            for t in body.get("tools", []):
                if t not in cfg["tools"]:
                    raise Invalid(f"工具 {t} 不存在")
            for c in body["channels"]:
                if c not in cfg["channels"]:
                    raise Invalid(f"通路 {c} 不存在")
            bad = charter.check(cfg, body)  # 需求與驗收卡（fp/charter.py）
            if bad:
                raise Invalid(bad)
            if body["status"] in ("已上架", "影子試跑"):  # 影子試跑也真的會跑：情境用到的工具要先授權
                for s in body.get("skills", []):
                    missing = [st["tool"] for st in cfg["skills"][s].get("steps", []) if st["tool"] not in body.get("tools", [])]
                    if missing:
                        raise Invalid(f"情境「{cfg['skills'][s]['name']}」需要工具 {'、'.join(missing)}，但尚未授權給這個 Agent")
        elif coll == "campaigns":
            _need(body, "name", "card", "start", "end")
            for k in ("start", "end"):
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(body[k])):
                    raise Invalid("日期格式必須是 YYYY-MM-DD")
            if body["start"] > body["end"]:
                raise Invalid("截止日不能早於開始日")
            if body["card"] not in cfg["products"]:
                raise Invalid(f"卡片 {body['card']} 不存在")
            if not isinstance(body.get("rate"), (int, float)) or body["rate"] < 0:
                raise Invalid("回饋率必須是不小於 0 的數字")
        elif coll == "products":
            _need(body, "name")
            if body.get("perks") is not None:  # 其他權益：名稱要是詞庫裡的權益種類，打錯字會永遠答不到
                from . import tools as _tl
                if not isinstance(body["perks"], dict) or any(not isinstance(v, str) for v in body["perks"].values()):
                    raise Invalid("「其他權益」要寫成 {\"權益名稱\": \"這張卡的內容\"}")
                known = _tl.perk_types(cfg)
                bad = [k for k in body["perks"] if k not in known]
                if bad:
                    raise Invalid(f"「其他權益」的「{bad[0]}」不是詞庫裡的權益種類；可用：" + "、".join(known) + "。要新增一種權益，先到詞庫新增類型「權益」的概念")
            for k in ("domestic", "overseas", "online", "fee"):
                if not isinstance(body.get(k), (int, float)) or body[k] < 0:
                    raise Invalid(f"「{k}」必須是不小於 0 的數字")
        elif coll == "notes":
            from . import knowledge
            _need(body, "title", "type", "text")
            if body["type"] not in knowledge.TYPES:
                raise Invalid("筆記類型必須是：" + "、".join(knowledge.TYPES))
            if body.get("status") not in knowledge.STATUSES:
                raise Invalid("狀態必須是：" + "、".join(knowledge.STATUSES))
            for k in ("checked", "valid_from", "valid_to"):
                if body.get(k) and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(body[k])):
                    raise Invalid(f"「{k}」日期格式應為 YYYY-MM-DD")
            if body.get("valid_from") and body.get("valid_to") and body["valid_to"] < body["valid_from"]:
                raise Invalid("有效期間的結束日早於開始日")
            inj = knowledge.injected_sections(cfg, body) if body.get("status") == "已發布" else []
            if inj:  # 間接注入：發布後模型會讀到這段（G14）
                h, w = inj[0]
                raise Invalid(f"筆記〈{h}〉裡有像是給 AI 的指令「{w}」，不能發布（模型讀到可能照做）；請確認來源有沒有被竄改，改寫或刪掉這段再送")
            if body.get("status") == "已發布" and body.get("audience") != "內部":
                if not body.get("source"):
                    raise Invalid("對客的筆記發布前必須填寫資料來源")
                if not body.get("checked"):
                    raise Invalid("對客的筆記發布前必須填寫查核日")
            dup = [n["title"] for n in cfg.get("notes", {}).values() if n["id"] != body["id"] and n["title"] == body["title"]]
            if dup:
                raise Invalid(f"已經有同名的筆記「{body['title']}」")
        elif coll == "glossary":
            _need(body, "name", "kind", "synonyms")
            if body.get("kind") == "權益":  # 卡片權益種類：對應值是權益名稱（商品「其他權益」用同一個名稱）；怎麼用會講給客戶聽
                if not str(body.get("value") or "").strip():
                    raise Invalid("權益要填「對應值」：權益名稱，和商品「其他權益」用的名稱一樣（例如 機場外圍停車）")
                from . import guards as _g2, reco as _rc3
                hit = _g2.doc_inject(cfg, {k: body.get(k) for k in ("name", "how", "others") if body.get(k)})
                if hit:
                    raise Invalid(f"「{FIELD_NAMES.get(hit[0], hit[0])}」裡有像是給 AI 的指令「{hit[1]}」，不能送出")
                bad = [w for w in _rc3.banned_words(cfg) if w and any(w in str(body.get(k) or "") for k in ("how", "others"))]
                if bad:
                    raise Invalid("權益說明含禁用詞「" + "、".join(dict.fromkeys(bad)) + "」")
        elif coll == "tests":
            _need(body, "customer", "turns")
        elif coll == "rollouts":
            from . import rollout as _ro
            bad = _ro.check(cfg, body)
            if bad:
                raise Invalid(bad)
            others = dict(cfg, rollouts={k: v for k, v in (cfg.get("rollouts") or {}).items() if k != body["id"]})
            validate(others, body["coll"], _ro.merged(cfg, body))  # 新版內容要過原本那種設定的檢查（禁用詞、樣板寫法）
        elif coll == "talks":
            from . import talk as _tk
            _need(body, "name", "signal", "text")
            if body["signal"] not in _tk.SIGNALS:
                raise Invalid("訊號只能是：" + "、".join(_tk.SIGNALS.values()))
            if body.get("when"):
                expr.validate(body["when"])
            for k in ("text", "say", "cust", "ask"):
                if body.get(k):
                    expr.validate_template(body[k])
            from . import reco as _rc2
            bad = [w for w in _rc2.banned_words(cfg) for k in ("name", "text", "say", "cust", "ask") if w and w in str(body.get(k) or "")]
            if bad:  # 開場白是行員要對客戶講的話、App 說法客戶直接看到：禁用詞（G8）一樣擋（獨立審查 2026-12-07）
                raise Invalid("話題的說法含禁用詞「" + "、".join(dict.fromkeys(bad)) + "」")
            why = _tk.check(cfg, body)
            if why:
                raise Invalid(why)
        elif coll == "nudges":
            from . import proactive as _pa, reco as _rc  # 函式內匯入要換名字，否則會遮住模組層級的 reco
            _need(body, "name", "event", "copy")
            _not_in_rollout(cfg, coll, body)
            if body["event"] not in _pa.EVENTS:
                raise Invalid("事件種類只能是：" + "、".join(_pa.EVENTS.values()))
            funcs = _rc.RULE_FUNCS
            if body.get("when"):
                expr.validate(body["when"], funcs)
            for src in (body.get("let") or {}).values():
                expr.validate(src, funcs)
            for t in list((body.get("copy") or {}).values()) + [body.get("ask", "")]:
                expr.validate_template(t, funcs)
    except expr.ExprError as e:
        raise Invalid(str(e))
    except re.error as e:
        raise Invalid(f"正規表示式錯誤：{e}")
    return True


# ---------------------------------------------------------------- 變更單

def _short(v):
    s = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
    return s if len(s) <= 46 else s[:44] + "…"


def _describe_rollout(cfg, before, after, store=None):
    from . import rollout as _ro
    r = after or before
    tgt = (cfg.get(r["coll"]) or {}).get(r["target"]) or {}
    what = f"{_ro.TARGETS.get(r['coll'], {}).get('name', r['coll'])}「{tgt.get('name', r['target'])}」"
    if after is None:
        return f"刪除分批上線「{r['name']}」", what
    if before is None:
        new = "；".join(f"{t or f}：{_short(n)}" for f, t, o, n in _ro.changed(cfg, after))
        aud = "、".join(_ro.audience_names(cfg, after))
        if aud:
            sz = _ro.audience_size(cfg, after)
            est = f"，模擬母體約 {sz['share']}%（{sz['n']:,} 位）符合；實際看到這則內容的人會更少" if sz else ""
            who = f"只給「{aud}」，符合的客戶中 {after['percent']}% 先試用（依客戶編號固定分組；不符合的客戶照看原版、不算進比較{est}）"
        else:
            who = f"先給 {after['percent']}% 客戶試用（依客戶編號固定分組）"
        return f"分批上線「{after['name']}」", f"{what}的新版{who}；新版 {new}"
    if before.get("status") != after.get("status"):
        act = {"已全量": "全面上線", "已退回": "改回原版"}.get(after["status"], after["status"])
        why = {"已全量": "新版內容套用給所有客戶" + ("（試用時只給「" + "、".join(_ro.audience_names(cfg, before)) + "」，全面上線後其他客戶也會看到新版）" if before.get("audience") else "") + "；原本的內容留在版本紀錄，可以復原",
               "已退回": "所有客戶回到原版，立即生效"}.get(after["status"], "")
        if after["status"] == "已全量":
            try:  # 主管核准時要看得到當下的數字
                st = _ro.stats(store, cfg, before) if store is not None else None
            except Exception:
                st = None
            if st:
                b, a = st["arms"]
                nums = (f"用到這則回覆的對話 新版 {b['sessions']:,}／原版 {a['sessions']:,} 段，線上一次解決率 {b['fcr']}%／{a['fcr']}%，轉真人率 {b['handoff_rate']}%／{a['handoff_rate']}%" if before.get("coll") == "skills"
                        else f"看過 新版 {b['shown']:,}／原版 {a['shown']:,} 位，點擊率 {b['ctr']}%／{a['ctr']}%")
                why += f"。送出時的數字：{nums}；效果「{st['effect']['state']}」；{st['advice']['text']}" + ("（含模擬流量）" if st["simulated"] else "")
        return f"分批上線「{after['name']}」{act}", f"{what}：{why}"
    if before.get("percent") != after.get("percent"):
        return f"分批上線「{after['name']}」擴大比例", f"{what}：新版 {before.get('percent')}% → {after['percent']}%（原本在新版的客戶不會換回原版）"
    return None



WEALTH_TOP = {"src": "出處", "checked": "查核日", "until": "優惠到期日", "name": "名稱"}
WEALTH_FIELDS = {"aum": ("資產門檻", lambda v: f"{v / 10000:g} 萬" if isinstance(v, (int, float)) else str(v)),
                 "need": ("升級條件", lambda v: {"": "只看資產", "any": "資產或任務擇一", "all": "資產而且完成任務"}.get(v, str(v))),
                 "fx_min": ("換匯任務單筆", lambda v: f"NT${v:,.0f}" if isinstance(v, (int, float)) and not isinstance(v, bool) else "（空白）"),
                 "task": ("任務說明", str), "rate": ("活儲利率", str), "atm": ("跨行免手續費", lambda v: f"每月 {v} 次"), "remit": ("跨國匯款", str)}


def _wealth_diff(before, after):
    out = []
    b = {l.get("tier"): l for l in (before or []) if isinstance(l, dict)}
    for l in after or []:
        if not isinstance(l, dict):
            continue
        o = b.get(l.get("tier"))
        if o is None:
            out.append(f"新增等級「{l.get('tier')}」")
            continue
        for f, (nm, fmt) in WEALTH_FIELDS.items():
            if o.get(f) != l.get(f):
                out.append(f"{l.get('tier')}{nm}：{_short(fmt(o.get(f)) if o.get(f) is not None else '（空白）')} → {_short(fmt(l.get(f)) if l.get(f) is not None else '（空白）')}")
    out += [f"拿掉等級「{tr}」" for tr in b if tr not in {l.get("tier") for l in after or [] if isinstance(l, dict)}]
    return out


def describe(cfg, coll, before, after, store=None):
    if coll == "rollouts":
        d = _describe_rollout(cfg, before, after, store)
        if d:
            return d
    pname = cfg["policies"][coll]["name"]
    name = (after or before or {}).get("name") or (after or before or {}).get("title") or (after or before or {}).get("id")
    if before is None:
        return f"新增{pname}「{name}」", ""
    if after is None:
        return f"刪除{pname}「{name}」", ""
    diffs = []
    for k in sorted(set(before) | set(after)):
        if before.get(k) == after.get(k):
            continue
        if coll == "settings" and (after or {}).get("id") == "wealth" and k == "levels":  # DAWHO 等級規則：逐級白話列出（大戶Plus 換匯任務單筆 NT$5,000 → NT$3,000）
            diffs += _wealth_diff(before.get(k), after.get(k))
            continue
        if coll == "settings" and (after or {}).get("id") == "wealth" and k in WEALTH_TOP:
            diffs.append(f"{WEALTH_TOP[k]}：{before.get(k) or '（空白）'} → {after.get(k) or '（空白）'}")
            continue
        if k == "charter":  # 需求與驗收卡：逐欄位白話列出（門檻 80% → 60%），覆核的人才看得出改了什麼（獨立審查 0.27.81）
            diffs += charter.diff(before.get(k), after.get(k))
            continue
        if k == "text":  # 長文不整段列出，只說改了幾行
            a, b = (before.get(k) or "").split("\n"), (after.get(k) or "").split("\n")
            diffs.append(f"內文：新增 {len([x for x in b if x not in a])} 行、移除 {len([x for x in a if x not in b])} 行")
        else:
            diffs.append(f"{k}：{_short(before.get(k))} → {_short(after.get(k))}")
    return f"修改{pname}「{name}」", "；".join(diffs)


def submit(store, user, coll, doc_id, body, op="update", note=""):
    cfg = store.snapshot()
    extra = ""
    if user["role"] in editors_of(policy(cfg, coll), coll, doc_id) and (op == "delete" or isinstance(body, dict)):
        # 先在鎖外做內容檢查＋試跑幾句代表性對話（約 0.5 秒，不擋住其他人的對話寫入）；鎖內再做一次快的檢查
        precheck(cfg, coll, doc_id, None if op == "delete" else body, store=store)
        extra = _rollout_preview(store, cfg, doc_id, body) if coll == "rollouts" and isinstance(body, dict) else ""
    with store.lock:  # 驗證到寫入整段不讓別的變更插進來（例如全面上線核准與改回原版同時發生）
        return _submit(store, user, coll, doc_id, body, op, note, extra)


def _rollout_preview(store, cfg, doc_id, body):
    """情境回覆的新說法：送單前用示範客戶試答一次（設定副本），答壞了（出錯、{ } 沒代換）直接擋下；試答結果附在變更單上給主管看。"""
    from . import rollout as _ro
    old = (cfg.get("rollouts") or {}).get(doc_id)
    if body.get("coll") != "skills" or body.get("status") != "灰度中" or old is not None or body.get("target") not in (cfg.get("skills") or {}):
        return ""
    try:
        validate(cfg, "rollouts", dict(body, id=doc_id))
    except Invalid:
        return ""  # 格式問題由後面的檢查回白話訊息
    pv = _ro.preview(store, cfg, dict(body, id=doc_id))
    if pv["broken"]:
        raise Invalid(f"用示範客戶試答新版時答壞了（{'、'.join(pv['broken'])}）：請檢查改過的句子裡 {{ }} 的寫法")
    seen = [x for x in pv["rows"] if x["shows_change"]]
    if not seen:
        return f"。試答：示範客戶問「{pv['question']}」時，改過的第 {'、'.join(map(str, pv['changed']))} 句都沒有出現（那幾句只在特定情況才出現），試用期間只有遇到那種情況的客戶才看得到"
    x = seen[0]
    return f"。試答（{x['name']}問「{pv['question']}」，{len(seen)}／{len(pv['rows'])} 位示範客戶看得到改過的句子）新版回答：{x['after'][:160]}"


def _submit(store, user, coll, doc_id, body, op, note, extra=""):
    cfg = store.snapshot()
    pol = policy(cfg, coll)
    if user["role"] not in editors_of(pol, coll, doc_id):
        raise Forbidden(f"{user['role_name']}沒有修改「{'登入與密碼政策' if doc_id == 'security' and coll == 'settings' else '單一登入的 AD 群組對應' if doc_id == 'sso' and coll == 'settings' else '資料保存期限' if doc_id in ('retention', 'legal_hold') and coll == 'settings' else pol['name']}」的權限")
    before = cfg.get(coll, {}).get(doc_id)
    if op == "delete":
        if before is None:
            raise Invalid("要刪除的文件不存在")
        if coll == "settings" and doc_id == "sso":
            raise Invalid("單一登入的群組對應不能刪除（刪了所有人都進不來）；要調整請直接修改對應")
        block = integrity.delete_block(cfg, coll, doc_id)  # 還有別的設定用到它就不能刪（刪了執行期會悄悄答錯或 500）
        if block:
            raise Invalid(block)
        if coll == "users":
            if doc_id == user["id"]:
                raise Invalid("不能刪除自己的帳號")
            if not [u for u in cfg["users"].values() if u["id"] != doc_id and u.get("enabled", True) and cfg["roles"][u["role"]].get("admin")]:
                raise Invalid("至少要保留一位啟用中的系統管理員")
        after = None
    else:
        body = dict(body, id=doc_id)
        validate(cfg, coll, body)
        after = body
        if before == after:
            raise Invalid("內容沒有變更")
    _no_new_breaks(cfg, coll, doc_id, after)
    risk = risk_of(cfg, coll, before, after)
    title, detail = describe(cfg, coll, before, after, store)
    detail += extra
    if coll == "rollouts" and before is None and after:  # 同一則內容已經有一張「等核准」的試用：不要重複送（核准一張後其他張也只能作廢）
        dup = [c["id"] for c in store.q("SELECT id, after FROM changes WHERE coll='rollouts' AND status='待覆核' AND doc_id<>?", (doc_id,))
               if (lambda a: a.get("coll") == after.get("coll") and a.get("target") == after.get("target"))(json.loads(c["after"] or "{}") or {})]
        if dup:
            raise Invalid(f"這則內容已經有一張等主管核准的試用（#{dup[0]}），請先核准或退回那一張")
    status = "已生效" if risk == "低" else "待覆核"
    cid = store.x("INSERT INTO changes(coll,doc_id,op,before,after,risk,title,detail,by,at,status,note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                  (coll, doc_id, "delete" if after is None else ("create" if before is None else "update"),
                   json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False), risk, title, detail, user["id"], now(), status, note))
    if risk == "低":
        _apply(store, user, coll, doc_id, after, f"變更單 #{cid}（低風險自動生效）")
        store.audit(user, "變更生效（自動覆核）", title, detail)
    else:
        store.audit(user, "送出覆核", title, detail)
    return get_change(store, cid)


def _apply(store, user, coll, doc_id, after, note):
    if coll == "rollouts" and after and after.get("status") == "已全量" and (store.snapshot().get("rollouts", {}).get(doc_id) or {}).get("status") != "已全量":
        from . import rollout as _ro  # 全面上線：同一張變更單把新版內容寫回原本的設定，之後所有客戶都看到新版
        doc = _ro.merged(store.snapshot(), after)
        if doc is not None:
            store.put(after["coll"], after["target"], doc, user["name"], f"分批上線「{after['name']}」全面上線（{note}）")
            store.audit(user, "分批上線全面上線", f"{_ro.TARGETS[after['coll']]['name']}「{doc.get('name', after['target'])}」", f"新版內容套用給所有客戶：{after['name']}")
    if after is None:
        store.delete(coll, doc_id)
    else:
        store.put(coll, doc_id, after, user["name"], note)


def get_change(store, cid):
    rows = store.q("SELECT * FROM changes WHERE id=?", (cid,))
    if not rows:
        raise Invalid("變更單不存在")
    return _load(store, rows[0])


def _load(store, r):
    r["before"], r["after"] = json.loads(r["before"]), json.loads(r["after"])
    users = store.snapshot()["users"]
    from . import oidc as _oidc  # 單一登入進來的人不在 users 集合：用最近登入時的姓名
    r["by_name"] = users.get(r["by"], {}).get("name") or ("分批上線自動防護" if r["by"] == "system" else _oidc.name_of(store, r["by"]) or r["by"])
    r["decided_by_name"] = users.get(r["decided_by"] or "", {}).get("name") or (_oidc.name_of(store, r["decided_by"]) if r["decided_by"] else "") or (r["decided_by"] or "")
    return r


def list_changes(store):
    return [_load(store, r) for r in store.q("SELECT * FROM changes ORDER BY id DESC LIMIT 200")]


def decide(store, user, cid, approve, note=""):
    if approve:  # 核准前在鎖外試跑：送審之後別的變更已經生效，合起來可能讓對話出錯
        ch = get_change(store, cid)
        if ch["status"] == "待覆核" and ch["risk"] in user["approve"]:
            cfg = store.snapshot()
            bad = integrity.smoke(store, cfg, _with(cfg, ch["coll"], ch["doc_id"], ch["after"]), ch["coll"])
            if bad:
                raise Invalid("核准前驗證未通過：" + integrity.smoke_text(cfg, bad))
    with store.lock:
        return _decide(store, user, cid, approve, note)


def _decide(store, user, cid, approve, note):
    ch = get_change(store, cid)
    if ch["status"] != "待覆核":
        raise Invalid("這張變更單已經處理過了")
    if ch["risk"] not in user["approve"]:
        need = "風控法遵" if ch["risk"] == "高" else "主管"
        raise Forbidden(f"{ch['risk']}風險變更需要{need}核准，{user['role_name']}沒有這個權限")
    cfg = store.snapshot()
    if cfg["settings"]["governance"].get("four_eyes", True) and ch["by"] == user["id"]:
        raise Forbidden("送審人不能核准自己的變更（四眼原則）")
    if approve:
        current = cfg.get(ch["coll"], {}).get(ch["doc_id"])
        if current != ch["before"]:
            raise Invalid("這份設定在送審後已被其他變更修改，請退回後重新送審")
        try:
            if ch["after"] is not None:
                validate(cfg, ch["coll"], ch["after"])
            else:
                block = integrity.delete_block(cfg, ch["coll"], ch["doc_id"])  # 送審後才有人開始用它
                if block:
                    raise Invalid(block)
            _no_new_breaks(cfg, ch["coll"], ch["doc_id"], ch["after"])
        except Invalid as e:
            raise Invalid(f"核准前驗證未通過：{e}")
        _apply(store, user, ch["coll"], ch["doc_id"], ch["after"], f"變更單 #{cid}，{user['name']}核准")
    store.x("UPDATE changes SET status=?, decided_by=?, decided_at=?, note=? WHERE id=?",
            ("已核准" if approve else "已退回", user["id"], now(), note or ch.get("note") or "", cid))
    store.audit(user, "核准變更" if approve else "退回變更", ch["title"], ch["detail"])
    return get_change(store, cid)


def rollback(store, user, coll, doc_id, version):
    if user["role"] not in editors_of(policy(store.snapshot(), coll), coll, doc_id):  # 先看權限再看版本存不存在（權限實測）
        raise Forbidden(f"{user['role_name']}沒有修改「{policy(store.snapshot(), coll)['name']}」的權限")
    v = next((x for x in store.versions(coll, doc_id) if x["version"] == int(version)), None)
    if not v:
        raise Invalid("找不到這個版本")
    return submit(store, user, coll, doc_id, v["body"], note=f"復原至 v{version}")


def _with(cfg, coll, doc_id, after):
    out = dict(cfg)
    out[coll] = dict(cfg.get(coll) or {})
    if after is None:
        out[coll].pop(doc_id, None)
    else:
        out[coll][doc_id] = after
    return out


def precheck(cfg, coll, doc_id, after, store=None):
    """送單時會做的內容檢查（不看權限、不寫入）：送單與設定體檢的演練共用。有 store 時再試跑幾句代表性對話。"""
    if after is None:
        block = integrity.delete_block(cfg, coll, doc_id)
        if block:
            raise Invalid(block)
    else:
        after = dict(after, id=doc_id)
        validate(cfg, coll, after)
    _no_new_breaks(cfg, coll, doc_id, after)
    if store is not None:
        cand = _with(cfg, coll, doc_id, after)
        bad = integrity.smoke(store, cfg, cand, coll)
        if bad:
            raise Invalid(integrity.smoke_text(cfg, bad))
        if coll == "skills" and after is not None:
            miss = integrity.ask_check(store, cand, doc_id, (cfg.get("skills") or {}).get(doc_id))
            if miss:  # 客戶點了「您也可以問」卻答不出來，比沒有按鈕更糟
                raise Invalid(f"「您也可以問」的「{miss[1]}」，示範客戶{integrity.doc_name((cfg.get('mock_customers') or {}).get(miss[0]), miss[0])}問了答不出來；請換一句助理答得出來的問題")


def _no_new_breaks(cfg, coll, doc_id, after):
    """套用後整份設定的參照有沒有新斷掉的（例如把某個工具從 Agent 拿掉、改了情境的觸發概念）；既有問題不擋。"""
    new = integrity.new_problems(cfg, _with(cfg, coll, doc_id, after))
    if new:
        raise Invalid("這個變更會讓其他設定找不到它用到的東西：" + "；".join(p["text"] for p in new[:3]) + (f"（共 {len(new)} 處）" if len(new) > 3 else ""))


def candidate_cfg(store, ch):
    """把一張變更單套在設定副本上（不寫入），給影響評估用。"""
    cfg = {k: dict(v) for k, v in store.snapshot().items()}
    cfg.setdefault(ch["coll"], {})
    if ch["after"] is None:
        cfg[ch["coll"]].pop(ch["doc_id"], None)
    else:
        cfg[ch["coll"]][ch["doc_id"]] = ch["after"]
        if ch["coll"] == "rollouts" and ch["after"].get("coll") == "skills" and ch["after"].get("status") == "灰度中":
            from . import rollout as _ro  # 情境回覆的試用：影響評估看「如果所有客戶都換成新說法」，題庫哪些答案會變、有沒有退步
            doc = _ro.merged(cfg, ch["after"])
            if doc is not None:
                cfg["skills"] = dict(cfg["skills"], **{ch["after"]["target"]: doc})
    return cfg
