"""環境搬遷：把一個環境的設定整包搬到另一個環境（例如雲端示範站 → 公司電腦，或測試 → 正式）。

原則：
  - 只搬業務設定；帳號、密碼政策、API 用戶端、模擬客戶屬於各環境自己的，不搬
  - 匯入先看差異，再送一張「搬遷單」；風控法遵核准後整包套用（送的人不能自己核准）
  - 只新增與更新，不刪除目的環境多出來的東西
  - 套用前逐份驗證，有一份不合格就整包不套用；套用後可以整包退回
"""
import hashlib
import json

from . import governance
from .store import now

FORMAT = 1
COLLS = ("settings", "channels", "agents", "skills", "tools", "models", "glossary", "ontology", "dictionary", "products", "campaigns", "offers", "rules", "nudges", "talks",
         "personas", "guardrails", "market", "tests", "notes")
# 灰度發布（rollouts）是各環境自己的實驗，不搬；全量後寫回 offers／nudges 的結果才跟著業務設定搬
LOCAL_SETTINGS = ("security", "legal_hold", "sso")  # sso：測試與正式環境的 AD 群組名稱通常不同  # 各環境自己決定，不跟著搬
DDL = """
CREATE TABLE IF NOT EXISTS migrations(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, by TEXT, source TEXT, note TEXT, summary TEXT, payload TEXT, snapshot TEXT,
  status TEXT, decided_by TEXT, decided_at TEXT);
"""


def attach(store):
    with store.lock:
        store.db.executescript(DDL)
        store.db.commit()


