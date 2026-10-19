import asyncio
import threading
from datetime import datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from app import api
from app.main import app


@pytest.mark.asyncio
async def test_power_status_runs_ocr_outside_event_loop(monkeypatch):
    monkeypatch.setattr(api, "_status_cache", None)
    monkeypatch.setattr(api, "_status_cache_time", 0)
    monkeypatch.setattr(
        api,
        "fetch_latest_posts",
        lambda limit=20: asyncio.sleep(
            0,
            result=[{"text": "", "image": "https://example.test/image.jpg"}],
        ),
    )
    monkeypatch.setattr(api, "download_image", lambda url: asyncio.sleep(0, result="image.jpg"))
    monkeypatch.setattr(api, "parse_power_text", lambda text: None)
    monkeypatch.setattr(
        api,
        "extract_schedule_from_image",
        lambda path: {
            "type": "GROUP_SCHEDULE",
            "date": "2099-01-01",
            "groups": {"1.1": {"status": "OFF", "outages": ["08:00-12:00"]}},
            "intervals": [],
            "message": "test",
            "confidence": 1.0,
        },
    )
    monkeypatch.setattr(api, "is_group_schedule_active", lambda parsed: True)
    monkeypatch.setattr(api, "save_status", lambda parsed: parsed)

    calls = []

    loop = asyncio.get_running_loop()
    original_run_in_executor = loop.run_in_executor

    def tracking_run_in_executor(executor, function, *args):
        calls.append((function, args))
        return original_run_in_executor(executor, function, *args)

    monkeypatch.setattr(loop, "run_in_executor", tracking_run_in_executor)

    result = await api._fetch_power_status()

    assert result["type"] == "GROUP_SCHEDULE"
    assert calls == [(api._run_ocr_job, ("image.jpg",))]


