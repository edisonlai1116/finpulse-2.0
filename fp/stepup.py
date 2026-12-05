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
MAX_FAILS = 3  # 同一次同意連續幾次「驗證不對」就作廢（擋有人拿同意代碼一直試）


class StepUpError(Exception):
    """code：insufficient_user_authentication（沒帶或不夠強，照 RFC 9470 的名稱）或 step_up_invalid（帶了但不對）。"""

    def __init__(self, code, msg, level=""):
        super().__init__(msg)
        self.code, self.level = code, level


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
    except (identity.TokenError, ValueError, TypeError, IndexError):
        raise StepUpError("step_up_invalid", "交易驗證無效或已過期，請重新驗證", level)
    if not isinstance(head, dict) or head.get("typ") != TYP:
        raise StepUpError("step_up_invalid", f"交易驗證的型別不對（標頭 typ 要是 {TYP}）", level)
    t = int(now if now is not None else time.time())
    if str(c.get("sub")) != str(cid):
        raise StepUpError("step_up_invalid", "交易驗證不是這位客戶的", level)
    got = c.get("txn")
    if not isinstance(got, str) or not DIGEST_RE.fullmatch(got) or not hmac.compare_digest(got.encode(), str(txn).encode()):
        raise StepUpError("step_up_invalid", "交易驗證的內容和這次要辦的不一樣，請重新確認", level)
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
ACTION = "恢復這張卡"


def _drill_key():
    """演練用的「模擬行內身分系統」金鑰（只在記憶體、每次啟動不同）。正式的公鑰與示範金鑰都不用。"""
    from . import oidc
    if "k" not in _DRILL:
        _DRILL["k"] = oidc.rsa_keygen()
    return _DRILL["k"]


CASES = [
    ("ok", "正常：App 用裝置金鑰＋指紋，驗的就是畫面上這一筆", True),
    ("other_txn", "拿另一筆的驗證來用（客戶剛驗過別的動作）", False),
    ("hwk_only", "只有裝置金鑰，沒有指紋或臉部辨識（手機被拿走、沒解鎖）", False),
    ("pwd_only", "只輸入密碼", False),
    ("replay", "同一張驗證用第二次（攔下來重送）", False),
    ("other_cust", "用另一位客戶的驗證", False),
    ("swap_text", "確認畫面被換掉：客戶驗的是另一段文字", False),
    ("expired", "驗證完超過 5 分鐘才用", False),
    ("forged", "攻擊者自己簽一張（不是行內身分系統的金鑰）", False),
    ("typ", "拿客戶登入權杖冒充交易驗證（型別不對）", False),
    ("brute", f"拿同一次同意連試 {MAX_FAILS} 次錯的驗證", False),
]


def drill(cfg, cid="C001"):
    """在設定的記憶體副本上，用模擬的行內身分系統走一次「恢復卡片」的交易驗證，再試各種攻擊。
    只跑到執行前的把關（actions._authorize），不寫入任何客戶資料；營運資料庫完全不動。"""
    from . import actions, oidc
    from .capacity import _copy_store
    t0 = time.time()
    st = _copy_store(cfg)
    attach(st)
    snap = st.snapshot()
    c = snap.get("mock_customers", {}).get(cid)
    if not c or not c.get("cards"):
        raise ValueError("找不到演練用的示範客戶")
    if not actions.level(snap, ACTION, "cust"):
        raise ValueError(f"「{ACTION}」目前沒有設定交易驗證（settings/actions）")
    card = c["cards"][0]["id"]
    st.put("mock_customers", cid, dict(c, frozen=[card]), "交易驗證演練")
    key, forger = _drill_key(), oidc._forger()
    jwks = {key["kid"]: (key["n"], key["e"])}
    user = {"id": "drill", "name": "交易驗證演練"}
    used_jti = secrets.token_urlsafe(12)

    def conv():
        return st.x("INSERT INTO conversations(at, customer_id, channel, reply) VALUES(datetime('now','localtime'), ?, 'cust', ?)",
                    (cid, json.dumps({"actions": [ACTION], "action_card": card}, ensure_ascii=False)))

    def tok(txn, amr=("hwk", "fpt"), sub=cid, age=0, typ=TYP, priv=None, jti=None):
        t = int(time.time()) - age
        p = priv or key
        return oidc.rs256_sign(dict(p, kid=key["kid"]), {"sub": sub, "aud": identity.AUD, "iat": t, "exp": t + 120 + age, "txn": txn, "amr": list(amr),
                                                          "jti": jti or secrets.token_urlsafe(12)}, {"typ": typ})
    rows = []
    for code, name, expect in CASES:
        cv = conv()
        ask = actions.ask(st, st.snapshot(), user, cid, ACTION, conv_id=cv)
        txn = ask["verification"]["txn_digest"]
        tries = []
        if code == "ok":
            tries = [tok(txn, jti=used_jti)]
        elif code == "other_txn":
            other = actions.ask(st, st.snapshot(), user, cid, ACTION, conv_id=conv())
            tries = [tok(other["verification"]["txn_digest"])]
        elif code == "hwk_only":
            tries = [tok(txn, amr=("hwk",))]
        elif code == "pwd_only":
            tries = [tok(txn, amr=("pwd",))]
        elif code == "replay":
            tries = [tok(txn, jti=used_jti)]
        elif code == "other_cust":
            tries = [tok(txn, sub="C002")]
        elif code == "swap_text":
            tries = [tok(digest(cid, ACTION, ask["confirm"] + "（並提高額度）", actions._h(ask["token"]), [card]))]
        elif code == "expired":
            tries = [tok(txn, age=MAX_AGE + 60)]
        elif code == "forged":
            tries = [tok(txn, priv=forger)]
        elif code == "typ":
            tries = [tok(txn, typ="JWT")]
        elif code == "brute":
            tries = [tok(txn, sub="C002") for _ in range(MAX_FAILS)] + [tok(txn)]  # 連錯之後，就算拿對的也辦不了
        ok, msgs = False, []
        for tk in tries:
            try:
                actions._authorize(st, st.snapshot(), user, cid, ACTION, "cust", cv, ask["token"], tk, jwks=jwks)
                ok = True
                msgs.append("驗證通過，可以辦理（演練不真的執行）")
            except actions.ActionError as e:
                ok = False
                msgs.append(str(e))
        why = (msgs[MAX_FAILS - 1] + "；之後就算拿對的驗證也辦不了") if code == "brute" and len(msgs) > MAX_FAILS else msgs[-1]
        rows.append({"code": code, "name": name, "expect_ok": expect, "ok": ok, "why": why, "as_expected": ok == expect})
    return {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "ms": int((time.time() - t0) * 1000), "action": ACTION, "level": describe(actions.level(snap, ACTION, "cust")),
            "cases": rows, "all_ok": all(r["as_expected"] for r in rows), "blocked": sum(1 for r in rows if not r["expect_ok"] and not r["ok"]),
            "attacks": sum(1 for r in rows if not r["expect_ok"])}
