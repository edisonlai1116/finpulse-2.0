"""客戶身分權杖（審查 R4）：只收 App 登入系統簽的、沒過期的、對象是本平台的 HS256 權杖。"""
import base64
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from fp import identity  # noqa: E402
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import customer_token  # noqa: E402  模擬「App 登入系統」用私鑰簽 RS256

K = b"shared-secret-with-app-login"


class TokenTest(unittest.TestCase):
    def test_roundtrip(self):
        self.assertEqual(identity.verify(identity.sign("C001", secret=K), secret=K), "C001")

    def test_rejects_tampering_and_wrong_key(self):
        t = identity.sign("C001", secret=K)
        h, b, s = t.split(".")
        body = json.loads(base64.urlsafe_b64decode(b + "=="))
        body["sub"] = "C002"  # 竄改客戶代號
        forged = h + "." + base64.urlsafe_b64encode(json.dumps(body).encode()).rstrip(b"=").decode() + "." + s
        for bad in (forged, identity.sign("C001", secret=b"other"), "a.b.c", "", "x" * 40):
            with self.assertRaises(identity.TokenError):
                identity.verify(bad, secret=K)

    def test_rejects_alg_none_expired_and_long_lived(self):
        none = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode() + "." + identity.sign("C001", secret=K).split(".")[1] + ".AA"
        with self.assertRaises(identity.TokenError):
            identity.verify(none, secret=K)
        with self.assertRaises(identity.TokenError) as e:
            identity.verify(identity.sign("C001", ttl=60, secret=K, now=1000), secret=K, now=2000)
        self.assertIn("過期", str(e.exception))
        with self.assertRaises(identity.TokenError):
            identity.verify(identity.sign("C001", ttl=identity.MAX_TTL + 60, secret=K), secret=K)



