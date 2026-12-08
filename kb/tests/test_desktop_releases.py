import hashlib
import io
import json
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse


class DesktopReleaseTests(TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(DESKTOP_RELEASE_DIR=self.folder))

    def publish(self, version, target="win32-x64", body=b"test release"):
        directory = self.folder / version
        directory.mkdir(exist_ok=True)
        archive = directory / f"EnGenie-{target}.zip"
        archive.write_bytes(body)
        archive.with_suffix(".json").write_text(json.dumps({"version":version, "target":target,
            "size":len(body), "sha256":hashlib.sha256(body).hexdigest()}))
        return archive

    def test_home_and_latest_publish_the_newest_complete_package_per_platform(self):
        self.assertContains(self.client.get(reverse("home")),"此站点尚未发布桌面安装包")
        self.publish("1.9.0")
        self.publish("1.10.1")
        self.publish("1.9.2","darwin-arm64")
        self.publish("1.11.0").write_bytes(b"incomplete")
        self.publish("1.12.0").with_suffix(".json").write_text("{")
        for target,version in [("win32-x64","1.10.1"),("darwin-arm64","1.9.2")]:
            result = self.client.get(reverse("desktop_release_latest",args=[target]))
            self.assertIn("no-store",result.headers["Cache-Control"])
            release = result.json()["release"]
            self.assertEqual(release["version"],version)
            url = reverse("desktop_release_download",args=[version,target])
            self.assertContains(self.client.get(reverse("home")),url)
            self.assertEqual(release["url"],url)
        for retired in ("win32-arm64", "darwin-x64"):
            self.publish("2.0.0", retired)
            self.assertNotContains(self.client.get(reverse("home")), retired)
            self.assertIsNone(self.client.get(reverse("desktop_release_latest", args=[retired])).json()["release"])
        self.assertEqual(self.client.get(reverse("desktop_release_latest",args=["other"])).status_code,404)
        for version in ["1.11.0","1.12.0","unknown",".."]:
            self.assertEqual(self.client.get(reverse("desktop_release_download",args=[version,"win32-x64"])).status_code,404)

    def test_stream_download_and_head(self):
        self.publish("2.0.0",body=b"package")
        url = reverse("desktop_release_download",args=["2.0.0","win32-x64"])
        response = self.client.get(url)
        self.assertEqual(b"".join(response.streaming_content), b"package")
        head = self.client.head(url)
        self.assertEqual(head.content,b"")
        self.assertEqual(head.headers["Content-Length"],"7")
        self.assertIn("EnGenie-2.0.0-win32-x64.zip",head.headers["Content-Disposition"])

    def test_windows_home_offers_installer_and_legacy_updater_still_downloads_zip(self):
        target = "win32-x64"
        archive = self.publish("1.7.0", target, b"zip for installed clients")
        manifest = archive.with_suffix(".json")
        data = json.loads(manifest.read_text())
        binary = b"MZ test executable"
        exe = archive.with_suffix(".exe")
        exe.write_bytes(binary)
        digest = hashlib.sha256(binary).hexdigest()
        data["installer"] = {"size": len(binary), "sha256": digest}
        manifest.write_text(json.dumps(data))
        latest = reverse("desktop_release_latest", args=[target])
        release = self.client.get(latest).json()["release"]
        link = release["installer"]["url"]
        self.assertContains(self.client.get(reverse("home")), f'href="{link}"')
        self.assertEqual(b"".join(self.client.get(release["url"]).streaming_content), archive.read_bytes())
        self.assertEqual(b"".join(self.client.get(link).streaming_content), binary)
        head = self.client.head(link)
        self.assertEqual(head.headers["Content-Type"], "application/octet-stream")
        self.assertEqual(head.headers["ETag"], f'"{digest}"')
        self.assertEqual(head.headers["Content-Length"], str(len(binary)))
        self.assertIn(f"EnGenie-1.7.0-{target}.exe", head.headers["Content-Disposition"])
        exe.write_bytes(b"incomplete")
        self.assertNotIn("installer", self.client.get(latest).json()["release"])
        self.assertEqual(self.client.get(link).status_code, 404)
        self.assertContains(self.client.get(reverse("home")), f'href="{release["url"]}"')

    async def test_asgi_streams_large_files_without_buffering_them(self):
        content = b"x"*1200000
        self.publish("2.0.0","darwin-x64",content)
        response = await self.async_client.get(reverse("desktop_release_download",args=["2.0.0","darwin-x64"]))
        self.assertTrue(response.is_async)
        blocks = [chunk async for chunk in response.streaming_content]
        self.assertGreater(len(blocks),1)
        self.assertEqual(b"".join(blocks),content)


