# Configure an OvisOCR3 API

EnGenie also supports [hosted PaddleOCR-VL-1.8 batches](paddleocr-batch.md).
Keep OvisOCR3 active while testing and saving a separate Paddle preset.
The OvisOCR3 task API, hosted batches and OpenAI-compatible API remain available.

## Parallel PDF processing

After upgrading, run `.venv/bin/python manage.py migrate` to add the per-preset
setting. In Site settings, edit the OCR preset and choose **Concurrent OCR
requests** (1–8). New and legacy presets default to 4. Use 1 for a strictly
sequential gateway. Compare the same representative PDF at 2, 4 and 8 and
check page references as well as elapsed time. A higher setting helps when
the gateway can process requests in parallel.

The setting limits simultaneous inference requests to one endpoint in a
process. The process also caps total inference requests at 8. One ingestion
worker owns the document queue. Each PDF holds up to 16 pages in active
requests. Rendering, reading form data and assembling citations stay local.
Replies can arrive in any order. Text and evidence are saved in PDF order.

OvisOCR3 sends one page per structured request. Concurrent requests can
overlap. Native Markdown batches keep their existing eight-page size.
For hosted services the client measures individual pages, then adjusts
eligible batches to fit the server limit and time budget. When a parallel
request gets HTTP 429 without a retry delay and others succeed, the client
drains the accepted work and retries rejected requests once in sequence.
Persistent overload and outages use the existing document retry queue.

## 国内下载模型

在项目根目录运行 `.venv/bin/python download_ovisocr.py`，macOS 也可双击
`download_ovisocr.command`。脚本通过 uv 和清华源在独立的 `.venv-ovisocr`
中安装魔搭下载器，再从官方魔搭仓库 `ATH-MaaS/OvisOCR3` 下载模型到
`.runtime/ovisocr3/model`，最后核对权重 SHA256。权重约 1.7 GB，另有分词器
和下载器依赖；不安装 PyTorch、推理框架或启动服务。

库镜像可用 `--mirror aliyun` 切换，模型始终从魔搭下载。
中断后重新执行相同命令可复用下载；`--model-dir /其他磁盘/OvisOCR3`
可指定保存位置，`--dry-run` 只预览命令。需要本机已有 uv 和 Python 3.13。

## 本地启动 API 服务

首次运行（安装推理库并启动，使用独立的 `.venv-ovisocr`）：

```sh
.venv/bin/python start_ovisocr.py --install
```

后续可双击 macOS 的 `start_ovisocr.command`，或运行
`.venv/bin/python start_ovisocr.py`。关闭服务终端或按 Ctrl+C 停止。
默认监听 `127.0.0.1:8889`；模型只从本地读取，启动不会下载权重。
`--device auto` 优先使用 CUDA，其次 MPS，否则 CPU；可指定
`--device cpu`。默认图片处理范围为 448²–2880² 像素，与官方示例一致。
`--max-pixels 2359296` 可降低内存占用，但可能影响小字识别。

在应用的「站点配置 → OvisOCR3」填写：

| 字段 | 本机值 |
|---|---|
| API Base | `http://127.0.0.1:8889/v1` |
| API Key | 默认留空 |
| 模型 | `ATH-MaaS/OvisOCR3` |

保存并测试，然后上传一份 PDF 验证识别和引用定位。应用的默认地址已使用本机
8889 端口；已有数据库里保存的地址仍需在配置页更新。
Docker 内的应用使用 `http://host.docker.internal:8889/v1`，并让模型服务以
`--host 0.0.0.0` 监听。需要鉴权时，在启动服务的环境中设置
`OVISOCR_SERVICE_API_KEY`，并在应用 API Key 中填写相同值。

服务同时提供以下接口：

- `GET /health`：模型和实际计算设备。
- `GET /tasks`：模型自带的 18 个任务。
- `POST /ocr`：`{"images":[{"b64":"<base64>"}],"task":"document_structured"}`。
  响应包含 `text`、`finish_reason`、`usage` 和 `elapsed_seconds`。
  `finish_reason=length` 表示输出截断，应增加 `max_tokens` 后重试。
- `GET /v1/models` 和 `POST /v1/chat/completions`：供本应用使用的 OpenAI
  兼容接口，支持一条 user 消息、1–2 张 base64 图片及文字指令、非流式贪心生成。
  传入的远程图片 URL 不会被访问。
- `GET /docs`：交互式 API 说明。

带参数任务使用 `params` 传参，参数名与模型 prompt 中的占位符一致，例如
`kie_fields` 使用 `{"keys_json":["invoice_number","total"]}`；
`region_ocr` 使用 `{"target_region":[0,0,999,999]}`。
`crosspage_table` 要求两张连续页图片及 `params.page_markdowns` 中对应的两页文本。
请求串行执行，避免多份 PDF 同时推理占满模型内存。服务脚本和推理依赖与应用分别管理。

本机 Apple M4 / 16 GB 已通过 MPS 实测：测试图片正确返回 `TEST 123`、
`Part A-01`、`Torque: 25 Nm`；同内容单页 PDF 通过应用 OCR 客户端返回
Markdown、页码及定位框。对应结果保存在本机 `output/ovisocr_smoke/`。

## 应用链路验证

可以从应用虚拟环境运行完整的隔离验证：

```sh
.venv/bin/python scripts/verify_ovisocr_ingestion.py --pdf /path/to/sample.pdf
```

