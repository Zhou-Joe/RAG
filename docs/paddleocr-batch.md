# PaddleOCR-VL-1.8 hosted batch API

Use the [native WSL2 deployment kit](../services/paddleocr/README.md) for Windows
and NVIDIA GPUs. The [Triton HPS deployment guide](../services/paddleocr/README-HPS.md)
covers the container stack. Both serve the same API and include a throughput benchmark.

EnGenie uses the same hosted batch format for PaddleOCR-VL-1.8 and OvisOCR3.
Route the Paddle endpoint to the Paddle deployment on the server. The request has
no `model` parameter. If both engines run at once, give them separate base URLs,
for example `https://gateway.example/paddle/v1` and `https://gateway.example/ocr/v1`.
Keep the existing Ovis service and its URL available during rollout.

## Contract for the gateway

Send JSON over HTTP(S). EnGenie adds `Authorization: Bearer <key>` when a key is
configured. A path prefix before `/v1` is preserved. Use the same authentication
policy for discovery and inference.

### POST /v1/ocr/batch

The client renders each PDF page in its displayed orientation. Each item contains
a base64-encoded PNG without a data URL prefix. Accept batches of one page, even
if the server can handle more.

```json
{
  "items": [{"image_base64": "<base64 PNG>"}],
  "prompt_name": "document_structured",
  "max_tokens": 16384
}
```

Return HTTP 200 and one result per input, in the original order. An optional
`index` must be zero-based within that request. For
`document_structured`, the `markdown` field is a **JSON-encoded string** containing
an array of regions in reading order. For example, the following is a complete
one-page response.

```json
{
  "results": [
    {
      "index": 0,
      "status": "ok",
      "truncated": false,
      "markdown": "[{\"category\":\"doc_title\",\"content\":\"Drive bracket\",\"bbox\":[30,20,800,90]},{\"category\":\"image\",\"content\":\"\",\"bbox\":[50,100,950,680]},{\"category\":\"table\",\"content\":\"<table><tr><td>Part</td><td>A-01</td></tr></table>\",\"bbox\":[50,700,950,920]}]"
    }
  ]
}
```

- Map Paddle's block labels and text to `category` and `content`. Common categories
  are `text`, `doc_title`, `paragraph_title`, `table`, `image`, `chart`,
  `figure_title`, `display_formula`, `header` and `footer`. Use `text` for
  unclassified text. Use an HTML table for table content.
- Each `bbox` is `[left, top, right, bottom]` in **0–1000** units relative to
  the top-left of the supplied PNG. For pixel boxes, multiply x by
  `1000 / width` and y by `1000 / height`. Undo any rotation, padding or resizing
  done by the server first. Boxes must have positive width and height.
  EnGenie crops figures from the original and uses these boxes for citations.
- For a blank page return `"markdown":"[]"`. For an unfinished page set
  `"truncated":true`. For a failed page use `"status":"error"` with a short
  `error` string. EnGenie retries the affected page individually.
- Use HTTP 401/403 for denied requests, 429 for throttling and 5xx for outages.

### GET /v1/ocr/prompts

Recommended for discovery. List only the supported tasks. EnGenie allows a
30-second read timeout for discovery, including the fallback model list.
The Paddle test batch has a 45-second read timeout and normal ingestion allows
600 seconds per batch.

```json
{
  "prompts": ["document_structured", "document_markdown"],
  "max_batch_pages": 5
}
```

EnGenie prefers `document_structured` for figures, tables and precise citations.
For a Markdown-only service advertise just `document_markdown` and return plain
Markdown in each `markdown` field. Without region boxes, exact highlights and
figure extraction are limited.

The client starts with concurrent single-page requests and uses their response
times to size later batches for either task. Each batch respects the advertised
maximum and the client's eight-page cap. Allow independent requests to overlap
on the gateway. The per-preset **Concurrent OCR requests** setting defaults
to 4 and supports 1–8. A setting of 1 still allows multiple pages per batch.
See [parallel PDF processing](ovisocr3.md#parallel-pdf-processing) for limits
and retry behavior.

If discovery returns 404 or 405, the Paddle preset checks `GET /v1/models`
to catch an Ovis-only deployment. Advertise `PaddleOCR-VL-1.8` in `data[].id` if
this endpoint is available. If both GET routes return 404 or 405, the client
uses one-page `document_structured` requests. A successful batch proves that
the contract works. The gateway operator controls which model runs.

## Configure and verify in EnGenie

1. In Site settings, open the OCR preset menu and choose **Create new preset**.
   Select **PaddleOCR-VL-1.8**, enter the Paddle gateway URL ending in `/v1`
   and supply its key if required. A full `/v1/ocr/batch` URL also works.
   Remote and LAN addresses follow the site's existing remote API setting.
2. Click **Test endpoint**. EnGenie sends a generated test image, validates the
   response and reports the task used. No KB pages are sent during the test.
3. Give the preset a new name and choose **Save only** to keep Ovis active.
   To switch later, select the saved preset. To switch back, select the Ovis preset.
   If the current Ovis settings are custom, save them as a named preset first.
4. Check a sample drawing before a large import. Verify its page number, table,
   figure crop and highlighted location. A preset switch affects subsequent OCR
   requests. It leaves previously indexed documents intact.

For environment-only deployments the existing `OVISOCR_API_BASE`,
`OVISOCR_API_KEY` and `OVISOCR_MODEL` variables remain supported. Set the model
to `PaddleOCR-VL-1.8` and supply the matching URL and key as a set. Site settings
take precedence. Personal OCR settings also accept this model name.