class Rs256Test(unittest.TestCase):
    """主線 6：App 登入系統（行內 IdP）用私鑰簽 RS256，平台只拿公鑰（JWKS）。"""
    @classmethod
    def setUpClass(cls):
        cls.priv, cls.jwks = customer_token.keygen(kid="k1")
        cls.priv2, cls.jwks2 = customer_token.keygen(kid="k2")

    def setUp(self):
        for k in ("FP_CUSTOMER_TOKEN_JWKS", "FP_CUSTOMER_TOKEN_SECRET", "FP_CUSTOMER_TOKEN_ISS"):
            self.addCleanup(os.environ.pop, k, None)
            os.environ.pop(k, None)
        identity._JW.update(src=None, at=0.0, keys={}, error="", tried=0.0)

    def keys(self, *sets):
        return identity._load_jwks(json.dumps({"keys": [k for s in sets for k in s["keys"]]}))

    def test_roundtrip_and_tampering(self):
        keys = self.keys(self.jwks)
        tok = customer_token.sign(self.priv, "C001")
        self.assertEqual(identity.verify(tok, jwks=keys), "C001")
        h, b, s = tok.split(".")
        body = json.loads(base64.urlsafe_b64decode(b + "=="))
        body["sub"] = "C002"
        forged = h + "." + base64.urlsafe_b64encode(json.dumps(body).encode()).rstrip(b"=").decode() + "." + s
        for bad in (forged, customer_token.sign(self.priv2, "C001"),  # 別把私鑰簽的（kid 不同）
                    h + "." + b + "." + s[:-4] + "AAAA", h + "." + b + ".AA"):
            with self.assertRaises(identity.TokenError):
                identity.verify(bad, jwks=keys)
        # 有效期太長、對象不對都不收；aud 是清單（OIDC 常見）時有本平台就收
        with self.assertRaises(identity.TokenError):
            identity.verify(customer_token.sign(self.priv, "C001", ttl=identity.MAX_TTL + 60), jwks=keys)
        with self.assertRaises(identity.TokenError):
            identity.verify(customer_token.sign(self.priv, "C001", aud="other"), jwks=keys)

    def test_jwks_mode_refuses_hs256_and_checks_issuer(self):
        path = os.path.join(os.environ.get("TMPDIR", "/tmp"), "fp_test_jwks_%d.json" % os.getpid())
        with open(path, "w") as f:
            json.dump(self.jwks, f)
        self.addCleanup(os.remove, path)
        os.environ["FP_CUSTOMER_TOKEN_JWKS"] = path
        self.assertTrue(identity.configured())
        self.assertEqual(identity.status()["kids"], ["k1"])
        self.assertEqual(identity.verify(customer_token.sign(self.priv, "C003")), "C003")
        with self.assertRaises(identity.TokenError):
            identity.verify(identity.sign("C003"))  # 平台的示範金鑰簽的 HS256：設了公鑰就不收
        none = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode() + "." + customer_token.sign(self.priv, "C003").split(".")[1] + "."
        with self.assertRaises(identity.TokenError):
            identity.verify(none + "AA")
        os.environ["FP_CUSTOMER_TOKEN_ISS"] = "https://idp.bank.local"
        with self.assertRaises(identity.TokenError):
            identity.verify(customer_token.sign(self.priv, "C003"))
        self.assertEqual(identity.verify(customer_token.sign(self.priv, "C003", iss="https://idp.bank.local")), "C003")
        # IdP 換金鑰：檔案換成新公鑰，看到新的 kid 就重讀，不用重啟
        with open(path, "w") as f:
            json.dump({"keys": self.jwks["keys"] + self.jwks2["keys"]}, f)
        identity._JW["tried"] = 0.0
        self.assertEqual(identity.verify(customer_token.sign(self.priv2, "C002", iss="https://idp.bank.local")), "C002")

    def test_nbf_crit_https_and_slow_idp(self):
        keys = self.keys(self.jwks)
        tok = customer_token.sign(self.priv, "C001")
        h, b, _ = tok.split(".")
        enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
        body = json.loads(base64.urlsafe_b64decode(b + "=="))
        head = json.loads(base64.urlsafe_b64decode(h + "=="))
        for hh, bb in ((head, dict(body, nbf=body["iat"] + 600)), (dict(head, crit=["exp"]), body)):
            with self.assertRaises(identity.TokenError):
                identity.verify(customer_token.sign_raw(self.priv, enc(hh), enc(bb)), jwks=keys)
        self.assertEqual(identity.verify(customer_token.sign_raw(self.priv, enc(head), enc(dict(body, nbf=body["iat"]))), jwks=keys), "C001")
        # 公鑰網址只收 https；讀不到時一律拒絕，畫面看得到原因
        os.environ["FP_CUSTOMER_TOKEN_JWKS"] = "http://idp.example/jwks"
        with self.assertRaises(identity.TokenError):
            identity.verify(tok)
        self.assertEqual(identity.status()["kids"], [])
        self.assertEqual(identity.status()["error"], "ValueError")
        # IdP 慢的時候：已經有人在重讀，其他請求直接用手上那一份，不排隊等
        os.environ["FP_CUSTOMER_TOKEN_JWKS"] = "https://idp.example/jwks"
        identity._JW.update(src="https://idp.example/jwks", at=0.0, keys=keys, busy=True, tried=0.0)
        self.addCleanup(identity._JW.update, busy=False)
        self.assertEqual(identity.verify(tok), "C001")

    def test_small_or_wrong_type_keys_are_ignored(self):
        small = {"keys": [dict(self.jwks["keys"][0], n=base64.urlsafe_b64encode((2 ** 1023 + 1).to_bytes(128, "big")).rstrip(b"=").decode())]}
        self.assertEqual(identity._load_jwks(json.dumps(small)), {})
        self.assertEqual(identity._load_jwks(json.dumps({"keys": [dict(self.jwks["keys"][0], kty="EC")]})), {})
        self.assertEqual(identity._load_jwks(json.dumps({"keys": [dict(self.jwks["keys"][0], use="enc")]})), {})


if __name__ == "__main__":
    unittest.main()
