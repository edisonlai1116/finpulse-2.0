"""灰度發布與 A/B：新版本先給一部分客戶，看數字再決定全量或退回。

數百萬客戶不能一次全換。每一項灰度是設定庫 rollouts 集合裡的一份文件，和其他設定一樣走變更單：
  {id, name, coll: "offers"|"nudges", target: "O6", patch: {"copy": {...}}, percent: 10, status: "灰度中"|"已全量"|"已退回", note}

  - 分組：依「灰度代號＋客戶編號」雜湊，同一位客戶永遠看到同一版；比例調高時，原本在新版的人不會被換回原版。
  - 執行期 apply(cfg, cid)：把這位客戶該看到的新版疊在設定副本上，只複製被改到的那個集合，其他集合原樣共用（不影響檢索快取）。
  - 全量：核准後把新版內容寫回原本的設定（同一張變更單，見 governance._apply）；退回：低風險、立即生效。
  - 比較：看過這則內容的客戶數、點擊的客戶數、點擊率；這段期間的對話回答率、轉真人率、👎、線上一次解決率。
    每組人數不到門檻（settings/poc 的 ab）不下結論；用兩組比例檢定（95% 信賴）才說「有差」；含模擬流量一律標示。

正式環境：分組規則不變（雜湊在 App 閘道或平台都可以算），曝光與點擊改由 App 埋點送進來。
"""
import hashlib
import math

from .store import now

STATUSES = ("灰度中", "已全量", "已退回")
TARGETS = {  # 可以灰度的設定種類 → 可以換的欄位（只換對客文字，條件與規則不在灰度範圍內）
    "offers": {"name": "推薦文案", "fields": ("copy", "cta")},
    "nudges": {"name": "主動提醒文案", "fields": ("copy", "ask", "cta")},
}
ARMS = {"B": "新版", "A": "原版"}
DEFAULT_AB = {"min_per_arm": 100, "conv_min_per_arm": 30}
Z95 = 1.96


def active(cfg):
    return [r for r in (cfg.get("rollouts") or {}).values() if r.get("status") == "灰度中"]


def arm(r, cid):
    """B＝新版。雜湊落在 0–9999，小於比例×100 的進新版：比例只會把更多人「加進」新版，不會把人換回去。"""
    h = int(hashlib.sha256(f"{r['id']}|{cid}".encode("utf-8")).hexdigest()[:8], 16) % 10000
    return "B" if h < float(r.get("percent", 0)) * 100 else "A"


def merged(cfg, r):
    cur = (cfg.get(r["coll"]) or {}).get(r["target"])
    return None if cur is None else dict(cur, **(r.get("patch") or {}))


def apply(cfg, cid):
    """回傳 (這位客戶看到的設定, {灰度代號: 'A' 或 'B'})。沒有進行中的灰度就原樣回傳。"""
    act = active(cfg)
    if not act:
        return cfg, {}
    arms, out = {}, None
    for r in act:
        a = arms[r["id"]] = arm(r, cid)
        if a != "B":
            continue
        doc = merged(cfg, r)
        if doc is None:
            continue
        if out is None:
            out = dict(cfg)
        if out[r["coll"]] is cfg[r["coll"]]:
            out[r["coll"]] = dict(cfg[r["coll"]])
        out[r["coll"]][r["target"]] = doc
    return (out or cfg), arms


def tag(arms):
    """存在對話紀錄的分組標記，前後加逗號方便查詢：,G1:B,G2:A,"""
    return ("," + ",".join(f"{k}:{v}" for k, v in sorted(arms.items())) + ",") if arms else ""


def log(store, cfg, cid, coll, target, kind, conv_id=None, simulated=False):
    """某則內容被看到（shown）或被點擊（click）：只記有灰度在跑的那幾則。"""
    for r in active(cfg):
        if r["coll"] == coll and r["target"] == target:
            store.x("INSERT INTO ab_log(at,exp,arm,customer_id,kind,conv_id,simulated) VALUES(?,?,?,?,?,?,?)",
                    (now(), r["id"], arm(r, cid), cid, kind, conv_id, int(bool(simulated))))


