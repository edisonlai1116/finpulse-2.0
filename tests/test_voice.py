"""語音對話：口語版的整理規則、行內語音模型的接線（假模型）、權限與安全標頭。"""
import base64
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fake_llm  # noqa: E402
import server  # noqa: E402
from fp import accounts, llm, runtime, seed, voice  # noqa: E402
from fp.store import Store  # noqa: E402


class SpokenTest(unittest.TestCase):
    def test_numbers_read_naturally(self):
        self.assertEqual(voice._int_zh(32000), "三萬兩千")
        self.assertEqual(voice._int_zh(1005), "一千零五")
        self.assertEqual(voice._int_zh(12), "十二")
        self.assertEqual(voice._int_zh(3091456), "三百零九萬一千四百五十六")
        t = voice.say_numbers("加碼每期上限 NT$1,000，日本消費 4.5%，活動到 12/31")
        self.assertEqual(t, "加碼每期上限一千元，日本消費百分之四點五，活動到十二月三十一日")
        self.assertEqual(voice.say_numbers("往來資產 NT$10 萬以上"), "往來資產十萬元以上")  # 不是「十元萬」
        sp = voice.spoken([{"text": "您的任務進度：✗ 帳戶自動扣繳幣倍卡帳款　✓ 往來資產 NT$10 萬以上。"}])
        self.assertIn("還沒完成帳戶自動扣繳幣倍卡帳款，已完成往來資產十萬元以上", sp)  # 勾叉不唸成符號
        self.assertNotRegex(sp, "[✓✗×]")
        # 整則回答就是一則核准的推薦文案：照原文唸（只改數字唸法），不是只唸「我幫您查了一下」就停住；稱呼不重複
        sp = voice.spoken([{"kind": "greet", "text": "陳小姐您好，"}, {"kind": "offer", "text": "陳小姐，您近兩個月網購約占消費 79%，蠻適合您的。"}], looked_up=True)
        self.assertEqual(sp, "我幫您查了一下，陳小姐，您近兩個月網購約占消費百分之七十九，蠻適合您的。")
        self.assertIn("畫面上", voice.spoken([{"kind": "greet", "text": "陳小姐您好，"}], looked_up=True))  # 沒有可唸的也不會只剩開場白

    def test_spoken_keeps_content_drops_sources(self):
        blocks = [{"kind": "greet", "text": "陳小姐您好，"},
                  {"kind": "p", "text": "DAWHO 卡本期應繳 **NT$28,900**，最低應繳 NT$2,890，請在 **12/20** 前繳款。"},
                  {"kind": "note", "text": "來源：帳務系統，11/29 查核。實際以官網公告為準。"}]
        sp = voice.spoken(blocks, looked_up=True)
        self.assertTrue(sp.startswith("陳小姐您好，我幫您查了一下，"), sp)
        self.assertIn("兩萬八千九百元", sp)
        self.assertIn("十二月二十日", sp)
        self.assertNotIn("**", sp)
        self.assertNotIn("來源", sp)
        long = voice.spoken([{"kind": "p", "text": "這是一句很長的說明。" * 30}])
        self.assertLessEqual(len(long), voice.MAX_CHARS + 20)
        self.assertTrue(long.endswith("其他細節我放在畫面上了。"))

    def test_reply_carries_speech_for_customers_only(self):
        s = Store()
        s.reset(seed.CONFIG)
        self.addCleanup(s.close)
        r = runtime.turn(s, "C001", "下週去東京，刷哪張卡最划算？額度夠嗎？", log=False, session={})
        sp = r["reply"]["speech"]
        self.assertIn("百分之", sp)
        self.assertNotIn("%", sp)
        self.assertNotIn("NT$", sp)
        hi = runtime.turn(s, "C003", "這筆不是我刷的", log=False, session={})["reply"]["speech"]
        self.assertNotIn("我幫您查了一下", hi)  # 高風險不用輕鬆的開場
        self.assertEqual(runtime.turn(s, "C001", "這期卡費多少？", channel="staff", log=False, session={})["reply"]["speech"], "")


