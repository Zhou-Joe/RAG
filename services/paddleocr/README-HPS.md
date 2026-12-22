# Deploy PaddleOCR-VL-1.8 for EnGenie

**Audience** — GPU service operators. The goal is to run a second OCR service alongside OvisOCR3, preserve drawing and table citations, and measure sustainable throughput before switching traffic.

| Give the EnGenie administrator | Example |
|---|---|
| API base | `https://ocr.example.com/paddle/v1` |
| Model preset | `PaddleOCR-VL-1.8` |
| Credential | A dedicated Bearer token delivered through your secret manager |
| Discovery | `GET /paddle/v1/ocr/prompts` |
| Inference | `POST /paddle/v1/ocr/batch` |
| Starting client settings | 4 concurrent requests, at most 2 pages per batch |

The deployment kit includes the adapter, Compose override, smoke test and benchmark. If you received only this document, request the accompanying ZIP or use the API contract in section 5 to adapt an existing gateway.

Keep the existing Ovis URL and credentials unchanged. The batch request carries no model selector. The URL determines which deployment receives the page.

## 1. Choose the serving stack

```text
EnGenie renders each PDF page as a PNG and retains the original page number
  → HTTPS proxy /paddle/v1/ocr/batch
  → EnGenie adapter /v1/ocr/batch             (included here)
  → PaddleOCR HPS /layout-parsing             (one call per PNG)
  → Triton layout analysis + vLLM recognition
  → ordered blocks, HTML tables and original-page coordinates
```

Use PaddleOCR's [High-Performance Serving (HPS) deployment](https://github.com/PaddlePaddle/PaddleOCR/blob/release/3.8/deploy/paddleocr_vl_docker/hps/README_en.md). The standard service described in the [PaddleOCR-VL deployment guide](https://www.paddleocr.ai/main/en/version3.x/pipeline_usage/PaddleOCR-VL.html) handles one request at a time. The vLLM endpoint alone handles recognition and lacks the complete page layout pipeline. HPS accepts concurrent pages and can batch work internally.

