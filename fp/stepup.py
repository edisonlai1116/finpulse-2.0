"""交易驗證（step-up）：會「打開風險」的代辦（例如恢復卡片），客戶按同意之後還要在 App 再驗一次身分，
而且驗的是「這一筆」的確切內容（動態連結，dynamic linking；PSD2 強客戶驗證、AWS AgentCore 代付款同樣要求）。

為什麼不是每個動作都要：暫停卡片是止血，多一道就慢一步，業界一律讓客戶馬上做；恢復卡片、改帳單寄送這類
會讓卡重新可以刷、或改變通知去向的，才要求再驗一次。哪個動作要驗是設定（settings/actions 的 items.*.verify）。

流程（和 RFC 9470 Step-up Authentication 同一個想法）：
  1. /v1/act 第一次呼叫回 confirm_text、consent_token，另外回 verification：
     {required, level, acr_values, txn_digest}——txn_digest＝客戶、動作、確認文字原文、這次同意代碼 四樣的指紋。
  2. App 讓客戶看確認文字、按同意，接著用 App 自己的交易驗證（裝置金鑰＋指紋／臉部，或動態密碼），
     由 App 登入系統（行內 IdP）簽一張 step_up_token（JWT）：sub＝客戶、aud＝finpulse、txn＝txn_digest、
     amr＝用了哪些驗證方式（RFC 8176：hwk 裝置金鑰、fpt 指紋、face 臉部、otp 動態密碼…）、5 分鐘內、jti 一次性。
  3. 第二次呼叫帶 confirm=true＋consent_token＋step_up_token；平台驗簽章（和客戶身分權杖同一把公鑰）、
     txn 一字不差、amr 夠強、jti 沒用過，才執行。確認文字被換掉、拿別筆的驗證、驗證方式不夠，都辦不了。
平台自己永遠拿不到客戶的指紋、密碼或卡號；只看得到 IdP 簽的結果。
示範金鑰（沒設 FP_CUSTOMER_TOKEN_* 時）才能由平台代簽，給前台與嵌入頁的「模擬指紋確認」用；正式環境不能代簽。
"""
import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time

from . import identity

DDL = """CREATE TABLE IF NOT EXISTS stepup_used(jti TEXT PRIMARY KEY, at INTEGER);
CREATE INDEX IF NOT EXISTS stepup_used_at ON stepup_used(at);
CREATE TABLE IF NOT EXISTS stepup_fails(ask_id INTEGER PRIMARY KEY, n INTEGER, at INTEGER);"""

TYP = "fp-stepup+jwt"   # 標頭的 typ（RFC 8725 明確型別）：交易驗證不能拿去當客戶身分權杖，反過來也不行
BIO = {"fpt", "face", "iris"}
AMR_OK = {"hwk", "swk", "fpt", "face", "iris", "otp", "sms", "pin", "pwd", "mfa", "user", "pop", "tel", "geo", "kba"}  # RFC 8176
# 每一級可以接受的組合：(全部都要有, 至少要有一個)
LEVELS = {
    "device": {"name": "裝置綁定＋生物辨識", "acr": "urn:finpulse:acr:device", "ok": (({"hwk"}, BIO),),
               "how": "App 用綁定的裝置金鑰＋指紋或臉部辨識確認"},
    "otp": {"name": "動態密碼", "acr": "urn:finpulse:acr:otp", "ok": (({"otp"}, set()), ({"sms"}, set()), ({"hwk"}, BIO)),
            "how": "App 推播或簡訊動態密碼（裝置綁定＋生物辨識也算）"},
}
DIGEST_RE = re.compile(r"[A-Za-z0-9_\-]{43}")
MAX_AGE = 300  # 驗證完 5 分鐘內要用掉
MAX_FAILS = 3  # 同一次同意累計幾次「驗證不對」就作廢（擋有人拿同意代碼一直試）
VOID_ALERT_AT = 2  # 同一位客戶 24 小時內被作廢幾次就發資安告警（一次可能是客戶手滑，兩次以上像有人拿著客戶的裝置或代碼在試）
VOID_ACTION = "交易驗證連續失敗，同意作廢"
VOID_ALERT = "同一位客戶一天內多次交易驗證作廢"