def offer_id(cfg, name_or_id):
    offers = cfg.get("offers") or {}
    if name_or_id in offers:
        return name_or_id
    return next((o["id"] for o in offers.values() if o.get("name") == name_or_id), None)


# ---------------------------------------------------------------- 驗證（governance.validate 呼叫）

def check(cfg, body):
    """回傳錯誤訊息或 None。新版內容要能通過原本那種設定的驗證（禁用詞、樣板寫法），由呼叫端再驗一次合併後的文件。"""
    for k in ("name", "coll", "target", "patch", "status"):
        if body.get(k) in (None, "", {}, []):
            return f"缺少必要欄位「{k}」"
    if body["coll"] not in TARGETS:
        return "目前只能灰度：" + "、".join(t["name"] for t in TARGETS.values())
    if body["target"] not in (cfg.get(body["coll"]) or {}):
        return f"找不到要灰度的對象 {body['target']}"
    if body["status"] not in STATUSES:
        return "狀態只能是：" + "、".join(STATUSES)
    old = (cfg.get("rollouts") or {}).get(body["id"])
    if old and old.get("status") != "灰度中":
        return f"這項灰度已經{old.get('status')}，不能再改；要再試新文案請另開一項"
    p = body.get("percent")
    if isinstance(p, bool) or not isinstance(p, (int, float)) or not 1 <= p <= 99:
        return "新版比例要是 1～99 的數字（要給所有人請用「全量」）"
    if not isinstance(body["patch"], dict):
        return "新版內容格式不對"
    extra = [k for k in body["patch"] if k not in TARGETS[body["coll"]]["fields"]]
    if extra:
        return "灰度只能換對客文字，不能改：" + "、".join(extra)
    if body["status"] == "灰度中":
        dup = [r["name"] for r in active(cfg) if r["id"] != body["id"] and r["coll"] == body["coll"] and r["target"] == body["target"]]
        if dup:
            return f"同一則內容已經有灰度在進行（{dup[0]}），先全量或退回再開新的"
    cur = cfg[body["coll"]][body["target"]]
    if all(cur.get(k) == v for k, v in body["patch"].items()):
        return "新版內容和目前的一樣"
    return None


# ---------------------------------------------------------------- 比較

def _z(x1, n1, x2, n2):
    """兩組比例檢定的 z 值（新版 − 原版）。"""
    if not n1 or not n2:
        return 0.0
    p = (x1 + x2) / (n1 + n2)
    se = math.sqrt(p * (1 - p) * (1 / n1 + 1 / n2))
    return 0.0 if se == 0 else (x1 / n1 - x2 / n2) / se


def _pct(a, b):
    return round(a / b * 100, 1) if b else None


def ab_settings(cfg):
    doc = ((cfg.get("settings") or {}).get("poc") or {}).get("ab") or {}
    return {k: doc.get(k, v) for k, v in DEFAULT_AB.items()}


