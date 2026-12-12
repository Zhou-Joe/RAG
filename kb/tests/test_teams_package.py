from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from django.test import SimpleTestCase
from PIL import Image, ImageChops

from scripts.build_teams_app import main


class TeamsPackageTests(SimpleTestCase):
    def setUp(self):
        self.output = Path(self.enterContext(TemporaryDirectory())) / "dist" / "EnGenie.zip"
        self.args = [
            "--app-id", "fb423bf9-c93a-469b-9ebc-44bc55d22a09",
            "--website", "https://example.org/support",
            "--privacy", "https://example.org/privacy",
            "--terms", "https://example.org/terms",
            "--output", str(self.output),
        ]
        self.enterContext(redirect_stdout(StringIO()))

    @patch.dict(os.environ, {"FOS_TEAMS_APP_SECRET": "fixture-only-secret"})
    def test_package_is_a_chat_only_bot_with_no_additional_permissions(self):
        main(self.args)
        with ZipFile(self.output) as archive:
            self.assertCountEqual(archive.namelist(), ["manifest.json", "color.png", "outline.png"])
            raw = archive.read("manifest.json")
            self.assertNotIn(b"fixture-only-secret", raw)
            manifest = json.loads(raw)
        self.assertEqual(manifest["id"], self.args[1])
        self.assertEqual(manifest["name"]["short"], "EnGenie")
        self.assertEqual(manifest["developer"], {
            "name": "EnGenie", "websiteUrl": self.args[3], "privacyUrl": self.args[5], "termsOfUseUrl": self.args[7],
        })
        self.assertEqual(manifest["bots"], [{
            "botId": self.args[1], "scopes": ["personal", "groupChat"],
            "isNotificationOnly": False, "supportsFiles": False,
        }])
        self.assertTrue({"permissions", "authorization", "webApplicationInfo", "devicePermissions"}.isdisjoint(manifest))
        self.assertEqual(manifest["$schema"],
                         f'https://developer.microsoft.com/json-schemas/teams/v{manifest["manifestVersion"]}/MicrosoftTeams.schema.json')

    def test_icons_and_separate_teams_app_id(self):
        teams_id = "de5ad7bb-0492-49ff-b564-a1a16749f022"
        main(self.args + ["--manifest-id", teams_id])
        with ZipFile(self.output) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["id"], teams_id)
            self.assertEqual(manifest["bots"][0]["botId"], self.args[1])
            with Image.open(BytesIO(archive.read(manifest["icons"]["color"]))) as color:
                self.assertEqual((color.format, color.size), ("PNG", (192, 192)))
                box = ImageChops.difference(color, Image.new("RGB", color.size, "white")).getbbox()
                self.assertTrue(box and min(box[:2]) >= 36 and max(box[2:]) <= 156)
            with Image.open(BytesIO(archive.read(manifest["icons"]["outline"]))) as outline:
                self.assertEqual((outline.format, outline.size), ("PNG", (32, 32)))
                self.assertEqual(outline.getextrema(), ((255, 255), (255, 255), (255, 255), (0, 255)))

    def test_invalid_identity_and_unsafe_links_are_rejected_without_echoing_credentials(self):
        for flag, bad in (
            ("--app-id", "fixture-secret"), ("--manifest-id", "not-a-uuid"),
            ("--app-id", "00000000-0000-0000-0000-000000000000"),
            ("--website", "http://example.org"), ("--privacy", "https://owner:fixture-secret@example.org"),
            ("--terms", "https://example.org/terms?sig=fixture-secret"), ("--terms", "https://"),
            ("--privacy", "https://example.org/#access_token=fixture-secret"),
        ):
            with self.subTest(flag=flag, bad=bad), redirect_stderr(StringIO()) as errors:
                with self.assertRaises(SystemExit) as error:
                    main(self.args + [flag, bad])
                self.assertEqual(error.exception.code, 2)
                self.assertNotIn("fixture-secret", errors.getvalue())
                self.assertFalse(self.output.exists())
