import cv2
import pytest

from app.ocr import extract_date_strict


def test_date_recognition(december_schedule):
    result = december_schedule

    assert result is not None
    assert result["date"] == "2025-12-25"
    assert result["confidence"]["date"] == 1.0


@pytest.mark.parametrize("scale", [1.0, 1.6])
def test_date_is_read_at_any_image_size(scale):
    image = cv2.imread("tests/images/channel/494.jpg")
    image = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)

    assert extract_date_strict(image) == "2026-12-11"
