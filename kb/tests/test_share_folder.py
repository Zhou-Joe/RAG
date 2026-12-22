"""Windows shared folder libraries: the path and account, the listing and reading, and the sync lifecycle."""
import inspect
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone as dt_timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from kb import share_client
from kb import sharepoint_sync as sync
from kb.models import Document, KnowledgeBase, SharePointSource
from kb.sharepoint_client import SHARE, FolderError, RemoteFile, check_config, form_config, pack, share_path, share_user, unpack
from kb.sharepoint_entra import connection_from_form
from smbclient._pool import get_smb_tree
from smbprotocol.exceptions import SMBAuthenticationError, SMBConnectionClosed, SMBOSError

ROOT = r"\\fileserver\drawings\EDMS"
ACCOUNT = {"path": ROOT, "username": r"CORP\reader", "secret": "test-only"}
POST = {"sp_provider": "share", "sp_share_path": "//fileserver/drawings/EDMS/", "sp_share_user": " CORP\\reader ",
        "sp_share_password": "test-only", "sp_interval": "60", "sp_start": "on"}
FORM = {"sp_provider": "share", "sp_share_path": ROOT, "sp_share_user": r"CORP\reader", "sp_interval": "60"}
FILE, DIRECTORY, REPARSE = 0x80, 0x10, 0x400
LOGON_FAILURE, ACCESS_DENIED, NOT_FOUND, SHARING_VIOLATION = 0xC000006D, 0xC0000022, 0xC0000034, 0xC0000043


class Entry:
    def __init__(self, size, mtime, *, attributes=FILE, tag=0):
        self.name = ""
        self.smb_info = SimpleNamespace(file_attributes=attributes, ea_size=tag, end_of_file=size,
                                        last_write_time=datetime.fromtimestamp(mtime, dt_timezone.utc))


class Folder:
    def __init__(self, attributes=DIRECTORY, tag=0, **children):
        self.name = ""
        self.smb_info = SimpleNamespace(file_attributes=attributes, ea_size=tag, end_of_file=0, last_write_time=None)
        self.children = {}
        for name, child in children.items():
            self.add(name, child)

    def add(self, name, child):
        child.name = name
        self.children[name] = child


def sub(path):
    return ROOT + "\\" + path.replace("/", "\\")


def tree():
    """Root files; Alpha with Deep and an empty Denied; Zeta; a junction and a symbolic link."""
    return Folder(**{
        "b.txt": Entry(5, 1_700_000_000), "a.txt": Entry(5, 1_700_000_000),
        "Alpha": Folder(**{"two.docx": Entry(7, 1_700_000_100), "Denied": Folder(),
                           "Deep": Folder(**{"three.xlsx": Entry(9, 1_700_000_200)})}),
        "Zeta": Folder(**{"one.pdf": Entry(6, 1_700_000_300)}),
        "Junction": Folder(attributes=DIRECTORY | REPARSE, tag=0xA0000003),
        "link.pdf": Entry(6, 1_700_000_000, attributes=FILE | REPARSE, tag=0xA000000C),
    })


BODIES = {sub("a.txt"): b"alpha", sub("b.txt"): b"bravo", sub("Alpha/two.docx"): b"PK\x03\x04doc",
          sub("Alpha/Deep/three.xlsx"): b"PK\x03\x04sheet", sub("Zeta/one.pdf"): b"%PDF-x"}
# What the real library's connection function takes; the fake below refuses anything else, as it does.
ACCEPTED = frozenset(inspect.signature(get_smb_tree).parameters) - {"path"}
LISTED = ["a.txt", "b.txt", "two.docx", "three.xlsx", "one.pdf"]
PATHS = ["a.txt", "b.txt", "Alpha/two.docx", "Alpha/Deep/three.xlsx", "Zeta/one.pdf"]
WALKED = ["(root)", "Alpha", "Alpha\\Deep", "Alpha\\Denied", "Zeta"]


