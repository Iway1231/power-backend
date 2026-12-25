def test_date_recognition(december_schedule):
    result = december_schedule

    assert result is not None
    assert result["date"] == "2025-12-25"
    assert result["confidence"]["date"] == 1.0
