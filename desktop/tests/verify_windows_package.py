"""Verify the actual Windows installer and compatibility ZIP on any build host with 7-Zip."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import zipfile


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def check_release():
    desktop = Path(__file__).resolve().parents[1]
    app = json.loads((desktop / "package.json").read_text())
    directory = Path(os.environ.get("ENGENIE_RELEASE_DIR") or desktop / "release" / app["version"])
    payload = directory / "EnGenie-win32-x64"
    installer = payload.with_suffix(".exe")
    archive = payload.with_suffix(".zip")
    manifest = json.loads(payload.with_suffix(".json").read_text())
    assert manifest["target"] == "win32-x64" and manifest["version"] == app["version"]
    for file, data in [(installer, manifest["installer"]), (archive, manifest)]:
        assert file.stat().st_size == data["size"] and digest(file) == data["sha256"], file
    with zipfile.ZipFile(archive) as wrapper:
        assert wrapper.namelist() == ["EnGenie-Setup.exe"]
        with wrapper.open("EnGenie-Setup.exe") as nested:
            assert hashlib.file_digest(nested, "sha256").hexdigest() == manifest["installer"]["sha256"]

    extractor = shutil.which("7zz") or shutil.which("7z")
    if not extractor:
        raise SystemExit("Install 7-Zip to inspect the Windows installer payload.")
    with tempfile.TemporaryDirectory() as target:
        subprocess.run([extractor, "x", "-y", "-bso0", "-bsp0", f"-o{target}", installer], check=True)
        (exe,) = Path(target).rglob("EnGenie.exe")
        with exe.open("rb") as binary:
            assert binary.read(2) == b"MZ"
            binary.seek(60)
            pe_header, = struct.unpack("<I", binary.read(4))
            binary.seek(pe_header)
            assert binary.read(6) == b"PE\0\0\x64\x86", "Expected AMD64 application"
        files = {file.relative_to(exe.parent).as_posix() for file in exe.parent.rglob("*") if file.is_file()}
        assert {"resources/app.asar", "resources/companion.ico", "resources.pak", "icudtl.dat",
                "locales/en-US.pak", "locales/zh-CN.pak", "LICENSE", "LICENSES.chromium.html"} <= files
        assert not any("webview2" in file.lower() for file in files)
        assert (exe.parent / "version").read_text().strip() == app["devDependencies"]["electron"]
        source_files = {file.relative_to(payload).as_posix() for file in payload.rglob("*") if file.is_file()}
        assert files == source_files
        for relative in files:
            assert digest(exe.parent / relative) == digest(payload / relative), relative
    print(f"Verified Windows x64 Electron installer, all {len(files)} payload files and the update ZIP.")


if __name__ == "__main__":
    check_release()
