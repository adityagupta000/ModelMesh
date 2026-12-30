import easyocr
import numpy as np
import cv2
import io
import os
import threading
from PIL import Image, UnidentifiedImageError

MAX_IMAGE_PIXELS = int(os.getenv('MAX_IMAGE_PIXELS', '16000000'))
_execution_lock = threading.Lock()

# Load once at module import, not per-request
reader = easyocr.Reader(['en'], gpu=False)


def extract_text(image_bytes: bytes) -> dict:
    """
    Extract text from image bytes using EasyOCR.
    Returns dict with extracted text, avg confidence, and line count.
    """
    if not image_bytes:
        raise ValueError('Invalid image data')
    try:
        with Image.open(io.BytesIO(image_bytes)) as header:
            if header.width * header.height > MAX_IMAGE_PIXELS:
                raise ValueError('Image pixel limit exceeded')
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise ValueError('Invalid image data') from None
    nparr = np.frombuffer(image_bytes, np.uint8)
    img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)

    if img is None:
        raise ValueError("Invalid image data")
    if img.shape[0] * img.shape[1] > MAX_IMAGE_PIXELS:
        raise ValueError('Image pixel limit exceeded')

    with _execution_lock:
        results = reader.readtext(img)

    lines = [text for (_, text, _) in results]
    confidences = [float(conf) for (_, _, conf) in results]

    return {
        "text": "\n".join(lines),
        "avg_confidence": sum(confidences) / len(confidences) if confidences else 0.0,
        "line_count": len(lines)
    }
