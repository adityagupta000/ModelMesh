"""
Unit tests for the doc OCR worker inference function.
These run without Docker or a downloaded EasyOCR model.
"""

import io
import types
from unittest.mock import MagicMock

import pytest
from PIL import Image

from helpers import load_module_from_path


def _make_image_bytes() -> bytes:
    img = Image.new("RGB", (300, 300), color=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture
def doc_ocr_module(monkeypatch):
    easyocr_stub = MagicMock()
    module = load_module_from_path(
        "doc_ocr_inference",
        "workers/doc_ocr/inference.py",
        stubs={"easyocr": easyocr_stub},
        monkeypatch=monkeypatch,
    )
    return module, easyocr_stub


def test_extract_text_returns_text_and_confidence(doc_ocr_module):
    module, easyocr_stub = doc_ocr_module
    easyocr_stub.Reader.return_value.readtext.return_value = [
        ([], "Hello", 0.95),
        ([], "World", 0.92),
    ]

    result = module.extract_text(_make_image_bytes())

    assert result["text"] == "Hello\nWorld"
    assert result["avg_confidence"] > 0.9
    assert result["line_count"] == 2


def test_extract_text_invalid_bytes_raises(doc_ocr_module):
    module, easyocr_stub = doc_ocr_module

    with pytest.raises(ValueError):
        module.extract_text(b"not-an-image")

    easyocr_stub.Reader.return_value.readtext.assert_not_called()


@pytest.mark.asyncio(scope="session")
async def test_doc_ocr_http_accepts_octet_stream(monkeypatch):
    easyocr_stub = MagicMock()
    inference_stub = types.SimpleNamespace(
        extract_text=lambda payload: {
            "text": "ok",
            "avg_confidence": 1.0,
            "line_count": 1,
        }
    )
    module = load_module_from_path(
        "doc_ocr_main",
        "workers/doc_ocr/main.py",
        stubs={"easyocr": easyocr_stub, "inference": inference_stub},
        monkeypatch=monkeypatch,
    )
    monkeypatch.setattr(
        module,
        "extract_text",
        lambda payload: {
            "text": "ok",
            "avg_confidence": 1.0,
            "line_count": 1,
        },
    )

    class StubUpload:
        content_type = "application/octet-stream"

        async def close(self): pass

        async def read(self, size):
            assert size == module.MAX_UPLOAD_BYTES + 1
            return b"not-actually-decoded-by-this-test"

    result = await module.infer(StubUpload())
    assert result["text"] == "ok"


@pytest.mark.asyncio(scope="session")
async def test_doc_ocr_http_invalid_image_returns_400(monkeypatch):
    inference_stub = types.SimpleNamespace(
        extract_text=lambda payload: (_ for _ in ()).throw(
            ValueError("Invalid image data")
        )
    )
    module = load_module_from_path(
        "doc_ocr_main_invalid",
        "workers/doc_ocr/main.py",
        stubs={"easyocr": MagicMock(), "inference": inference_stub},
        monkeypatch=monkeypatch,
    )

    class StubUpload:
        content_type = "image/jpeg"

        async def close(self): pass

        async def read(self, size):
            assert size == module.MAX_UPLOAD_BYTES + 1
            return b"not-an-image"

    with pytest.raises(module.HTTPException) as exc:
        await module.infer(StubUpload())
    assert exc.value.status_code == 400

@pytest.mark.parametrize('pixels,accepted',[(90000,True),(89999,False)])
def test_header_pixel_boundary_before_decode(doc_ocr_module,monkeypatch,pixels,accepted):
    module,stub=doc_ocr_module
    monkeypatch.setattr(module,'MAX_IMAGE_PIXELS',pixels)
    decode=MagicMock(wraps=module.cv2.imdecode)
    monkeypatch.setattr(module.cv2,'imdecode',decode)
    if accepted:
        module.extract_text(_make_image_bytes());decode.assert_called_once()
    else:
        with pytest.raises(ValueError,match='pixel limit'):module.extract_text(_make_image_bytes())
        decode.assert_not_called();module.reader.readtext.assert_not_called()


def test_empty_image_permanent_without_cv2(doc_ocr_module,monkeypatch):
    module,stub=doc_ocr_module
    decode=MagicMock();monkeypatch.setattr(module.cv2,'imdecode',decode)
    with pytest.raises(ValueError,match='Invalid image data'):module.extract_text(b'')
    decode.assert_not_called();module.reader.readtext.assert_not_called()


def test_decoded_shape_rechecked(doc_ocr_module,monkeypatch):
    module,stub=doc_ocr_module
    monkeypatch.setattr(module,'MAX_IMAGE_PIXELS',90000)
    monkeypatch.setattr(module.cv2,'imdecode',lambda *args:types.SimpleNamespace(shape=(301,300,3)))
    with pytest.raises(ValueError,match='pixel limit'):module.extract_text(_make_image_bytes())
    module.reader.readtext.assert_not_called()
