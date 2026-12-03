import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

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
        self.assertIsNone(self.client.get(reverse("desktop_release_latest",args=["win32-arm64"])).json()["release"])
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
        for target in ("win32-x64", "win32-arm64"):
            with self.subTest(target=target):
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
