"""Send synthetic marked pages to the EnGenie endpoint. No customer files are read."""
import argparse
import asyncio
import base64
import io
import json
import math
import os
import statistics
import time
from pathlib import Path

import aiohttp
from PIL import Image, ImageDraw

from gateway import LABELS, TASK


def sample(i):
    with Image.new("RGB", (1000, 700), "white") as image:
        draw = ImageDraw.Draw(image)
        draw.text((60, 40), f"TEST SHEET   REF {710001+i}", fill="black", font_size=52)
        for row, values in enumerate([("Part", "Quantity"), ("Bolt", str(i + 4)), ("Nut", str(i + 8))]):
            for col, value in enumerate(values):
                x, y = 60 + col * 425, 175 + row * 130
                draw.rectangle((x, y, x + 425, y + 130), outline="black", width=3)
                draw.text((x + 20, y + 30), value, fill="black", font_size=46)
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        return {"image_base64": base64.b64encode(buf.getvalue()).decode()}


def check(row, index, page):
    if row.get("index", index) != index or row.get("status") != "ok" or row.get("truncated"):
        raise ValueError(f"Missing, reordered or truncated result on test page {page+1}")
    blocks = json.loads(row["markdown"])
    if not isinstance(blocks, list) or not blocks:
        raise ValueError("Expected a nonempty list of regions")
    for b in blocks:
        if b["category"] not in LABELS or not isinstance(b["content"], str):
            raise ValueError("Invalid category or content")
        x0, y0, x1, y1 = b["bbox"]
        if not (0 <= x0 < x1 <= 1000 and 0 <= y0 < y1 <= 1000):
            raise ValueError("Invalid bounding box")
    if not any(str(710001 + page) in b["content"] for b in blocks):
        raise ValueError(f"Incorrect reference on test page {page+1}. Inspect OCR and page order.")
    if not any(b["category"] == "table" and "<table" in b["content"].lower() for b in blocks):
        raise ValueError(f"Test page {page+1} has no HTML table. Check layout and table parsing.")


async def verify(args):
    key = args.key_file.read_text().strip()
    url = args.base.rstrip("/")
    headers = {"Authorization": "Bearer " + key}
    timeout = aiohttp.ClientTimeout(total=600, sock_connect=8)
    async with aiohttp.ClientSession(headers=headers, timeout=timeout) as client:
        async with client.get(url + "/ocr/prompts", allow_redirects=False) as r:
            if r.status != 200:
                raise RuntimeError(f"Discovery HTTP {r.status}")
            config = await r.json()
        if TASK not in config["prompts"] or args.batch > config["max_batch_pages"]:
            raise ValueError("This gateway does not advertise the requested task or batch size")
        print("Discovery OK", config)
        inputs = [sample(i) for i in range(args.pages)]

        async def send(first, count):
            payload = {"items": inputs[first:first+count], "prompt_name": TASK, "max_tokens": 16384}
            start = time.perf_counter()
            async with client.post(url + "/ocr/batch", json=payload, allow_redirects=False) as r:
                if r.status != 200:
                    raise RuntimeError(f"Batch HTTP {r.status} at test page {first+1}")
                result = await r.json()
            if result.get("prompt_name", TASK) != TASK or len(result["results"]) != count:
                raise ValueError("Task or page count mismatch")
            for offset, row in enumerate(result["results"]):
                check(row, offset, first + offset)
            return time.perf_counter() - start

        warm = await send(0, 1)
        print(f"Single-page warm-up {warm:.2f}s. Reference, coordinates and HTML table OK.")
        if warm > 45:
            print("Warning: time exceeds the EnGenie 45s site connection test.")
        for level in args.levels:
            slots = asyncio.Semaphore(level)

            async def measured(first):
                async with slots:
                    return await send(first, min(args.batch, args.pages - first))

            start = time.perf_counter()
            durations = sorted(await asyncio.gather(*(measured(i) for i in range(0, args.pages, args.batch))))
            elapsed = time.perf_counter() - start
            print(f"clients={level} pages={args.pages} batch={args.batch} total={elapsed:.2f}s "
                  f"pages/s={args.pages/elapsed:.2f} request_p50={statistics.median(durations):.2f}s "
                  f"request_p95={durations[math.ceil(0.95*len(durations))-1]:.2f}s")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://127.0.0.1:8081/v1")
    parser.add_argument("--key-file", type=Path, default=Path(os.getenv("KEY_FILE", "/run/secrets/ocr_key")))
    parser.add_argument("--levels", type=int, nargs="+", choices=range(1, 9), default=[1])
    parser.add_argument("--batch", type=int, choices=[1, 2], default=1)
    parser.add_argument("--pages", type=int, default=2)
    args = parser.parse_args()
    if not 1 <= args.pages <= 200:
        parser.error("--pages must be 1 through 200")
    asyncio.run(verify(args))
