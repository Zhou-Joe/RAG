"""Generate a harmless test page and inspect the deployed OvisOCR task API."""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFont


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True, help="Service root, e.g. http://192.168.1.10:8889")
    parser.add_argument("--timeout", type=float, default=180)
    args = parser.parse_args()

    with Image.new("RGB", (640, 160), "white") as image:
        ImageDraw.Draw(image).text((30, 45), "TEST 123", fill="black", font=ImageFont.load_default(size=48))
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
    body = {"images": [{"b64": base64.b64encode(buffer.getvalue()).decode("ascii")}],
            "task": "document_structured"}
    key = os.environ.get("OVISOCR_API_KEY", "")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    results = {}
    try:
        with httpx.Client(timeout=args.timeout, headers=headers, trust_env=False) as client:
            for method, path, payload in [("GET", "/tasks", None), ("POST", "/ocr", body)]:
                response = client.request(method, args.base_url.rstrip("/") + path, json=payload)
                try:
                    data = response.json()
                except ValueError:
                    data = response.text[:16000]
                results[f"{method} {path}"] = {"status": response.status_code, "response": data}
    except httpx.HTTPError as exc:
        results["connection_error"] = str(exc)
    output = json.dumps(results, ensure_ascii=False, indent=2)
    print(output)
    target = Path(__file__).resolve().parents[1] / "output" / "ovisocr_probe.json"
    target.parent.mkdir(exist_ok=True)
    target.write_text(output + "\n", encoding="utf-8")
    print(f"\nSaved: {target}")


if __name__ == "__main__":
    main()