class DesktopPublishTests(TestCase):
    """The publish page is the only way a package reaches /data in a container deployment."""
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(DESKTOP_RELEASE_DIR=self.folder))
        get_user_model().objects.create_user("colleague", password="x")
        get_user_model().objects.create_user("release-admin", password="x", is_staff=True)

    def build(self, version="1.6.0", target="win32-x64", *, body=b"electron runtime", sha=None, size=None):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as package:
            package.writestr("./EnGenie.exe", body)
        archive = buffer.getvalue()
        manifest = {"version": version, "target": target, "size": size if size is not None else len(archive),
                    "sha256": sha or hashlib.sha256(archive).hexdigest()}
        return archive, json.dumps(manifest).encode()

    def upload(self, archive, manifest, target="win32-x64"):
        return {"archive": SimpleUploadedFile(f"EnGenie-{target}.zip", archive, content_type="application/zip"),
                "manifest": SimpleUploadedFile(f"EnGenie-{target}.json", manifest, content_type="application/json")}

    def sign_in(self, username="release-admin"):
        self.client.login(username=username, password="x")

    def test_publish_page_is_for_global_admins_only(self):
        url = reverse("desktop_release_publish")
        self.assertEqual(self.client.get(url).status_code,302)  # anonymous → sign in
        self.sign_in("colleague")
        self.assertEqual(self.client.get(url).status_code,302)  # a colleague without the staff flag
        self.sign_in()
        response = self.client.get(url)
        self.assertContains(response,"发布桌面安装包")
        self.assertContains(response,"尚未发布任何安装包")

    def test_verified_package_is_published_to_home_and_the_updater(self):
        self.sign_in()
        archive, manifest = self.build()
        response = self.client.post(reverse("desktop_release_publish"), self.upload(archive, manifest))
        self.assertContains(response,"已发布")
        self.assertNotContains(response,"publish-result error")
        stored = self.folder / "1.6.0"
        self.assertEqual(sorted(path.name for path in stored.iterdir()),["EnGenie-win32-x64.json","EnGenie-win32-x64.zip"])
        self.assertEqual((stored / "EnGenie-win32-x64.zip").read_bytes(),archive)
        release = self.client.get(reverse("desktop_release_latest",args=["win32-x64"])).json()["release"]
        self.assertEqual((release["version"],release["size"]),( "1.6.0",len(archive)))
        self.assertEqual(release["sha256"],hashlib.sha256(archive).hexdigest())
        home = self.client.get(reverse("home"))
        self.assertContains(home,release["url"])
        self.assertContains(home,reverse("desktop_release_publish"))  # the admin's way back to the page

    def test_package_that_disagrees_with_its_manifest_is_rejected_and_nothing_is_written(self):
        self.sign_in()
        for bad in (self.build(sha="0"*64), self.build(size=1), self.build(target="linux-x64"),
                    self.build(version="1.6"), self.build(version="../1.6.0")):
            response = self.client.post(reverse("desktop_release_publish"), self.upload(*bad))
            self.assertContains(response,"publish-result error")
        self.assertFalse(self.folder.exists() and any(self.folder.iterdir()))

    def manifest_for(self, archive, **changes):
        manifest = {"version": "1.6.0", "target": "win32-x64", "size": len(archive),
                    "sha256": hashlib.sha256(archive).hexdigest()}
        return json.dumps({**manifest, **changes}).encode()

    def test_upload_that_is_not_a_desktop_package_is_rejected(self):
        self.sign_in()
        archive, manifest = self.build()
        response = self.client.post(reverse("desktop_release_publish"), self.upload(b"not a zip", self.manifest_for(b"not a zip")))
        self.assertContains(response,"ZIP 安装包格式不对")
        readme = io.BytesIO()
        with zipfile.ZipFile(readme, "w") as package:
            package.writestr("readme.txt", "x")
        response = self.client.post(reverse("desktop_release_publish"), self.upload(readme.getvalue(), self.manifest_for(readme.getvalue())))
        self.assertContains(response,"没有 EnGenie 程序")
        response = self.client.post(reverse("desktop_release_publish"), {"archive": self.upload(archive, manifest)["archive"]})
        self.assertContains(response,"请同时选择")
        self.assertFalse(self.folder.exists() and any(self.folder.iterdir()))

    def test_publishing_the_same_version_again_replaces_the_package(self):
        self.sign_in()
        self.client.post(reverse("desktop_release_publish"), self.upload(*self.build(body=b"first")))
        newer, manifest = self.build(body=b"second build, somewhat longer")
        self.client.post(reverse("desktop_release_publish"), self.upload(newer, manifest))
        url = reverse("desktop_release_download",args=["1.6.0","win32-x64"])
        self.assertEqual(b"".join(self.client.get(url).streaming_content), newer)
        self.assertEqual(len(list((self.folder / "1.6.0").iterdir())),2)

    def windows_171(self, *, body=b"webview2 installer", setup_sha=None, setup_size=None, with_setup=True, target="win32-x64"):
        """The 1.7.1 Windows set: a zip that only wraps EnGenie-Setup.exe, the .exe and a manifest with an installer section."""
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as package:
            package.writestr("EnGenie-Setup.exe", body)
        archive = buffer.getvalue()
        exe = b"MZ" + body
        manifest = {"version": "1.7.1", "target": target, "size": len(archive), "sha256": hashlib.sha256(archive).hexdigest()}
        if with_setup:
            manifest["installer"] = {"size": setup_size if setup_size is not None else len(exe),
                                     "sha256": setup_sha or hashlib.sha256(exe).hexdigest()}
        files = self.upload(archive, json.dumps(manifest).encode(), target)
        files["installer"] = SimpleUploadedFile(f"EnGenie-{target}.exe", exe, content_type="application/octet-stream")
        return files

    def test_windows_171_installer_set_is_published_and_the_home_offers_the_exe(self):
        self.sign_in()
        response = self.client.post(reverse("desktop_release_publish"), self.windows_171())
        self.assertNotContains(response,"publish-result error")
        self.assertEqual(sorted(path.name for path in (self.folder / "1.7.1").iterdir()),
                         ["EnGenie-win32-x64.exe","EnGenie-win32-x64.json","EnGenie-win32-x64.zip"])
        home = self.client.get(reverse("home"))
        self.assertContains(home, reverse("desktop_release_installer", args=["1.7.1","win32-x64"]))
        self.assertEqual(self.client.get(reverse("desktop_release_latest", args=["win32-x64"])).json()["release"]["installer"]["size"], 20)

    def test_windows_171_set_needs_its_installer_and_every_file_must_match(self):
        self.sign_in()
        for files in (self.windows_171(setup_sha="0"*64), self.windows_171(setup_size=1), self.windows_171(target="darwin-arm64")):
            self.assertContains(self.client.post(reverse("desktop_release_publish"), files),"publish-result error")
        missing = self.windows_171(); missing.pop("installer")
        response = self.client.post(reverse("desktop_release_publish"), missing)
        self.assertContains(response,"清单带有安装程序")
        archive, manifest = self.build()  # an Electron pair plus a stray exe
        files = self.upload(archive, manifest); files["installer"] = SimpleUploadedFile("EnGenie-win32-x64.exe", b"MZ...")
        self.assertContains(self.client.post(reverse("desktop_release_publish"), files),"清单没有 installer 段")
        self.assertFalse(self.folder.exists() and any(self.folder.iterdir()))
