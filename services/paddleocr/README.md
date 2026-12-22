# PaddleOCR-VL-1.8 for EnGenie on Windows and WSL2

Run two **native Linux processes in WSL2**. No container runtime is required. Leave the OvisOCR3 service and preset in place until the new preset passes acceptance.

| Stage | First configuration to benchmark | Local endpoint |
|---|---|---|
| Text and table recognition with vLLM | RTX PRO 5000, 48 GB | `127.0.0.1:8118` |
| PaddleOCR-VL layout detection and EnGenie adapter | RTX 5070, 12 GB | `127.0.0.1:18081` |
| HTTPS reverse proxy on Windows | Existing gateway or equivalent | `https://ocr.example.com/paddle/v1` |

EnGenie renders pages and keeps the original page numbers. The adapter collects concurrent PNGs into small batches. The [PaddleOCR-VL Python pipeline](https://www.paddleocr.ai/main/en/version3.x/pipeline_usage/PaddleOCR-VL.html) detects regions and sends recognition work to vLLM, then returns ordered blocks. This gives the client tables, figure locations and bounding boxes for citations. Only the adapter speaks EnGenie's batch protocol.

This deployment uses Paddle's queue pipeline and vLLM batching. Paddle's [packaged HPS service](https://github.com/PaddlePaddle/PaddleOCR/blob/release/3.8/deploy/paddleocr_vl_docker/hps/README_en.md) uses Triton and has a different serving architecture. Measure throughput on this host before choosing a configuration.

## 1. Check the Windows host

Update the NVIDIA **Windows** driver to a version that supports both cards, WSL CUDA and the CUDA 12.9 runtime or later. Both cards are [Blackwell SM 12.0](https://developer.nvidia.com/cuda/gpus). Use WDDM. Follow [NVIDIA's WSL guidance](https://docs.nvidia.com/cuda/wsl-user-guide/index.html) and keep Linux display drivers out of WSL. The Python environments supply the runtime libraries.

In PowerShell, check the driver, the GPU memory already in use, and which distro runs WSL version 2.

```powershell
nvidia-smi
wsl.exe --update
wsl.exe --list --verbose
```

The commands below target x86-64 Ubuntu 24.04 on WSL2 with Python 3.12. Use your existing compatible distro. If needed, install a separate one using `wsl.exe --install -d Ubuntu-24.04`. Open that distro as a regular Linux user.

## 2. Install the two environments

Keep the kit, virtual environments and model cache in the Linux home directory. Save the ZIP to your Windows Downloads folder, or copy the repository's `services/paddleocr` directory to `~/engenie-paddle`. Use a fresh directory. Allow space and network access for Python wheels, model downloads and compilation caches.

```bash
nvidia-smi || /usr/lib/wsl/lib/nvidia-smi
sudo apt-get update
sudo apt-get install -y python3.12-venv python3.12-dev build-essential libgl1 libglib2.0-0t64 libgomp1 curl openssl unzip
mkdir -p ~/engenie-paddle
cd ~/engenie-paddle
# Skip the next two lines if you copied the service directory.
read -r -p 'Windows user folder name: ' WIN_USER
unzip "/mnt/c/Users/$WIN_USER/Downloads/EnGenie-PaddleOCR-VL-1.8-WSL2.zip"
bash install.sh
```

If the GPU check fails, fix [WSL GPU support](https://learn.microsoft.com/en-us/windows/wsl/tutorials/gpu-compute) before continuing. `install.sh` installs PaddleOCR 3.8.0 in two isolated Python environments. It uses Paddle's vLLM installation command with the [PyTorch CUDA 12.9 index](https://download.pytorch.org/whl/cu129/) in `.venv-vlm` and the [PaddlePaddle GPU 3.3.1 CUDA 12.9 wheel](https://www.paddlepaddle.org.cn/packages/stable/cu129/paddlepaddle-gpu/) plus the document parser in `.venv-api`. It checks dependencies, tests the adapter with fixtures and creates `~/.config/engenie/paddle.key` if missing. Transfer the token through a secret manager. Keep it out of source control, shell history and logs.

## 3. Select the GPUs and start both processes

Run `bash run.sh list` from `~/engenie-paddle` to see the CUDA indices in PCI bus order. Check the names every time hardware changes. **These examples assume index 0 is the 48 GB card and index 1 is the 12 GB card.** Substitute the indices the script prints. Each process sees only its selected card as local device 0. Check each launcher's printed device name.

In the first WSL terminal, start the recognition model and leave it running.

```bash
cd ~/engenie-paddle
bash run.sh vlm 0
```

In a second WSL terminal, wait for the model to load, then start the layout pipeline and HTTP adapter. Initial downloads and compilation can take several minutes.

```bash
cd ~/engenie-paddle
until curl --noproxy '*' -fsS --max-time 5 http://127.0.0.1:8118/health >/dev/null; do sleep 5; done
bash run.sh api 1
```

If either card is occupied, check available VRAM before launching. To reserve the 5070 for Ovis, run both commands with the PRO 5000's index. If Ovis needs the PRO 5000, test both Paddle processes on a free 5070 with `max-num-seqs: 8` in `vllm.yaml` and `VL_CONCURRENCY=4 PIPELINE_PAGES=2 PAGE_LIMIT=4 bash run.sh api 1`. Treat the 12 GB configuration as a capacity test. If memory is insufficient, wait for space on the larger GPU.

For automated startup after testing, use two Windows Task Scheduler tasks under the Windows account that owns this WSL distro. Run the same commands in the foreground using `wsl.exe` as the program and `-d Ubuntu-24.04 -- bash -lc "cd ~/engenie-paddle && exec bash run.sh vlm 0"` as arguments. For the second task replace `vlm 0` with `api 1`. Use the real distro name, remove the task time limit and configure retries on failure. The API launcher checks vLLM health before starting. Verify both services after a Windows restart.

## 4. Verify locally and publish through HTTPS

After the adapter starts, run a real recognition check from a third WSL terminal.

```bash
cd ~/engenie-paddle
bash run.sh verify --pages 2 --batch 2
```

Check the expected reference number for each page, HTML table output and valid coordinates. Discovery alone cannot prove that the model works. From Windows PowerShell, check that the host can reach WSL and that the adapter rejects an unauthenticated request.

```powershell
curl.exe -s -o NUL -w "%{http_code}" http://127.0.0.1:18081/v1/ocr/prompts
```

Expect **401**. If the connection fails, check [Windows to WSL localhost forwarding](https://learn.microsoft.com/en-us/windows/wsl/networking), firewall policy and port conflicts. Keep both Linux services on loopback. Use a trusted host because local processes can access the vLLM port.

Add a path to the Windows HTTPS reverse proxy. The following example assumes Nginx runs on this Windows machine. For another proxy, apply the equivalent prefix rewrite, bearer forwarding, request size and time limits. Only expose the authenticated EnGenie route to the intended network.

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

Validate the proxy configuration before reloading it. Disable logging of authorization headers and request bodies. Protect temporary files. Use the real hostname below and verify the HTTPS certificate from the client network.

```bash
cd ~/engenie-paddle
bash run.sh verify --base https://ocr.example.com/paddle/v1 --pages 2 --batch 2
```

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

- Supply the original PNG pixels to the SDK as BGR arrays. Keep layout detection on and disable orientation changes, unwarping and deformation correction. Read each result's `json["res"]["parsing_res_list"]` in reading order. Map the block labels, text and boxes to EnGenie regions, preserving HTML tables and figure locations.
- Normalize pixel coordinates to `[left, top, right, bottom]` using `x × 1000 / width` and `y × 1000 / height`, measured from the input PNG's upper left. For example, `[100,70,800,560]` on a 1000 × 700 PNG becomes `[100,100,800,800]`. Reject mismatched dimensions or invalid boxes. Check actual red-box alignment visually during acceptance.
- The EnGenie `max_tokens` field is a compatibility hint. This adapter keeps Paddle's configured generation limits. Paddle's `maxNewTokens` applies to individual recognition results, so a page-level value is not directly equivalent. Paddle may omit a reliable truncation flag. Check the final rows of long BOMs when tuning.
- For a blank page return `"markdown":"[]"`. An invalid input image gets an individual `"status":"error"` result. A gateway that can detect a cut-off result should set `"truncated":true` on that item. EnGenie retries a damaged page individually. Treat missing layout data, service outages and timeouts as request failures.

| Status | Operator action |
|---|---|
| 400 / 413 | Check prompt, batch limit, PNG format and every proxy's body-size limit. |
| 401 / 403 | Verify the Paddle token, proxy forwarding and network policy. |
| 404 / 405 | Check the prefix rewrite and the final `/v1/ocr/...` paths. |
| 429 | Reduce concurrency or batch size. Check other users of the GPU. |
| 502 / 503 / 504 | Check vLLM health and pipeline readiness, model errors, coordinates, GPU memory and timeouts. |

## 6. Benchmark before switching

Use the same test set and keep the first warm-up request out of the timings. The included test creates synthetic reference sheets and checks ordering, coordinates and HTML tables. It reads no KB files. Watch GPU use and free memory in Windows with `nvidia-smi -l 1` during the run.

```bash
cd ~/engenie-paddle
bash run.sh verify --pages 32 --batch 1 --levels 1 2 4 8
bash run.sh verify --pages 32 --batch 2 --levels 1 2 4 8
```

Record pages per second and median and p95 request time. Compare split GPUs against both processes on the 48 GB card, allowing for existing GPU traffic. Run each candidate three times and choose the lowest concurrency within 5% of the best error-free throughput. For tail latency use a longer run, such as `--pages 200`. Keep the fastest configuration that also passes the drawing checks below.

| Control | Initial value | Purpose |
|---|---:|---|
| EnGenie concurrent OCR requests | 4 | Try 1, 2, 4 and 8 per process. |
| `MAX_BATCH_PAGES` | 2 | Advertised HTTP batch limit. Try 1 for unusually large or uneven pages. |
| `PAGE_LIMIT` | 8 | Active pages including those waiting on the pipeline. The gateway also caps accepted requests at 16. |
| `PIPELINE_PAGES` | 4 | Maximum pages per SDK call, collected across requests. Try 2, 4 and 8. |
| `COLLECT_MS` | 10 | Maximum time spent gathering a batch once the worker is free. Try 0 for interactive traffic. |
| `VL_CONCURRENCY` | 16 | SDK recognition concurrency. Try 8, 16 and 32 while monitoring GPU use. |
| `gpu-memory-utilization` | 0.55 | vLLM memory target as a fraction of total selected GPU memory. Leave room for Windows and other models. |
| `max-num-seqs` | 32 | vLLM scheduler limit for active sequences. Lower if memory is tight. |

Change one control at a time. For example, restart the adapter using `PIPELINE_PAGES=8 bash run.sh api 1`. Edit `vllm.yaml` and restart recognition for the last two settings. Let current requests finish before restarting. Increasing memory alone may have little effect if layout, CPU or the network limits throughput.

## 7. Acceptance and rollback

1. Verify the installed model and GPU names in both startup logs. All adapter routes require authentication, including `GET /health/ready`. Readiness checks the local vLLM service after the SDK has loaded. Use the synthetic inference check for complete validation.
2. In **Site settings → OCR → Create new preset**, choose **PaddleOCR-VL-1.8**, enter `https://ocr.example.com/paddle/v1` with the actual hostname and the new key. Start at 4 concurrent requests. Use **Test endpoint** and **Save only**. Keep the prior Ovis preset and its URL available.
3. During a test window, compare authorized multipage drawings, scanned manuals and dense BOMs with Ovis. Use the same documents, page resolution and network path. Verify page count, drawing numbers, revisions, first and last BOM rows, figure crops and red-box positions on the original. Record full ingestion time separately from OCR throughput.
4. Switch the active preset only after acceptance. To roll back, reselect Ovis, let active jobs drain and stop the two Paddle processes with Ctrl+C. Disable their scheduled tasks if configured. Existing indexed content is unchanged by switching the preset.
