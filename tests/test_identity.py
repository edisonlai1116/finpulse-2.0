"""客戶身分權杖（審查 R4）：只收 App 登入系統簽的、沒過期的、對象是本平台的 HS256 權杖。"""
import base64
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from fp import identity  # noqa: E402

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


if __name__ == "__main__":
    unittest.main()
