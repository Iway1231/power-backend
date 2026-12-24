import asyncio
import hashlib
import json
import threading
import time

import pytest

from app import api, ocr


def complete_ocr_result(status_date, group_intervals=None):
    groups = {group: [] for group in api.GROUP_ORDER}
    groups.update(group_intervals or {})
    return {
        "groups": groups,
        "recognized_groups": list(api.GROUP_ORDER),
        "date": status_date,
        "confidence": {"date": 1.0, "groups": 1.0},
    }


def test_ocr_cache_rejects_malformed_or_empty_schedule_results():
    assert not api._is_cacheable_ocr_result({"date": "2026-10-23", "groups": {"1.1": []}})
    assert not api._is_cacheable_ocr_result(
        {"date": "2026-10-23", "groups": {"1.1": ["25:00-26:00"]}}
    )
    assert not api._is_cacheable_ocr_result({"date": None, "groups": {"1.1": ["08:00-12:00"]}})
    assert api._is_cacheable_ocr_result({"type": "NO_OUTAGES", "date": "2026-10-23", "groups": {}})
    assert not api._is_cacheable_ocr_result({"type": "NO_OUTAGES", "date": None, "groups": {}})


def test_ocr_tempfile_cleanup_retries_transient_unlink_failure(monkeypatch, tmp_path):
    image_path = tmp_path / "transient-cleanup.jpg"
    image_path.write_bytes(b"temporary image")
    real_unlink = api.os.unlink
    attempts = 0

    def flaky_unlink(path):
        nonlocal attempts
        if path == str(image_path) and attempts == 0:
            attempts += 1
            raise PermissionError("temporary test failure")
        if path == str(image_path):
            attempts += 1
        return real_unlink(path)

    monkeypatch.setattr(api.os, "unlink", flaky_unlink)

    api._remove_ocr_image(str(image_path))

    assert attempts == 2
    assert not image_path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("simulated_ocr_seconds", [10, 30, 60, 81])
