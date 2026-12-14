"""交叉銷售成效閉環（ROADMAP 00-0 第一項）：推薦被看到 → 點擊 → 申辦／登錄（轉換），依規則、客群、文案拆開看。

PM 在「推薦與文案 → 成效」看得到「哪條規則最有效、哪個客群沒反應、哪條是點了卻沒辦」，看到問題直接開分批上線試新文案。

- 紀錄（reco_funnel 表，定義在 fp/store.py）：每一列是一位客戶在某個階段碰到某則推薦。
  - 看到（shown）：對話裡的主動提醒、App 首頁的推薦，以及 Agent 回覆裡帶推薦目標的導流按鈕（情境回覆項目設了 offer，
    例如外匯／理財 Agent 說「換匯也算進升級任務」＋「前往換匯」；規則欄記成 skill:情境代號，畫面顯示「對話回覆：情境名稱」）。同一位客戶、同一則推薦、同一條規則、同一個地方一天只記一次（重新整理不灌水）。
  - 點擊（click）：沿用這位客戶最近一次「看到」這則推薦時的規則、客群、語氣、分組；沒看到過就點的記成「沒經過推薦」，不算進任何規則。
  - 轉換（convert）：App 回報客戶送出申辦、完成登錄或預約（/v1/events type=conversion）。點擊後 N 天內（settings/poc.funnel.window_days）
    才算這條推薦帶來的（業界常用的「點擊後歸因」）；沒點過推薦的轉換另計「其他管道」。同一位客戶同一則推薦在歸因期內只算一次。
  - 模擬與否沿用起點：看到的那一列是模擬，後面的點擊、轉換也是模擬（後台同仁預覽首頁、示範腳本、模擬流量都標模擬）。
- 比較：以「人數」算（同一個人看到三次算一人），點擊率＝點擊人數／看到人數、辦成率＝轉換人數／點擊人數、整體轉換率＝轉換人數／看到人數。
  每一格看到的人數未達門檻（settings/poc.funnel.min_shown）一律標「樣本不足」，不下結論；含模擬資料一律標「示範資料」，不能當成果。
  這裡沒有做統計檢定：它是用來找「該試新文案的地方」，要確認新文案比較好，用分批上線比較兩組（rollout.py 有檢定）。
"""
import hashlib
import random
import time

from .store import now

STAGES = ("shown", "click", "convert")
STAGE_NAME = {"shown": "看到", "click": "點擊", "convert": "轉換"}
GOAL_BY_TYPE = {"卡片": "申辦", "活動": "完成登錄", "服務": "使用", "貸款": "申請"}  # 推薦內容沒寫 goal 時，依類型說「轉換」是什麼
DEFAULT = {"min_shown": 30, "window_days": 7, "days": 30}
VIA = {"chat": "對話裡的提醒", "staff": "行員助理", "home": "App 首頁", "app": "App 回報"}

SKILL_RULE = "skill:"  # 回覆裡的導流按鈕：rule 欄記 skill:情境代號（和推薦規則代號分開，規則代號不會有冒號）


def rule_info(cfg, rid):
    """規則代號 → (白話名稱, 推的內容代號, 能不能開分批上線試新文案)。回覆按鈕的「規則」是情境：名稱寫哪個 Agent 的哪個情境，文案在情境回覆裡改。"""
    if rid.startswith(SKILL_RULE):
        sid = rid[len(SKILL_RULE):]
        sk = (cfg.get("skills") or {}).get(sid) or {}
        ag = next((a.get("name", "") for a in (cfg.get("agents") or {}).values() if sid in (a.get("skills") or [])), "")
        oid = next((i.get("offer") for i in sk.get("reply") or [] if isinstance(i, dict) and i.get("offer")), "")
        return "對話回覆：" + (sk.get("name") or sid + "（已刪除）") + (f"（{ag}）" if ag else ""), oid, False
    r = (cfg.get("rules") or {}).get(rid)
    if not r:
        return rid + "（已刪除）", "", False
    return r.get("name", rid), r.get("offer", ""), True


def settings(cfg):
    return dict(DEFAULT, **(((cfg.get("settings") or {}).get("poc") or {}).get("funnel") or {}))


def goal(offer):
    return (offer or {}).get("goal") or GOAL_BY_TYPE.get((offer or {}).get("type", ""), "轉換")


def _ago(days):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - days * 86400))