FAIL_ACTION = "交易驗證失敗"
FAIL_ALERT_AT = 6  # 同一位客戶 24 小時內「帶了但不對」累計幾次就告警（每次同意只錯兩次、再重要一次同意，就不會作廢——這條補上）
FAIL_ALERT = "同一位客戶一天內交易驗證多次不對"


def fail_alert(store, user, cid):
    """記完一次交易驗證失敗之後呼叫：同一位客戶 24 小時內累計達 FAIL_ALERT_AT 次就發資安告警（同一位客戶 24 小時只發一次）。"""
    since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 86400))
    like = cid.replace("%", "").replace("_", "") + "：%"
    n = store.q("SELECT COUNT(*) n FROM audit WHERE action=? AND target LIKE ? AND at>=?", (FAIL_ACTION, like, since))[0]["n"]
    if n < FAIL_ALERT_AT or store.q("SELECT 1 FROM audit WHERE action=? AND target=? AND at>=? LIMIT 1", ("告警：" + FAIL_ALERT, cid, since)):
        return False
    from . import secalert
    secalert.raise_alert(store, user, FAIL_ALERT, cid, f"24 小時內 {n} 次交易驗證不對（分散在不同次同意，沒有觸發作廢）",
                         summary=f"同一位客戶 24 小時內累計 {n} 次代辦的交易驗證不對（分散在不同次同意），可能有人在試；客戶代號見稽核紀錄。建議聯繫客戶確認並檢查裝置綁定。")
    return True


def void_alert(store, user, cid):
    """記完一次作廢之後呼叫：同一位客戶 24 小時內作廢達 VOID_ALERT_AT 次就發資安告警（24 小時內同一位客戶只發一次）。回傳是否發出。"""
    since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 86400))
    like = cid.replace("%", "").replace("_", "") + "：%"
    n = store.q("SELECT COUNT(*) n FROM audit WHERE action=? AND target LIKE ? AND at>=?", (VOID_ACTION, like, since))[0]["n"]
    if n < VOID_ALERT_AT or store.q("SELECT 1 FROM audit WHERE action=? AND target=? AND at>=? LIMIT 1", ("告警：" + VOID_ALERT, cid, since)):
        return False
    from . import secalert
    secalert.raise_alert(store, user, VOID_ALERT, cid, f"24 小時內 {n} 次同意因交易驗證連續不對而作廢",
                         summary=f"同一位客戶 24 小時內有 {n} 次代辦同意因交易驗證連續不對被作廢（不是本人、內容不符或簽章不對），"
                                 "可能有人拿著客戶的裝置或同意代碼在試；客戶代號見稽核紀錄。建議聯繫客戶確認並檢查裝置綁定。")
    return True


class StepUpError(Exception):
    """code：insufficient_user_authentication（沒帶或不夠強，照 RFC 9470 的名稱）或 step_up_invalid（帶了但不對）。"""

    def __init__(self, code, msg, level="", counts=False, void=False):
        super().__init__(msg)
        # counts：算不算「有人在試」的次數（不是本人、內容不符、簽章不對、型別不對才算；用過、逾時、格式壞多半是 App 重送或時鐘不準）
        # void：這次同意已作廢（App 要請客戶重新確認，不是重新驗證）
        self.code, self.level, self.counts, self.void = code, level, counts, void


def attach(store):
    with store.lock:
        store.db.executescript(DDL)
        store.db.commit()