def stats(store, cfg, r):
    st = ab_settings(cfg)
    arms = {a: {"arm": a, "name": ARMS[a], "shown": 0, "clicked": 0, "conv": 0, "ok": 0, "handoff": 0, "down": 0, "sessions": 0, "resolved": 0, "sim": 0} for a in ("B", "A")}
    for row in store.q("SELECT arm, kind, COUNT(DISTINCT customer_id) n, SUM(simulated) sim FROM ab_log WHERE exp=? GROUP BY arm, kind", (r["id"],)):
        if row["arm"] in arms:
            arms[row["arm"]]["shown" if row["kind"] == "shown" else "clicked"] = row["n"]
            arms[row["arm"]]["sim"] += row["sim"] or 0
    for a, d in arms.items():
        conv = store.q("SELECT id, session_id, ok, handoff, simulated FROM conversations WHERE ab LIKE ?", (f"%,{r['id']}:{a},%",))
        ids = [c["id"] for c in conv]
        down = set()
        for i in range(0, len(ids), 500):  # 分批查，避免一次帶太多參數
            part = ids[i:i + 500]
            down |= {e["conv_id"] for e in store.q(f"SELECT conv_id FROM events WHERE type='feedback' AND data LIKE '%down%' AND conv_id IN ({','.join('?' * len(part))})", part)}
        sess = {}
        for c in conv:
            s = sess.setdefault(c["session_id"], True)
            sess[c["session_id"]] = s and bool(c["ok"]) and not c["handoff"] and c["id"] not in down
        d.update(conv=len(conv), ok=sum(c["ok"] for c in conv), handoff=sum(c["handoff"] for c in conv), down=len(down),
                 sessions=len(sess), resolved=sum(sess.values()), sim=d["sim"] + sum(c["simulated"] for c in conv))
        d.update(ctr=_pct(d["clicked"], d["shown"]), answer_rate=_pct(d["ok"], d["conv"]), handoff_rate=_pct(d["handoff"], d["conv"]),
                 down_rate=_pct(d["down"], d["conv"]), fcr=_pct(d["resolved"], d["sessions"]))
    b, a = arms["B"], arms["A"]
    # 效果：點擊率
    if min(b["shown"], a["shown"]) < st["min_per_arm"]:
        effect = {"state": "樣本不足", "text": f"每組至少 {st['min_per_arm']:,} 位客戶看過才比較（目前新版 {b['shown']:,} 位、原版 {a['shown']:,} 位）"}
    else:
        z = _z(b["clicked"], b["shown"], a["clicked"], a["shown"])
        diff = round((b["clicked"] / b["shown"] - a["clicked"] / a["shown"]) * 100, 1)
        if abs(z) >= Z95:
            effect = {"state": "新版較好" if z > 0 else "新版較差", "z": round(z, 2), "diff": diff,
                      "text": f"新版點擊率{'高' if z > 0 else '低'} {abs(diff)} 個百分點，差異在統計上站得住（95% 信賴）"}
        else:
            effect = {"state": "差異不明顯", "z": round(z, 2), "diff": diff, "text": f"相差 {diff:+} 個百分點，可能只是隨機波動，還不能說哪一版比較好"}
    # 安全：新版有沒有讓服務變差（單邊檢定，變差才算）
    safety = []
    for k, name, worse in (("handoff", "轉真人率", 1), ("down", "👎 比例", 1), ("ok", "回答率", -1)):
        if min(b["conv"], a["conv"]) < st["conv_min_per_arm"]:
            safety.append({"name": name, "state": "樣本不足", "text": f"每組至少 {st['conv_min_per_arm']} 則對話才判斷"})
            continue
        z = _z(b[k], b["conv"], a[k], a["conv"]) * worse
        bad = z >= 1.645
        safety.append({"name": name, "state": "變差" if bad else "沒有變差", "text": f"新版 {_pct(b[k], b['conv'])}%、原版 {_pct(a[k], a['conv'])}%"})
    worse = [s["name"] for s in safety if s["state"] == "變差"]
    enough = effect["state"] != "樣本不足" and all(s["state"] != "樣本不足" for s in safety)
    if worse:
        advice = {"level": "bad", "text": f"建議退回：新版的{'、'.join(worse)}明顯變差"}
    elif not enough:
        advice = {"level": "wait", "text": "繼續觀察：樣本還不夠，先不下結論"}
    elif effect["state"] == "新版較好":
        advice = {"level": "ok", "text": "新版較好、服務沒有變差：可以擴大比例或全量"}
    elif effect["state"] == "新版較差":
        advice = {"level": "bad", "text": "建議退回：新版點擊率較低"}
    else:
        advice = {"level": "ok", "text": "兩版效果差不多、服務沒有變差：可依品牌與合規考量決定是否全量"}
    sim = b["sim"] + a["sim"]
    return {"arms": [b, a], "effect": effect, "safety": safety, "advice": advice, "settings": st, "simulated": sim,
            "caveat": "含模擬流量：模擬時兩組的點擊機率設成一樣，只用來驗證分流與統計方法，不能當成文案成效。" if sim else ""}


