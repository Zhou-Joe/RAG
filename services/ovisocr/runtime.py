"""Offline Transformers inference with one model instance and serialized requests."""
from __future__ import annotations

import json
from pathlib import Path
import re
import threading
import time

MODEL_ID = "ATH-MaaS/OvisOCR3"
PARAMETERS = {
    "image_classification": ("target description", "candidate_labels"),
    "kie_fields": ("keys_json",), "kie_schema": ("schema_json",),
    "reference_grounding": ("references",), "region_ocr": ("target_region",),
    "text_translation": ("target_language", "target_region"),
    "visual_question_answering": ("question",), "position_aware_vqa": ("question",),
}


def task_prompt(prompts: dict[str, str], task: str, params: dict, image_count: int) -> str:
    if task not in prompts:
        raise ValueError(f"未知任务: {task}")
    if image_count != (2 if task == "crosspage_table" else 1):
        raise ValueError("crosspage_table 需要两张连续页图片，其他任务需要一张图片")
    required = PARAMETERS.get(task, ())
    missing = [name for name in required if name not in params]
    if missing:
        raise ValueError("params 缺少: " + ", ".join(missing))
    # Replace only actual task parameters, once. JSON/LaTeX and bbox examples
    # contain braces too; str.format would corrupt the upstream instructions.
    def substitute(match):
        name = match[1]
        if name not in required:
            return match[0]
        value = params[name]
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    prompt = re.sub(r"\{([a-zA-Z_][a-zA-Z_ ]*)\}", substitute, prompts[task])
    if task == "crosspage_table":
        pages = params.get("page_markdowns")
        if not isinstance(pages, list) or len(pages) != 2 or not all(isinstance(p, str) for p in pages):
            raise ValueError("params.page_markdowns 需要两页各自的 Markdown 文本")
        for index, markdown in enumerate(pages, 1):
            prompt += f"\n\nPage {index} Markdown:\n{markdown}"
    return prompt


class Engine:
    def __init__(self, model_dir: Path, device="auto", max_pixels=2880 * 2880):
        import torch
        from transformers import AutoProcessor, Qwen3_5ForConditionalGeneration

        self.torch = torch
        self.lock = threading.Lock()
        self.max_pixels = max_pixels
        self.prompts = {p.stem: p.read_text(encoding="utf-8")
                        for p in (model_dir / "prompts").glob("*.txt")}
        if "document_structured" not in self.prompts or not (model_dir / "model.safetensors").is_file():
            raise RuntimeError("模型未下载完整，请先运行 download_ovisocr.py")
        if device == "auto":
            device = "cuda" if torch.cuda.is_available() else "mps" if torch.backends.mps.is_available() else "cpu"
        self.device = device
        # fp32 on Apple/CPU avoids precision loss in the reference DeltaNet path.
        dtype = (torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16) if device == "cuda" else torch.float32
        if device == "cpu":
            torch.set_num_threads(4)
        print(f"Loading {MODEL_ID}: device={device}, dtype={dtype}", flush=True)
        self.processor = AutoProcessor.from_pretrained(str(model_dir), local_files_only=True, trust_remote_code=False)
        self.model = Qwen3_5ForConditionalGeneration.from_pretrained(
            str(model_dir), local_files_only=True, trust_remote_code=False,
            dtype=dtype, attn_implementation="sdpa",
        ).to(device).eval()
        print("OvisOCR3 model ready.", flush=True)

    def generate(self, images, prompt, max_tokens):
        with self.lock, self.torch.inference_mode():
            started = time.monotonic()
            messages = [{"role": "user", "content": [
                *[{"type": "image"} for _ in images], {"type": "text", "text": prompt},
            ]}]
            text = self.processor.apply_chat_template(messages, tokenize=False,
                        add_generation_prompt=True, enable_thinking=False)
            inputs = self.processor(text=[text], images=images, return_tensors="pt",
                                    images_kwargs={"min_pixels": 448 * 448, "max_pixels": self.max_pixels}).to(self.device)
            output = self.model.generate(**inputs, max_new_tokens=max_tokens, do_sample=False)
            tokens = output[0, inputs["input_ids"].shape[1]:]
            eos = self.model.generation_config.eos_token_id
            eos = eos if isinstance(eos, list) else [eos]
            finished = len(tokens) > 0 and tokens[-1].item() in eos
            return {
                "text": self.processor.decode(tokens, skip_special_tokens=True),
                "finish_reason": "stop" if finished else "length",
                "usage": {"prompt_tokens": inputs["input_ids"].shape[1], "completion_tokens": len(tokens),
                          "total_tokens": inputs["input_ids"].shape[1] + len(tokens)},
                "elapsed_seconds": round(time.monotonic() - started, 3),
            }