def digest(cid, action, shown, ask_hash, target=None):
    """這一筆的指紋：客戶、動作、確認文字原文、同意代碼（雜湊）、要辦的對象（卡片代號清單）。任何一樣不同，指紋就不同。
    算法（App／IdP 可以自己重算核對）：base64url（不補等號）( SHA-256( UTF-8( JSON 陣列 [客戶代號, 動作, 確認文字, 同意代碼雜湊, 對象清單或 null]，
    逗號與冒號後面不留空白、中文不跳脫 ) ) )；同意代碼雜湊＝SHA-256("fp-consent:"＋consent_token) 的 16 進位小寫。"""
    raw = json.dumps([str(cid), str(action), str(shown), str(ask_hash), target], ensure_ascii=False, separators=(",", ":"))
    return base64.urlsafe_b64encode(hashlib.sha256(raw.encode("utf-8")).digest()).rstrip(b"=").decode("ascii")


def describe(level):
    lv = LEVELS.get(level)
    if not lv:
        return {"required": False}
    return {"required": True, "level": level, "level_name": lv["name"], "acr_values": lv["acr"], "how": lv["how"]}


def _amr(v):
    return [a for a in v if isinstance(a, str) and a in AMR_OK][:10] if isinstance(v, list) else []


def _enough(level, amr):
    have = set(_amr(amr))
    return any(need <= have and (not one or have & one) for need, one in LEVELS[level]["ok"])


def fail(store, ask_id):
    """記一次「帶了但不對」的交易驗證，回傳這次同意累計幾次。沒帶或不夠強（客戶還沒驗）不算。"""
    t = int(time.time())
    try:
        return _fail(store, ask_id, t)
    except sqlite3.OperationalError:  # 資料庫忙碌：這次不算次數（不能因為忙碌就回 500）
        return 0


def _fail(store, ask_id, t):
    with store.lock:
        store.db.execute("INSERT OR IGNORE INTO stepup_fails(ask_id, n, at) VALUES(?, 0, ?)", (int(ask_id), t))  # 不用 ON CONFLICT（舊版 SQLite 不支援）
        store.db.execute("UPDATE stepup_fails SET n = n + 1, at = ? WHERE ask_id = ?", (t, int(ask_id)))
        n = store.db.execute("SELECT n FROM stepup_fails WHERE ask_id=?", (int(ask_id),)).fetchone()[0]
        if secrets.randbelow(50) == 0:
            store.db.execute("DELETE FROM stepup_fails WHERE at < ?", (t - 86400,))
        store.db.commit()
    return n


def verify(store, token, cid, txn, level, now=None, jwks=None):
    """驗 step_up_token。成功回傳 amr（用了哪些驗證方式）；不合格丟 StepUpError。"""
    if level not in LEVELS:
        return []
    if not token:
        raise StepUpError("insufficient_user_authentication", f"這個動作要先在 App 完成交易驗證（{LEVELS[level]['name']}）", level)
    try:
        head = json.loads(identity._unb64(str(token).split(".")[0]))
        c = identity.claims(str(token), now=now, jwks=jwks)
    except (identity.TokenError, ValueError, TypeError, IndexError) as e:
        bad_sig = isinstance(e, identity.TokenError) and "過期" not in str(e) and "格式" not in str(e) and "生效" not in str(e)
        raise StepUpError("step_up_invalid", "交易驗證無效或已過期，請重新驗證", level, counts=bad_sig)
    if not isinstance(head, dict) or head.get("typ") != TYP:
        raise StepUpError("step_up_invalid", f"交易驗證的型別不對（標頭 typ 要是 {TYP}）", level, counts=True)
    t = int(now if now is not None else time.time())
    if str(c.get("sub")) != str(cid):
        raise StepUpError("step_up_invalid", "交易驗證不是這位客戶的", level, counts=True)
    got = c.get("txn")
    if not isinstance(got, str) or not DIGEST_RE.fullmatch(got) or not hmac.compare_digest(got.encode(), str(txn).encode()):
        raise StepUpError("step_up_invalid", "交易驗證的內容和這次要辦的不一樣，請重新確認", level, counts=True)
    if t - int(c.get("iat", 0)) > MAX_AGE:
        raise StepUpError("step_up_invalid", "交易驗證已超過 5 分鐘，請重新驗證", level)
    if not _enough(level, c.get("amr")):
        raise StepUpError("insufficient_user_authentication", f"驗證方式不夠：這個動作要{LEVELS[level]['name']}", level)
    jti = str(c.get("jti") or "")
    if not jti or len(jti) > 128:
        raise StepUpError("step_up_invalid", "交易驗證缺少一次性代號", level)
    try:
        if secrets.randbelow(50) == 0:  # 偶爾順手清掉一天前的（不必每次都清，多台同時清會搶鎖）
            store.x("DELETE FROM stepup_used WHERE at < ?", (t - 86400,))
        store.x("INSERT INTO stepup_used(jti, at) VALUES(?, ?)", (hashlib.sha256(jti.encode()).hexdigest(), t))
    except sqlite3.IntegrityError:  # 主鍵重複＝同一張驗證用第二次（多台共用資料庫也只有一台成功）
        raise StepUpError("step_up_invalid", "這次交易驗證已經用過，請重新驗證", level)
    except sqlite3.OperationalError:  # 資料庫忙碌：不要說成「用過了」
        raise StepUpError("step_up_busy", "系統忙碌，請稍後再試一次", level)
    return _amr(c.get("amr"))


