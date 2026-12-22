#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
export PYTHONNOUSERSITE=1 CUDA_DEVICE_ORDER=PCI_BUS_ID
export NO_PROXY="127.0.0.1,localhost,${NO_PROXY:-},${no_proxy:-}"
export no_proxy="$NO_PROXY"
export KEY_FILE="${KEY_FILE:-$HOME/.config/engenie/paddle.key}"
unset PYTHONPATH
usage() {
    echo "Usage: bash run.sh list | vlm GPU_INDEX | api GPU_INDEX | verify [options]" >&2
    exit 2
}
case "${1:-}" in
    list)
        unset CUDA_VISIBLE_DEVICES
        exec .venv-vlm/bin/python - <<'PY'
import torch
if not torch.cuda.is_available():
    raise SystemExit("No CUDA device found in WSL. Check the Windows driver and WSL2.")
for i in range(torch.cuda.device_count()):
    p = torch.cuda.get_device_properties(i)
    print(f"{i}  {p.name}   {p.total_memory / 2**30:.1f} GiB   SM {p.major}.{p.minor}")
PY
        ;;
    vlm|api)
        [[ $# -eq 2 && $2 =~ ^[0-9]+$ ]] || usage
        export CUDA_VISIBLE_DEVICES="$2"
        ;;
    verify)
        shift
        exec .venv-api/bin/python verify.py --base http://127.0.0.1:18081/v1 "$@"
        ;;
    *) usage ;;
esac
if [[ $1 == vlm ]]; then
    source .venv-vlm/bin/activate
    python - <<'PY'
import torch
assert torch.cuda.is_available() and torch.cuda.device_count() == 1, "Check the selected VLM GPU"
print("Recognition GPU:", torch.cuda.get_device_name(0))
print("CUDA check:", (torch.ones(1, device="cuda") + 1).item())
PY
    exec paddleocr genai_server --model_name PaddleOCR-VL-1.8-0.9B \
        --host 127.0.0.1 --port 8118 --backend vllm --backend_config "$PWD/vllm.yaml"
else
    source .venv-api/bin/activate
    [[ -s "$KEY_FILE" ]] || { echo "Missing Paddle token file" >&2; exit 1; }
    curl --noproxy '*' -fsS --max-time 10 http://127.0.0.1:8118/health >/dev/null || {
        echo "Start the VLM service first and wait for /health." >&2
        exit 1
    }
    python - <<'PY'
import paddle
assert paddle.device.cuda.device_count() == 1, "Check the selected layout GPU"
paddle.set_device("gpu:0")
print("Layout GPU:", paddle.device.cuda.get_device_name(0))
print("CUDA check:", (paddle.ones([1]) + 1).item())
PY
    exec python native.py
fi
