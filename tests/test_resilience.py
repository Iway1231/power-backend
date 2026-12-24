import asyncio
import threading
from datetime import datetime

import httpx
import pytest

from app import api
from app.main import app, create_app


@pytest.mark.asyncio
async def test_power_status_runs_ocr_outside_event_loop(monkeypatch, tmp_path):
    image_path = tmp_path / "image.jpg"
    image_path.write_bytes(b"image")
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
    monkeypatch.setattr(api, "download_image", lambda url: asyncio.sleep(0, result=str(image_path)))
    monkeypatch.setattr(api, "parse_power_text", lambda text: None)
    monkeypatch.setattr(
        api,
        "extract_schedule_from_image",
        lambda path: {
            "type": "GROUP_SCHEDULE",
            "date": "2099-01-01",
            "groups": {
                group: ["08:00-12:00"] if group == "1.1" else []
                for group in api.GROUP_ORDER
            },
            "recognized_groups": list(api.GROUP_ORDER),
            "intervals": [],
            "message": "test",
            "confidence": 1.0,
        },
    )
    monkeypatch.setattr(api, "is_group_schedule_active", lambda parsed: True)
    monkeypatch.setattr(api, "save_status", lambda parsed: parsed)

    async def save_dated_status(_parsed, _published_at):
        return True

    monkeypatch.setattr(api, "save_dated_status", save_dated_status)
    monkeypatch.setattr(
        api,
        "load_dated_status",
        lambda _status_date: asyncio.sleep(0, result=None),
    )

    calls = []

    async def fake_to_thread(function, *args):
        calls.append((function, args))
        return function(*args)

    monkeypatch.setattr(api.asyncio, "to_thread", fake_to_thread)

    result = await api._fetch_power_status()

    assert result["type"] == "GROUP_SCHEDULE"
    assert calls == [(api._run_ocr_job, (str(image_path),))]
    assert not image_path.exists()