The supplied adapter translates the two HTTP schemas. Pointing an HTTP rewrite straight at `/layout-parsing` will leave the request and response formats incompatible. Teams with an existing gateway can implement [the same contract](#5-api-contract) there.

### Host assumptions

- A Linux x86-64 server with a supported NVIDIA GPU, NVIDIA Container Toolkit and a compatible driver. The upstream 3.8 configuration covers a Triton CUDA 11.8 image and a vLLM CUDA 12.9 image. Paddle reports testing an A100. Check your actual GPU against [upstream requirements](https://github.com/PaddlePaddle/PaddleOCR/blob/release/3.8/deploy/paddleocr_vl_docker/hps/README_en.md#requirements).
- Prefer a GPU with free memory for both models. If Ovis remains on the same GPU, benchmark under the expected combined load. Check VRAM before starting a second stack.
- Use Docker Engine 28+ for [loopback publishing](https://docs.docker.com/engine/network/port-publishing/) and Docker Compose v2.24.4+ for [`!override`](https://docs.docker.com/reference/compose-file/merge/). Install Git, Bash, wget, curl, OpenSSL and GNU tar. Allow the initial downloads of SDK, models, base images and Python packages.
- Examples assume a host-based HTTPS reverse proxy and a regular deployment user with Docker access. Use a fresh directory without spaces. Upstream assigns fixed container names, so check for an existing HPS stack first.

```bash
nvidia-smi
docker version
docker compose version
docker ps --format 'table {{.Names}}\t{{.Ports}}'
docker run --rm --gpus all ubuntu:24.04 nvidia-smi
```

## 2. Prepare the deployment

Start in the extracted `paddleocr` directory containing `gateway.py`, `compose.engenie.yaml`, `Dockerfile`, `requirements.txt` and `verify.py`. Run the following commands in one Bash session. They create a separate upstream checkout and a new secret outside the build context. Reuse your managed key on subsequent deployments.

```bash
set -euo pipefail
KIT="$(pwd -P)"
test -f "$KIT/gateway.py"
test -f "$KIT/compose.engenie.yaml"
ROOT="$HOME/engenie-paddle"
mkdir -p "$ROOT"
cd "$ROOT"
git clone --depth 1 --branch release/3.8 --filter=blob:none --sparse \
  https://github.com/PaddlePaddle/PaddleOCR.git upstream
git -C upstream sparse-checkout set deploy/paddleocr_vl_docker/hps
git -C upstream rev-parse HEAD > upstream-commit.txt
cd upstream/deploy/paddleocr_vl_docker/hps
cp .env.example .env
grep -E '^HPS_(PIPELINE_NAME|PADDLEX_VERSION|SDK_DIR|DEVICE_ID)=' .env
```

Confirm `HPS_PIPELINE_NAME=PaddleOCR-VL-1.8`, `HPS_PADDLEX_VERSION=3.8` and `HPS_SDK_DIR=paddlex_hps_PaddleOCR-VL-1.8_sdk`. Change `GPU_ID` below if device 0 is already occupied. The following settings are **starting values**, subject to the benchmark in section 6.

```bash
GPU_ID=0
sed -i \
  -e "s/^HPS_DEVICE_ID=.*/HPS_DEVICE_ID=$GPU_ID/" \
  -e 's/^HPS_MAX_CONCURRENT_INFERENCE_REQUESTS=.*/HPS_MAX_CONCURRENT_INFERENCE_REQUESTS=8/' \
  -e 's/^HPS_UVICORN_WORKERS=.*/HPS_UVICORN_WORKERS=2/' \
  -e 's/^HPS_INFERENCE_TIMEOUT=.*/HPS_INFERENCE_TIMEOUT=480/' .env
bash prepare.sh

KEY_FILE="$ROOT/ocr.key"
if [ ! -e "$KEY_FILE" ]; then
  (umask 077 && openssl rand -hex 32 > "$KEY_FILE")
fi
test -s "$KEY_FILE"
chmod 400 "$KEY_FILE"
cat >> .env <<EOF

COMPOSE_FILE=compose.yaml:$KIT/compose.engenie.yaml
ENGENIE_GATEWAY_DIR=$KIT
ENGENIE_GATEWAY_UID=$(id -u)
ENGENIE_KEY_FILE=$KEY_FILE
ENGENIE_BATCH_PAGES=2
ENGENIE_PAGE_LIMIT=8
EOF
```

`prepare.sh` downloads the pipeline SDK and configures the vLLM connection. If you change the model or SDK version, prepare and rebuild the images again. Record the approved Git commit, image IDs and values in `.env` for repeatable rollouts. The [upstream Compose file](https://github.com/PaddlePaddle/PaddleOCR/blob/release/3.8/deploy/paddleocr_vl_docker/hps/compose.yaml) defines the three inference containers. The included override adds the adapter and removes direct host access to Paddle's API.

## 3. Start and check the stack

Run all Compose commands from `$HOME/engenie-paddle/upstream/deploy/paddleocr_vl_docker/hps`. The local `.env` loads both Compose files. An explicit `-f compose.yaml` alone would bypass the override.

```bash
docker compose config --services
docker compose config > "$ROOT/compose.resolved.yaml"
grep -A6 'ports:' "$ROOT/compose.resolved.yaml"
```

Expect four services. Before starting, verify that the only published port is `127.0.0.1:18081` for `engenie-paddle`. If port 8080 is published, check `COMPOSE_FILE` and the Compose version.

```bash
docker compose up -d --build
docker compose ps
docker compose logs --tail 80 paddleocr-vlm-server paddleocr-vl-pipeline paddleocr-vl-api engenie-paddle
```

The first start includes model downloads. Wait until the upstream services report healthy. The commands below keep the token out of the command arguments. Disable shell tracing and avoid printing headers.

```bash
set +x
KEY_FILE="$HOME/engenie-paddle/ocr.key"
ocr_get() {
  printf 'Authorization: Bearer %s\n' "$(cat "$KEY_FILE")" |
    curl --fail --silent --show-error --header @- "$1"
}
ocr_get http://127.0.0.1:18081/health/ready
ocr_get http://127.0.0.1:18081/v1/ocr/prompts
docker compose exec -T engenie-paddle python verify.py --pages 2 --batch 2
```

Expect `{"ready":true}`, the structured prompt and a successful synthetic page check. The test verifies the reference text, a real HTML table, valid coordinates and result order. A green health check alone cannot establish OCR quality.

## 4. Publish the adapter on the existing gateway

Example for an existing Nginx HTTPS virtual host. Replace the example hostname in client settings with your real hostname. Only the new location is needed. The [`proxy_pass` URI replacement](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_pass) strips `/paddle` while preserving `/v1/ocr/...`.

```nginx
location ^~ /paddle/v1/ {
    client_max_body_size 72m;
    proxy_pass http://127.0.0.1:18081/v1/;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_set_header Authorization $http_authorization;
    proxy_connect_timeout 5s;
    proxy_read_timeout 570s;
    proxy_send_timeout 570s;
    proxy_next_upstream off;
}
```

Restrict access to the intended networks. Keep the internal Paddle, Triton and vLLM ports private. Disable logging of bodies and authorization headers throughout the proxy chain. Apply your site's data retention controls to proxy temporary files. Validate the Nginx configuration before reloading it. For a containerized proxy, use a private shared network and its service DNS instead of host loopback.

```bash
sudo nginx -t && sudo nginx -s reload
read -r -p 'Enter your Paddle HTTPS hostname (no path): ' OCR_HOST
BASE="https://${OCR_HOST:?A hostname is required}/paddle/v1"
ocr_get "$BASE/ocr/prompts"
curl -sS -o /dev/null -w '%{http_code}\n' "$BASE/ocr/prompts"  # expect 401 without a key
docker compose exec -T engenie-paddle python verify.py --base "$BASE" --pages 2 --batch 2
```

The last command requires the container to resolve and trust the external HTTPS endpoint. If the gateway is accessible only from the EnGenie network, use the EnGenie **Test endpoint** action from that network. Install the correct CA certificate for a private PKI.

## 5. API contract

Paths below are relative to the service root, after the proxy removes `/paddle`. Require `Authorization: Bearer <token>` on discovery, inference and the local readiness endpoint. Use `Content-Type: application/json` for inference.

**`GET /v1/ocr/prompts`** returns the supported task and the maximum number of pages in one HTTP request. This is independent of the number of simultaneous requests.

```json
{"model":"PaddleOCR-VL-1.8","prompts":["document_structured"],"max_batch_pages":2}
```

**`POST /v1/ocr/batch`** accepts one or two PNGs in the default configuration. EnGenie supplies raw base64 without a data URL prefix. Each PNG is already in display orientation, at most 2400 pixels on its long side.

```json
{
  "items": [{"image_base64": "<base64 of one PNG>"}],
  "prompt_name": "document_structured",
  "max_tokens": 16384
}
```

**HTTP 200** returns one result per item, in input order. The `markdown` field is a JSON **string** containing an array of blocks. The adapter supplies zero-based indices within the request. EnGenie maps them back to the original document pages.

```json
{
  "prompt_name": "document_structured",
  "results": [
    {
      "index": 0,
      "status": "ok",
      "markdown": "[{\"category\":\"doc_title\",\"content\":\"Drive bracket\",\"bbox\":[30,20,800,90]},{\"category\":\"image\",\"content\":\"\",\"bbox\":[50,100,950,680]},{\"category\":\"table\",\"content\":\"<table><tr><td>Part</td><td>A-01</td></tr></table>\",\"bbox\":[50,700,950,920]}]"
    }
  ]
}
```

### How the adapter preserves citations

- Submit one PNG as `file` with `fileType=1` and `useLayoutDetection=true` to the internal [`POST /layout-parsing` API](https://www.paddleocr.ai/main/en/version3.x/pipeline_usage/PaddleOCR-VL.html). Disable orientation changes, unwarping, deformation correction, cross-page restructuring, visualizations and returned Markdown images.
- Read `result.layoutParsingResults[0].prunedResult.parsing_res_list` in reading order. Translate `block_label`, `block_content` and `block_bbox` into `category`, `content` and `bbox`. Preserve HTML tables. Keep figure regions so EnGenie can crop from the original.
- Normalize pixel coordinates to `[left, top, right, bottom]` using `x × 1000 / width` and `y × 1000 / height`, measured from the input PNG's upper left. For example, `[100,70,800,560]` on a 1000 × 700 PNG becomes `[100,100,800,800]`. Reject mismatched dimensions or invalid boxes. Check actual red-box alignment visually during acceptance.
- The EnGenie `max_tokens` field is a compatibility hint. This adapter keeps Paddle's configured generation limits. Paddle's `maxNewTokens` applies to individual recognition results, so a page-level value is not directly equivalent. Paddle may omit a reliable truncation flag. Check the final rows of long BOMs when tuning.
- For a blank page return `"markdown":"[]"`. An invalid input image gets an individual `"status":"error"` result. A gateway that can detect a cut-off result should set `"truncated":true` on that item. EnGenie retries a damaged page individually. Treat missing layout data, service outages and timeouts as request failures.

| Status | Operator action |
|---|---|
| 400 / 413 | Check prompt, batch limit, PNG format and every proxy's body-size limit. |
| 401 / 403 | Verify the Paddle token, proxy forwarding and network policy. |
| 404 / 405 | Check the prefix rewrite and the final `/v1/ocr/...` paths. |
| 429 | Reduce concurrency or batch size. Check other users of the GPU. |
| 502 / 503 / 504 | Check HPS readiness, model errors, coordinates, GPU memory and timeouts. |

## 6. Measure throughput and choose a limit

**Start with 4 client requests × 2 pages each, with at most 8 page calls to HPS.** The adapter limits simultaneous work independently of the HPS worker count. EnGenie first sends single pages, then adjusts batch sizes from observed latency. It can issue up to eight concurrent requests per process. The adapter accepts at most 16 simultaneous batch requests, including queued work, and returns 429 above that threshold.

Run the benchmark after warming the models. Use an isolated test window and stop if errors or memory pressure appear. The script sends synthetic pages only, fails on the first bad response and prints elapsed time, pages/second and median and p95 request times. It excludes one warm-up request per run.

```bash
docker compose exec -T engenie-paddle python verify.py --pages 16 --levels 1 2 4 8 --batch 1
docker compose exec -T engenie-paddle python verify.py --pages 16 --levels 2 4 8 --batch 2
```

Monitor `nvidia-smi -l 1` and `docker stats` in another terminal. Repeat promising settings at least three times and compare medians. Use a longer run for a reliable p95. Repeat from the client network and with authorized representative drawings, scanned manuals and dense bills of materials in a test KB. Record **end-to-end time** separately from OCR-only throughput. Compare the same files, resolution and network path with Ovis.

| Control | Start | When to change |
|---|---:|---|
| EnGenie concurrent OCR requests | 4 | Sweep 1, 2, 4, 8. Keep the lowest value within 5% of the best error-free throughput. |
| `ENGENIE_BATCH_PAGES` | 2 | Use 1 for large drawings or very uneven page times. This adapter supports 1 or 2. |
| `ENGENIE_PAGE_LIMIT` | 8 | Try 4 on a small GPU. Try 12 or 16 only if the GPU has headroom, requests queue and latency stays acceptable. |
| `HPS_MAX_CONCURRENT_INFERENCE_REQUESTS` | 8 | HPS applies this inside its gateway workers. Check GPU capacity before raising it. |
| `HPS_UVICORN_WORKERS` | 2 | Try 4 if CPU request handling is limiting throughput. |
| Triton model instances | 1 | Keep dynamic batching enabled. Additional instances consume GPU memory. Test one adjustment at a time. |

After editing the HPS `.env`, run `docker compose up -d --build`, verify readiness and repeat the test. For deeper tuning, see [HPS performance guidance](https://github.com/PaddlePaddle/PaddleOCR/blob/release/3.8/deploy/paddleocr_vl_docker/hps/README_en.md#performance-tuning). The inner vLLM batch size, the EnGenie page count and the number of HTTP requests control different stages.

**Reference only.** The existing Ovis gateway completed one eight-page synthetic run in 9.56 seconds with four requests and 6.84 seconds with eight, excluding discovery. Those measurements are for Ovis on a particular service. Establish Paddle's own baseline on the target hardware.

## 7. Acceptance and rollback

- Confirm the model name and revision from HPS startup logs. The adapter's discovery response labels the configured service and cannot independently verify which weights are loaded.
- Check that discovery finishes within EnGenie's 30-second read timeout and the warm test batch within 45 seconds. Normal ingestion has a 600-second read timeout. This setup budgets 480 seconds for HPS, 540 seconds for the adapter's batch work and 570 seconds for the proxy read.
- In **Site settings → OCR → Create new preset**, choose **PaddleOCR-VL-1.8**, enter the public base ending in `/paddle/v1` and the dedicated key. Click **Test endpoint** and **Save only**. The remote API policy must allow the host.
- Activate first in staging or a controlled test window. Inspect the drawing number, revision, first and last BOM rows, units, figure crops and several red boxes on different pages. Require the expected page count and order, no missing content and no unhandled timeouts or throttling. Retain the best measured settings that pass these checks.
- Send the service owner the base URL, measured concurrency, batch size, hardware and benchmark results. Transfer the token separately. Keep the Ovis preset and service available.
- To roll back, select the prior Ovis preset for subsequent requests. Let active jobs drain. If necessary, remove the new proxy location and stop only the dedicated Paddle stack from its own HPS directory with `docker compose stop`. Existing indexed documents remain intact.

### Offline checks for the adapter

On Python 3.13, create an isolated environment in the extracted kit directory and run the fixture tests. These use a simulated upstream service, so they exercise the HTTP contract without measuring any GPU performance.

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python test_gateway.py -v
```
