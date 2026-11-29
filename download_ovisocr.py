#!/usr/bin/env python3
r"""用 uv 国内源准备下载器，再从魔搭下载官方 OvisOCR3。

macOS/Linux: .venv/bin/python download_ovisocr.py
Windows:     .venv\Scripts\python.exe download_ovisocr.py
切换库镜像:  python3 download_ovisocr.py --mirror aliyun
只预览命令:  python3 download_ovisocr.py --dry-run

仅安装下载器和下载模型；不启动推理服务。中断后可再次运行。
需要本机已有 uv 和 Python 3.13，不自动下载 Python。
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
MODEL_ID = "ATH-MaaS/OvisOCR3"
WEIGHT_SHA256 = "aa2311c6b22b07cf3afe9aac6e8bcb02a2b19dd8671b2a91d0b144071577e600"

# Executed by the isolated download environment, never the application .venv.
DOWNLOAD = r'''
import hashlib
import json
from pathlib import Path
import sys
from modelscope import snapshot_download

target = Path(sys.argv[1])
snapshot_download(
    model_id="ATH-MaaS/OvisOCR3",
    revision="master",
    local_dir=str(target),
    endpoint="https://www.modelscope.cn",
    max_workers=4,
    allow_patterns=[
        "*.json", "*.jinja", "*.safetensors", "merges.txt", "vocab.json",
        "prompts/*.txt", "LICENSE", "README.md",
    ],
)
required = ["config.json", "tokenizer.json", "tokenizer_config.json",
            "preprocessor_config.json", "chat_template.jinja", "LICENSE",
            "prompts/document_structured.txt", "prompts/document_markdown.txt"]
for name in required:
    path = target / name
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError("下载不完整，缺少文件: " + name)
if json.loads((target / "config.json").read_text(encoding="utf-8")).get("model_type") != "qwen3_5":
    raise RuntimeError("下载的模型架构与 OvisOCR3 不符")
weight = target / "model.safetensors"
if not weight.is_file():
    raise RuntimeError("下载不完整，缺少 model.safetensors")
print("\n正在校验模型权重 SHA256……", flush=True)
digest = hashlib.sha256()
with weight.open("rb") as source:
    for block in iter(lambda: source.read(8 * 1024 * 1024), b""):
        digest.update(block)
if digest.hexdigest() != sys.argv[2]:
    raise RuntimeError("权重 SHA256 与已核对的官方版本不符；请保留文件并反馈，不要启动服务")
print("\nOvisOCR3 下载完成，权重校验通过。", flush=True)
print("模型目录: " + str(target), flush=True)
'''


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mirror", choices=MIRRORS, default="tuna", help="库的国内源，默认清华；模型始终从魔搭下载")
    parser.add_argument("--model-dir", default=".runtime/ovisocr3/model", help="模型保存目录，可指定其他磁盘")
    parser.add_argument("--python", default="3.13", help="本机已有的 Python 版本/路径，默认 3.13")
    parser.add_argument("--dry-run", action="store_true", help="只预览，不创建环境、安装或下载")
    args = parser.parse_args(argv)
    uv = shutil.which("uv")
    if not uv:
        print("未找到 uv，请先安装 uv。", file=sys.stderr)
        return 1

    venv = ROOT / ".venv-ovisocr"
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    target = Path(args.model_dir).expanduser()
    if not target.is_absolute():
        target = ROOT / target
    target = target.resolve()
    env = os.environ.copy()
    for name in ("UV_INDEX", "UV_INDEX_URL", "UV_DEFAULT_INDEX", "UV_EXTRA_INDEX_URL",
                 "PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL"):
        env.pop(name, None)
    env.update(UV_HTTP_TIMEOUT="300", UV_HTTP_RETRIES="3", UV_CONCURRENT_DOWNLOADS="4",
               MODELSCOPE_DOMAIN="www.modelscope.cn")

    def run(command):
        print("\n> " + display(command), flush=True)
        if not args.dry_run:
            subprocess.run(command, cwd=ROOT, env=env, check=True)

    print(f"模型: {MODEL_ID}\n模型来源: https://www.modelscope.cn/models/{MODEL_ID}\n"
          f"库镜像: {MIRRORS[args.mirror]}\n保存到: {target}\n"
          "权重约 1.7 GB；另需下载分词器和下载工具。", flush=True)
    try:
        if not python.is_file():
            if venv.exists():
                raise RuntimeError(f"{venv} 已存在但没有 Python，请先检查该目录。")
            run([uv, "--no-config", "venv", "--python", args.python,
                 "--no-python-downloads", str(venv)])
        run([uv, "--no-config", "pip", "install", "--python", str(python),
             "--default-index", MIRRORS[args.mirror], "modelscope==1.40.3"])
        command = [str(python), "-c", DOWNLOAD, str(target), WEIGHT_SHA256]
        # Keep the progress output readable instead of printing embedded Python.
        print("\n> 从魔搭下载模型并校验文件", flush=True)
        if not args.dry_run:
            subprocess.run(command, cwd=ROOT, env=env, check=True)
    except KeyboardInterrupt:
        print("\n已中断；再次执行相同命令可复用已下载的文件。", file=sys.stderr)
        return 130
    except (subprocess.CalledProcessError, OSError, RuntimeError) as exc:
        print(f"\n下载未完成: {exc}\n调整网络后再次执行；库下载慢可加 --mirror aliyun。", file=sys.stderr)
        return 1
    if args.dry_run:
        print("\n预览完成，未安装或下载任何文件。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