@pytest.mark.asyncio
async def test_concurrent_refreshes_do_not_run_ocr_in_parallel(monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def fake_to_thread(function, *args):
        nonlocal calls
        calls += 1
        started.set()
        try:
            await release.wait()
            return {
                "type": "GROUP_SCHEDULE",
                "date": "2099-01-01",
                "groups": {"1.1": {"status": "OFF", "outages": ["08:00-12:00"]}},
                "intervals": [],
                "message": "test",
                "confidence": 1.0,
            }
        finally:
            api._ocr_gate.release()

    monkeypatch.setattr(api.asyncio, "to_thread", fake_to_thread)

    first = asyncio.create_task(api.extract_schedule_with_gate("first.jpg"))
    await started.wait()
    second = await api.extract_schedule_with_gate("second.jpg")
    release.set()
    result = await first

    assert result["type"] == "GROUP_SCHEDULE"
    assert second is None
    assert calls == 1


@pytest.mark.asyncio
async def test_cancelled_ocr_keeps_gate_until_worker_finishes(monkeypatch, tmp_path):
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    event_loop_thread = threading.get_ident()
    ocr_threads = []
    image_path = tmp_path / "ocr.jpg"
    image_path.write_bytes(b"image")
    worker_threads = []

    async def run_in_worker_thread(function, *args):
        loop = asyncio.get_running_loop()
        result = loop.create_future()

        def run():
            try:
                value = function(*args)
            except BaseException as error:
                loop.call_soon_threadsafe(result.set_exception, error)
            else:
                loop.call_soon_threadsafe(result.set_result, value)

        worker = threading.Thread(target=run)
        worker_threads.append(worker)
        worker.start()
        return await result

    def slow_ocr(_path):
        ocr_threads.append(threading.get_ident())
        started.set()
        release.wait(timeout=2)
        finished.set()
        return {"type": "GROUP_SCHEDULE", "groups": {}}

    monkeypatch.setattr(api, "extract_schedule_from_image", slow_ocr)
    monkeypatch.setattr(api.asyncio, "to_thread", run_in_worker_thread)

    task = asyncio.create_task(api.extract_schedule_with_gate(str(image_path)))
    await _wait_for_thread_event(started, timeout=1)
    task.cancel()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    second_path = tmp_path / "second.jpg"
    second_path.write_bytes(b"image")
    assert await api.extract_schedule_with_gate(str(second_path)) is None
    assert not second_path.exists()
    assert not finished.is_set()
    assert image_path.exists()

    release.set()
    assert release.is_set()
    await _wait_for_thread_event(finished, timeout=1)
    await asyncio.wait_for(_wait_for_ocr_gate_release(), timeout=1)
    assert not image_path.exists()
    assert ocr_threads[0] != event_loop_thread
    worker_threads[0].join(timeout=1)
    assert not worker_threads[0].is_alive()


@pytest.mark.asyncio
async def test_app_shutdown_drains_active_ocr_before_returning(monkeypatch, tmp_path):
    data_dir = tmp_path / "data"
    history_dir = data_dir / "history"
    history_dir.mkdir(parents=True)
    monkeypatch.setattr(api.config, "DATA_DIR", data_dir)
    monkeypatch.setattr(api, "HISTORY_DIR", history_dir)
    monkeypatch.setattr(api, "_ocr_memory_cache", {})

    image_path = tmp_path / "shutdown-ocr.jpg"
    image_path.write_bytes(b"shutdown image")
    image_digest = api._image_digest(str(image_path))
    status_date = api.current_status_date()
    post = {
        "post_id": "shutdown-post",
        "image": "https://example.test/shutdown.jpg",
        "published_at": f"{status_date}T10:00:00+03:00",
    }
    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()
    refresh_started = asyncio.Event()
    redis_values = {}

    async def blocked_ocr(path):
        started.set()
        await release.wait()
        api._remove_ocr_image(path)
        finished.set()
        return {
            "groups": {
                group: ["08:00-12:00"] if group == "1.1" else []
                for group in api.GROUP_ORDER
            },
            "recognized_groups": list(api.GROUP_ORDER),
            "date": status_date,
            "confidence": {"date": 1.0, "groups": 1.0},
        }

    async def redis_get(key):
        return redis_values.get(key)

    async def redis_set(key, value, _ttl):
        redis_values[key] = value

    async def background_refresh(stop_event):
        task = asyncio.create_task(api._process_image_post(post, str(image_path)))
        api._track_ocr_task(task)
        refresh_started.set()
        await stop_event.wait()

    monkeypatch.setattr(api, "extract_schedule_with_gate", blocked_ocr)
    monkeypatch.setattr(api, "is_group_schedule_active", lambda _parsed: True)
    monkeypatch.setattr(api, "run_background_refresh_loop", background_refresh)
    monkeypatch.setattr(api._redis_store, "get_json", redis_get)
    monkeypatch.setattr(api._redis_store, "set_json", redis_set)

    application = create_app(start_background_refresh=True)
    lifespan = application.router.lifespan_context(application)
    await lifespan.__aenter__()
    await asyncio.wait_for(refresh_started.wait(), timeout=1)
    image_task = next(iter(api._pending_ocr_tasks))
    await asyncio.wait_for(started.wait(), timeout=1)

    async def release_worker_during_shutdown():
        await asyncio.sleep(0.05)
        assert image_path.exists()
        assert api._pending_ocr_tasks
        release.set()

    release_task = asyncio.create_task(release_worker_during_shutdown())
    try:
        await asyncio.wait_for(lifespan.__aexit__(None, None, None), timeout=5)
    finally:
        release.set()
        if not release_task.done():
            await asyncio.gather(release_task, return_exceptions=True)
    assert release_task.done()
    assert image_task.done()
    assert not image_task.cancelled()

    assert finished.is_set()
    assert not image_path.exists()
    assert not api._pending_ocr_tasks
    assert (history_dir / f"{status_date}.json").exists()
    assert api._ocr_cache_key(post, image_digest) in redis_values
    assert api._ocr_gate.acquire(blocking=False)
    api._ocr_gate.release()
    current_task = asyncio.current_task()
    assert not [task for task in asyncio.all_tasks() if task is not current_task]


async def _wait_for_ocr_gate_release():
    while not api._ocr_gate.acquire(blocking=False):
        await asyncio.sleep(0.001)
    api._ocr_gate.release()


async def _wait_for_thread_event(event, timeout):
    deadline = asyncio.get_running_loop().time() + timeout
    while not event.is_set():
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("thread event was not set before timeout")
        await asyncio.sleep(0.001)


def test_remove_ocr_image_retries_temporary_unlink_error(monkeypatch, tmp_path):
    image_path = tmp_path / "temporary-unlink-error.jpg"
    image_path.write_bytes(b"image")
    original_unlink = api.os.unlink
    attempts = 0

    def flaky_unlink(path):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise PermissionError("temporary filesystem error")
        return original_unlink(path)

    monkeypatch.setattr(api.os, "unlink", flaky_unlink)

    api._remove_ocr_image(str(image_path))

    assert attempts == 2
    assert not image_path.exists()


@pytest.mark.asyncio
async def test_concurrent_power_refreshes_share_one_result(monkeypatch, tmp_path):
    monkeypatch.setattr(api, "_status_cache", None)
    monkeypatch.setattr(api, "_status_cache_time", 0)
    monkeypatch.setattr(api.config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(api, "FALLBACK_FILE", tmp_path / "last_status.json")
    monkeypatch.setattr(api, "HISTORY_DIR", tmp_path / "history")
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
async def test_power_status_ignores_expired_planned_outage_in_redis(monkeypatch, tmp_path):
    monkeypatch.setattr(api.config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(api, "FALLBACK_FILE", tmp_path / "last_status.json")
    monkeypatch.setattr(api, "HISTORY_DIR", tmp_path / "history")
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


@pytest.mark.asyncio
async def test_status_route_returns_fallback_after_refresh_timeout(
    monkeypatch, tmp_path, asgi_client_factory
):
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

    async with asgi_client_factory(app) as client:
        response = await client.get("/api/v1/status")

    assert response.status_code == 200
    assert response.json()["message"] == "saved"
