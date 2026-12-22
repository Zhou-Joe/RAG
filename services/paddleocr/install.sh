#!/usr/bin/env bash
# Run as the WSL user who will host both processes.
set -euo pipefail
cd "$(dirname "$0")"
umask 077
if [[ $(uname -sm) != "Linux x86_64" || $(id -u) == 0 ]]; then
    echo "Use an ordinary user in x86-64 Ubuntu under WSL2." >&2
    exit 1
fi
if [[ -n ${VIRTUAL_ENV:-} ]]; then
    echo "Deactivate the current Python environment before installing." >&2
    exit 1
fi
export PYTHONNOUSERSITE=1
unset PYTHONPATH
for env in .venv-vlm .venv-api; do
    python3.12 -m venv "$env"
    "$env/bin/python" -m pip install --upgrade pip
done
(
    source .venv-vlm/bin/activate
    python -m pip install paddleocr==3.8.0 paddlex==3.8.0
    PIP_EXTRA_INDEX_URL=https://download.pytorch.org/whl/cu129 paddleocr install_genai_server_deps vllm
    python -m pip check
    python -c 'import vllm, torch; print("vLLM", vllm.__version__, "CUDA", torch.version.cuda)'
)
(
    source .venv-api/bin/activate
    python -m pip install paddlepaddle-gpu==3.3.1 --index-url https://www.paddlepaddle.org.cn/packages/stable/cu129/
    python -m pip install 'paddleocr[doc-parser]==3.8.0' paddlex==3.8.0 -r requirements.txt
    python -m pip check
    python -c 'from paddleocr import PaddleOCRVL; import paddle; print("Paddle", paddle.__version__)'
    python -m unittest -v test_gateway test_native
)
key="${KEY_FILE:-$HOME/.config/engenie/paddle.key}"
mkdir -p "$(dirname "$key")"
if [[ ! -e "$key" ]]; then
    (set -C; openssl rand -hex 32 > "$key")
fi
[[ -s "$key" ]] || { echo "Empty token file at $key" >&2; exit 1; }
echo "Using token file $key. Keep it private."
bash run.sh list
