"""Run the native PaddleOCR-VL pipeline and EnGenie API in one WSL process."""
import asyncio
import io
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

import numpy as np
from aiohttp import web
from PIL import Image

from gateway import create_app

VLM = "http://127.0.0.1:8118"
LOG = logging.getLogger("paddle.native")


class NativeBatcher:
    """One model owner. Combine pages from different HTTP requests before prediction."""

    def __init__(self, factory, pages=4, wait_ms=10):
        if not 1 <= pages <= 8 or not 0 <= wait_ms <= 100:
            raise ValueError("Use 1–8 pages and a 0–100 ms collection window")
        self.factory = factory
        self.pages = pages
        self.wait = wait_ms / 1000
        self.queue = asyncio.Queue(maxsize=16)

    async def __aenter__(self):
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="paddle")
        try:
            self.pipeline = await asyncio.get_running_loop().run_in_executor(self.pool, self.factory)
        except BaseException:
            self.pool.shutdown(wait=False, cancel_futures=True)
            raise
        self.worker = asyncio.create_task(self._run())
        return self

    async def __aexit__(self, *exc):
        self.worker.cancel()
        await asyncio.gather(self.worker, return_exceptions=True)
        while not self.queue.empty():
            self.queue.get_nowait()[1].cancel()
        try:
            close = getattr(self.pipeline, "close", None)
            if close:
                await asyncio.get_running_loop().run_in_executor(self.pool, close)
        finally:
            await asyncio.to_thread(self.pool.shutdown)

    async def submit(self, png):
        reply = asyncio.get_running_loop().create_future()
        if self.worker.done():
            raise web.HTTPServiceUnavailable(text="OCR worker unavailable")
        if self.queue.full():
            raise web.HTTPTooManyRequests()
        self.queue.put_nowait((png, reply))
        return await reply

    def _predict(self, batch):
        images, indices = [], []
        pages = [None] * len(batch)
        for i, (png, _) in enumerate(batch):
            try:
                with Image.open(io.BytesIO(png), formats=["PNG"]) as im:
                    # PaddleX accepts BGR arrays. Keep the unrotated client pixel frame.
                    images.append(np.asarray(im.convert("RGB"))[:, :, ::-1].copy())
            except (OSError, ValueError, SyntaxError):
                continue
            indices.append(i)
        if images:
            results = self.pipeline.predict(input=images)
            for i, result in zip(indices, results, strict=True):
                data = result.json["res"]
                if not isinstance(data, dict) or "parsing_res_list" not in data:
                    raise ValueError("Missing PaddleOCR-VL layout")
                pages[i] = data
        return pages

    async def _run(self):
        loop = asyncio.get_running_loop()
        while True:
            batch = [await self.queue.get()]
            try:
                deadline = loop.time() + self.wait
                while len(batch) < self.pages:
                    if not self.queue.empty():
                        batch.append(self.queue.get_nowait())
                    elif loop.time() < deadline:
                        try:
                            async with asyncio.timeout_at(deadline):
                                batch.append(await self.queue.get())
                        except TimeoutError:
                            break
                    else:
                        break
                batch = [(png, f) for png, f in batch if not f.cancelled()]
                if batch:
                    pages = await loop.run_in_executor(self.pool, self._predict, batch)
                    for (_, reply), page in zip(batch, pages, strict=True):
                        if not reply.done():
                            reply.set_result(page)
            except asyncio.CancelledError:
                for _, reply in batch:
                    reply.cancel()
                raise
            except Exception as error:
                LOG.error("Paddle prediction failed (%s)", type(error).__name__)
                for _, reply in batch:
                    if not reply.done():
                        reply.set_exception(web.HTTPBadGateway(text="Paddle prediction failed"))
            finally:
                batch.clear()


def main():
    from paddleocr import PaddleOCRVL

    key = Path(os.getenv("KEY_FILE", "~/.config/engenie/paddle.key")).expanduser().read_text().strip()
    concurrency = int(os.getenv("VL_CONCURRENCY", "16"))
    if not 1 <= concurrency <= 128:
        raise ValueError("VL_CONCURRENCY must be in the range 1–128")
    factory = partial(
        PaddleOCRVL, pipeline_version="v1.8", device="gpu:0",
        vl_rec_backend="vllm-server", vl_rec_server_url=VLM + "/v1",
        vl_rec_max_concurrency=concurrency, use_queues=True,
        use_doc_orientation_classify=False, use_doc_unwarping=False,
        use_layout_deform=False, use_layout_detection=True, format_block_content=False,
    )
    backend = NativeBatcher(factory, pages=int(os.getenv("PIPELINE_PAGES", "4")),
                            wait_ms=int(os.getenv("COLLECT_MS", "10")))
    app = create_app(VLM, key, int(os.getenv("MAX_BATCH_PAGES", "2")),
                     int(os.getenv("PAGE_LIMIT", "8")), native=backend)
    web.run_app(app, host="127.0.0.1", port=18081, access_log=None)


if __name__ == "__main__":
    main()