class FakeSMB:
    """The three smbclient calls the client makes, over a tree of folders and files."""

    def __init__(self):
        self.folders, self.files, self.calls, self.resets = tree(), dict(BODIES), [], []
        self.denied, self.busy, self.root_error = set(), set(), None

    def node(self, path):
        node = self.folders
        for part in [] if path == ROOT else path[len(ROOT) + 1:].split("\\"):
            node = node.children[part]
        return node

    @staticmethod
    def checked(options):
        # As with the real library: an option get_smb_tree does not take is a programming error, not a server failure.
        if set(options) - ACCEPTED:
            raise TypeError("unexpected keyword argument: " + ", ".join(sorted(set(options) - ACCEPTED)))
        options["connection_cache"].setdefault("fileserver:445", object())  # as register_session does
        return options

    @contextmanager
    def scandir(self, path, **options):
        self.calls.append(("list", path, self.checked(options)))
        if path == ROOT and self.root_error is not None:
            raise self.root_error
        if path in self.denied:
            raise SMBOSError(ACCESS_DENIED, path)
        yield list(self.node(path).children.values())

    @contextmanager
    def open_file(self, path, mode="rb", **options):
        self.calls.append(("read", path, self.checked(options)))
        if path in self.busy:
            raise SMBOSError(SHARING_VIOLATION, path)
        if path not in self.files:
            raise SMBOSError(NOT_FOUND, path)
        yield SimpleNamespace(read=lambda size: self.files[path][:size])

    def reset_connection_cache(self, fail_on_error=True, connection_cache=None):
        self.resets.append(connection_cache)

    def listed(self):
        return [path[len(ROOT) + 1:] or "(root)" for kind, path, _ in self.calls if kind == "list"]

    def read(self):
        return [path for kind, path, _ in self.calls if kind == "read"]


def names(client, folder=""):
    return [file.name for file in client.listing("share", folder).values()]


class ShareConfigTests(SimpleTestCase):
    def stored(self):
        return SimpleNamespace(provider="share", auth_mode="password", connection=pack(ACCOUNT))

    def test_the_path_is_a_full_unc_path_and_the_account_names_a_user(self):
        self.assertEqual(share_path(" //fileserver/drawings/EDMS/ "), ROOT)
        self.assertEqual(share_path(r"\\host\share"), r"\\host\share")
        self.assertEqual(share_user(" CORP\\reader\n"), r"CORP\reader")
        for value in ("Y:\\Operations\\FOS", r"\\fileserver", r"\\fileserver\drawings\..\x", r"\\fileserver\drawings\a:b",
                      "", "fileserver\\drawings", r"\\file server\drawings", r"\\fileserver\drawings\\" + "x" * 300):
            with self.subTest(value=value), self.assertRaises(FolderError):
                share_path(value)
        with self.assertRaises(FolderError):
            share_user(" ")

    def test_a_new_library_becomes_a_share_source_without_an_entra_profile(self):
        fields, stored = form_config(POST)
        self.assertEqual(fields, {"provider": SHARE, "auth_mode": "password", "folder": "", "interval_minutes": 60,
                                  "mirror_deletes": False})
        self.assertEqual({key: stored[key] for key in ACCOUNT}, ACCOUNT)
        fields, saved, effective = connection_from_form(POST, SimpleNamespace(pk=7))
        self.assertIsNone(fields["entra_owner_id"])
        self.assertEqual((saved, effective), (stored, stored))
        scoped, config = form_config({**POST, "sp_folder": "/Alpha/", "sp_cap": "20", "sp_mirror": "on"})
        self.assertEqual((scoped["folder"], scoped["mirror_deletes"], config["cap"]), ("Alpha", True, 20))

    def test_the_stored_password_follows_only_an_unchanged_path_and_account(self):
        self.assertEqual(form_config(POST, self.stored())[1]["secret"], "test-only")
        kept = {**POST, "sp_share_password": "", "sp_share_user": " corp\\READER "}
        self.assertEqual(form_config(kept, self.stored())[1]["secret"], "test-only")
        moved = {**POST, "sp_share_path": sub("Elsewhere"), "sp_share_password": "second"}
        config = form_config(moved, self.stored())[1]
        self.assertEqual((config["path"], config["secret"]), (sub("Elsewhere"), "second"))
        for changed in ({"sp_share_path": sub("Elsewhere")}, {"sp_share_user": "CORP\\writer"}):
            with self.subTest(changed=changed), self.assertRaisesRegex(FolderError, "重新填写密码"):
                form_config({**kept, **changed}, self.stored())

    def test_a_library_cannot_switch_between_a_share_and_a_cloud_folder(self):
        cloud = SimpleNamespace(provider="sharepoint", auth_mode="bearer", connection=pack({"list_url": "https://x.invalid/"}))
        for post, source in ((POST, cloud), ({**POST, "sp_provider": "sharepoint", "sp_auth": "bearer",
                                              "sp_list_url": "https://x.invalid/"}, self.stored())):
            with self.subTest(provider=post["sp_provider"]), self.assertRaisesRegex(FolderError, "不能在共享文件夹和云文件夹之间切换"):
                form_config(post, source)
        with self.assertRaisesRegex(FolderError, "同步频率"):
            form_config({**POST, "sp_interval": "45"})

    def test_an_enabled_share_library_needs_its_path_account_and_password(self):
        check_config(ACCOUNT, "password")
        for missing in ACCOUNT:
            with self.subTest(missing=missing), self.assertRaisesRegex(FolderError, "请填写共享文件夹路径、账号和密码"):
                check_config({key: value for key, value in ACCOUNT.items() if key != missing}, "password")


