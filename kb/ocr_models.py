"""Model names used by the OCR presets and the hosted batch client."""
import re

OVIS = "OvisOCR3"
PADDLE = "PaddleOCR-VL-1.8"


def is_paddle(model):
    # Accept the short name, repository IDs and the 0.9B model suffix.
    name = (model or "").rsplit("/", 1)[-1].lower()
    return bool(re.fullmatch(r"paddleocr(?:vl)?v?18(?:09b)?", re.sub(r"[-_.\s]", "", name)))


def provider_name(model):
    return PADDLE if is_paddle(model) else OVIS