def _tags(personas):
    """行為標籤存成「、旅遊族、網購族、」：依標籤查時用 LIKE '%、旅遊族、%'，不會把「大戶」對到「大戶Plus」。"""
    if isinstance(personas, str):
        return personas
    return ("、" + "、".join(personas) + "、") if personas else ""


def _ins(store, stage, cid, oid, rule="", seg="", tone="", arm="", via="", conv_id=None, simulated=False, tags=""):
    return store.x("INSERT INTO reco_funnel(at,customer_id,offer,rule,seg,tags,tone,arm,stage,via,conv_id,simulated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                   (now(), cid, oid, rule or "", seg or "", _tags(tags), tone or "", arm or "", stage, via or "", conv_id, int(bool(simulated))))


def shown(store, cid, oid, rule, seg="", tone="", via="chat", conv_id=None, simulated=False, arm="", personas=()):
    """推薦被看到。同一天同一位客戶、同一則、同一條規則、同一個地方只記一次。"""
    if not cid or not oid:
        return False
    today = now()[:10]
    if store.q("SELECT 1 FROM reco_funnel WHERE customer_id=? AND offer=? AND stage='shown' AND at>=? AND rule=? AND via=? AND simulated=? LIMIT 1",
               (cid, oid, today, rule or "", via, int(bool(simulated)))):
        return False
    _ins(store, "shown", cid, oid, rule, seg, tone, arm, via, conv_id, simulated, personas)
    return True


def _last(store, cid, oid, stage, since, conv_id=None):
    if conv_id:
        r = store.q("SELECT * FROM reco_funnel WHERE customer_id=? AND offer=? AND stage=? AND conv_id=? ORDER BY id DESC LIMIT 1", (cid, oid, stage, conv_id))
        if r:
            return r[0]
    r = store.q("SELECT * FROM reco_funnel WHERE customer_id=? AND offer=? AND stage=? AND at>=? ORDER BY id DESC LIMIT 1", (cid, oid, stage, since))
    return r[0] if r else None


def click(store, cfg, cid, oid, via="chat", conv_id=None, simulated=None):
    """推薦被點。規則、客群、語氣、分組沿用最近一次看到時的；沒看過就點的記成沒經過推薦（rule 空白）。"""
    if not cid or not oid:
        return None
    s = _last(store, cid, oid, "shown", _ago(settings(cfg)["window_days"]), conv_id)
    sim = s["simulated"] if s else bool(simulated)
    _ins(store, "click", cid, oid, s["rule"] if s else "", s["seg"] if s else "", s["tone"] if s else "", s["arm"] if s else "", via, conv_id, sim, s["tags"] if s else "")
    return {"rule": s["rule"] if s else "", "simulated": bool(sim)}


def convert(store, cfg, cid, oid, via="app", simulated=None):
    """客戶完成申辦／登錄／預約（App 回報）。點擊後歸因期內才算這條推薦帶來的；同一位客戶同一則推薦在歸因期內只算一次。"""
    offer = (cfg.get("offers") or {}).get(oid)
    if not cid or not offer:
        return {"counted": False, "reason": "找不到這則推薦"}
    since = _ago(settings(cfg)["window_days"])
    if store.q("SELECT 1 FROM reco_funnel WHERE customer_id=? AND offer=? AND stage='convert' AND at>=? LIMIT 1", (cid, oid, since)):
        return {"counted": False, "reason": "這位客戶最近已經算過一次", "goal": goal(offer)}
    c = _last(store, cid, oid, "click", since)
    sim = bool(c and c["simulated"]) or bool(simulated)  # 點擊時是模擬，或這次是示範／後台同仁按的：都算模擬（只能往模擬標，不能把模擬洗成實際）
    rid = c["rule"] if c else ""
    _ins(store, "convert", cid, oid, rid, c["seg"] if c else "", c["tone"] if c else "", c["arm"] if c else "", via, None, sim, c["tags"] if c else "")
    return {"counted": True, "goal": goal(offer), "rule": rule_info(cfg, rid)[0] if rid else "", "rule_id": rid, "attributed": bool(rid), "simulated": bool(sim)}


# ---------------------------------------------------------------- 彙總

def _rate(a, b):
    return round(a / b * 100, 1) if b else None


MIN_CLICK = 10  # 「點了之後完成」至少要幾人點過才看比例（1 人點、1 人辦＝100% 沒有意義）


def _cell(d, min_n):
    s, k, v = d.get("shown", 0), d.get("click", 0), d.get("convert", 0)
    return {"shown": s, "click": k, "convert": v, "ctr": _rate(k, s), "cvr": _rate(v, k), "rate": _rate(v, s), "enough": s >= min_n,
            "cvr_enough": k >= MIN_CLICK, "sim": d.get("sim", 0)}


def _group(store, cols, since, tag=None):
    sel = ", ".join(cols)
    out = {}
    for r in store.q(f"SELECT {sel + ', ' if sel else ''}stage, COUNT(DISTINCT customer_id) n, COUNT(DISTINCT CASE WHEN simulated=1 THEN customer_id END) s "
                     f"FROM reco_funnel WHERE at>=? AND rule<>''{' AND tags LIKE ?' if tag else ''} GROUP BY {sel + ', ' if sel else ''}stage",
                     (since, f"%、{tag}、%") if tag else (since,)):
        key = tuple(r[c] for c in cols)
        d = out.setdefault(key, {"sim": 0})
        d[r["stage"]] = r["n"]
        d["sim"] = max(d["sim"], r["s"])
    return out


def board(store, cfg, days=None):
    """推薦成效：總數、依規則、依客群、規則 × 客群、依語氣，加上白話的「該看哪裡」。"""
    st = settings(cfg)
    days = int(days or st["days"])
    min_n = int(st["min_shown"])
    since = _ago(days)
    rules, offers = cfg.get("rules") or {}, cfg.get("offers") or {}
    tot = _group(store, [], since).get((), {"sim": 0})
    total = _cell(tot, min_n)
    by_rule = _group(store, ["rule"], since)
    by_seg = _group(store, ["seg"], since)
    by_rs = _group(store, ["rule", "seg"], since)
    by_tone = _group(store, ["tone"], since)
    tag_names = [p["name"] for p in sorted((cfg.get("personas") or {}).values(), key=lambda p: p.get("order", 99)) if p.get("kind") != "segment"]
    by_tag = {t: _group(store, ["rule"], since, t) for t in tag_names}  # 行為標籤數量固定（設定裡的 Persona），每個標籤一次查詢
    tag_tot = {t: _group(store, [], since, t).get((), {}) for t in tag_names}
    goals = {}
    for r in store.q("SELECT offer, rule, COUNT(DISTINCT customer_id) n FROM reco_funnel WHERE at>=? AND stage='convert' GROUP BY offer, rule", (since,)):
        g = goal(offers.get(r["offer"]))
        k = "推薦帶來" if r["rule"] else "其他管道"
        goals.setdefault(g, {"推薦帶來": 0, "其他管道": 0})[k] += r["n"]
    active = {r["target"] for r in (cfg.get("rollouts") or {}).values() if r.get("status") == "灰度中" and r.get("coll") == "offers"}
    out_rules = []
    for rid, d in by_rule.items():
        rid = rid[0]
        if not rid:
            continue
        name, oid, can_try = rule_info(cfg, rid)
        r = rules.get(rid) or {}
        o = offers.get(oid) or {}
        c = _cell(d, min_n)
        segs = sorted(({"seg": k[1] or "（未分群）", "kind": "客群", **_cell(v, min_n)} for k, v in by_rs.items() if k[0] == rid), key=lambda x: -x["shown"])
        segs += sorted(({"seg": t, "kind": "標籤", **_cell(by_tag[t][(rid,)], min_n)} for t in tag_names if (rid,) in by_tag[t]), key=lambda x: -x["shown"])
        for x in segs:
            x["cold"] = _cold(x, c)
        out_rules.append(dict(c, id=rid, name=name, offer_id=oid if can_try else "", offer=o.get("name", ""), goal=goal(o), type=o.get("type", ""),
                              enabled=r.get("enabled", True), trying=can_try and oid in active, segs=segs, reply=not can_try))
    out_rules.sort(key=lambda x: (-(x["rate"] or 0) if x["enough"] else 1, -x["shown"]))
    seg_rows = sorted(({"seg": k[0] or "（未分群）", "kind": "客群", **_cell(v, min_n)} for k, v in by_seg.items()), key=lambda x: -x["shown"])
    seg_rows += sorted(({"seg": t, "kind": "標籤", **_cell(v, min_n)} for t, v in tag_tot.items() if v.get("shown")), key=lambda x: -x["shown"])
    tone_rows = sorted(({"tone": k[0] or "（未記）", **_cell(v, min_n)} for k, v in by_tone.items() if k[0]), key=lambda x: -x["shown"])
    relay = {r["stage"]: r["n"] for r in store.q("SELECT stage, COUNT(DISTINCT customer_id) n FROM reco_funnel WHERE at>=? AND rule LIKE ? GROUP BY stage", (since, SKILL_RULE + "%"))}
    relay_sim = store.q("SELECT COUNT(*) n FROM reco_funnel WHERE at>=? AND rule LIKE ? AND simulated=1", (since, SKILL_RULE + "%"))[0]["n"]
    unattributed_click = store.q("SELECT COUNT(DISTINCT customer_id) n FROM reco_funnel WHERE at>=? AND rule='' AND stage='click'", (since,))[0]["n"]
    return {"days": days, "min_shown": min_n, "window_days": int(st["window_days"]), "total": total,
            "goals": [{"goal": g, "reco": v["推薦帶來"], "other": v["其他管道"]} for g, v in sorted(goals.items(), key=lambda e: -sum(e[1].values()))],
            "relay": {"shown": relay.get("shown", 0), "click": relay.get("click", 0), "convert": relay.get("convert", 0), "sim": relay_sim},
            "rules": out_rules, "segments": seg_rows, "tones": tone_rows, "unattributed_click": unattributed_click,
            "insights": insights(out_rules, total, min_n), "simulated": tot.get("sim", 0), "trying": sorted(active),
            "how": f"以人數計：同一位客戶看到幾次都算一人。點擊後 {int(st['window_days'])} 天內完成才算推薦帶來的；看到的人數未達 {min_n} 人標「樣本不足」，不下結論。"}


EXPECT_MIN = 5  # 照這條規則平均的點擊率，這群人應該要有至少幾人點，才判斷「沒反應」（否則只是人少、碰巧沒人點）


def _cold(cell, rule):
    """這群人對這條規則沒反應：樣本夠、照平均應該有 EXPECT_MIN 人以上會點，實際點擊率卻不到平均的一半。"""
    if not (cell["enough"] and rule["enough"] and rule["ctr"]):
        return False
    return cell["shown"] * rule["ctr"] / 100 >= EXPECT_MIN and (cell["ctr"] or 0) < rule["ctr"] * 0.5


def insights(rules, total, min_n):
    """白話的「該看哪裡」：最有效的規則、哪個客群沒反應、哪條點了卻沒辦。只看樣本夠的格子。
    Agent 接力的回覆按鈕不參加評選：客戶自己問到換匯才看到，本來就有這個意圖，不能和主動推的推薦比（獨立審查）。"""
    out = []
    rules = [r for r in rules if not r.get("reply")]
    ok = [r for r in rules if r["enough"] and r["convert"]]
    if ok:
        b = max(ok, key=lambda r: (r["rate"], r["shown"]))
        same = [r for r in rules if r["enough"] and r["type"] == b["type"]]  # 活動登錄本來就比辦卡容易：同類推薦互相比才公平
        n_s = sum(r["shown"] for r in same)
        avg = round(sum(r["convert"] for r in same) / n_s * 100, 1) if len(same) > 1 and n_s else None
        out.append({"kind": "best", "rule_id": b["id"], "offer_id": b["offer_id"], "seg": "",
                    "text": f"最有效：〈{b['name']}〉看到的 {b['shown']} 人裡有 {b['convert']} 人{b['goal']}（{b['rate']}%"
                            + (f"，同屬「{b['type']}」的推薦平均 {avg}%" if avg is not None else f"；這是唯一一條「{b['type']}」類推薦，不同類的目標難易不同，不直接比") + "）。",
                    "hint": "可以考慮提高這條規則的優先順序，或把成功的說法用到同類推薦。"})
    cold = []
    for r in rules:
        if not r["enough"] or not r["ctr"]:
            continue
        cold += [(r, s) for s in r["segs"] if s.get("cold")]
    cold.sort(key=lambda e: ((e[1]["ctr"] or 0) / (e[0]["ctr"] or 1), -e[1]["shown"]))
    for r, s in cold[:3]:
        out.append({"kind": "cold", "rule_id": r["id"], "offer_id": r["offer_id"], "seg": s["seg"], "trying": r["trying"],
                    "text": f"沒反應：〈{r['name']}〉推給{'客群' if s.get('kind') == '客群' else '有「' + s['seg'] + '」標籤的'}{'「' + s['seg'] + '」' if s.get('kind') == '客群' else '客戶'} {s['shown']} 人，"
                            f"點擊率 {s['ctr'] or 0}%（這條規則平均 {r['ctr']}%）。",
                    "hint": "這群人可能不在意這個賣點：試一版針對他們的說法，或在規則條件排除這群人。"})
    for r in rules:
        if r["enough"] and r["click"] >= 10 and total["cvr"] and r["ctr"] and total["ctr"] and r["ctr"] >= total["ctr"] and (r["cvr"] or 0) < total["cvr"] * 0.5:
            out.append({"kind": "leak", "rule_id": r["id"], "offer_id": r["offer_id"], "seg": "", "trying": r["trying"],
                        "text": f"點了卻沒{r['goal']}：〈{r['name']}〉點擊率 {r['ctr']}% 不低，但點了之後只有 {r['cvr'] or 0}% {r['goal']}（平均 {total['cvr']}%）。",
                        "hint": "文案吸引人，但申辦頁或條件說明讓人卻步：先看 App 申辦流程與文案講的條件是否一致。"})
    return out


# ---------------------------------------------------------------- 示範用：模擬一批客戶看到首頁推薦

def _f(*key):
    """模擬時每個（規則、客群）固定的反應強弱；只是示範假設，讓畫面上看得出「有的客群沒反應」。"""
    h = int(hashlib.sha256("|".join(key).encode("utf-8")).hexdigest()[:6], 16) % 6
    return (0.15, 0.7, 1.0, 1.0, 1.25, 1.5)[h]


BASE = {"卡片": (0.12, 0.22), "活動": (0.20, 0.50), "服務": (0.14, 0.35), "貸款": (0.06, 0.15)}  # 示範假設：點擊機率、點了之後完成的機率


def simulate(store, cfg, n=2000, seed=5, budget_s=8.0):
    """模擬 n 位客戶打開 App 首頁看到推薦：有些人點、有些人接著完成申辦或登錄。全部標模擬（不能當成果）。"""
    from . import population, runtime
    rnd = random.Random(f"{seed}|{store.q('SELECT COUNT(*) n FROM reco_funnel WHERE simulated=1')[0]['n']}")
    rows, people, t0 = [], 0, time.time()
    offers = cfg.get("offers") or {}
    seen = set()
    while people < n and time.time() - t0 < budget_s:
        cid = population.cid_of(rnd.randint(1, population.N))
        if cid in seen:
            continue
        seen.add(cid)
        h = runtime.home(store, cid, cfg=cfg, insights=False)
        top, f = h.get("top"), h.get("features") or {}
        if not top:
            continue
        people += 1
        seg = f.get("segment", "") if hasattr(f, "get") else ""
        tone = f.get("tone", "") if hasattr(f, "get") else ""
        tags = _tags(f.get("personas", []) if hasattr(f, "get") else [])
        rid, oid = top["rule_id"], top["offer_id"]
        pc, pv = BASE.get((offers.get(oid) or {}).get("type", ""), (0.1, 0.25))
        at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - rnd.uniform(0, 5) * 86400))
        rows.append((at, cid, oid, rid, seg, tags, tone, "", "shown", "home", None, 1))
        k = _f(rid, seg)
        for t in filter(None, tags.split("、")):  # 行為標籤也有各自的反應（示範假設）：少數標籤對某條規則幾乎沒反應
            k *= (0.2, 1.0, 1.0, 1.0, 1.0, 1.2)[int(hashlib.sha256(f"{rid}|{t}".encode("utf-8")).hexdigest()[:6], 16) % 6]
        if rnd.random() < min(0.9, pc * k):
            rows.append((at, cid, oid, rid, seg, tags, tone, "", "click", "home", None, 1))
            if rnd.random() < min(0.95, pv * _f(rid, seg, "辦")):
                rows.append((at, cid, oid, rid, seg, tags, tone, "", "convert", "app", None, 1))
    with store.lock:
        store.db.executemany("INSERT INTO reco_funnel(at,customer_id,offer,rule,seg,tags,tone,arm,stage,via,conv_id,simulated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        store.db.commit()
    return {"visitors": people, "clicks": sum(1 for r in rows if r[8] == "click"), "converts": sum(1 for r in rows if r[8] == "convert"),
            "seconds": round(time.time() - t0, 1)}
