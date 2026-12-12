"""Untrusted Office 365 Outlook Get emails (V3) payloads."""
import base64
from datetime import datetime, timezone
from unittest.mock import patch

from django.test import SimpleTestCase

from kb.md2html import md_to_html
from kb.outlook_messages import parse_message
from kb.sharepoint_client import FolderError


def attachment(**overrides):
    return {"id": "file-id", "name": "Inspection.pdf", "contentType": "application/pdf",
            "contentBytes": base64.b64encode(b"%PDF-1.7\nExample").decode(), "isInline": False,
            "size": 3024, **overrides}


def message(**overrides):
    return {"id": "work-item", "internetMessageId": "<item@example.org>",
            "subject": "设备 / Monthly Inspection", "from": "Lab <Lab@example.org>",
            "receivedDateTime": "2026-11-19T05:30:00.0000000+08:00",
            "body": "<head><style>HIDE</style></head><p>设备 &amp; records</p>"
                    "<script>HIDE</script><img src='https://tracker.example/pixel'>",
            "bodyPreview": "INCOMPLETE", "isHtml": True, "hasAttachments": True,
            "attachments": [attachment()], **overrides}


def files(mode="both", **changes):
    return list(parse_message(message(**changes)).files("flow", mode))


class OutlookMessageTests(SimpleTestCase):
    def test_default_grouping_uses_scoped_case_sensitive_thread_ids(self):
        first = files(conversationId="AaBC/+==", attachments=[attachment(id="1"), attachment(id="2")])
        reply = files(ConversationId="AaBC/+==", internetMessageId="<reply@example.org>", subject="RE: New subject")
        key = first[0].group_key
        self.assertRegex(key, r"^[a-f0-9]{64}$")
        self.assertEqual({file.group_key for file in first + reply}, {key})
        self.assertEqual({file.group_name for file in first}, {"设备 / Monthly Inspection"})
        self.assertEqual(len({file.key for file in first + reply}), 5)
        self.assertNotEqual(files(conversationId="aaBC/+==")[0].group_key, key)
        other = parse_message(message(conversationId="AaBC/+=="))
        self.assertNotEqual(next(other.files("another-flow", "body")).group_key, key)
        self.assertNotEqual(files(internetMessageId="AaBC/+==")[0].group_key, key)

    def test_message_and_separate_grouping_leave_file_identity_and_content_unchanged(self):
        item = parse_message(message(conversationId="thread-A", attachments=[attachment(id="a"), attachment(id="b")]))
        threaded = list(item.files("flow", "both"))
        grouped = list(item.files("flow", "both", grouping="message"))
        separate = list(item.files("flow", "both", "separate"))
        self.assertEqual({file.group_key for file in grouped}, {item.key("flow")})
        self.assertEqual({file.group_key for file in separate}, {""})
        reply = parse_message(message(conversationId="thread-A", internetMessageId="<reply@example.org>"))
        self.assertNotEqual(next(reply.files("flow", "attachments", "message")).group_key, grouped[0].group_key)
        for result in (grouped, separate):
            self.assertEqual([(f.key, f.version, f.content()) for f in result],
                             [(f.key, f.version, f.content()) for f in threaded])
        with self.assertRaises(FolderError):
            list(item.files("flow", "body", "subject"))

    def test_missing_or_invalid_conversation_ids_never_merge_by_subject(self):
        first, attachment_file = files()
        self.assertEqual(first.group_key, attachment_file.group_key)
        self.assertTrue(first.group_key)
        for invalid in (None, "", " ", "x\ny", "a\x00b", "a\ud800", 42, {}, ["id"], "a" * 6001):
            with self.subTest(conversation=invalid):
                self.assertEqual(files(conversationId=invalid)[0].group_key, first.group_key)
                other = files(conversationId=invalid, internetMessageId="<other@example.org>")
                self.assertNotEqual(other[0].group_key, first.group_key)
        name = files(subject="   \u202e<a>\x00 " + "长" * 220)[0].group_name
        self.assertEqual(name, "a " + "长" * 198)
        fallback = files(subject="  ", conversationId="private-id")[0].group_name
        self.assertTrue(fallback.strip())
        self.assertNotIn("private-id", fallback)
        self.assertNotIn("item@example.org", fallback)

    def test_v3_body_attachment_and_header_normalization(self):
        parsed = parse_message(message())
        self.assertEqual(parsed.received, datetime(2026, 11, 18, 21, 30, tzinfo=timezone.utc))
        body, pdf = files()
        self.assertTrue(body.name.endswith(".txt"))
        self.assertNotIn("/", body.name)
        raw = body.content().decode()
        for expected in ("设备 & records", "Lab@example.org", "2026-11-18T21:30:00+00:00", "Monthly Inspection"):
            self.assertIn(expected, raw)
        for hidden in ("HIDE", "tracker.example", "INCOMPLETE"):
            self.assertNotIn(hidden, raw)
        self.assertEqual(pdf.name, "Inspection.pdf")
        self.assertEqual(pdf.content(), b"%PDF-1.7\nExample")
        self.assertEqual(pdf.size, len(pdf.content()))
        self.assertEqual(files("body"), [body])
        self.assertEqual(files("attachments", body=None), [pdf])
        self.assertNotIn(attachment()["contentBytes"], repr(pdf))
        self.assertNotIn("work-item", repr(parsed))

    def test_pascal_case_plain_text_is_not_active_markup(self):
        def pascal(row):
            return {key[0].upper() + key[1:]: value for key, value in row.items()}
        data = pascal(message(subject="![image](https://example.org/secret)", isHtml=False,
                              body="![tracking](https://example.org/test)\n\x60\x60\x60\n<img src='https://example.org'>",
                              attachments=[pascal(attachment())]))
        data["DateTimeReceived"] = data.pop("ReceivedDateTime")
        body, pdf = parse_message(data).files("flow", "both")
        self.assertNotIn("<img", md_to_html(body.content().decode()))
        self.assertEqual(pdf.content(), b"%PDF-1.7\nExample")

    def test_sender_filter_matches_one_exact_address_or_domain_and_subject_substring(self):
        for sender in ("Lab <Lab@example.org>", "lab@example.org", {"emailAddress": {"address": "LAB@EXAMPLE.ORG"}}):
            item = parse_message(message(**{"from": sender}))
            self.assertTrue(item.matches(" LAB@EXAMPLE.org ", "MONTHLY in"))
            self.assertTrue(item.matches("@example.org", "设备"))
            self.assertFalse(item.matches("@ample.org", ""))
            self.assertFalse(item.matches("ab@example.org", ""))
            self.assertFalse(item.matches("", "missing"))
        self.assertFalse(parse_message(message(**{"from": "lab@evil-example.org"})).matches("@example.org", ""))

    def test_versions_survive_read_state_and_identity_changes(self):
        original = files()
        self.assertEqual(original, files(isRead=True, id="moved", importance="high"))
        changed = files(body="updated", attachments=[attachment(contentBytes="JVBERi0xLjQ=")])
        for old, new in zip(original, changed):
            self.assertEqual(old.key, new.key)
            self.assertNotEqual(old.version, new.version)
        self.assertNotEqual(original[0].key, files(internetMessageId="<other@example.org>")[0].key)
        self.assertNotEqual(original[0].key, files(internetMessageId=None)[0].key)
        self.assertNotEqual(original[0].key, next(parse_message(message()).files("second-flow", "body")).key)

    def test_same_name_attachments_stay_distinct_and_inline_images_are_excluded(self):
        attachments = [attachment(id="1"), attachment(id="2"), attachment(id="image", isInline=True),
                       attachment(id="app", name="application.exe")]
        first, second, unsupported = files("attachments", attachments=attachments)
        self.assertNotEqual(first.key, second.key)
        self.assertFalse(unsupported.supported)
        self.assertEqual(first, files("attachments", attachments=attachments[::-1])[-1])
        a, b = files("attachments", attachments=[attachment(id=None), attachment(id=None)])
        self.assertNotEqual(a.key, b.key)
        long = "../folder\\bad\n" + "名" * 400 + ".pdf"
        for file in files(subject=long, attachments=[attachment(name=long)]):
            self.assertLessEqual(len(file.name), 255)
            self.assertNotRegex(file.name, r"[/\\\n]")
            self.assertTrue(file.supported)

    def test_no_hidden_download_and_errors_do_not_contain_payload(self):
        self.assertEqual(len(files("body", attachments=[])), 1)
        with self.assertRaisesRegex(FolderError, "附件"):
            files("attachments", attachments=[])
        for value in ("SECRET_BROKEN", "", None, base64.b64encode(b"SECRET").decode()):
            with self.subTest(value=value):
                body, bad, good = files(attachments=[attachment(contentBytes=value), attachment(id="2")])
                self.assertTrue(body.content())
                self.assertTrue(good.content())
                with self.assertRaises(FolderError) as exc:
                    bad.content()
                self.assertNotIn("SECRET", str(exc.exception))
                self.assertNotIn("example.org", str(exc.exception))

    def test_decoding_limits_and_malformed_metadata(self):
        with patch("kb.sharepoint_client.MAX_FILE", 8), patch("kb.outlook_messages.base64.b64decode") as decoder:
            with self.assertRaises(FolderError):
                files("attachments", attachments=[attachment(size=1)])[0].content()
            decoder.assert_not_called()
        for data in [None, {}, message(internetMessageId="", id=None), message(receivedDateTime="invalid"),
                     message(receivedDateTime="2026-12-01"), message(attachments="invalid"),
                     message(attachments=[None]), message(body=None), message(**{"from": "a@b.com,c@d.com"})]:
            with self.subTest(data=data), self.assertRaises(FolderError):
                list(parse_message(data).files("scope", "both"))
