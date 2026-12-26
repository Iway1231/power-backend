from datetime import date

import cv2
import numpy as np
import pytest

from app import ocr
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


def fake_date_readings(monkeypatch, *readings):
    remaining = list(readings)
    monkeypatch.setattr(
        ocr.pytesseract,
        "image_to_string",
        lambda *args, **kwargs: remaining.pop(0) if remaining else "",
    )
    return np.full((800, 500, 3), 255, dtype=np.uint8)


def test_date_that_does_not_fit_the_post_is_read_again(monkeypatch):
    image = fake_date_readings(monkeypatch, "10.07.2026", "10.01.2026")

    assert extract_date_strict(image, date(2026, 1, 9)) == "2026-01-10"


@pytest.mark.parametrize(
    "text, published, expected",
    [
        ("26.12.2026", date(2026, 12, 26), "2026-12-26"),
        ("27.12.2026", date(2026, 12, 26), "2026-12-27"),
        ("28.12.2026", date(2026, 12, 26), "2026-12-28"),
        ("25.12.2026", date(2026, 12, 26), None),
        ("29.12.2026", date(2026, 12, 26), None),
        ("01.01.2026", date(2026, 12, 31), "2027-01-01"),
        ("31.02.2026", None, None),
        ("10.07.2026", None, "2026-07-10"),
    ],
)
def test_date_is_compared_with_the_day_of_the_post(monkeypatch, text, published, expected):
    image = fake_date_readings(monkeypatch, text)

    assert extract_date_strict(image, published) == expected