def overview(store, cfg):
    rows = sorted((cfg.get("rollouts") or {}).values(), key=lambda r: (r.get("status") != "灰度中", r["id"]))
    out = []
    for r in rows:
        tgt = (cfg.get(r["coll"]) or {}).get(r["target"]) or {}
        pend = store.q("SELECT id, title FROM changes WHERE coll='rollouts' AND doc_id=? AND status='待覆核' ORDER BY id DESC LIMIT 1", (r["id"],))
        out.append({"doc": r, "target_name": tgt.get("name", r["target"]), "kind_name": TARGETS.get(r["coll"], {}).get("name", r["coll"]),
                    "current": {k: tgt.get(k) for k in (r.get("patch") or {})}, "stats": stats(store, cfg, r), "pending": pend[0] if pend else None})
    new = store.q("SELECT id, title, after FROM changes WHERE coll='rollouts' AND op='create' AND status='待覆核' ORDER BY id DESC")  # 送出但還沒核准的新灰度
    return {"items": out, "waiting": [{"id": c["id"], "title": c["title"]} for c in new], "targets": {k: v["name"] for k, v in TARGETS.items()}, "settings": ab_settings(cfg)}


# ---------------------------------------------------------------- 示範用：模擬客戶來訪

def simulate(store, cfg, r, n=3000, seed=11, click_rate=0.08, chats_per_arm=40):
    """模擬 n 位「會看到這則內容」的客戶來訪：看到 → 有些人點 → 每組再挑幾位接著問問題（看服務有沒有變差）。
    兩組點擊機率相同；每組挑一樣多人發問，只是為了兩組都有足夠的對話可比，比較的是「比例」，不受人數影響。"""
    import random
    import time

    from . import population, runtime
    rnd = random.Random(f"{seed}|{r['id']}|{store.q('SELECT COUNT(*) n FROM ab_log WHERE exp=?', (r['id'],))[0]['n']}")
    picked = []
    if r["coll"] == "offers":
        name = cfg["offers"][r["target"]]["name"]
        pool = [x["id"] for x in population._q("SELECT id FROM population WHERE offer=?", (name,))]  # 名單試算的索引：先找可能的人，再逐一確認
        rnd.shuffle(pool)
        tries, seen, t0 = 0, set(), time.time()
        while len(picked) < n and tries < n * 30 and time.time() - t0 < 8:  # 名單索引還沒建好時改用隨機找，最多花 8 秒
            cid = pool[tries] if tries < len(pool) else population.cid_of(rnd.randint(1, population.N))
            tries += 1
            if cid in seen:
                continue
            seen.add(cid)
            top = runtime.home(store, cid, cfg=cfg)["top"]
            if top and top["offer_id"] == r["target"]:
                picked.append(cid)
    else:
        picked = list(dict.fromkeys(population.cid_of(rnd.randint(1, population.N)) for _ in range(n)))  # 主動提醒：模擬「事件已發生、提醒已送出」
    rows, by_arm = [], {"A": [], "B": []}
    for cid in picked:
        a = arm(r, cid)
        by_arm[a].append(cid)
        rows.append((now(), r["id"], a, cid, "shown", None, 1))
        if rnd.random() < click_rate:
            rows.append((now(), r["id"], a, cid, "click", None, 1))
    with store.lock:
        store.db.executemany("INSERT INTO ab_log(at,exp,arm,customer_id,kind,conv_id,simulated) VALUES(?,?,?,?,?,?,?)", rows)
        store.db.commit()
    chats = 0
    for a, people in by_arm.items():
        for cid in rnd.sample(people, min(chats_per_arm, len(people))):
            res = runtime.turn(store, cid, rnd.choice(population.QUESTIONS), channel="cust", simulated=True)
            chats += 1
            if rnd.random() < 0.2:
                store.x("INSERT INTO events(at,conv_id,type,data) VALUES(?,?,?,?)", (now(), res["conv_id"], "feedback", '{"value": "' + ("up" if res["meta"]["ok"] else "down") + '"}'))
    return {"visitors": len(picked), "new": len(by_arm["B"]), "old": len(by_arm["A"]), "chats": chats}
