"""模擬「行內身分系統」（OIDC IdP），給 IT 在自己電腦試走一次 FP_AUTH=oidc 的完整登入。只用標準函式庫。

    python tools/mock_idp.py --port 9400 --client-id finpulse --secret 換成一串長字 --redirect http://127.0.0.1:8080/auth/oidc/callback

    FP_AUTH=oidc FP_OIDC_ISSUER=http://127.0.0.1:9400 FP_OIDC_CLIENT_ID=finpulse FP_OIDC_CLIENT_SECRET=同一串 \\
      python server.py --port 8080

打開 http://127.0.0.1:8080/ → 「用行內帳號登入」→ 這裡選一位模擬員工（等同在 AD FS／Entra 登入）→ 回平台，角色由 AD 群組決定。
http 只在本機、非正式環境（FP_ENV 不是 prod）才收；正式環境的 IdP 一定是 https。
這支只為了演練與測試：員工、群組都是虛構的，金鑰每次啟動隨機產生，不要拿來上線。
"""
import argparse
import html
import json
import os
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from fp import oidc  # noqa: E402


def make_handler(idp, redirect):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json", headers=()):
            data = body if isinstance(body, bytes) else (json.dumps(body, ensure_ascii=False).encode("utf-8") if ctype == "application/json" else body.encode("utf-8"))
            self.send_response(code)
            self.send_header("Content-Type", ctype + ("; charset=utf-8" if "charset" not in ctype else ""))
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            q = dict(urllib.parse.parse_qsl(u.query))
            if u.path == "/.well-known/openid-configuration":
                return self._send(200, idp.discovery())
            if u.path == "/jwks":
                return self._send(200, idp.jwks())
            if u.path == "/logout":
                return self._send(200, "<p>已登出模擬身分系統。</p>", "text/html")
            if u.path == "/authorize":
                if redirect and q.get("redirect_uri") != redirect:
                    return self._send(400, {"error": "invalid_request", "error_description": "redirect_uri 和登錄的不同"})
                who = q.get("login_hint", "")
                if who:  # 測試用：直接指定員工（等同已在 AD 登入）
                    try:
                        return self._send(302, b"", headers=[("Location", idp.authorize(q, who))])
                    except oidc.Denied as e:
                        return self._send(403, {"error": "access_denied", "error_description": str(e)})
                rows = "".join(f'<p><a href="/authorize?{html.escape(urllib.parse.urlencode(dict(q, login_hint=k)))}">{html.escape(p["name"])}</a>'
                               f'　<small>{html.escape(p["dept"])}・{html.escape("、".join(p["groups"]))}{"・已停用" if not p["enabled"] else ""}</small></p>'
                               for k, p in idp.people.items())
                return self._send(200, f"<!doctype html><meta charset=utf-8><title>模擬行內身分系統</title><body style='font-family:sans-serif;padding:32px'>"
                                       f"<h2>模擬行內身分系統（AD）</h2><p>選一位員工登入（正式環境這裡是行內的帳號密碼＋多因子）：</p>{rows}</body>", "text/html")
            return self._send(404, {"error": "not_found"})

        def do_POST(self):
            if urllib.parse.urlsplit(self.path).path != "/token":
                return self._send(404, {"error": "not_found"})
            n = int(self.headers.get("Content-Length") or 0)
            form = dict(urllib.parse.parse_qsl(self.rfile.read(min(n, 16384)).decode("utf-8")))
            cid, sec = form.get("client_id"), form.get("client_secret")
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Basic "):
                import base64
                raw = base64.b64decode(auth[6:]).decode("utf-8")
                cid, _, sec = raw.partition(":")
                cid, sec = urllib.parse.unquote(cid), urllib.parse.unquote(sec)
            try:
                return self._send(200, idp.token(form, client_id=cid, secret=sec or ""))
            except oidc.Denied as e:
                return self._send(401 if "密鑰" in str(e) else 400, {"error": "invalid_grant", "error_description": str(e)})

    return H


def serve(port=0, client_id="finpulse", secret="mock-secret-change-me", redirect="", issuer=None, key=None):
    """啟動模擬 IdP（背景執行緒）。回傳 (伺服器, MockIdP)；測試用 port=0 自動挑一個。"""
    srv = ThreadingHTTPServer(("127.0.0.1", port), None)
    iss = issuer or f"http://127.0.0.1:{srv.server_address[1]}"
    idp = oidc.MockIdP(iss, client_id, secret, key=key)
    srv.RequestHandlerClass = make_handler(idp, redirect)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, idp


def main(argv=None):
    ap = argparse.ArgumentParser(description="模擬行內身分系統（OIDC IdP）")
    ap.add_argument("--port", type=int, default=9400)
    ap.add_argument("--client-id", default="finpulse")
    ap.add_argument("--secret", required=True)
    ap.add_argument("--redirect", default="", help="只接受這個回呼網址（建議設）")
    a = ap.parse_args(argv)
    print("產生金鑰中…", flush=True)
    srv, idp = serve(a.port, a.client_id, a.secret, a.redirect)
    print(f"模擬身分系統：{idp.issuer}（issuer）  client_id={a.client_id}", flush=True)
    print("員工：" + "、".join(f"{k} {p['name']}（{'、'.join(p['groups'])}）" for k, p in idp.people.items()), flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    main()
