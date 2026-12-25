import os
import sys

import pytest

ROOT_DIR = os.path.dirname(os.path.dirname(__file__))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)


@pytest.fixture(scope="session")
def project_root():
    return ROOT_DIR


@pytest.fixture(scope="session")
def test_app():
    from app.config import SETTINGS
    from app.main import create_app

    settings = SETTINGS.model_copy(
        update={
            "environment": "test",
            "allowed_hosts": ["testserver", "localhost", "127.0.0.1"],
        }
    )
    return create_app(settings, start_background_refresh=False)


@pytest.fixture(autouse=True)
def clean_ocr_cache():
    """Tests reuse the same image bytes, so cached OCR must not leak between them."""
    from app import api

    api._ocr_memory_cache.clear()
    api._ocr_retry_at.clear()
    yield


@pytest.fixture(autouse=True)
def clean_outage_events(monkeypatch):
    from app import api

    monkeypatch.setattr(api, "_outage_events", [])


@pytest.fixture(autouse=True)
def clean_water_notices(monkeypatch):
    from app import water

    monkeypatch.setattr(water, "_memory_notices", None)
    monkeypatch.setattr(water, "_recognized", {})
    monkeypatch.setattr(water, "_recognition_tasks", {})
    monkeypatch.setattr(water, "_recognition_retry_at", {})


@pytest.fixture(scope="session")
def december_schedule():
    """The recognized schedule of 2025-12-25. OCR is slow on the server, so do it once."""
    from app.ocr import extract_schedule_from_image

    return extract_schedule_from_image("tests/images/2025-12-25.jpg")
