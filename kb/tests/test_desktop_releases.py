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

    async def test_asgi_streams_large_files_without_buffering_them(self):
        content = b"x"*1200000
        self.publish("2.0.0","darwin-x64",content)
        response = await self.async_client.get(reverse("desktop_release_download",args=["2.0.0","darwin-x64"]))
        self.assertTrue(response.is_async)
        blocks = [chunk async for chunk in response.streaming_content]
        self.assertGreater(len(blocks),1)
        self.assertEqual(b"".join(blocks),content)
