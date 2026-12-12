"""The owner channel's sign-in and the teams CLI installer, against stand-ins. No network."""
import hashlib
import json
import os
import shutil
import stat
import tempfile
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import skipIf
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from kb import teams_signin as signin
from scripts.install_teams_cli import InstallError, checksums, install

FAKE = str(Path(__file__).with_name("teams_fake_cli.py"))
OWNER, OTHER = "jane.owner@disney.com", "colleague@disney.com"
CODE = "F5BCA5AB9"


def reset():
    signin._checked.update(account=None, at=0.0, identity={})
    signin._running.clear()


class FakeCli(SimpleTestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="teams-cli-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.ctl = self.root / "ctl"
        self.ctl.mkdir()
        env = patch.dict(os.environ, {"FAKE_TEAMS_DIR": str(self.ctl), "TEAMS_TOKEN": "not-a-token"})
        env.start()
        self.addCleanup(env.stop)
        setting = override_settings(TEAMS_CLI=FAKE, TEAMS_OWNER_HOME=self.root / "home",
                                    TEAMS_OWNER_STATE=self.root / "state", TEAMS_OWNER_EMAIL=OWNER)
        setting.enable()
        self.addCleanup(setting.disable)
        reset()
        self.addCleanup(reset)

    def control(self, name, text=""):
        (self.ctl / name).write_text(text, encoding="utf-8")

    def lines(self, name):
        path = self.ctl / name
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def approve(self, who):
        self.control("approve", who)
        result = signin.wait(15)
        self.assertIsNotNone(result, "the stand-in login never ended")
        return result

    def session(self):
        try:
            return json.loads((self.root / "home" / ".aix" / "fake-session.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def test_status_sign_in_and_the_waiting_code(self):
        state = signin.status()
        self.assertEqual((state["signed_in"], state["owner"], state["version"]), (False, OWNER, "teams 0.53.0"))
        self.assertEqual(signin.identity_file(), {})
        info = signin.start()
        self.assertEqual((info["user_code"], info["verification_uri"]), (CODE, "https://login.microsoft.com/device"))
        self.assertEqual(signin.pending(), info)
        self.assertFalse(signin.status()["signed_in"])
        result = self.approve(OWNER)
        self.assertTrue(result["ok"], result)
        self.assertIsNone(signin.pending())
        who = {"account": OWNER, "name": "Signed In Person", "object_id": self.session()["id"]}
        self.assertEqual(signin.identity(fresh=True), who)
        self.assertEqual(signin.identity_file(), who)
        self.assertTrue(signin.status()["signed_in"])
        # A checked owner is trusted for a while: no new call to Microsoft.
        count = len(self.lines("calls.jsonl"))
        self.assertEqual(signin.identity(), who)
        self.assertEqual(len(self.lines("calls.jsonl")), count)

    def test_every_call_runs_with_the_data_folder_as_home_and_no_passed_token(self):
        signin.start()
        self.assertTrue(self.approve(OWNER)["ok"])
        signin.identity(fresh=True)
        calls = self.lines("calls.jsonl")
        self.assertIn(["--agent", "user", "me"], [call["argv"] for call in calls])
        self.assertEqual({call["home"] for call in calls}, {str(self.root / "home")})
        self.assertEqual({call["token"] for call in calls}, {None})

    @skipIf(os.name == "nt", "file modes are not enforced on Windows")
    def test_the_session_folder_and_waiting_code_are_private(self):
        info = signin.start()
        self.assertEqual(oct(stat.S_IMODE(os.stat(signin.home()).st_mode)), "0o700")
        self.assertEqual(oct(stat.S_IMODE(os.stat(signin.home() / "signin.json").st_mode)), "0o600")
        self.assertTrue(self.approve(OWNER)["ok"])
        self.assertEqual(oct(stat.S_IMODE(os.stat(signin.home() / ".aix").st_mode)), "0o700")

    def test_only_the_configured_account_is_kept(self):
        signin.start()
        result = self.approve(OTHER)
        self.assertFalse(result["ok"])
        self.assertIn(OTHER, result["message"])
        self.assertIsNone(self.session())
        self.assertEqual(signin.identity_file(), {})
        with self.assertRaises(signin.NotSignedIn):
            signin.identity(fresh=True)

    def test_unused_codes_and_a_refused_network(self):
        signin.start()
        result = self.approve("deny")
        self.assertFalse(result["ok"])
        self.assertIn("5 分钟", result["message"])
        self.assertIsNone(self.session())
        signin._checked.update(at=0.0)
        self.control("refuse")
        signin.start()
        result = self.approve(OWNER)
        self.assertFalse(result["ok"])
        self.assertIn("AADSTS53003", result["message"])
        self.assertIsNone(self.session())

    def test_a_second_start_shows_the_same_code(self):
        first = signin.start()
        self.assertEqual(signin.start(), first)
        self.assertEqual(sum(call["argv"] == ["auth", "login"] for call in self.lines("calls.jsonl")), 1)
        self.approve("deny")

    def test_sign_out_ends_the_session_and_the_recorded_owner(self):
        signin.start()
        self.assertTrue(self.approve(OWNER)["ok"])
        signin.identity(fresh=True)
        before = len(self.lines("calls.jsonl"))
        signin.sign_out()
        auth = [call["argv"] for call in self.lines("calls.jsonl")[before:] if call["argv"][:2] == ["--agent", "auth"]]
        self.assertEqual(auth, [["--agent", "auth", "logout"], ["--agent", "auth", "status"]])
        self.assertIsNone(self.session())
        with self.assertRaises(signin.NotSignedIn):
            signin.identity(fresh=True)

    def test_sign_out_stops_a_login_that_is_still_waiting(self):
        signin.start()
        self.assertTrue(signin._running)
        signin.sign_out()
        self.assertFalse(signin._running)
        self.assertIsNone(signin.pending())
        self.assertIsNone(signin.last_result())
        self.assertIsNone(self.session())
        self.assertEqual(signin.identity_file(), {})

    def test_without_a_cli_or_an_account_it_says_so(self):
        with override_settings(TEAMS_CLI=str(self.root / "missing-teams.py")):
            state = signin.status()
            self.assertEqual((state["installed"], state["version"], state["signed_in"]), (False, None, False))
            for call in (lambda: signin.run("user", "me"), signin.start):
                with self.assertRaisesRegex(signin.SignInError, "未安装"):
                    call()
        with override_settings(TEAMS_OWNER_EMAIL=""):
            for call in (signin.identity, signin.start):
                with self.assertRaisesRegex(signin.SignInError, "FOS_TEAMS_OWNER_EMAIL"):
                    call()
        with self.assertRaisesRegex(signin.NotSignedIn, "Teams 本人账号"):
            signin.identity(fresh=True)

    def test_cli_errors_rate_limits_and_the_chat_list(self):
        with self.assertRaises(signin.NotSignedIn):
            signin.list_chats()
        signin.start()
        self.assertTrue(self.approve(OWNER)["ok"])
        self.control("rate-limit", "2")
        for _ in range(2):
            with self.assertRaises(signin.CliError) as caught:
                signin.run("message", "send", "--chat-id=19:x@thread.v2", "--content=hello")
            self.assertEqual((caught.exception.code, caught.exception.retryable), ("RATE_LIMITED", True))
        self.assertTrue(signin.run("message", "send", "--chat-id=19:x@thread.v2", "--content=hello"))
        with self.assertRaises(signin.CliError) as caught:
            signin.run("message", "get")
        self.assertEqual(caught.exception.code, "NOT_FOUND")
        self.assertEqual([row["id"] for row in signin.list_chats()], ["19:ops-alerts@thread.v2", "19:a_b@unq.gbl.spaces"])

    def test_login_text_parsing_shows_only_microsoft_links(self):
        self.assertEqual(signin.parse_login("!  Enter this code when prompted: F5BCA5AB9\n"
                                            "  (manual URL: https://login.microsoft.com/device )\n"),
                         (CODE, "https://login.microsoft.com/device"))
        self.assertEqual(signin.parse_login('{"user_code": "AB12CD34"}'), ("AB12CD34", signin.DEFAULT_URL))
        text = "Enter this code when prompted: F5BCA5AB9\n(manual URL: https://evil.example.com/device )"
        self.assertEqual(signin.parse_login(text)[1], signin.DEFAULT_URL)
        self.assertIsNone(signin.parse_login("Timed out waiting for Microsoft sign-in (5 minutes)."))

    def test_while_nobody_is_signed_in_microsoft_is_not_asked_again_at_once(self):
        with self.assertRaises(signin.NotSignedIn):
            signin.identity()
        count = len(self.lines("calls.jsonl"))
        with self.assertRaises(signin.NotSignedIn):
            signin.identity()
        self.assertEqual(len(self.lines("calls.jsonl")), count)
        signin._checked["at"] = 0.0
        with self.assertRaises(signin.NotSignedIn):
            signin.identity()
        self.assertGreater(len(self.lines("calls.jsonl")), count)


class InstallTeamsCliTests(SimpleTestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="teams-install-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.src, self.dest = self.root / "v9.9.9", self.root / "bin"
        self.src.mkdir()
        data = b"#!/bin/sh\necho teams\n"
        (self.src / "teams-linux-amd64").write_bytes(data)
        (self.src / "checksums.txt").write_text(
            hashlib.sha256(data).hexdigest() + "  teams-linux-amd64\n" + "0" * 64 + "  outlook-linux-amd64\n",
            encoding="utf-8")

    def install(self):
        with redirect_stdout(StringIO()):
            return install("9.9.9", self.root.as_uri(), str(self.dest), "amd64")

    def test_a_checked_download_is_installed(self):
        target = self.install()
        self.assertEqual(Path(target), self.dest / "teams")
        self.assertEqual(Path(target).read_bytes(), b"#!/bin/sh\necho teams\n")
        self.assertEqual(sorted(p.name for p in self.dest.iterdir()), ["teams"])

    def test_a_tampered_download_installs_nothing(self):
        (self.src / "teams-linux-amd64").write_bytes(b"tampered")
        with self.assertRaisesRegex(InstallError, "teams-linux-amd64: sha256 is"):
            self.install()
        self.assertFalse(self.dest.exists())

    def test_a_tool_missing_from_checksums_installs_nothing(self):
        (self.src / "checksums.txt").write_text("0" * 64 + "  outlook-linux-amd64\n", encoding="utf-8")
        with self.assertRaisesRegex(InstallError, "not in checksums.txt"):
            self.install()
        self.assertFalse(self.dest.exists())

    def test_checksums_follow_the_sha256sum_format(self):
        sums = checksums("b81f2c7b4b20d364f2648fdd0bd13f9febfe503452880eb4e065ca187a4aa83b  teams-linux-amd64\n"
                         "B81F2C7B4B20D364F2648FDD0BD13F9FEBFE503452880EB4E065CA187A4AA83B *teams-linux-arm64\n"
                         "not a checksum line\n")
        self.assertEqual(sums, {"teams-linux-amd64": "b81f2c7b4b20d364f2648fdd0bd13f9febfe503452880eb4e065ca187a4aa83b",
                                "teams-linux-arm64": "b81f2c7b4b20d364f2648fdd0bd13f9febfe503452880eb4e065ca187a4aa83b"})
