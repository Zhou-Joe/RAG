#!/usr/bin/env python3
"""Install the AIX `teams` command line for the Teams「本人账号」channel (kb/teams_owner.py).

平台 skills/microsoft-signin 的做法：从公司 Artifactory 取固定版本，先取 checksums.txt，逐个核对 sha256，
全部对上才落盘。只用标准库；镜像构建时以 root 运行。装不上就退出 1，由 Dockerfile 决定是否放行。

  python3 scripts/install_teams_cli.py [--version 0.53.0] [--dest /usr/local/bin] [--base URL]
"""

import argparse
import hashlib
import json
import os
import platform
import re
import sys
import tempfile
import urllib.request

VERSION = "0.53.0"   # 平台钉住的版本（2026-11-03 最新的一个）；要升版本就改这里，然后重新构建
BASE = "https://artifactory.global.twdcgrid.net/artifactory/aix-generic/cli-universe"
ARCH = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


class InstallError(Exception):
    pass


def fetch(url, timeout=120):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as answer:
            return answer.read()
    except (OSError, ValueError) as exc:
        raise InstallError("Could not download %s: %s" % (url, exc)) from None


def checksums(text):
    """{file name: sha256} from a `sha256sum` listing."""
    found = {}
    for line in text.splitlines():
        match = re.match(r"\s*([0-9a-fA-F]{64})\s+\*?(\S+)\s*$", line)
        if match:
            found[match.group(2)] = match.group(1).lower()
    return found


def install(version=VERSION, base=None, dest="/usr/local/bin", arch=None):
    """Download and check the tool, then install it. Its path."""
    base = (base or os.environ.get("AIX_CLI_BASE") or BASE).rstrip("/")
    arch = arch or ARCH.get(platform.machine().lower())
    if not arch:
        raise InstallError("No AIX CLI build for %s" % platform.machine())
    folder = "%s/v%s" % (base, version)
    name = "teams-linux-%s" % arch
    sums = checksums(fetch(folder + "/checksums.txt").decode("utf-8", "replace"))
    if name not in sums:
        raise InstallError("%s is not in checksums.txt for v%s" % (name, version))
    data = fetch("%s/%s" % (folder, name), timeout=600)
    got = hashlib.sha256(data).hexdigest()
    if got != sums[name]:
        raise InstallError("%s: sha256 is %s, checksums.txt says %s. Nothing was installed" % (name, got, sums[name]))
    os.makedirs(dest, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest, prefix=".teams-")
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.chmod(tmp, 0o755)
    target = os.path.join(dest, "teams")
    os.replace(tmp, target)
    print("installed %s v%s (%d bytes, sha256 ok)" % (target, version, len(data)))
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--version", default=VERSION)
    parser.add_argument("--dest", default="/usr/local/bin")
    parser.add_argument("--base", default=None)
    args = parser.parse_args(argv)
    try:
        install(args.version.lstrip("v"), args.base, args.dest)
    except InstallError as exc:
        print("install_teams_cli: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