@pytest.mark.asyncio
async def test_concurrent_refreshes_do_not_run_ocr_in_parallel(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    calls = 0

    parsed = {
        "type": "GROUP_SCHEDULE",
        "date": "2099-01-01",
        "groups": {
            "1.1": {
                "status": "OFF",
                "outages": ["08:00-12:00"],
            }
        },
        "intervals": [],
        "message": "test",
        "confidence": 1.0,
    }

    def fake_ocr(image_path):
        nonlocal calls
        calls += 1
        started.set()
        if not release.wait(timeout=10):
            raise TimeoutError("Test OCR worker was not released")
        return parsed

    monkeypatch.setattr(api, "extract_schedule_from_image", fake_ocr)

    first = asyncio.create_task(api.extract_schedule_with_gate("first.jpg"))

    try:
        assert await asyncio.to_thread(started.wait, 5), "First OCR worker did not start"

        second = await api.extract_schedule_with_gate("second.jpg")

        assert second is None
        assert calls == 1
    finally:
        release.set()

    result = await asyncio.wait_for(first, timeout=5)

    assert result == parsed
    assert calls == 1
    assert not api._ocr_gate.locked()


@pytest.mark.asyncio
async def test_cancelled_ocr_keeps_gate_until_worker_finishes(monkeypatch, tmp_path):
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    image_path = tmp_path / "ocr.jpg"
    image_path.write_bytes(b"image")

    def slow_ocr(_path):
        started.set()
        release.wait(timeout=2)
        finished.set()
        return {"type": "GROUP_SCHEDULE", "groups": {}}

    monkeypatch.setattr(api, "extract_schedule_from_image", slow_ocr)

    task = asyncio.create_task(api.extract_schedule_with_gate(str(image_path)))
    await asyncio.wait_for(asyncio.to_thread(started.wait), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    second_path = tmp_path / "second.jpg"
    second_path.write_bytes(b"image")
    assert await api.extract_schedule_with_gate(str(second_path)) is None
    assert not second_path.exists()
    assert not finished.is_set()

    release.set()
    await asyncio.wait_for(asyncio.to_thread(finished.wait), timeout=1)

    # Wait for the worker's finally block to remove the image.
    for _ in range(100):
        if not image_path.exists():
            break
        await asyncio.sleep(0.01)

    assert not image_path.exists()

    third_path = tmp_path / "third.jpg"
    third_path.write_bytes(b"image")
    result = await api.extract_schedule_with_gate(str(third_path))
    assert result["type"] == "GROUP_SCHEDULE"
    assert not third_path.exists()


@pytest.mark.asyncio
async def test_concurrent_power_refreshes_share_one_result(monkeypatch, tmp_path):
    monkeypatch.setattr(api, "_status_cache", None)
    monkeypatch.setattr(api, "_status_cache_time", 0)
    monkeypatch.setattr(api, "FALLBACK_FILE", tmp_path / "last_status.json")
    monkeypatch.setattr(api._redis_store, "get_json", lambda key: asyncio.sleep(0, result=None))
    monkeypatch.setattr(api._redis_store, "set_json", lambda *args: asyncio.sleep(0))
    monkeypatch.setattr(
        api,
        "fetch_latest_posts",
        lambda limit=20: asyncio.sleep(0, result=[{"text": "outage", "image": None}]),
    )
    parsed = {
        "type": "GROUP_SCHEDULE",
        "date": "2099-01-01",
        "groups": {"1.1": {"status": "OFF", "outages": ["08:00-12:00"]}},
        "intervals": [],
        "message": "test",
        "confidence": 1.0,
    }
    calls = 0

    def fake_parse_power_text(text):
        nonlocal calls
        calls += 1
        return parsed

    monkeypatch.setattr(api, "parse_power_text", fake_parse_power_text)
    monkeypatch.setattr(api, "is_planned_outage_active", lambda value: True)

    first, second = await asyncio.gather(
        api.refresh_power_status_once(),
        api.refresh_power_status_once(),
    )

    assert first is True
    assert second is False
    assert calls == 1


@pytest.mark.asyncio
async def test_power_status_restores_last_status_after_upstream_failure(monkeypatch, tmp_path):
    fallback_file = tmp_path / "last_status.json"
    fallback_file.write_text(
        '{"city":"Новояворівськ","operator":"Нафтогаз Тепло",'
        '"type":"GROUP_SCHEDULE","message":"saved","groups":{},'
        f'"intervals":[],"date":"{datetime.now().date().isoformat()}","updatedAt":"{datetime.now().isoformat()}",'
        '"confidence":1.0}',
        encoding="utf-8",
    )
    monkeypatch.setattr(api, "FALLBACK_FILE", fallback_file)
    monkeypatch.setattr(api, "_status_cache", None)
    monkeypatch.setattr(api, "_status_cache_time", 0)
    monkeypatch.setattr(api._redis_store, "get_json", lambda key: asyncio.sleep(0, result=None))

    async def fail_fetch():
        raise httpx.ConnectError("upstream offline")

    monkeypatch.setattr(api, "_fetch_power_status", fail_fetch)

    assert not await api.refresh_power_status_once()
    result = await api.get_power_status()

    assert result.type == "GROUP_SCHEDULE"
    assert result.message == "saved"


@pytest.mark.asyncio
async def test_power_status_ignores_expired_planned_outage_in_redis(monkeypatch):
    stale = {
        "city": "Новояворівськ",
        "operator": "Нафтогаз Тепло",
        "type": "PLANNED_OUTAGE",
        "message": "expired",
        "groups": None,
        "intervals": [{"from_time": "11:00", "to_time": "12:00", "status": "OFF"}],
        "date": "2026-10-16",
        "updatedAt": "2026-10-16T21:11:57",
        "confidence": 1.0,
    }
    redis_data = {"status:power": stale}

    async def redis_get(key):
        return redis_data.get(key)

    async def redis_set(key, value, _ttl):
        redis_data[key] = value
        return True

    monkeypatch.setattr(api._redis_store, "get_json", redis_get)
    monkeypatch.setattr(api._redis_store, "set_json", redis_set)
    refreshed = api.PowerStatus(
        city="Новояворівськ",
        operator="Нафтогаз Тепло",
        type="DAILY_STATUS",
        message="current",
        date=datetime.now().date().isoformat(),
        updatedAt=datetime.now().isoformat(),
        confidence=1.0,
    )
    monkeypatch.setattr(api, "_fetch_power_status", lambda: asyncio.sleep(0, result=refreshed))
    monkeypatch.setattr(
        api,
        "is_planned_outage_active",
        lambda value: value.get("date") == datetime.now().date().isoformat(),
    )

    assert await api.refresh_power_status_once()
    result = await api.get_power_status()

    assert result.type == "DAILY_STATUS"
    assert result.message == "current"


def test_status_route_returns_fallback_after_refresh_timeout(monkeypatch, tmp_path):
    fallback_file = tmp_path / "last_status.json"
    fallback_file.write_text(
        '{"city":"Новояворівськ","operator":"Нафтогаз Тепло",'
        '"type":"GROUP_SCHEDULE","message":"saved","groups":{},'
        f'"intervals":[],"date":"{datetime.now().date().isoformat()}","updatedAt":"{datetime.now().isoformat()}",'
        '"confidence":1.0}',
        encoding="utf-8",
    )
    monkeypatch.setattr(api, "FALLBACK_FILE", fallback_file)
    monkeypatch.setattr(api, "_status_cache", None)
    monkeypatch.setattr(api, "_status_cache_time", 0)
    monkeypatch.setattr(api._redis_store, "get_json", lambda key: asyncio.sleep(0, result=None))

    async def timeout_fetch():
        raise asyncio.TimeoutError

    monkeypatch.setattr(api, "_fetch_power_status", timeout_fetch)

    response = TestClient(app).get("/api/v1/status")

    assert response.status_code == 200
    assert response.json()["message"] == "saved"


@pytest.mark.asyncio
async def test_ocr_executor_submission_failure_releases_gate(monkeypatch, tmp_path):
    image_path = tmp_path / "executor-failure.jpg"
    image_path.write_bytes(b"image")

    loop = asyncio.get_running_loop()

    def fail_submission(*args, **kwargs):
        raise RuntimeError("executor submission failed")

    monkeypatch.setattr(loop, "run_in_executor", fail_submission)

    with pytest.raises(RuntimeError, match="executor submission failed"):
        await api.extract_schedule_with_gate(str(image_path))

    assert not api._ocr_gate.locked()
    assert not image_path.exists()
