#!/usr/bin/env python3
"""使用 uv + 国内 PyPI 镜像安装 EnGenie 的全部应用依赖。

Windows:      py install_deps_uv.py
macOS/Linux:  python3 install_deps_uv.py
切换镜像:     python3 install_deps_uv.py --mirror aliyun
仅预览命令:   python3 install_deps_uv.py --dry-run

需要预先安装 uv 和 Python 3.13。本脚本复用/创建项目 .venv，安装
requirements-server.txt（含运维工作台和已固定的传递依赖）。
不下载 OvisOCR3 权重，不安装或启动模型推理服务，不修改全局 pip/uv 配置。
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys


ROOT = Path(__file__).resolve().parent
MIRRORS = {
    "tuna": "https://pypi.tuna.tsinghua.edu.cn/simple",
    "aliyun": "https://mirrors.aliyun.com/pypi/simple",
    "ustc": "https://mirrors.ustc.edu.cn/pypi/simple",
    "huawei": "https://repo.huaweicloud.com/repository/pypi/simple",
    "tencent": "https://mirrors.cloud.tencent.com/pypi/simple",
}


def display(command: list[str]) -> str:
    return subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mirror", choices=MIRRORS, default="tuna", help="国内镜像，默认 tuna（清华）")
    parser.add_argument("--index-url", help="自定义镜像地址；指定后覆盖 --mirror")
    parser.add_argument("--python", default="3.13", help="创建虚拟环境使用的本机 Python 版本/路径，默认 3.13")
    parser.add_argument("--venv", default=".venv", help="虚拟环境路径，默认项目内 .venv")
    parser.add_argument("--timeout", type=int, default=300, help="uv 网络超时秒数，默认 300")
    parser.add_argument("--with-browser", action="store_true", help="为网页采集安装与 Playwright 版本匹配的无头 Chromium")
    parser.add_argument("--dry-run", action="store_true", help="只打印命令，不创建环境或安装依赖")
    args = parser.parse_args(argv)
    if args.timeout < 1:
        parser.error("--timeout 必须大于 0")

    uv = shutil.which("uv")
    if not uv:
        print("uv was not found. Install uv first, then run this script again.", file=sys.stderr)
        return 1
    requirements = ROOT / "requirements-server.txt"
    if not requirements.is_file():
        print(f"Requirements file is missing: {requirements}", file=sys.stderr)
        return 1
    venv = Path(args.venv).expanduser()
    if not venv.is_absolute():
        venv = ROOT / venv
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    index = args.index_url or MIRRORS[args.mirror]
    if not index.startswith("https://"):
        parser.error("镜像地址必须使用 https://")

    # Only these child processes receive the selected mirror/timeout. Do not
    # rewrite the user's global config or silently use extra configured indexes.
    env = os.environ.copy()
    for key in ("UV_INDEX", "UV_INDEX_URL", "UV_DEFAULT_INDEX", "UV_EXTRA_INDEX_URL",
                "PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL"):
        env.pop(key, None)
    env["UV_HTTP_TIMEOUT"] = str(args.timeout)
    env["UV_HTTP_RETRIES"] = "3"
    env["UV_CONCURRENT_DOWNLOADS"] = "4"

    def run(command: list[str]):
        print("\n> " + display(command), flush=True)
        if not args.dry_run:
            subprocess.run(command, cwd=ROOT, env=env, check=True)

    print(f"Project: {ROOT}\nMirror:  {index}\nVenv:    {venv}", flush=True)
    try:
        if python.is_file():
            if not args.dry_run:
                version = subprocess.run(
                    [str(python), "-c", "import sys; print('%s.%s' % sys.version_info[:2])"],
                    check=True, capture_output=True, text=True,
                ).stdout.strip()
                if tuple(map(int, version.split("."))) < (3, 13):
                    print(f"Existing environment uses Python {version}; Python >=3.13 is required.\n"
                          "Select a different environment, e.g. --venv .venv313. The old environment was kept.",
                          file=sys.stderr)
                    return 1
        elif venv.exists():
            print(f"{venv} exists but has no Python executable. Use --venv with another path.", file=sys.stderr)
            return 1
        else:
            # The user manages Python/network setup; never download Python here.
            run([uv, "--no-config", "venv", "--python", args.python, "--no-python-downloads", str(venv)])

        run([uv, "--no-config", "pip", "install", "--python", str(python),
             "--default-index", index, "--requirements", str(requirements)])
        run([uv, "--no-config", "pip", "check", "--python", str(python)])
        if args.with_browser:
            run([str(python), "-m", "playwright", "install", "--only-shell", "chromium"])
    except KeyboardInterrupt:
        print("\nInstallation interrupted. Run the same command again to reuse the uv cache.", file=sys.stderr)
        return 130
    except (subprocess.CalledProcessError, OSError, ValueError) as exc:
        print(f"\nInstallation failed: {exc}\n"
              "Adjust your network or select another --mirror, then rerun the script.\n"
              "Completed downloads stay in the uv cache.", file=sys.stderr)
        return 1
    print("\nCommands checked (dry run)." if args.dry_run else "\nAll application dependencies installed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