@pytest.mark.parametrize("cancel_repeatedly", [False, True])
async def test_refresh_timeout_finishes_ocr_caches_and_saves_status(
    monkeypatch, tmp_path, simulated_ocr_seconds, cancel_repeatedly
):
    """Model OCR durations without making the suite sleep for several minutes."""
    data_dir = tmp_path / "data"
    history_dir = data_dir / "history"
    history_dir.mkdir(parents=True)
    monkeypatch.setattr(api.config, "DATA_DIR", data_dir)
    monkeypatch.setattr(api, "HISTORY_DIR", history_dir)
    monkeypatch.setattr(
        api.config.SETTINGS,
        "status_refresh_timeout_seconds",
        100 if cancel_repeatedly else 0.03,
    )
    monkeypatch.setattr(api, "_ocr_memory_cache", {})

    status_date = api.current_status_date()
    post = {
        "post_id": "timeout-post",
        "text": "",
        "image": "https://example.test/timeout-post.jpg",
        "published_at": f"{status_date}T10:00:00+03:00",
    }
    monkeypatch.setattr(
        api,
        "fetch_latest_posts",
        lambda limit=20: asyncio.sleep(0, result=[post]),
    )
    image_bytes = b"image bytes whose digest identifies this exact post image"
    downloads = 0

    async def download(_url):
        nonlocal downloads
        downloads += 1
        image_path = tmp_path / f"image-{downloads}.jpg"
        image_path.write_bytes(image_bytes)
        return str(image_path)

    monkeypatch.setattr(api, "download_image", download)

    started = threading.Event()
    release = threading.Event()
    ocr_calls = 0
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

    async def wait_for_event(event, timeout):
        deadline = asyncio.get_running_loop().time() + timeout
        while not event.is_set():
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError("thread event was not set before timeout")
            await asyncio.sleep(0.001)

    def slow_ocr(_path):
        nonlocal ocr_calls
        ocr_calls += 1
        started.set()
        if not release.wait(timeout=2):
            raise TimeoutError("test OCR was not released")
        if simulated_ocr_seconds > ocr.TESSERACT_TIMEOUT_SECONDS:
            raise RuntimeError("Tesseract process timeout")
        return complete_ocr_result(status_date, {"1.1": ["08:00-12:00"]})

    monkeypatch.setattr(api, "extract_schedule_from_image", slow_ocr)
    monkeypatch.setattr(api, "is_group_schedule_active", lambda _parsed: True)
    monkeypatch.setattr(api.asyncio, "to_thread", run_in_worker_thread)

    redis_values = {}
    redis_ttls = {}

    async def redis_get(key):
        return redis_values.get(key)

    async def redis_set(key, value, ttl):
        redis_values[key] = value
        redis_ttls[key] = ttl
        return True

    monkeypatch.setattr(api._redis_store, "get_json", redis_get)
    monkeypatch.setattr(api._redis_store, "set_json", redis_set)

    refresh = asyncio.create_task(api.refresh_power_status_once())
    try:
        await wait_for_event(started, timeout=1)
        if cancel_repeatedly:
            refresh.cancel()
            refresh.cancel()
            with pytest.raises(asyncio.CancelledError):
                await refresh
        else:
            refresh_result = await asyncio.wait_for(refresh, timeout=1)
            assert refresh_result is False
        assert list(history_dir.glob("*.json")) == []
        assert (tmp_path / "image-1.jpg").exists()
        assert not api._ocr_gate.acquire(blocking=False)
    finally:
        release.set()
        if not refresh.done():
            refresh.cancel()
            await asyncio.gather(refresh, return_exceptions=True)

    deadline = time.monotonic() + 2
    while api._pending_ocr_tasks and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert not api._pending_ocr_tasks

    worker_threads[0].join(timeout=1)
    assert not worker_threads[0].is_alive()
    image_path = tmp_path / "image-1.jpg"
    assert not image_path.exists()
    assert api._ocr_gate.acquire(blocking=False)
    api._ocr_gate.release()
    assert not api._pending_ocr_tasks

    if simulated_ocr_seconds > ocr.TESSERACT_TIMEOUT_SECONDS:
        assert not list(history_dir.glob("*.json"))
        assert not redis_values
        return

    status_file = history_dir / f"{status_date}.json"
    assert status_file.exists()
    saved_record = json.loads(status_file.read_text(encoding="utf-8"))
    assert saved_record["status"]["date"] == status_date
    assert saved_record["published_at"] == post["published_at"]

    image_digest = hashlib.sha256(image_bytes).hexdigest()
    cache_key = api._ocr_cache_key(post, image_digest)
    assert redis_values[cache_key]["date"] == status_date
    assert redis_ttls[cache_key] == api.OCR_CACHE_TTL_SECONDS

    # A later refresh downloads the image to derive its digest, then reuses
    # OCR output without starting another Tesseract worker.
    result = await api._fetch_power_status()
    assert result.date == status_date
    assert ocr_calls == 1
    current_task = asyncio.current_task()
    pending_tasks = [task for task in asyncio.all_tasks() if task is not current_task]
    assert not pending_tasks


@pytest.mark.asyncio
async def test_redis_errors_do_not_discard_successful_ocr_or_local_status(monkeypatch, tmp_path):
    data_dir = tmp_path / "data"
    history_dir = data_dir / "history"
    history_dir.mkdir(parents=True)
    monkeypatch.setattr(api.config, "DATA_DIR", data_dir)
    monkeypatch.setattr(api, "HISTORY_DIR", history_dir)
    monkeypatch.setattr(api, "_ocr_memory_cache", {})
    status_date = api.current_status_date()
    post = {
        "post_id": "redis-error-post",
        "image": "https://example.test/redis-error-post.jpg",
        "published_at": f"{status_date}T10:00:00+03:00",
    }
    image_path = tmp_path / "redis-error.jpg"
    image_path.write_bytes(b"redis error image")

    async def redis_error(*_args, **_kwargs):
        raise ConnectionError("test Redis unavailable")

    async def successful_ocr(_path):
        return complete_ocr_result(status_date, {"1.1": ["08:00-12:00"]})

    monkeypatch.setattr(api._redis_store, "get_json", redis_error)
    monkeypatch.setattr(api._redis_store, "set_json", redis_error)
    monkeypatch.setattr(api, "extract_schedule_with_gate", successful_ocr)
    monkeypatch.setattr(api, "is_group_schedule_active", lambda _parsed: True)

    result = await api._process_image_post(post, str(image_path))

    assert result["date"] == status_date
    assert api._ocr_memory_cache
    saved = json.loads((history_dir / f"{status_date}.json").read_text(encoding="utf-8"))
    assert saved["status"]["date"] == status_date