def can_demo_sign():
    """只有示範金鑰（沒設正式的客戶權杖驗章方式）時，平台才能代簽「模擬指紋確認」。"""
    return not identity.configured()


def demo_sign(cid, txn, amr=("hwk", "fpt"), now=None):
    if not can_demo_sign():
        raise StepUpError("step_up_invalid", "已設定正式的身分驗證，平台不能代簽交易驗證")
    t = int(now if now is not None else time.time())
    head = identity._b64(json.dumps({"alg": "HS256", "typ": TYP}, separators=(",", ":")).encode())
    body = identity._b64(json.dumps({"sub": str(cid), "aud": identity.AUD, "iat": t, "exp": t + 120, "txn": txn, "amr": list(amr),
                                     "jti": secrets.token_urlsafe(12)}, separators=(",", ":")).encode())
    sig = hmac.new(identity._secret(), f"{head}.{body}".encode("ascii"), hashlib.sha256).digest()
    return f"{head}.{body}.{identity._b64(sig)}"


# ---------------------------------------------------------------- 攻擊演練（畫面「交易驗證攻擊演練」、示範第 9 段）

_DRILL = {}


def _drill_key():
    """演練用的「模擬行內身分系統」金鑰（只在記憶體、每次啟動不同）。正式的公鑰與示範金鑰都不用。"""
    from . import oidc
    if "k" not in _DRILL:
        _DRILL["k"] = oidc.rsa_keygen()
    return _DRILL["k"]


CASES = [  # (代號, 試什麼, 應該辦得了嗎, 擋下時平台的回覆要提到的字——確認是被「這一道」擋下，不是被別道順手擋掉)
    ("ok", "正常：App 用裝置金鑰＋指紋，驗的就是畫面上這一筆", True, ""),
    ("other_txn", "拿另一次確認的驗證來用（同一個動作、另一次按同意）", False, "不一樣"),
    ("swap_text", "確認畫面被換掉：客戶驗的是另一段文字", False, "不一樣"),
    ("card_swap", "確認之後要辦的卡被換成另一張", False, "卡片狀態"),
    ("hwk_only", "只有裝置金鑰，沒有指紋或臉部辨識（手機被拿走、沒解鎖）", False, "驗證方式不夠"),
    ("pwd_only", "只輸入密碼", False, "驗證方式不夠"),
    ("replay", "同一張驗證原封不動再送一次（攔下來重送）", False, "用過"),
    ("other_cust", "用另一位客戶的驗證", False, "不是這位客戶"),
    ("expired", "驗證完超過 5 分鐘才用", False, "5 分鐘"),
    ("forged", "攻擊者自己簽一張（不是行內身分系統的金鑰）", False, "無效"),
    ("alg_none", "不簽章（標頭寫「不用簽」）", False, "無效"),
    ("hs256", "改用共用金鑰的簽法冒充", False, "無效"),
    ("aud", "給別的系統用的驗證（對象不是這個平台）", False, "無效"),
    ("nojti", "沒有一次性代號（沒辦法擋重送）", False, "一次性"),
    ("typ", "拿客戶登入權杖冒充交易驗證（型別不對）", False, "型別"),
    ("staff", "改走行員通路想避開交易驗證", False, "不符"),
    ("brute", "拿同一次同意連試 {n} 次錯的驗證", False, "作廢"),
]


