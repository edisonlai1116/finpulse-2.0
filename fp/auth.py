"""存取密碼。

設了環境變數 FP_PASSWORD 才啟用；啟用後所有頁面與 API 都要先輸入密碼。
放到雲端主機（例如 Render）時一定要設：偵測到雲端環境卻沒有密碼，整站不開放。

這只是「進門的鎖」，所有人共用一組密碼；進門之後的角色切換仍是示範用的模擬登入。
正式環境要接行內單一登入。
"""
import hashlib
import hmac
import os
import threading
import time

COOKIE = "fp_session"
TTL = 12 * 3600


class Gate:
    def __init__(self, password=None, hosted=None):
        self.password = os.environ.get("FP_PASSWORD", "") if password is None else password
        self.hosted = bool(os.environ.get("RENDER") or os.environ.get("FP_HOSTED")) if hosted is None else hosted
        self.enabled = bool(self.password)
        self.locked = self.hosted and not self.enabled
        # 簽章金鑰由密碼導出：重新啟動後登入仍有效，改密碼則全部失效
        self._secret = hashlib.sha256(("fp-session|" + self.password).encode("utf-8")).digest()
        self._fails, self._lock = {}, threading.Lock()

    def _sign(self, exp):
        return hmac.new(self._secret, exp.encode(), hashlib.sha256).hexdigest()

    def token(self):
        exp = str(int(time.time() + TTL))
        return f"{exp}.{self._sign(exp)}"

    def valid(self, token):
        exp, _, sig = (token or "").partition(".")
        return bool(self.enabled and exp.isdigit() and int(exp) > time.time() and hmac.compare_digest(sig, self._sign(exp)))

    def login(self, ip, password):
        """回傳 (成功？, 訊息)。同一來源 5 分鐘內錯 5 次就要等 1 分鐘，擋掉猜密碼。"""
        now = time.time()
        with self._lock:
            fails = [t for t in self._fails.get(ip, []) if now - t < 300]
            if len(fails) >= 5 and now - fails[-1] < 60:
                return False, "嘗試次數過多，請 1 分鐘後再試"
            if hmac.compare_digest(str(password or "").encode("utf-8"), self.password.encode("utf-8")):
                self._fails.pop(ip, None)
                return True, ""
            self._fails[ip] = fails + [now]
            return False, "密碼不正確"


LOGIN_PAGE = """<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>FinPulse Agent Platform</title>
<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#16284A;font-family:"Noto Sans TC","PingFang TC","Microsoft JhengHei",sans-serif}
form{background:#fff;border-radius:12px;padding:32px 34px;width:320px;box-shadow:0 12px 40px rgba(0,0,0,.35)}h1{margin:0 0 4px;font-size:20px;color:#16284A}h1 b{color:#D98B2B}
p{margin:0 0 18px;font-size:13px;color:#667085}input{width:100%;box-sizing:border-box;font-size:15px;padding:10px 12px;border:1px solid #CBD2DC;border-radius:6px}
button{margin-top:12px;width:100%;font-size:15px;font-weight:800;padding:10px;border:0;border-radius:6px;background:#D98B2B;color:#fff;cursor:pointer}
#e{min-height:18px;margin-top:10px;font-size:13px;color:#C0392B;font-weight:700}small{display:block;margin-top:14px;font-size:12px;color:#98A2B3;line-height:1.6}</style></head>
<body><form id="f"><h1>Fin<b>Pulse</b> Agent Platform</h1><p>PoC 示範環境，請輸入存取密碼</p>
<input id="p" type="password" autocomplete="current-password" placeholder="密碼" autofocus><button>進入</button><div id="e"></div>
<small>本環境只含模擬資料，未連接任何行內系統。<br>版本 v__VERSION__</small></form>
<script>document.getElementById('f').addEventListener('submit',go);async function go(ev){ev.preventDefault();const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:document.getElementById('p').value})});
if(r.ok){location.href='/';}else{const j=await r.json().catch(()=>({}));document.getElementById('e').textContent=j.error||'無法登入';}return false;}</script></body></html>"""

LOCKED_PAGE = """<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8"><meta name="robots" content="noindex,nofollow"><title>尚未開放</title></head>
<body style="font-family:sans-serif;padding:48px;line-height:1.8"><h2>尚未設定存取密碼</h2>
<p>這個環境放在雲端主機上，必須先設定密碼才會開放。</p><p>請到主機後台的 Environment 新增環境變數 <code>FP_PASSWORD</code>，儲存後重新部署。</p></body></html>"""


def _script_hash(page):
    """登入頁唯一一段內嵌程式的 sha256，給內容安全政策白名單用（政策不允許其他內嵌程式）。"""
    import base64
    import hashlib
    import re as _re
    body = _re.search(r"<script>(.*?)</script>", page, _re.S).group(1)
    return "'sha256-" + base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode() + "'"


LOGIN_SCRIPT_HASH = _script_hash(LOGIN_PAGE)
