#!/usr/bin/env python3
"""Start the independent local OvisOCR3 API (default 127.0.0.1:8889).

Use --install to install inference dependencies with uv and a domestic mirror.
Use --device cpu if MPS acceleration is unavailable on your machine.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys

from install_deps_uv import MIRRORS, display

ROOT = Path(__file__).resolve().parent


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install", action="store_true", help="先通过 uv 国内源安装推理依赖")
    parser.add_argument("--mirror", choices=MIRRORS, default="tuna")
    parser.add_argument("--model-dir", type=Path, default=ROOT / ".runtime/ovisocr3/model")
    parser.add_argument("--device", choices=["auto", "mps", "cpu", "cuda"], default="auto")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8889)
    parser.add_argument("--max-pixels", type=int, default=2880 * 2880)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535 or not 448 * 448 <= args.max_pixels <= 2880 * 2880:
        parser.error("端口必须为 1–65535，max-pixels 必须为 200704–8294400")
    python = ROOT / ".venv-ovisocr" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.is_file() or not (args.model_dir / "model.safetensors").is_file():
        parser.error("请先运行 download_ovisocr.py 完成模型下载")
    env = os.environ.copy()
    env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", PYTORCH_ENABLE_MPS_FALLBACK="1",
               OVISOCR_MODEL_DIR=str(args.model_dir.resolve()), OVISOCR_DEVICE=args.device,
               OVISOCR_MAX_PIXELS=str(args.max_pixels), UV_HTTP_TIMEOUT="300", UV_HTTP_RETRIES="3")
    try:
        if args.install:
            uv = shutil.which("uv")
            if not uv:
                parser.error("未找到 uv")
            for key in ("UV_INDEX", "UV_INDEX_URL", "UV_DEFAULT_INDEX", "UV_EXTRA_INDEX_URL", "PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL"):
                env.pop(key, None)
            subprocess.run([uv, "--no-config", "pip", "install", "--python", str(python),
                            "--default-index", MIRRORS[args.mirror], "-r", str(ROOT / "requirements-ovisocr.txt")],
                           cwd=ROOT, env=env, check=True)
        command = [str(python), "-m", "uvicorn", "services.ovisocr.server:create_app", "--factory",
                   "--host", args.host, "--port", str(args.port), "--workers", "1"]
        print(f"API Base: http://{args.host}:{args.port}/v1\n" + display(command), flush=True)
        return subprocess.call(command, cwd=ROOT, env=env)
    except KeyboardInterrupt:
        return 130
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"启动失败: {exc}。可加 --install 安装推理依赖。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