@pytest.mark.asyncio
async def test_late_older_ocr_cannot_replace_newer_dated_status(monkeypatch, tmp_path):
    data_dir = tmp_path / "data"
    history_dir = data_dir / "history"
    history_dir.mkdir(parents=True)
    monkeypatch.setattr(api.config, "DATA_DIR", data_dir)
    monkeypatch.setattr(api, "HISTORY_DIR", history_dir)
    status_date = api.current_status_date()

    newer = {
        "type": "GROUP_SCHEDULE",
        "groups": api.build_group_state({"1.1": ["14:00-18:00"]}),
        "date": status_date,
        "confidence": 1.0,
    }
    assert await api.save_dated_status(newer, f"{status_date}T12:00:00+03:00")

    older = {
        "post_id": "older-post",
        "image": "https://example.test/older-post.jpg",
        "published_at": f"{status_date}T09:00:00+03:00",
    }
    image_path = tmp_path / "older.jpg"
    image_path.write_bytes(b"older image")

    monkeypatch.setattr(
        api,
        "_image_digest",
        lambda _path: hashlib.sha256(b"older image").hexdigest(),
    )
    monkeypatch.setattr(api._redis_store, "get_json", lambda _key: asyncio.sleep(0, result=None))
    monkeypatch.setattr(api._redis_store, "set_json", lambda *args: asyncio.sleep(0, result=True))
    monkeypatch.setattr(api, "is_group_schedule_active", lambda _parsed: True)

    async def old_ocr(_path):
        return complete_ocr_result(status_date, {"1.1": ["08:00-12:00"]})

    monkeypatch.setattr(api, "extract_schedule_with_gate", old_ocr)
    await api._process_image_post(older, str(image_path))

    record = json.loads((history_dir / f"{status_date}.json").read_text(encoding="utf-8"))
    assert record["published_at"] == f"{status_date}T12:00:00+03:00"
    assert record["status"]["groups"]["1.1"]["outages"] == ["14:00-18:00"]


@pytest.mark.asyncio
async def test_concurrent_dated_saves_preserve_newest_publication(monkeypatch, tmp_path):
    data_dir = tmp_path / "data"
    history_dir = data_dir / "history"
    history_dir.mkdir(parents=True)
    monkeypatch.setattr(api.config, "DATA_DIR", data_dir)
    monkeypatch.setattr(api, "HISTORY_DIR", history_dir)
    status_date = api.current_status_date()
    first_redis_read = asyncio.Event()
    calls = 0

    async def delayed_redis_get(_key):
        nonlocal calls
        calls += 1
        if calls == 1:
            first_redis_read.set()
            await asyncio.sleep(0.05)
        return None

    async def redis_set(*_args):
        return True

    monkeypatch.setattr(api._redis_store, "get_json", delayed_redis_get)
    monkeypatch.setattr(api._redis_store, "set_json", redis_set)
    older = {
        "type": "GROUP_SCHEDULE",
        "groups": api.build_group_state({"1.1": ["08:00-12:00"]}),
        "date": status_date,
    }
    newer = {
        "type": "GROUP_SCHEDULE",
        "groups": api.build_group_state({"1.1": ["14:00-18:00"]}),
        "date": status_date,
    }

    older_save = asyncio.create_task(api.save_dated_status(older, f"{status_date}T09:00:00+03:00"))
    await first_redis_read.wait()
    newer_save = asyncio.create_task(api.save_dated_status(newer, f"{status_date}T12:00:00+03:00"))
    await asyncio.gather(older_save, newer_save)

    record = json.loads((history_dir / f"{status_date}.json").read_text(encoding="utf-8"))
    assert record["published_at"] == f"{status_date}T12:00:00+03:00"
    assert record["status"]["groups"]["1.1"]["outages"] == ["14:00-18:00"]
