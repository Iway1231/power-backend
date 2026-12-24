from app.ocr import extract_intervals
from app.api import build_status_from_ocr


def test_extracts_october_schedule_intervals():
    assert extract_intervals(
        "1.1 з 10:00 по 14:00; 2.2 з 14:00 по 18:00; "
        "4.1 з 18:00 по 22:00"
    ) == [
        "10:00-14:00",
        "14:00-18:00",
        "18:00-22:00",
    ]


def test_empty_dated_ocr_is_not_treated_as_no_outages():
    assert build_status_from_ocr(
        {
            "groups": {},
            "date": "2026-10-17",
            "confidence": {"date": 1.0, "groups": 0.5},
        },
        None,
    ) is None


def test_explicit_no_outages_result_is_preserved():
    result = build_status_from_ocr(
        {
            "type": "NO_OUTAGES",
            "groups": {},
            "date": "2026-10-17",
            "confidence": {"date": 1.0, "groups": 0.9},
        },
        None,
    )

    assert result["type"] == "DAILY_STATUS"
    assert result["date"] == "2026-10-17"
