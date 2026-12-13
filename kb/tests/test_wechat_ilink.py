"""Transport-level checks with local stand-ins. No account, DNS or socket access."""
import asyncio
import base64
import json
import logging
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

import httpx

from kb import wechat_ilink as api

BASE = api.DEFAULT_BASE_URL
QR = "https://liteapp.weixin.qq.com/q/test?qrcode=sensitive"
REGION = "ilinkai.wechat.com"
OWNER = "member@im.wechat"
TOKEN = "private-bot-token"


class LoginAndSendTests(TestCase):
    def setUp(self):
        self.calls = []
        self.responses = []
        client_class = httpx.Client

        def make_client(**kwargs):
            return client_class(transport=httpx.MockTransport(self.reply), **kwargs)

        self.enterContext(patch.object(api.httpx, "Client", side_effect=make_client))

    def reply(self, request):
        self.calls.append(request)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item if isinstance(item, httpx.Response) else httpx.Response(200, json=item)

    def test_private_qr_confirm_with_pin_and_regional_handoff(self):
        confirmed = {"status": "confirmed", "bot_token": TOKEN, "ilink_bot_id": "bot@im.bot",
                     "ilink_user_id": OWNER, "baseurl": "https://" + REGION + "/"}
        self.responses.extend([
            {"qrcode": "opaque+qr/=", "qrcode_img_content": QR},
            {"status": "scaned_but_redirect", "redirect_host": REGION},
            {"status": "confirmed_but_need_verifycode", "bot_token": "not-verified"},
            {"status": "scaned"}, confirmed,
        ])
        with self.assertLogs("httpx", level="DEBUG") as logs:
            qrcode = api.start_login()["qrcode"]
            host = api.poll_login(qrcode)["redirect_host"]
            self.assertEqual(api.poll_login(qrcode, host=host), {"status": "need_verifycode"})
            self.assertEqual(api.poll_login(qrcode, host=host, pin="0012z"), {"status": "scaned"})
            verified = api.poll_login(qrcode, host=host)
            logging.getLogger("httpx").info("other request")
        self.assertEqual(logs.output, ["INFO:httpx:other request"])
        self.assertEqual(verified, {**confirmed, "baseurl": "https://" + REGION})
        start, _, _, pin, _ = self.calls
        self.assertEqual(str(start.url), BASE + "/ilink/bot/get_bot_qrcode?bot_type=3")
        self.assertEqual(start.method, "POST")
        self.assertEqual(json.loads(start.content), {"local_token_list": []})
        self.assertEqual(pin.method, "GET")
        self.assertEqual(pin.url.host, REGION)
        self.assertEqual(pin.url.path, "/ilink/bot/get_qrcode_status")
        self.assertEqual(dict(pin.url.params), {"qrcode": qrcode, "verify_code": "0012z"})
        for call in self.calls:
            self.assertNotIn("authorization", call.headers)
            self.assertEqual(call.headers["ilink-app-id"], "bot")
            self.assertEqual(call.headers["ilink-app-clientversion"], "196608")

    def test_expiry_and_long_poll_without_automatic_pin_retry(self):
        self.responses.append(httpx.ReadTimeout("sensitive query"))
        self.assertEqual(api.poll_login("qrcode", pin="0012"), {"status": "wait"})
        for status in ("expired", "verify_code_blocked", "binded_redirect", "need_verifycode"):
            self.responses.append({"status": status})
            self.assertEqual(api.poll_login("qrcode"), {"status": status})
        self.assertEqual(len(self.calls), 5)

    def test_rejects_bad_hosts_and_redirects_before_disclosing_secrets(self):
        for host in ("bad.example", "https://ilinkai.weixin.qq.com:8443", "https://ilinkai.weixin.qq.com@evil",
                     "http://ilinkai.weixin.qq.com", "ilinkai.weixin.qq.com.example", BASE + "/elsewhere"):
            with self.subTest(host=host), self.assertRaises(api.ILinkError):
                api.poll_login("secret", host=host)
            with self.subTest(host=host), self.assertRaises(api.ILinkError):
                api.send_text(TOKEN, host, OWNER, "context", "private", "id")
        self.assertEqual(self.calls, [])
        self.responses.extend([
            {"status": "scaned_but_redirect", "redirect_host": "unexpected.example"},
            {"status": "confirmed", "baseurl": "https://unexpected.example", "ilink_user_id": OWNER,
             "ilink_bot_id": "bot@im.bot", "bot_token": TOKEN},
            {"status": "confirmed", "ilink_bot_id": "bot@im.bot", "bot_token": TOKEN},
            httpx.Response(307, headers={"Location": "https://unexpected.example/pin"}),
        ])
        for _ in range(4):
            with self.assertRaises(api.ILinkError):
                api.poll_login("secret")
        self.assertEqual(len(self.calls), 4)

    def test_invalid_qr_and_pin(self):
        self.responses.extend([{"qrcode": "qr", "qrcode_img_content": "https://phishing.example/"},
                               {"qrcode": "qr", "qrcode_img_content": "javascript:alert()"}])
        for _ in range(2):
            with self.assertRaises(api.ILinkError):
                api.start_login()
        for pin in ("12 34", "12&other=3", "1" * 33):
            with self.assertRaises(api.ILinkError):
                api.poll_login("qr", pin=pin)
        self.assertEqual(len(self.calls), 2)

    def test_sends_one_message_to_the_inbound_context(self):
        self.responses.append({"ret": 0, "message_id": 18446744073709551613})
        reply = api.send_text(TOKEN, BASE, OWNER, "original", "你好", "stable-id")
        self.assertEqual(reply["message_id"], 18446744073709551613)
        request, = self.calls
        self.assertEqual(request.url.path, "/ilink/bot/sendmessage")
        self.assertEqual(request.headers["Authorization"], "Bearer " + TOKEN)
        self.assertEqual(request.headers["AuthorizationType"], "ilink_bot_token")
        self.assertTrue(base64.b64decode(request.headers["X-WECHAT-UIN"]).isdigit())
        body = json.loads(request.content)
        self.assertTrue(body["base_info"]["bot_agent"].startswith("EnGenie/"))
        self.assertEqual(body["msg"], {"from_user_id": "", "to_user_id": OWNER, "message_type": 2,
                                       "message_state": 2, "context_token": "original", "client_id": "stable-id",
                                       "item_list": [{"type": 1, "text_item": {"text": "你好"}}]})

    def test_never_echoes_secrets_or_resends_an_ambiguous_delivery(self):
        cases = [httpx.ReadTimeout(TOKEN), httpx.Response(502, content=TOKEN), {"ret": 100, "errmsg": TOKEN},
                 httpx.Response(200, content=TOKEN), httpx.Response(200, content=b""), ["unexpected"]]
        for case in cases:
            self.responses.append(case)
            with self.assertRaises(api.ILinkError) as err:
                api.send_text(TOKEN, BASE, OWNER, "original", "你好", "stable-id")
            self.assertNotIn(TOKEN, str(err.exception))
        self.assertEqual(len(self.calls), len(cases))


