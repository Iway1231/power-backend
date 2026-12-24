import numpy as np

from app import ocr
from app.ocr import extract_schedule_from_image


def test_date_recognition():
    result = extract_schedule_from_image("tests/images/2025-12-25.jpg")

    assert result is not None
    assert result["date"] == "2025-12-25"
    assert result["confidence"]["date"] == 1.0


def test_no_outages_result_includes_recognized_image_date(monkeypatch):
    monkeypatch.setattr(ocr.cv2, "imread", lambda _path: np.zeros((20, 20, 3), dtype=np.uint8))
    monkeypatch.setattr(ocr, "extract_date_strict", lambda _img: "2026-10-23")
    monkeypatch.setattr(ocr, "detect_no_outages", lambda _img: True)

    result = extract_schedule_from_image("no-outages.jpg")

    assert result["type"] == "NO_OUTAGES"
    assert result["date"] == "2026-10-23"
    assert result["confidence"]["date"] == 1.0


def test_no_outages_result_keeps_missing_image_date_as_none(monkeypatch):
    monkeypatch.setattr(ocr.cv2, "imread", lambda _path: np.zeros((20, 20, 3), dtype=np.uint8))
    monkeypatch.setattr(ocr, "extract_date_strict", lambda _img: None)
    monkeypatch.setattr(ocr, "detect_no_outages", lambda _img: True)

    result = extract_schedule_from_image("no-outages.jpg")

    assert result["type"] == "NO_OUTAGES"
    assert result["date"] is None
    assert result["confidence"]["date"] == 0.0