class VoiceApiTest(unittest.TestCase):
    def setUp(self):
        server.make_store(":memory:", reset=True)
        self.fake, self.seen = fake_llm.make(key="sk-voice-9999")
        self.old = llm.CONN
        llm.CONN = llm.Connection(env={})
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self._down)

    def _down(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.fake.shutdown()
        server.STORE.close()
        llm.CONN = self.old

    def call(self, method, path, body=None, user="u_pm", raw=False):
        req = urllib.request.Request(self.base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json", "X-User": user, "X-FP-Request": "1"})
        try:
            with urllib.request.urlopen(req) as r:
                data = r.read()
                return r.status, (data if raw else json.loads(data)), r.headers
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}"), e.headers

    def test_not_configured_then_inhouse_speech_model(self):
        code, boot, h = self.call("GET", "/api/bootstrap")
        self.assertEqual((boot["voice"]["stt"], boot["voice"]["tts"], boot["voice"]["browser"]), (False, False, False))  # 本機版：預設不把聲音送出去
        self.assertIn("microphone=(self)", h["Permissions-Policy"])
        self.assertIn("media-src 'self' blob:", h["Content-Security-Policy"])
        audio = base64.b64encode(b"\x1aE\xdf\xa3" + b"0" * 4000).decode()
        self.assertEqual(self.call("POST", "/api/voice/stt", {"audio": audio, "mime": "audio/webm"})[0], 400)
        # 接上公司端點並填語音模型：聲音走同一個端點（同一把金鑰），不經過瀏覽器廠商
        url = f"http://127.0.0.1:{self.fake.server_address[1]}/v1"
        code, r, _ = self.call("PUT", "/api/llm", {"cloud": {"base_url": url, "model": "gemma4:e4b"}, "api_key": "sk-voice-9999",
                                                   "voice": {"stt_model": "whisper-1", "tts_model": "tts-1", "tts_voice": "alloy"}}, user="u_data")
        self.assertEqual(code, 200, r)
        boot = self.call("GET", "/api/bootstrap")[1]["voice"]
        self.assertTrue(boot["stt"] and boot["tts"])
        self.assertIn("127.0.0.1", boot["where"]["server"])
        code, r, _ = self.call("POST", "/api/voice/stt", {"audio": audio, "mime": "audio/webm;codecs=opus"})
        self.assertEqual((code, r["text"]), (200, "我下週要去東京，刷哪張卡比較好"))
        code, data, h = self.call("POST", "/api/voice/tts", {"text": "我幫您查了一下"}, raw=True)
        self.assertEqual((code, h["Content-Type"].split(";")[0]), (200, "audio/mpeg"))
        self.assertTrue(data.startswith(b"ID3"))
        self.assertEqual((self.seen["tts"]["model"], self.seen["tts"]["voice"]), ("tts-1", "alloy"))
        # 錯的內容與名稱
        self.assertEqual(self.call("POST", "/api/voice/stt", {"audio": "不是base64!!"})[0], 400)
        self.assertEqual(self.call("POST", "/api/voice/tts", {"text": "  "})[0], 400)
        self.assertIn(self.call("PUT", "/api/llm", {"voice": {"tts_model": "a b; rm"}}, user="u_data")[0], (400, 422))
        # 金鑰不外露；稽核記下語音設定
        blob = json.dumps(self.call("GET", "/api/llm", user="u_data")[1], ensure_ascii=False) + json.dumps(server.STORE.q("SELECT * FROM audit"), ensure_ascii=False)
        self.assertNotIn("sk-voice-9999", blob)
        self.assertIn("語音轉文字 whisper-1", blob)

    def test_front_only_tester_can_use_voice_and_v1_has_speech(self):
        self.assertIn(("POST", "/api/voice/stt"), server.FRONT_API)
        self.assertIn(("POST", "/api/voice/tts"), server.FRONT_API)
        spec = server.apigw.openapi("x", ["cust"])
        self.assertIn("speech", spec["components"]["schemas"]["ChatResponse"]["properties"])

    def test_browser_recognition_default_only_on_hosted_site(self):
        self.assertFalse(llm.Connection(env={}).state["voice"]["browser"])
        self.assertTrue(llm.Connection(env={"RENDER": "1"}).state["voice"]["browser"])
        self.assertFalse(llm.Connection(env={"RENDER": "1", "FP_VOICE_BROWSER": "0"}).state["voice"]["browser"])


if __name__ == "__main__":
    unittest.main()