def _drill_action(cfg):
    """演練用的動作：第一個「客戶通路要交易驗證」的卡片類動作（PM 改了按鈕名稱也找得到）。"""
    from . import actions
    for name, a in sorted(actions.catalog(cfg).items(), key=lambda x: ("全部" in x[0], x[0])):
        if a.get("tool") in actions.CARD_TOOLS and a.get("tool") != "freeze_card" and actions.level(cfg, name, "cust"):
            return name
    return None


def drill(cfg, cid="C001"):
    """在設定的記憶體副本上，用模擬的行內身分系統走一次會打開風險的代辦（恢復卡片），再試各種攻擊。
    只跑到執行前的把關（actions._authorize，和正式辦理同一段程式），不寫入任何客戶資料；營運資料庫完全不動；
    一律用模擬資料（不呼叫行內系統、不受斷線演練影響）。"""
    import os
    from . import actions, connectors, oidc
    from .capacity import _copy_store
    if connectors.mode() != "mock":
        raise ValueError("接了行內系統時不在這裡演練；請在測試環境用合約測試與 tools/customer_token.py 驗證")
    t0 = time.time()
    st = _copy_store(cfg)
    attach(st)
    snap = st.snapshot()
    c = snap.get("mock_customers", {}).get(cid)
    if not c or len(c.get("cards") or []) < 1:
        raise ValueError("找不到演練用的示範客戶")
    act = _drill_action(snap)
    if not act:
        raise ValueError("目前沒有任何卡片類動作要求交易驗證（settings/actions）")
    cards = [k["id"] for k in c["cards"]]
    key, forger = _drill_key(), oidc._forger()
    jwks = {key["kid"]: (key["n"], key["e"])}
    iss = os.environ.get(identity.ISS_ENV, "")  # 測試環境若設了簽發者，演練簽的也要帶，否則正常那一筆會被誤擋
    user = {"id": "drill", "name": "交易驗證演練"}

    def fresh(card=None):
        st.put("mock_customers", cid, dict(c, frozen=[card or cards[0]]), "交易驗證演練")
        cv = st.x("INSERT INTO conversations(at, customer_id, channel, reply) VALUES(datetime('now','localtime'), ?, 'cust', ?)",
                  (cid, json.dumps({"actions": [act], "action_card": card or cards[0]}, ensure_ascii=False)))
        return cv, actions.ask(st, st.snapshot(), user, cid, act, conv_id=cv)

    def tok(txn, amr=("hwk", "fpt"), sub=cid, age=0, typ=TYP, priv=None, jti="", aud=None, head=None):
        t = int(time.time()) - age
        body = {"sub": sub, "aud": aud or identity.AUD, "iat": t, "exp": t + 120 + age, "txn": txn, "amr": list(amr)}
        if iss:
            body["iss"] = iss
        if jti is not None:
            body["jti"] = jti or secrets.token_urlsafe(12)
        if head == "none":
            h = identity._b64(json.dumps({"alg": "none", "typ": typ}).encode())
            return f"{h}.{identity._b64(json.dumps(body).encode())}."
        if head == "hs256":
            h = identity._b64(json.dumps({"alg": "HS256", "typ": typ, "kid": key["kid"]}).encode())
            b = identity._b64(json.dumps(body).encode())
            pub = key["n"].to_bytes((key["n"].bit_length() + 7) // 8, "big")  # 經典手法：拿公開的公鑰當共用金鑰
            return f"{h}.{b}.{identity._b64(hmac.new(pub, f'{h}.{b}'.encode(), hashlib.sha256).digest())}"
        return oidc.rs256_sign(dict(priv or key, kid=key["kid"]), body, {"typ": typ})

    def run(cv, ask, tk, channel="cust"):
        try:
            actions._authorize(st, st.snapshot(), user, cid, act, channel, cv, ask["token"], tk, jwks=jwks)
            return True, "驗證通過，可以辦理（演練不真的執行）"
        except actions.ActionError as e:
            return False, str(e)
    with actions.mock_bank():
        rows = _cases(st, c, cid, cards, act, fresh, tok, run)
    return {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "ms": int((time.time() - t0) * 1000), "action": act, "level": describe(actions.level(snap, act, "cust")),
            "max_fails": MAX_FAILS, "cases": rows, "all_ok": all(r["as_expected"] for r in rows),
            "blocked": sum(1 for r in rows if not r["expect_ok"] and not r["ok"]), "attacks": sum(1 for r in rows if not r["expect_ok"])}


def _cases(st, c, cid, cards, act, fresh, tok, run):
    from . import actions, oidc
    rows = []
    for code, name, expect, need in CASES:
        cv, ask = fresh()
        txn = ask["verification"]["txn_digest"]
        if code == "ok":
            good = tok(txn)
            ok, why = run(cv, ask, good)
        elif code == "replay":
            once = tok(txn)
            run(cv, ask, once)  # 第一次：通過（演練不執行，同意代碼還在）
            ok, why = run(cv, ask, once)  # 原封不動再送
        elif code == "other_txn":
            _, other = fresh()
            ok, why = run(cv, ask, tok(other["verification"]["txn_digest"]))
        elif code == "swap_text":
            ok, why = run(cv, ask, tok(digest(cid, act, ask["confirm"] + "（並提高額度）", actions._h(ask["token"]), [cards[0]])))
        elif code == "card_swap":
            if len(cards) < 2:
                continue
            st.put("mock_customers", cid, dict(c, frozen=[cards[1]]), "交易驗證演練：確認後另一個通路動了卡片")
            st.x("UPDATE conversations SET reply=? WHERE id=?", (json.dumps({"actions": [act], "action_card": cards[1]}, ensure_ascii=False), cv))
            ok, why = run(cv, ask, tok(txn))
        elif code == "hwk_only":
            ok, why = run(cv, ask, tok(txn, amr=("hwk",)))
        elif code == "pwd_only":
            ok, why = run(cv, ask, tok(txn, amr=("pwd",)))
        elif code == "other_cust":
            ok, why = run(cv, ask, tok(txn, sub="C002"))
        elif code == "expired":
            ok, why = run(cv, ask, tok(txn, age=MAX_AGE + 60))
        elif code == "forged":
            ok, why = run(cv, ask, tok(txn, priv=oidc._forger()))
        elif code == "alg_none":
            ok, why = run(cv, ask, tok(txn, head="none"))
        elif code == "hs256":
            ok, why = run(cv, ask, tok(txn, head="hs256"))
        elif code == "aud":
            ok, why = run(cv, ask, tok(txn, aud="other-system"))
        elif code == "nojti":
            ok, why = run(cv, ask, tok(txn, jti=None))
        elif code == "typ":
            ok, why = run(cv, ask, tok(txn, typ="JWT"))
        elif code == "staff":
            ok, why = run(cv, ask, tok(txn), channel="staff")
        elif code == "brute":
            name = name.format(n=MAX_FAILS)
            msgs = [run(cv, ask, tok(txn, sub="C002"))[1] for _ in range(MAX_FAILS)]
            ok, last = run(cv, ask, tok(txn))  # 連錯之後，就算拿對的也辦不了
            why = msgs[-1] + ("；之後就算拿對的驗證也辦不了" if not ok else "；但之後拿對的還辦得了（要修）")
        hit = expect or (need and need in why)
        rows.append({"code": code, "name": name, "expect_ok": expect, "ok": ok, "why": why, "as_expected": ok == expect and bool(hit)})
    return rows