脚本在临时数据库中通过应用接口保存 OCR 预设、测试连接、上传 PDF，再经
入库队列调用真实 OCR 服务，检查 Chroma、关键词索引、正文页码锚点、原始 PDF
页以及引用证据接口。向量生成使用确定性的测试替身；数据库、索引和媒体全部隔离，
不会把测试向量混入业务库。结果写入 `output/ovisocr_smoke/application_result.json`。
业务入库仍使用配置页中的实际向量服务，问答使用实际回答模型。

## 接入独立服务

For a native OvisOCR3 service, set API Base to its root address, for example
`http://192.168.1.10:8889`. The connection test reads `GET /tasks`. When the
service advertises `document_markdown`, EnGenie submits up to eight PNG pages
at a time to `POST /ocr_batch`.

```json
{"pages": [{"b64": "<page 1>"}, {"b64": "<page 2>"}], "task": "document_markdown", "batch_size": 8}
```

The response's `texts` array must contain one Markdown string per page in the
same order. EnGenie checks the page count before indexing and uses the PDF text
layer to locate passages. Image references with coordinates retain their crop
and bounding box. When a reader clicks a passage or table that still lacks a
box, the viewer can request `document_structured` for that page. It caches the
matched positions for future clicks. A legacy service advertising `document_structured`
can process each page through `/ocr` if the batch route is unavailable (404/405).

平台托管的 OvisOCR3（MinerU-compatible，`/v1/models` 里显示为 `OvisOCR3`）直接填它的
`/v1` 地址。应用先读 `GET {API Base}/ocr/prompts` 认出这类服务，再把页面按它公布的
`max_batch_pages`（目前 5 页一批）发到 `POST {API Base}/ocr/batch`。结构化识别每次请求一页，可并发发送。托管服务只提供 Markdown 时，先用单页请求测速，再按 240 秒的预算估算每批页数，
免得整批顶到 600 秒的读取超时。它没有
`chat/completions`，只凭模型列表判断会把它当成 OpenAI 兼容服务，上传后每份 PDF 都在
第 1 页报 HTTP 404；连接测试现在会写明识别到的接口，遇到只应答模型列表的服务报
「待确认」而不是通过。

For an OpenAI-compatible service, use the `/v1` base address and configure its
served model ID as below.

In **站点配置 → OvisOCR3 → 编辑**, enter:

| Field | Example |
|---|---|
| API Base | `http://gpu-server:8888/v1` |
| API Key | Your service's bearer key, or blank if it requires none |
| 模型 | `ATH-MaaS/OvisOCR3`, or the model ID advertised by your service |

Save, then click **测试**. The test calls `GET {API Base}/models` and checks that
the configured model ID is available. Use the model's served alias if it differs
from the Hugging Face repository name. A successful connection test verifies
connectivity and the model name; upload a known PDF to validate parsing quality.

The same values can be supplied through `.env`:

```dotenv
OVISOCR_API_BASE=http://gpu-server:8888/v1
OVISOCR_API_KEY=
OVISOCR_MODEL=ATH-MaaS/OvisOCR3
```

Saved settings override these defaults. For a LAN/remote service, enable the
existing **允许全部远程／局域网 API** setting. The address must be reachable from
the application process/container; `localhost` inside Docker refers to the app
container itself.

## OpenAI-compatible API contract

The service must support `POST {API Base}/chat/completions` with a model ID,
image data URLs, text instructions, and non-streaming responses. The adapter uses
the OvisOCR3 structured-document prompt and the model card's vLLM options
(`chat_template_kwargs.enable_thinking=false` and image processor settings).
Responses use `choices[0].message.content` for the JSON array and
`choices[0].finish_reason=stop` when a page is complete.

EnGenie renders each PDF page using its existing thread-safe PDFium wrapper and
sends that page image to the configured API. It converts the returned regions to
Markdown, HTML tables, formulas, content-hashed figure crops, and zero-based page
numbers with 0–1000 bounding boxes. The original PDF page orientation and crop
geometry are retained for citation highlights. Footnotes are preserved.

The existing ingestion queue reports per-page progress. A page the service
cannot finish (token-truncated, failed, malformed JSON, invalid boxes) is retried
on its own — a truncated page at half resolution, which often lets the model
finish within the per-page output limit. If it is still unusable, the page is
marked in the document text ("本页 OCR 未完成") and in the document's stage text
with its page number, and the other pages are indexed normally. A document is
failed only when the service itself is unusable (connection, HTTP status, a
reply that does not account for every page) or when none of its pages could be
parsed. Adjacent-page table reconstruction is
not automatically requested. Each page's table structure is retained.

## Upgrade

Update application dependencies and run `python manage.py migrate`. The
migration keeps the saved parser address, key, and named presets, and adds a
model-name field. Set the saved address to the OvisOCR3 task API root or the
OpenAI-compatible API base and its served model ID. Existing indexed documents
and citation metadata remain available; reprocess a document explicitly to use
OvisOCR3 for it. MinerU and its inference dependencies are no longer required by
the app.

## License

The bundled structured prompt is unchanged from
`ATH-MaaS/OvisOCR3@5b252386ba615bd464a5a26597560eaba87dae5c`, whose published code,
weights, and prompts use Apache License 2.0. Retain the accompanying
[upstream license](licenses/OvisOCR3-APACHE-2.0.txt) when redistributing that prompt.
See the [model card](https://huggingface.co/ATH-MaaS/OvisOCR3) for the independently
managed inference runtime and model files.