class UpdateTests(IsolatedAsyncioTestCase):
    async def test_concurrent_polls_reuse_a_client_but_never_share_cookies_or_identity(self):
        async def reply(request):
            self.assertEqual(request.url.path, "/ilink/bot/getupdates")
            self.assertNotIn("Cookie", request.headers)
            token = request.headers["Authorization"].removeprefix("Bearer ")
            self.assertEqual(json.loads(request.content)["get_updates_buf"], "prev-" + token)
            await asyncio.sleep(0)
            return httpx.Response(200, json={"msgs": [{"message_id": 18446744073709551613}],
                                             "get_updates_buf": "next-" + token},
                                  headers={"Set-Cookie": "private=value; Path=/"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            client.cookies.set("other", "account")
            results = await asyncio.gather(*(
                api.get_updates(t, BASE, "prev-" + t, client=client) for t in ("alice", "bob")))
            self.assertEqual([r["get_updates_buf"] for r in results], ["next-alice", "next-bob"])
            self.assertEqual(results[0]["msgs"][0]["message_id"], 18446744073709551613)

    async def test_expiration_errors_and_idle_timeout(self):
        responses = [httpx.Response(401), httpx.Response(200, json={"errcode": -14, "ret": -1}),
                     httpx.Response(200, json={"ret": "-14"}), httpx.Response(200, json={"msgs": "oops"}),
                     httpx.Response(200, json={"get_updates_buf": ["oops"]})]

        def reply(request):
            if not responses:
                raise httpx.ReadTimeout("idle")
            return responses.pop(0)

        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            for error in [api.SessionExpired] * 3 + [api.ILinkError] * 2:
                with self.assertRaises(error):
                    await api.get_updates(TOKEN, BASE, "prev", client=client)
            self.assertEqual(await api.get_updates(TOKEN, BASE, "prev", client=client),
                             {"ret": 0, "msgs": [], "get_updates_buf": "prev"})
