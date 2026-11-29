"""Task API and the non-streaming chat API consumed by EnGenie."""
from __future__ import annotations

import base64
import binascii
import hmac
import io
import logging
import os
from pathlib import Path
import time
import uuid

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field
from PIL import Image, ImageOps, UnidentifiedImageError

from .runtime import Engine, MODEL_ID, task_prompt

logger = logging.getLogger(__name__)


class InputImage(BaseModel):
    b64: str = Field(min_length=1, max_length=24_000_000)


class OCRRequest(BaseModel):
    images: list[InputImage] = Field(min_length=1, max_length=2)
    task: str = "document_structured"
    params: dict = Field(default_factory=dict)
    max_tokens: int = Field(default=16384, ge=1, le=32768)


class ChatRequest(BaseModel):
    model: str
    messages: list[dict] = Field(min_length=1, max_length=1)
    max_tokens: int = Field(default=16384, ge=1, le=32768)
    temperature: float = Field(default=0, ge=0, le=0)
    stream: bool = False


def decode_image(value: str):
    if value.startswith("data:image/") and ";base64," in value:
        value = value.split(",", 1)[1]
    if len(value) > 24_000_000:
        raise ValueError("图片过大，base64 上限为 24 MB")
    try:
        raw = base64.b64decode(value, validate=True)
        with Image.open(io.BytesIO(raw)) as image:
            if image.width * image.height > 40_000_000:
                raise ValueError("图片像素数超过 4000 万")
            oriented = ImageOps.exif_transpose(image)
            try:
                return oriented.convert("RGB")
            finally:
                oriented.close()
    except (binascii.Error, OSError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
        raise ValueError("图片不是有效的 base64 PNG/JPEG 等受支持格式") from exc


def build_app(engine, api_key=""):
    def authorize(authorization: str = Header(default="")):
        if api_key and not hmac.compare_digest(authorization.encode(), f"Bearer {api_key}".encode()):
            raise HTTPException(status_code=401, detail="API Key 无效")

    app = FastAPI(title="OvisOCR3 local API", dependencies=[Depends(authorize)])

    def infer(encoded_images, prompt, max_tokens):
        images = []
        try:
            for value in encoded_images:
                images.append(decode_image(value))
            return engine.generate(images, prompt, max_tokens)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("OvisOCR3 inference failed")
            raise HTTPException(status_code=500, detail="模型推理失败，请检查服务终端日志") from exc
        finally:
            for image in images:
                image.close()

    @app.get("/health")
    def health():
        return {"ok": True, "model": MODEL_ID, "device": engine.device}

    @app.get("/tasks")
    def tasks():
        return {"tasks": sorted(engine.prompts), "count": len(engine.prompts)}

    @app.get("/v1/models")
    def models():
        return {"object": "list", "data": [{"id": MODEL_ID, "object": "model", "owned_by": "ATH-MaaS"}]}

    @app.post("/ocr")
    def ocr(request: OCRRequest):
        try:
            prompt = task_prompt(engine.prompts, request.task, request.params, len(request.images))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        result = infer([image.b64 for image in request.images], prompt, request.max_tokens)
        return {"task": request.task, **result}

    @app.post("/v1/chat/completions")
    def chat(request: ChatRequest):
        if request.model != MODEL_ID:
            raise HTTPException(status_code=404, detail="模型不存在，请使用 " + MODEL_ID)
        if request.stream:
            raise HTTPException(status_code=422, detail="此 OCR 接口只支持非流式请求")
        message = request.messages[0]
        content = message.get("content")
        if message.get("role") != "user" or not isinstance(content, list):
            raise HTTPException(status_code=422, detail="需要一条包含图片和文字的 user 消息")
        images, texts = [], []
        for part in content:
            if not isinstance(part, dict):
                raise HTTPException(status_code=422, detail="消息内容格式不正确")
            if part.get("type") == "image_url":
                url = part.get("image_url", {}).get("url") if isinstance(part.get("image_url"), dict) else None
                if not isinstance(url, str) or not url.startswith("data:image/"):
                    raise HTTPException(status_code=422, detail="图片必须使用 base64 data URL")
                images.append(url)
            elif part.get("type") == "text" and isinstance(part.get("text"), str):
                texts.append(part["text"])
            else:
                raise HTTPException(status_code=422, detail="只支持 text 和 image_url 内容")
        if not 1 <= len(images) <= 2 or not texts:
            raise HTTPException(status_code=422, detail="需要 1–2 张图片和文字指令")
        result = infer(images, "\n".join(texts), request.max_tokens)
        return {"id": "chatcmpl-" + uuid.uuid4().hex, "object": "chat.completion", "created": int(time.time()),
                "model": MODEL_ID, "choices": [{"index": 0, "message": {"role": "assistant", "content": result["text"]},
                                                  "finish_reason": result["finish_reason"]}],
                "usage": result["usage"]}

    return app


def create_app():
    root = Path(__file__).resolve().parents[2]
    engine = Engine(Path(os.environ.get("OVISOCR_MODEL_DIR", root / ".runtime/ovisocr3/model")),
                    device=os.environ.get("OVISOCR_DEVICE", "auto"),
                    max_pixels=int(os.environ.get("OVISOCR_MAX_PIXELS", 2880 * 2880)))
    return build_app(engine, os.environ.get("OVISOCR_SERVICE_API_KEY", ""))
