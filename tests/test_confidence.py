def test_confidence_structure(december_schedule):
    result = december_schedule

    confidence = result["confidence"]

    assert "date" in confidence
    assert "groups" in confidence
    assert 0 <= confidence["groups"] <= 1