def _digest(colls):
    return hashlib.sha256(json.dumps(colls, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def export(cfg, version, by, source=""):
    colls = {c: [d for d in cfg.get(c, {}).values() if not (c == "settings" and d["id"] in LOCAL_SETTINGS)] for c in COLLS}
    return {"kind": "finpulse-config", "format": FORMAT, "version": version, "exported_at": now(), "exported_by": by, "source": source,
            "collections": colls, "sha256": _digest(colls)}


def _name(d):
    return d.get("name") or d.get("title") or d.get("term") or d["id"]


def diff(cfg, pkg):
    """回傳 {problems, summary, items, total}。problems 不是空的就不能送出。"""
    problems = []
    if not isinstance(pkg, dict) or pkg.get("kind") != "finpulse-config":
        return {"problems": ["這不是 FinPulse 的設定包"], "summary": {}, "items": [], "total": 0}
    if pkg.get("format") != FORMAT:
        problems.append(f"設定包格式是第 {pkg.get('format')} 版，這個環境只認得第 {FORMAT} 版")
    colls = pkg.get("collections")
    if not isinstance(colls, dict):
        return {"problems": problems + ["設定包沒有內容"], "summary": {}, "items": [], "total": 0}
    if _digest(colls) != pkg.get("sha256"):
        problems.append("設定包的內容和它的指紋對不起來：檔案可能不完整或被改過")
    names = {p["id"]: p["name"] for p in cfg.get("policies", {}).values()}
    summary, items = {}, []
    for c, docs in colls.items():
        if c not in COLLS:
            problems.append(f"設定包含有不能搬遷的集合「{c}」")
            continue
        here = cfg.get(c, {})
        s = {"name": names.get(c, c), "added": 0, "changed": 0, "same": 0, "only_here": 0}
        ids = set()
        for d in docs if isinstance(docs, list) else []:
            if not isinstance(d, dict) or not d.get("id") or (c == "settings" and d["id"] in LOCAL_SETTINGS):
                continue
            ids.add(d["id"])
            op = "added" if d["id"] not in here else "same" if here[d["id"]] == d else "changed"
            s[op] += 1
            if op != "same":
                items.append({"coll": c, "coll_name": s["name"], "id": d["id"], "name": _name(d), "op": "新增" if op == "added" else "更新"})
        s["only_here"] = len([k for k in here if k not in ids and not (c == "settings" and k in LOCAL_SETTINGS)])
        summary[c] = s
    if not problems:  # 預覽就先說：整包套上去會不會有設定指到這個環境沒有的東西（核准時同一套檢查，擋下就整包不套用）
        from . import integrity
        merged = {k: dict(v) for k, v in cfg.items() if isinstance(v, dict)}
        docs = []
        for it in items:
            d = next(x for x in colls[it["coll"]] if isinstance(x, dict) and x.get("id") == it["id"])
            merged.setdefault(it["coll"], {})[it["id"]] = d
            docs.append((it["coll"], d))
        for c, d in docs:  # 格式檢查（平台設定不能拿掉欄位等）在預覽就說
            try:
                governance.validate(merged, c, d, before=cfg.get(c, {}).get(d["id"]))
            except governance.Invalid as e:
                problems.append(f"{_name(d)}：{e}")
        problems += ["套用後會找不到：" + p["text"] for p in integrity.new_problems(cfg, merged)[:5]]
    return {"problems": problems, "summary": summary, "items": items, "total": len(items)}


def _load(r):
    r = dict(r)
    r["summary"] = json.loads(r["summary"] or "{}")
    r.pop("payload", None)
    r.pop("snapshot", None)
    return r


def listing(store):
    return [_load(r) for r in store.q("SELECT id,at,by,source,note,summary,status,decided_by,decided_at FROM migrations ORDER BY id DESC LIMIT 50")]


def submit(store, user, pkg, note=""):
    if user["role"] not in ("data", "admin"):
        raise governance.Forbidden(f"搬遷單只有數據團隊或系統管理員能送，{user['role_name']}沒有這個權限")
    cfg = store.snapshot()
    d = diff(cfg, pkg)
    if d["problems"]:
        raise governance.Invalid("；".join(d["problems"]))
    if not d["total"]:
        raise governance.Invalid("設定包和這個環境的設定完全相同，沒有需要搬遷的")
    summary = {"added": sum(s["added"] for s in d["summary"].values()), "changed": sum(s["changed"] for s in d["summary"].values()),
               "by_coll": {s["name"]: [s["added"], s["changed"]] for s in d["summary"].values() if s["added"] or s["changed"]},
               "from_version": pkg.get("version", ""), "exported_at": pkg.get("exported_at", ""), "sha": pkg.get("sha256", "")[:16]}
    mid = store.x("INSERT INTO migrations(at,by,source,note,summary,payload,status) VALUES(?,?,?,?,?,?,?)",
                  (now(), user["id"], str(pkg.get("source") or "")[:80], note[:200], json.dumps(summary, ensure_ascii=False), json.dumps(pkg["collections"], ensure_ascii=False), "待覆核"))
    store.audit(user, "送出搬遷單", f"#{mid}", f"新增 {summary['added']}、更新 {summary['changed']}・來源 {pkg.get('source') or '未註明'}・指紋 {summary['sha']}")
    return get(store, mid)


def get(store, mid):
    r = store.q("SELECT id,at,by,source,note,summary,status,decided_by,decided_at FROM migrations WHERE id=?", (int(mid),))
    if not r:
        raise governance.Invalid("搬遷單不存在")
    return _load(r[0])


def decide(store, user, mid, approve):
    """核准＝整包套用。回傳 (搬遷單, 有異動的筆記 [(id, 舊內容)])，後者給呼叫端同步知識庫資料夾。"""
    if "高" not in user["approve"]:
        raise governance.Forbidden(f"搬遷單屬高風險，需要風控法遵核准，{user['role_name']}沒有這個權限")
    if approve:  # 鎖外先試跑幾句代表性對話（約 0.5 秒）；鎖內再做參照與格式檢查
        row = store.q("SELECT payload FROM migrations WHERE id=? AND status='待覆核'", (int(mid),))
        if row:
            from . import integrity
            cfg = store.snapshot()
            merged, _todo = _merge(cfg, json.loads(row[0]["payload"]))
            bad = integrity.smoke(store, cfg, merged)
            if bad:
                raise governance.Invalid(integrity.smoke_text(cfg, bad) + "。整包沒有套用")
    with store.lock:  # 從驗證到寫入不讓別的變更單插進來（兩邊各自檢查都過、合起來卻斷掉）
        return _decide(store, user, mid, approve)


def _merge(cfg, colls):
    merged = {k: dict(v) for k, v in cfg.items()}
    todo = []
    for c, docs in colls.items():
        for d in docs:
            if c in COLLS and not (c == "settings" and d["id"] in LOCAL_SETTINGS) and cfg.get(c, {}).get(d["id"]) != d:
                merged.setdefault(c, {})[d["id"]] = d
                todo.append((c, d))
    return merged, todo


def _decide(store, user, mid, approve):
    if "高" not in user["approve"]:  # 先看權限再看資料：沒有權限的人連搬遷單存不存在都不該知道（權限實測）
        raise governance.Forbidden(f"搬遷單屬高風險，需要風控法遵核准，{user['role_name']}沒有這個權限")
    row = store.q("SELECT * FROM migrations WHERE id=?", (int(mid),))
    if not row:
        raise governance.Invalid("搬遷單不存在")
    row = row[0]
    if row["status"] != "待覆核":
        raise governance.Invalid("這張搬遷單已經處理過了")
    cfg = store.snapshot()
    if cfg["settings"]["governance"].get("four_eyes", True) and row["by"] == user["id"]:
        raise governance.Forbidden("送出的人不能核准自己的搬遷單（四眼原則）")
    notes = []
    if approve:
        merged, todo = _merge(cfg, json.loads(row["payload"]))
        for c, d in todo:  # 先全部驗完，有一份不合格就整包不動
            try:
                governance.validate(merged, c, d, before=cfg.get(c, {}).get(d["id"]))  # 改前要用這個環境原本的（merged 已經換成新包）
            except governance.Invalid as e:
                raise governance.Invalid(f"{c}／{d['id']} 驗證未通過：{e}。整包沒有套用")
        from . import integrity  # 整包套上去之後，有沒有設定指到這個環境沒有的東西（例如情境用到這邊沒有的工具）
        broken = integrity.new_problems(cfg, merged)
        if broken:
            raise governance.Invalid("套用後會有設定找不到它用到的東西：" + "；".join(p["text"] for p in broken[:3]) + (f"（共 {len(broken)} 處）" if len(broken) > 3 else "") + "。整包沒有套用")
        snap = [[c, d["id"], cfg.get(c, {}).get(d["id"])] for c, d in todo]
        for c, d in todo:
            store.put(c, d["id"], d, user["id"], f"搬遷單 #{mid}，{user['name']}核准")
            if c == "notes":
                notes.append((d["id"], cfg.get(c, {}).get(d["id"])))
        store.x("UPDATE migrations SET snapshot=? WHERE id=?", (json.dumps(snap, ensure_ascii=False), int(mid)))
    store.x("UPDATE migrations SET status=?, decided_by=?, decided_at=? WHERE id=?", ("已套用" if approve else "已退回", user["id"], now(), int(mid)))
    s = json.loads(row["summary"])
    store.audit(user, "核准搬遷單" if approve else "退回搬遷單", f"#{mid}", f"新增 {s['added']}、更新 {s['changed']}")
    return get(store, mid), notes


def revert(store, user, mid):
    """整包還原：更新過的改回原樣，新增的拿掉。之後又被改過的文件不動，列出來請人處理。"""
    if "高" not in user["approve"]:
        raise governance.Forbidden(f"還原搬遷單需要風控法遵，{user['role_name']}沒有這個權限")
    row = store.q("SELECT * FROM migrations WHERE id=?", (int(mid),))
    if not row or row[0]["status"] != "已套用":
        raise governance.Invalid("只有已套用的搬遷單可以還原")
    with store.lock:
        return _revert(store, user, mid, row[0])


def _revert(store, user, mid, row):
    if store.q("SELECT status FROM migrations WHERE id=?", (int(mid),))[0]["status"] != "已套用":  # 鎖外檢查之後可能已被別人還原
        raise governance.Invalid("只有已套用的搬遷單可以還原")
    cfg, colls = store.snapshot(), json.loads(row["payload"])
    applied = {(c, d["id"]): d for c, docs in colls.items() for d in docs}
    skipped, notes, done, plan = [], [], 0, []
    cand = {k: dict(v) for k, v in cfg.items()}
    for c, doc_id, before in json.loads(row["snapshot"] or "[]"):
        if cfg.get(c, {}).get(doc_id) != applied.get((c, doc_id)):
            skipped.append(f"{c}／{doc_id}")
            continue
        plan.append((c, doc_id, before))
        if before is None:
            cand.setdefault(c, {}).pop(doc_id, None)
        else:
            cand.setdefault(c, {})[doc_id] = before
    from . import integrity  # 套用後別人開始用搬進來的東西（例如情境用了搬進來的詞）：還原會讓它們找不到
    broken = integrity.new_problems(cfg, cand)
    if broken:
        raise governance.Invalid("還原後會有設定找不到它用到的東西：" + "；".join(p["text"] for p in broken[:3]) + "。請先改掉這些地方再還原（整包沒有動）")
    for c, doc_id, before in plan:
        cur = cfg.get(c, {}).get(doc_id)
        if before is None:
            store.delete(c, doc_id)
        else:
            store.put(c, doc_id, before, user["id"], f"還原搬遷單 #{mid}")
        if c == "notes":
            notes.append((doc_id, cur))
        done += 1
    store._snap = None
    store.x("UPDATE migrations SET status='已還原', decided_by=?, decided_at=? WHERE id=?", (user["id"], now(), int(mid)))
    store.audit(user, "還原搬遷單", f"#{mid}", f"還原 {done} 份" + (f"；之後又被改過、沒有動的：{'、'.join(skipped[:8])}" if skipped else ""))
    return dict(get(store, mid), skipped=skipped, reverted=done), notes
