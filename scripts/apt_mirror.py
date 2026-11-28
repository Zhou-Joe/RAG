"""量一量工作站到各个 Debian 镜像的速度，按快慢列出来（只用标准库）。

和 pip_mirror.py 是同一个道理：镜像站对单连接限速时，Chromium 这两百来 MB 装不进
平台 45 分钟的构建时限。每个镜像单连接下载本发行版的 Packages 索引若干秒。
表格打到 stderr，镜像主机名按快慢打到 stdout（一行一个，量不通的排在后面当备选），
明细写进参数给的 JSON。

用法：python apt_mirror.py <结果 json> <发行版代号> [每个镜像下载几秒，默认 3]
"""
from __future__ import annotations

import datetime
import json
import os
import sys
import time
import urllib.request

CANDIDATES = [
    "mirrors.aliyun.com",
    "repo.huaweicloud.com",
    "mirror.sjtu.edu.cn",
    "mirrors.tuna.tsinghua.edu.cn",
    "mirrors.ustc.edu.cn",
    "deb.debian.org",
]
# apt 源文件里写的是 http（Release 的签名由 apt 校验，不靠传输层），量速也走 http，
# 量到的就是 apt 待会儿用的那条路。
HEADERS = {"User-Agent": "Debian APT-HTTP/1.3", "Accept-Encoding": "identity"}


def measure(host: str, codename: str, window: float) -> dict:
    row = {"mirror": host}
    url = f"http://{host}/debian/dists/{codename}/main/binary-amd64/Packages.xz"
    try:
        started = time.monotonic()
        got = 0
        request = urllib.request.Request(url, headers={**HEADERS, "Range": "bytes=0-"})
        with urllib.request.urlopen(request, timeout=10) as response:
            while time.monotonic() - started < window:
                data = response.read(64 * 1024)
                if not data:
                    break
                got += len(data)
        if not got:
            raise OSError("没下到数据")
        row["kBps"] = round(got / (time.monotonic() - started) / 1000)
    except Exception as exc:
        row["error"] = f"{type(exc).__name__}: {exc}"[:160]
    return row


def main(out_path: str, codename: str, window: float) -> None:
    rows = [measure(host, codename, window) for host in CANDIDATES]
    for row in rows:  # 进构建日志
        print(f"{row['mirror']:32s} {row.get('kBps', 0):>8} kB/s  {row.get('error', '')}", file=sys.stderr, flush=True)
    ordered = sorted((row for row in rows if row.get("kBps")), key=lambda row: -row["kBps"]) + \
        [row for row in rows if not row.get("kBps")]
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as out:
        json.dump({"measured_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                   "codename": codename, "window_s": window, "rows": rows, "chosen": ordered[0]["mirror"]},
                  out, ensure_ascii=False, indent=1)
    for row in ordered:
        print(row["mirror"])


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4):
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2], float(sys.argv[3]) if len(sys.argv) == 4 else 3)