class ShareClientTests(SimpleTestCase):
    def share(self):
        smb = FakeSMB()
        self.enterContext(patch("kb.share_client.smb", smb))
        return share_client.ShareClient(ACCOUNT), smb

    def test_the_listing_walks_subfolders_in_name_order_and_stamps_each_file_with_its_time_and_size(self):
        client, smb = self.share()
        files = client.listing("share", "")
        self.assertEqual([file.name for file in files.values()], LISTED)
        self.assertEqual(smb.listed(), WALKED)
        deep = next(file for file in files.values() if file.name == "three.xlsx")
        self.assertEqual((deep.path, deep.identifier, deep.size, deep.supported), ("Alpha/Deep/three.xlsx", sub("Alpha/Deep/three.xlsx"), 9, True))
        self.assertEqual(smb.calls[0][2], {"username": r"CORP\reader", "password": "test-only", "connection_cache": client.pool})
        self.assertEqual(client.notice(), "")
        # A file's identity is where it sits; its version is what the server last wrote there.
        self.assertTrue(all(file.version for file in files.values()))
        smb.folders.children["b.txt"].smb_info.end_of_file = 6
        before, after = {file.name: file for file in files.values()}, {file.name: file for file in client.listing("share", "").values()}
        self.assertEqual((after["b.txt"].key, after["b.txt"].version == before["b.txt"].version, after["b.txt"].size),
                         (before["b.txt"].key, False, 6))

    def test_a_subfolder_scope_reads_only_that_branch(self):
        client, smb = self.share()
        self.assertEqual(names(client, "alpha"), ["two.docx", "three.xlsx"])
        self.assertEqual(smb.listed(), WALKED[:4])
        self.assertEqual(names(client, "Alpha/Deep"), ["three.xlsx"])
        self.assertEqual(names(client, "Zeta"), ["one.pdf"])

    def test_an_unreadable_subfolder_is_reported_and_a_root_failure_names_its_cause(self):
        client, smb = self.share()
        smb.denied.add(sub("Alpha"))
        self.assertEqual(names(client), ["a.txt", "b.txt", "one.pdf"])
        self.assertEqual(client.notice(), "有 1 个子文件夹无法读取（例如 Alpha），请检查账号权限。")
        for error, message in [(SMBOSError(LOGON_FAILURE, ROOT), "拒绝了账号或密码"),
                               (SMBAuthenticationError("Failed to authenticate with server"), "拒绝了账号或密码"),
                               (SMBOSError(ACCESS_DENIED, ROOT), "没有权限读取"),
                               (SMBOSError(0xC000003A, ROOT), "找不到共享文件夹"),
                               (ValueError("Failed to connect to 'fileserver:445'"), "连不上共享盘服务器"),
                               (SMBConnectionClosed("Connection timed out. Server did not respond within timeout."), "连不上共享盘服务器"),
                               (RuntimeError("odd"), "读取共享文件夹失败（RuntimeError）"),
                               (SMBOSError(0xC0000078, ROOT), "读取共享文件夹失败（状态 0xc0000078）")]:
            with self.subTest(error=type(error).__name__):
                smb.root_error = error
                with self.assertRaisesRegex(FolderError, message) as caught:
                    client.listing("share", "")
                self.assertNotIn("test-only", str(caught.exception))

    def test_the_fake_refuses_what_the_real_library_refuses_and_the_client_passes_less(self):
        # The first live check failed here: the fake took an option the real library rejects.
        self.assertEqual(FakeSMB.checked({"username": "u", "password": "p", "connection_cache": {}})["username"], "u")
        with self.assertRaisesRegex(TypeError, "timeout"):
            FakeSMB.checked({"timeout": 60})
        with patch.object(share_client, "smb", None):
            self.assertLessEqual(set(share_client.ShareClient(ACCOUNT)._options()), ACCEPTED)

    def test_a_missing_library_is_named_as_a_deployment_problem(self):
        with patch.object(share_client, "smb", None), patch.dict("sys.modules", {"smbclient": None}), \
                self.assertRaisesRegex(FolderError, "服务器缺少读取共享文件夹的组件"):
            share_client._library()

    def test_with_the_real_library_the_options_reach_the_sign_in_step(self):
        # No network: the sign-in itself is replaced, so this only proves the real library accepts every option.
        client = share_client.ShareClient(ACCOUNT)
        file = RemoteFile("key", sub("a.txt"), "a.txt", "a.txt", "v1", 5, None)
        with patch.object(share_client, "smb", None), \
                patch("smbclient._pool.register_session", side_effect=RuntimeError("stop before any connection")) as sign_in:
            for call in (lambda: client.listing("share", ""), lambda: client.content(file)):
                with self.assertRaisesRegex(FolderError, "读取共享文件夹失败（RuntimeError）"):
                    call()
        self.assertEqual([called.kwargs["password"] for called in sign_in.call_args_list], ["test-only", "test-only"])
        self.assertEqual(sign_in.call_args.kwargs["connection_cache"], client.pool)

    def test_more_files_than_one_listing_may_hold_is_an_error(self):
        client, _ = self.share()
        with patch.object(share_client, "MAX_ITEMS", 3), self.assertRaisesRegex(FolderError, "超过两万个"):
            names(client)

    def test_content_reads_with_the_account_and_reports_what_changed_under_it(self):
        client, smb = self.share()
        files = client.listing("share", "")
        self.assertEqual(client.content(next(iter(files.values()))), b"alpha")
        self.assertEqual(smb.calls[-1][2], {"username": r"CORP\reader", "password": "test-only", "connection_cache": client.pool})
        self.assertEqual(smb.read(), [sub("a.txt")])
        two = next(file for file in files.values() if file.name == "two.docx")
        smb.files[sub("Alpha/two.docx")] = b"PK\x03\x04new-longer"
        with self.assertRaisesRegex(FolderError, "读取时发生了变化"):
            client.content(two)
        smb.busy.add(sub("Alpha/two.docx"))
        with self.assertRaisesRegex(FolderError, "正被其他人打开"):
            client.content(two)
        smb.busy.clear()
        del smb.files[sub("Alpha/two.docx")]
        with self.assertRaisesRegex(FolderError, "已被移走或改名"):
            client.content(two)
        smb.folders.children["Zeta"].children["one.pdf"].smb_info.end_of_file = 51 * 1024 * 1024
        (big,) = client.listing("share", "Zeta").values()
        smb.calls.clear()
        with self.assertRaisesRegex(FolderError, "50 MiB"):
            client.content(big)
        self.assertEqual(smb.read(), [])

    def test_closing_the_client_drops_its_own_connections(self):
        client, smb = self.share()
        pooled = client.pool
        pooled["fileserver:445"] = object()
        client.close()
        client.close()
        self.assertEqual((smb.resets, client.pool), ([pooled], {}))


class ShareSyncTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=root, MEDIA_ROOT=root / "media", MD_ROOT=root / "md", CHROMA_ROOT=root / "chroma"))
        self.owner = get_user_model().objects.create_user("share-owner")
        self.kb = KnowledgeBase.objects.create(name="Drawings", slug="drawings", purpose="sharepoint", created_by=self.owner,
                                               is_folder=True, visibility="individual")
        self.source = SharePointSource.objects.create(kb=self.kb, provider="share", auth_mode="password", connection=pack(ACCOUNT),
                                                      enabled=True, next_run_at=timezone.now(), requested="initial")
        self.client.force_login(self.owner)
        self.queue = self.enterContext(patch("kb.pipeline.process_document_async"))
        self.wake = self.enterContext(patch("kb.sharepoint_sync.wake"))
        self.enterContext(patch("kb.retriever.reset_kb_collection"))
        self.enterContext(patch("kb.keyword_index.delete_kb"))
        self.enterContext(patch("kb.document_outline.discard_index"))

    def scan(self, smb):
        SharePointSource.objects.filter(pk=self.source.pk).update(next_run_at=timezone.now())
        with patch("kb.share_client.smb", smb), self.captureOnCommitCallbacks(execute=True):
            return sync.execute(self.source.pk)

    def index(self, doc):
        # Publish through the normal document pipeline using real local text extraction.
        from kb.pipeline import _process_document
        with patch("kb.pipeline.run_indexing", return_value=1), patch("kb.document_outline.document_index"), \
                patch("kb.descriptions.enqueue_import"), patch("kb.tracker.run_extraction_async"), self.captureOnCommitCallbacks(execute=True):
            _process_document(str(doc.pk))
        doc.refresh_from_db()
        self.assertEqual(doc.status, Document.Status.COMPLETED, doc.error_msg)

    def pending(self, name):
        return next((row.pending for row in self.source.files.select_related("pending")
                     if row.pending and row.pending.original_name == name), None)

    def test_a_round_creates_then_skips_what_is_unchanged_updates_and_removes_what_left(self):
        smb = FakeSMB()
        run = self.scan(smb)
        self.assertEqual((run.status, run.trigger, run.error, run.counts["created"]), ("done", "initial", "", 5))
        self.assertEqual(smb.read(), [sub(path) for path in PATHS])
        self.assertEqual((self.source.files.count(), len(smb.resets)), (5, 1))
        alpha = self.pending("a.txt")
        self.assertIn(alpha.pk, [called.args[0] for called in self.queue.call_args_list])
        self.index(alpha)
        self.assertIn("alpha", alpha.md_content)
        smb.calls.clear()
        run = self.scan(smb)
        self.assertEqual((run.status, run.counts["unchanged"], smb.read(), len(smb.resets)), ("done", 5, [], 2))
        self.index(self.pending("b.txt"))
        smb.folders.children["b.txt"].smb_info.end_of_file = 6
        smb.folders.children["b.txt"].smb_info.last_write_time = datetime.fromtimestamp(1_700_000_900, dt_timezone.utc)
        smb.files[sub("b.txt")] = b"bravo!"
        run = self.scan(smb)
        self.assertEqual((run.status, run.counts["updated"], run.counts["unchanged"], smb.read()), ("done", 1, 4, [sub("b.txt")]))
        self.assertEqual(self.source.files.count(), 5)
        # Without the mirror rule a file that left the folder keeps its copy.
        del smb.folders.children["Zeta"].children["one.pdf"]
        run = self.scan(smb)
        self.assertEqual((run.status, run.counts["removed"], self.source.files.count()), ("done", 0, 5))
        # Its indexing had failed, so nothing is in flight when the mirror rule removes the copy.
        Document.objects.filter(original_name="one.pdf").update(status=Document.Status.FAILED)
        SharePointSource.objects.filter(pk=self.source.pk).update(mirror_deletes=True)
        run = self.scan(smb)
        self.assertEqual((run.status, run.counts["removed"], self.source.files.count()), ("done", 1, 4))
        self.assertFalse(Document.objects.filter(original_name="one.pdf").exists())
        # A subfolder nobody could read may still hold its files, so nothing is removed that round.
        smb.denied.add(sub("Alpha"))
        del smb.folders.children["Alpha"].children["two.docx"]
        run = self.scan(smb)
        self.assertEqual((run.status, run.counts["removed"], run.counts["failed"], self.source.files.count()), ("failed", 0, 0, 4))
        self.assertTrue(run.error.startswith("有 1 个子文件夹无法读取"), run.error)

    def test_a_limit_leaves_the_rest_for_later_and_pausing_closes_the_connections(self):
        SharePointSource.objects.filter(pk=self.source.pk).update(connection=pack({**ACCOUNT, "cap": 2}))
        smb = FakeSMB()
        run = self.scan(smb)
        self.assertEqual((run.status, run.counts["created"], run.counts["remaining"], smb.read()),
                         ("done", 2, 3, [sub("a.txt"), sub("b.txt")]))
        self.assertEqual(len(smb.resets), 1)
        for name in ("a.txt", "b.txt"):
            self.index(self.pending(name))
        smb.folders.add("c.txt", Entry(5, 1_700_000_000))
        smb.folders.add("d.txt", Entry(5, 1_700_000_000))
        smb.files.update({sub("c.txt"): b"gamma", sub("d.txt"): b"delta"})
        page, staged, stage = reverse("kb:sharepoint_settings", args=[self.kb.slug]), [], sync._stage

        def stage_then_pause(*args, **kwargs):
            outcome = stage(*args, **kwargs)
            staged.append(outcome)
            if len(staged) == 1:
                # The owner pauses once the first new file is in.
                response = self.client.post(page, {"action": "pause"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
                self.assertEqual(response.json()["message"], "已暂停定时同步，本轮已停止。")
            return outcome

        SharePointSource.objects.filter(pk=self.source.pk).update(connection=pack(ACCOUNT), next_run_at=timezone.now())
        smb.calls.clear()
        with patch("kb.share_client.smb", smb), patch("kb.sharepoint_sync._stage", side_effect=stage_then_pause), \
                self.captureOnCommitCallbacks(execute=True):
            stopped = sync.execute(self.source.pk)
        self.assertEqual((stopped.status, stopped.error, stopped.counts["created"], stopped.counts["failed"]),
                         ("failed", "已暂停定时同步，本轮已停止。", 1, 0))
        self.assertEqual((smb.read(), len(smb.resets)), ([sub("c.txt")], 2))
        self.assertIsNone(self.pending("d.txt"))

    def test_a_library_is_created_for_an_owner_without_an_entra_profile(self):
        form = {**POST, "action": "create_kb", "purpose": "sharepoint", "name": "Site drawings", "access_level": "individual"}
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("kb:manage_list"), form, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 200, response.content)
        created = SharePointSource.objects.get(kb__name="Site drawings")
        self.assertEqual((created.provider, created.auth_mode, created.enabled, created.requested, created.entra_owner_id),
                         ("share", "password", True, "initial", None))
        self.assertEqual({key: unpack(created)[key] for key in ACCOUNT}, ACCOUNT)
        self.assertEqual(KnowledgeBase.objects.get(pk=created.kb_id).purpose, "sharepoint")
        self.wake.assert_called_with(created.pk)
        self.assertContains(self.client.get(reverse("kb:manage_list")), 'data-origin="share"')
        self.assertContains(self.client.get(reverse("kb:manage_list")), 'data-cover="network"')
        self.assertContains(self.client.get(reverse("kb:manage_list")), '<option value="share">共享文件夹</option>')

    def test_the_settings_page_shows_the_share_fields_and_never_the_password(self):
        response = self.client.get(reverse("kb:sharepoint_settings", args=[self.kb.slug]))
        html = response.content.decode()
        self.assertIn('<option value="share" selected>Windows 共享文件夹</option>', html)
        self.assertIn('name="sp_share_path" value="' + ROOT + '"', html)
        self.assertIn('name="sp_share_user" value="CORP\\reader"', html)
        self.assertIn('name="sp_share_password" autocomplete="new-password" placeholder="已保存，留空保留"', html)
        # The cloud-only controls start hidden; the script keeps them that way.
        self.assertEqual(html.count("data-sp-cloud hidden>"), 4)
        self.assertNotContains(response, "test-only")
        self.assertEqual(list(response.context["messages"]), [])

    def test_the_test_button_reports_the_listing_and_what_could_not_be_read(self):
        page = reverse("kb:sharepoint_test", args=[self.kb.slug])
        smb = FakeSMB()
        with patch("kb.share_client.smb", smb):
            response = self.client.post(page, FORM)
        self.assertEqual(response.json(), {
            "listed": 5, "sample": "a.txt", "missing": 0, "ok": True, "message": "已验证文件内容。",
            "first": PATHS, "folders": [["(根目录)", 2], ["Alpha", 1], ["Alpha/Deep", 1], ["Zeta", 1]]})
        self.assertEqual((smb.read(), len(smb.resets)), ([sub("a.txt")], 1))
        smb = FakeSMB()
        smb.denied.add(sub("Alpha"))
        with patch("kb.share_client.smb", smb):
            response = self.client.post(page, FORM)
        self.assertEqual((response.status_code, response.json()["listed"], response.json()["message"]),
                         (200, 3, "已验证文件内容。有 1 个子文件夹无法读取（例如 Alpha），请检查账号权限。"))
        smb = FakeSMB()
        smb.root_error = SMBOSError(LOGON_FAILURE, ROOT)
        with patch("kb.share_client.smb", smb):
            response = self.client.post(page, {**FORM, "sp_share_password": "wrong"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"ok": False, "message": "共享盘拒绝了账号或密码，请检查密码、账号是否带域名，以及该账号是否允许从网络登录。"})
        # Another path or account is another credential: the saved password is never carried over to it.
        response = self.client.post(page, {**FORM, "sp_share_path": sub("Elsewhere")})
        self.assertEqual((response.status_code, response.json()), (400, {"ok": False, "message": "更改共享文件夹路径或账号后，请重新填写密码。"}))
        smb = FakeSMB()
        with patch("kb.share_client.smb", smb):
            response = self.client.post(reverse("kb:sharepoint_preview"), POST)
        self.assertEqual((response.status_code, response.json()["listed"], response.json()["message"]), (200, 5, "已验证文件内容。"))

    def test_saving_and_the_actions_need_no_entra_profile(self):
        page = reverse("kb:sharepoint_settings", args=[self.kb.slug])
        form = {**FORM, "action": "save", "sp_share_password": "second", "sp_start": "on"}
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(page, form, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual((response.status_code, response.json()), (200, {"ok": True}))
        self.source.refresh_from_db()
        self.assertEqual((unpack(self.source)["secret"], self.source.requested, self.source.entra_owner_id), ("second", "manual", None))
        self.wake.assert_called_with(self.source.pk)
        response = self.client.post(page, {**form, "sp_share_password": ""}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(unpack(self.source)["secret"], "second")  # left blank: the saved one stays
        self.client.post(page, {"action": "pause"})
        self.source.refresh_from_db()
        self.assertFalse(self.source.enabled)
        self.client.post(page, {"action": "sync"})
        self.source.refresh_from_db()
        self.assertEqual((self.source.enabled, self.source.requested), (False, "manual"))
        self.client.post(page, {"action": "resume"})
        self.source.refresh_from_db()
        self.assertEqual((self.source.enabled, self.source.requested), (True, "manual"))
