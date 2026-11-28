"""量一量工作站到各个 PyPI 镜像的速度，按快慢列出来（只用标准库）。

阿里云镜像（平台规则 7）对单个连接限速，2026-11 实测 ~23 kB/s，pip 装不完平台
45 分钟的构建时限。每个镜像：取 simple 索引页，再单连接下载 playwright 的大 wheel
若干秒。表格打到 stderr，镜像地址按快慢打到 stdout（一行一个，量不通的排在后面
当备选），明细写进参数给的 JSON。

用法：python pip_mirror.py <结果 json> [每个镜像下载几秒，默认 3]
"""
from __future__ import annotations

import datetime
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

CANDIDATES = [
    ("aliyun", "https://mirrors.aliyun.com/pypi/simple"),
    ("tencent", "https://mirrors.cloud.tencent.com/pypi/simple"),
    ("sjtu", "https://mirror.sjtu.edu.cn/pypi/web/simple"),
    ("tuna", "https://pypi.tuna.tsinghua.edu.cn/simple"),
    ("ustc", "https://mirrors.ustc.edu.cn/pypi/simple"),
    ("huawei", "https://repo.huaweicloud.com/repository/pypi/simple"),
    ("pypi", "https://pypi.org/simple"),
]
PAGE, WHEEL = "playwright", "playwright-1.65.2-py3-none-manylinux1_x86_64.whl"
HEADERS = {"User-Agent": "pip/25.3", "Accept": "text/html", "Accept-Encoding": "identity"}


def measure(label: str, index: str, window: float) -> dict:
    row = {"mirror": label, "index": index}
    try:
        started = time.monotonic()
        page_url = f"{index}/{PAGE}/"
        page = urllib.request.urlopen(urllib.request.Request(page_url, headers=HEADERS), timeout=20).read()
        row["index_ms"] = round((time.monotonic() - started) * 1000)
        href = next((h.split("#")[0] for h in re.findall(r'href="([^"]+)"', page.decode("utf-8", "replace"))
                     if h.split("#")[0].endswith("/" + WHEEL)), None)
        if not href:
            raise OSError("索引页里没有这个 wheel")
        started = time.monotonic()
        got = 0
        request = urllib.request.Request(urllib.parse.urljoin(page_url, href), headers={**HEADERS, "Range": "bytes=0-"})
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


def main(out_path: str, window: float) -> None:
    rows = [measure(label, index, window) for label, index in CANDIDATES]
    for row in rows:  # 进构建日志
        print(f"{row['mirror']:8s} {row.get('kBps', 0):>8} kB/s  index {row.get('index_ms', '-'):>6} ms  {row.get('error', '')}",
              file=sys.stderr, flush=True)
    ordered = sorted((row for row in rows if row.get("kBps")), key=lambda row: -row["kBps"]) + \
        [row for row in rows if not row.get("kBps")]
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as out:
        json.dump({"measured_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                   "window_s": window, "rows": rows, "chosen": ordered[0]["mirror"]}, out, ensure_ascii=False, indent=1)
    for row in ordered:
        print(row["index"])


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        sys.exit(__doc__)
    main(sys.argv[1], float(sys.argv[2]) if len(sys.argv) == 3 else 3)
