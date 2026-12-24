import asyncio
import os
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

import pytest

from app import api, ocr
from app.ocr import extract_intervals, fix_time, is_valid_interval


def test_fix_time_does_not_rewrite_1100_as_2000():
    assert fix_time("11", "00") == "11:00"


def test_extract_intervals_accepts_valid_non_template_minutes():
    assert extract_intervals("з 17:00 по 19:30") == ["17:00-19:30"]


def test_extract_intervals_keeps_partial_results_without_inventing_ranges():
    text = "з 17:00 по 19:30; з 25:00 по 26:00"

    assert extract_intervals(text) == ["17:00-19:30"]


def test_invalid_intervals_are_not_treated_as_outages():
    assert not is_valid_interval("25:00-26:00")
    assert not is_valid_interval("12:60-13:00")
    assert not is_valid_interval("19:30-17:00")
    assert not is_valid_interval("10:00-10:00")


def test_tesseract_timeout_kills_and_reaps_process():
    class FakeProcess:
        def __init__(self):
            self.returncode = None
            self.terminated = False
            self.killed = False
            self.wait_calls = 0

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            self.wait_calls += 1
            if timeout is not None:
                raise subprocess.TimeoutExpired("tesseract", timeout)
            return 1

        def kill(self):
            self.killed = True

    process = FakeProcess()
    ocr._terminate_tesseract_process(process, -1)

    assert process.terminated
    assert process.killed
    assert process.wait_calls == 2
    assert process.returncode == -1


def test_schedule_with_no_intervals_does_not_create_outage_data():
    assert extract_intervals("Електроенергія є") == []


def test_group_schedule_without_date_is_not_active():
    parsed = {
        "type": "GROUP_SCHEDULE",
        "date": None,
        "groups": {"1.1": {"outages": ["11:00-14:00"]}},
    }

    assert not api.is_group_schedule_active(parsed, now=datetime(2026, 6, 6, 10, 0))


@pytest.mark.asyncio
async def test_source_failure_does_not_create_daily_status(monkeypatch, tmp_path):
    async def fail_fetch():
        raise api.StatusRefreshUnavailable("source unavailable")

    monkeypatch.setattr(api, "_fetch_power_status", fail_fetch)
    monkeypatch.setattr(api, "_status_cache", None)
    monkeypatch.setattr(api, "_status_cache_time", 0)
    monkeypatch.setattr(api, "HISTORY_DIR", tmp_path / "history")
    api.HISTORY_DIR.mkdir()
    monkeypatch.setattr(api._redis_store, "get_json", lambda key: asyncio.sleep(0, result=None))
    monkeypatch.setattr(api, "FALLBACK_FILE", api.config.DATA_DIR / "missing-test-status.json")

    with pytest.raises(api.HTTPException) as error:
        await api.get_power_status()

    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_missing_ocr_date_is_not_saved_as_dated_status(monkeypatch, tmp_path):
    monkeypatch.setattr(api, "HISTORY_DIR", tmp_path / "history")
    api.HISTORY_DIR.mkdir()
    monkeypatch.setattr(api, "current_status_date", lambda: "2026-06-06")
    monkeypatch.setattr(
        api,
        "fetch_latest_posts",
        lambda limit=20: asyncio.sleep(
            0,
            result=[
                {
                    "text": "",
                    "image": "https://example.test/image.jpg",
                    "published_at": "2026-06-06T08:00:00+03:00",
                }
            ],
        ),
    )
    monkeypatch.setattr(api, "download_image", lambda url: asyncio.sleep(0, result="image.jpg"))
    monkeypatch.setattr(
        api,
        "extract_schedule_with_gate",
        lambda path: asyncio.sleep(
            0,
            result={
                "groups": {"1.1": ["11:00-14:00"]},
                "date": None,
                "confidence": {"date": 0.0, "groups": 0.9},
            },
        ),
    )

    with pytest.raises(api.StatusRefreshUnavailable):
        await api._fetch_power_status()

    assert list(api.HISTORY_DIR.glob("*.json")) == []


@pytest.mark.asyncio
async def test_ocr_cache_uses_image_digest_and_survives_redis_failure(monkeypatch, tmp_path):
    status_date = api.current_status_date()
    history_dir = tmp_path / "history"
    history_dir.mkdir()
    monkeypatch.setattr(api, "HISTORY_DIR", history_dir)
    monkeypatch.setattr(api.config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(api, "FALLBACK_FILE", tmp_path / "last_status.json")

    redis_data = {}

    async def redis_get(key):
        return redis_data.get(key)

    async def redis_set(key, value, _ttl):
        return False

    monkeypatch.setattr(api._redis_store, "get_json", redis_get)
    monkeypatch.setattr(api._redis_store, "set_json", redis_set)
    monkeypatch.setattr(api, "_ocr_memory_cache", {})
    monkeypatch.setattr(
        api,
        "fetch_latest_posts",
        lambda limit=20: asyncio.sleep(
            0,
            result=[
                {
                    "post_id": "42",
                    "text": "",
                    "image": "https://example.test/42.jpg",
                    "published_at": f"{status_date}T08:00:00+03:00",
                }
            ],
        ),
    )

    downloads = 0
    ocr_calls = 0
    image_contents = [b"first image", b"first image", b"updated image"]

    async def download(_url):
        nonlocal downloads
        content = image_contents[downloads]
        downloads += 1
        path = tmp_path / f"image-{downloads}.jpg"
        path.write_bytes(content)
        return str(path)

    async def extract(_path):
        nonlocal ocr_calls
        ocr_calls += 1
        return {
            "groups": {"1.1": ["00:00-23:59"]},
            "date": status_date,
            "confidence": {"date": 1.0, "groups": 1.0},
        }

    monkeypatch.setattr(api, "download_image", download)
    monkeypatch.setattr(api, "extract_schedule_with_gate", extract)

    await api._fetch_power_status()
    await api._fetch_power_status()
    await api._fetch_power_status()

    assert downloads == 3
    assert ocr_calls == 2
    assert api._ocr_memory_cache


@pytest.mark.asyncio
async def test_valid_status_is_saved_before_a_later_slow_ocr(monkeypatch):
    status_date = api.current_status_date()
    saved = asyncio.Event()
    release_slow_ocr = asyncio.Event()
    ocr_calls = 0

    monkeypatch.setattr(
        api,
        "fetch_latest_posts",
        lambda limit=20: asyncio.sleep(
            0,
            result=[
                {
                    "post_id": "new",
                    "text": "",
                    "image": "https://example.test/new.jpg",
                    "published_at": f"{status_date}T10:00:00+03:00",
                },
                {
                    "post_id": "old",
                    "text": "",
                    "image": "https://example.test/old.jpg",
                    "published_at": f"{status_date}T09:00:00+03:00",
                },
            ],
        ),
    )
    monkeypatch.setattr(
        api,
        "download_image",
        lambda url: asyncio.sleep(0, result=url),
    )
    monkeypatch.setattr(api, "_image_digest", lambda path: path)
    monkeypatch.setattr(api, "_ocr_memory_cache", {})
    monkeypatch.setattr(api._redis_store, "get_json", lambda key: asyncio.sleep(0, result=None))
    monkeypatch.setattr(api._redis_store, "set_json", lambda *args: asyncio.sleep(0, result=False))
    monkeypatch.setattr(api, "is_group_schedule_active", lambda parsed: True)
    monkeypatch.setattr(api, "load_dated_status", lambda date: asyncio.sleep(0, result=None))

    async def save_dated_status(_parsed, _published_at):
        saved.set()
        return True

    async def extract(_path):
        nonlocal ocr_calls
        ocr_calls += 1
        if ocr_calls == 2:
            await release_slow_ocr.wait()
        return {
            "groups": {"1.1": ["00:00-23:59"]},
            "date": status_date,
            "confidence": {"date": 1.0, "groups": 1.0},
        }

    monkeypatch.setattr(api, "save_dated_status", save_dated_status)
    monkeypatch.setattr(api, "extract_schedule_with_gate", extract)

    task = asyncio.create_task(api._fetch_power_status())
    await asyncio.wait_for(saved.wait(), timeout=1)
    assert not task.done()
    release_slow_ocr.set()
    await task


@pytest.mark.asyncio
async def test_ocr_cancellation_waits_for_worker_before_releasing_gate(monkeypatch, tmp_path):
    image_path = tmp_path / "image.jpg"
    image_path.write_bytes(b"image")
    started = threading.Event()
    release = threading.Event()

    def slow_ocr(_path):
        started.set()
        release.wait(timeout=2)
        return None

    monkeypatch.setattr(api, "extract_schedule_from_image", slow_ocr)
    task = asyncio.create_task(api.extract_schedule_with_gate(str(image_path)))
    assert await asyncio.wait_for(asyncio.to_thread(started.wait), timeout=1)

    task.cancel()
    assert api._ocr_gate.locked()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)
    assert not api._ocr_gate.locked()


@pytest.mark.asyncio
async def test_ocr_lock_release_failure_does_not_leave_worker_task(monkeypatch, tmp_path):
    image_path = tmp_path / "image.jpg"
    image_path.write_bytes(b"image")

    monkeypatch.setattr(type(api._redis_store), "enabled", property(lambda _self: True))
    monkeypatch.setattr(
        api._redis_store,
        "acquire_lock",
        lambda *_args: asyncio.sleep(0, result=True),
    )
    monkeypatch.setattr(
        api._redis_store,
        "release_lock",
        lambda *_args: asyncio.sleep(0, result=None),
    )
    monkeypatch.setattr(
        api._redis_store,
        "renew_lock",
        lambda *_args: asyncio.sleep(0, result=True),
    )
    monkeypatch.setattr(api, "extract_schedule_from_image", lambda _path: None)

    assert await api.extract_schedule_with_gate(str(image_path)) is None
    await api.drain_pending_ocr_tasks()
    assert not api._pending_ocr_tasks


@pytest.mark.asyncio
async def test_ocr_exception_releases_owned_resources(monkeypatch, tmp_path):
    image_path = tmp_path / "failed-ocr.jpg"
    image_path.write_bytes(b"image")

    def fail_ocr(_path):
        raise RuntimeError("OCR failed")

    monkeypatch.setattr(api, "extract_schedule_from_image", fail_ocr)
    with pytest.raises(RuntimeError, match="OCR failed"):
        await api.extract_schedule_with_gate(str(image_path))

    assert not api._ocr_gate.locked()
    assert not image_path.exists()
    assert not api._pending_ocr_tasks


@pytest.mark.asyncio
async def test_ocr_wrapper_releases_gate_exactly_once(monkeypatch, tmp_path):
    class CountingGate:
        def __init__(self):
            self._lock = threading.Lock()
            self.release_count = 0

        def acquire(self, blocking=False):
            return self._lock.acquire(blocking=blocking)

        def release(self):
            self.release_count += 1
            self._lock.release()

        def locked(self):
            return self._lock.locked()

    gate = CountingGate()
    image_path = tmp_path / "single-release.jpg"
    image_path.write_bytes(b"image")
    monkeypatch.setattr(api, "_ocr_gate", gate)
    monkeypatch.setattr(api, "extract_schedule_from_image", lambda _path: None)

    assert await api.extract_schedule_with_gate(str(image_path)) is None

    assert gate.release_count == 1
    assert not gate.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_creation", [1, 2])
async def test_ocr_task_creation_failure_closes_coroutines_and_releases_resources(
    monkeypatch, tmp_path, failed_creation
):
    image_path = tmp_path / "task-creation.jpg"
    image_path.write_bytes(b"image")
    creations = 0
    original_create_task = asyncio.create_task

    async def acquire(_key, _token, _lease):
        return True

    async def release(_key, _token):
        return True

    async def renew(_key, _token, _lease):
        return True

    def create_task(coro, *args, **kwargs):
        nonlocal creations
        creations += 1
        if creations == failed_creation:
            raise RuntimeError("task creation failed")
        return original_create_task(coro, *args, **kwargs)

    monkeypatch.setattr(type(api._redis_store), "enabled", property(lambda _self: True))
    monkeypatch.setattr(api._redis_store, "acquire_lock", acquire)
    monkeypatch.setattr(api._redis_store, "release_lock", release)
    monkeypatch.setattr(api._redis_store, "renew_lock", renew)
    monkeypatch.setattr(api.asyncio, "create_task", create_task)

    with pytest.raises(RuntimeError, match="task creation failed"):
        await api.extract_schedule_with_gate(str(image_path))

    assert not api._ocr_gate.locked()
    assert not image_path.exists()
    assert not api._pending_ocr_tasks


@pytest.mark.asyncio
async def test_wrapper_creation_failure_keeps_gate_until_coordination_cleanup(
    monkeypatch, tmp_path
):
    class CountingGate:
        def __init__(self):
            self._lock = threading.Lock()
            self.acquire_count = 0
            self.release_count = 0

        def acquire(self, blocking=False):
            self.acquire_count += 1
            return self._lock.acquire(blocking=blocking)

        def release(self):
            self.release_count += 1
            self._lock.release()

        def locked(self):
            return self._lock.locked()

    gate = CountingGate()
    image_path = tmp_path / "wrapper-create-failure.jpg"
    second_path = tmp_path / "second-wrapper-create-failure.jpg"
    image_path.write_bytes(b"image")
    second_path.write_bytes(b"image")
    release_started = asyncio.Event()
    allow_release = asyncio.Event()
    release_calls = 0
    original_create_task = asyncio.create_task
    unstarted_wrapper = None

    async def acquire(_key, _lease):
        return True, object()

    async def blocked_coordination_release(_key, _token):
        nonlocal release_calls
        release_calls += 1
        release_started.set()
        await allow_release.wait()

    def fail_wrapper_creation(coro, *args, **kwargs):
        nonlocal unstarted_wrapper
        if getattr(coro, "cr_code", None) is api._run_ocr_job_with_lock.__code__:
            unstarted_wrapper = coro
            raise RuntimeError("wrapper task creation failed")
        return original_create_task(coro, *args, **kwargs)

    monkeypatch.setattr(api, "_ocr_gate", gate)
    monkeypatch.setattr(api, "_acquire_distributed_lock", acquire)
    monkeypatch.setattr(api, "_release_coordination_lock", blocked_coordination_release)
    monkeypatch.setattr(api.asyncio, "create_task", fail_wrapper_creation)

    request = original_create_task(api.extract_schedule_with_gate(str(image_path)))
    try:
        await release_started.wait()
        assert gate.locked()
        assert unstarted_wrapper is not None and unstarted_wrapper.cr_frame is None

        assert await api.extract_schedule_with_gate(str(second_path)) is None
        assert gate.acquire_count == 2
        assert gate.release_count == 0
        assert release_calls == 1
        assert not second_path.exists()
    finally:
        allow_release.set()

    with pytest.raises(RuntimeError, match="wrapper task creation failed"):
        await request

    assert not gate.locked()
    assert gate.release_count == 1
    assert release_calls == 1
    assert not image_path.exists()
    assert not api._pending_ocr_tasks


@pytest.mark.asyncio
async def test_wrapper_creation_error_survives_coordination_release_error(
    monkeypatch, tmp_path
):
    class CountingGate:
        def __init__(self):
            self._lock = threading.Lock()
            self.release_count = 0

        def acquire(self, blocking=False):
            return self._lock.acquire(blocking=blocking)

        def release(self):
            self.release_count += 1
            self._lock.release()

        def locked(self):
            return self._lock.locked()

    gate = CountingGate()
    image_path = tmp_path / "release-error.jpg"
    image_path.write_bytes(b"image")
    original_create_task = asyncio.create_task
    release_calls = 0

    async def acquire(_key, _lease):
        return True, object()

    async def fail_coordination_release(_key, _token):
        nonlocal release_calls
        release_calls += 1
        raise RuntimeError("coordination release failed")

    def fail_wrapper_creation(coro, *args, **kwargs):
        if getattr(coro, "cr_code", None) is api._run_ocr_job_with_lock.__code__:
            raise RuntimeError("wrapper task creation failed")
        return original_create_task(coro, *args, **kwargs)

    monkeypatch.setattr(api, "_ocr_gate", gate)
    monkeypatch.setattr(api, "_acquire_distributed_lock", acquire)
    monkeypatch.setattr(api, "_release_coordination_lock", fail_coordination_release)
    monkeypatch.setattr(api.asyncio, "create_task", fail_wrapper_creation)

    with pytest.raises(RuntimeError, match="wrapper task creation failed"):
        await api.extract_schedule_with_gate(str(image_path))

    assert release_calls == 1
    assert gate.release_count == 1
    assert not gate.locked()
    assert not image_path.exists()
    assert not api._pending_ocr_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("cancellation_count", [1, 2])
async def test_wrapper_creation_cleanup_cancellation_releases_local_resources(
    monkeypatch, tmp_path, cancellation_count
):
    class CountingGate:
        def __init__(self):
            self._lock = threading.Lock()
            self.release_count = 0

        def acquire(self, blocking=False):
            return self._lock.acquire(blocking=blocking)

        def release(self):
            self.release_count += 1
            self._lock.release()

        def locked(self):
            return self._lock.locked()

    gate = CountingGate()
    image_path = tmp_path / "cleanup-cancel.jpg"
    image_path.write_bytes(b"image")
    release_started = asyncio.Event()
    allow_release = asyncio.Event()
    release_finished = asyncio.Event()
    release_calls = 0
    original_create_task = asyncio.create_task
    cleanup_task = None

    async def acquire(_key, _lease):
        return True, object()

    async def blocked_coordination_release(_key, _token):
        nonlocal cleanup_task
        nonlocal release_calls
        release_calls += 1
        cleanup_task = asyncio.current_task()
        release_started.set()
        await allow_release.wait()
        release_finished.set()

    def fail_wrapper_creation(coro, *args, **kwargs):
        if getattr(coro, "cr_code", None) is api._run_ocr_job_with_lock.__code__:
            raise RuntimeError("wrapper task creation failed")
        return original_create_task(coro, *args, **kwargs)

    monkeypatch.setattr(api, "_ocr_gate", gate)
    monkeypatch.setattr(api, "_acquire_distributed_lock", acquire)
    monkeypatch.setattr(api, "_release_coordination_lock", blocked_coordination_release)
    monkeypatch.setattr(api.asyncio, "create_task", fail_wrapper_creation)

    request = original_create_task(api.extract_schedule_with_gate(str(image_path)))
    await release_started.wait()
    assert gate.locked()
    for _ in range(cancellation_count):
        request.cancel()
        cancellation_checkpoint = asyncio.Event()
        asyncio.get_running_loop().call_soon(cancellation_checkpoint.set)
        await cancellation_checkpoint.wait()
        assert not request.done()
        assert gate.locked()
        assert gate.release_count == 0
        assert not release_finished.is_set()

    allow_release.set()
    with pytest.raises(asyncio.CancelledError):
        await request

    assert release_finished.is_set()
    assert cleanup_task is not None and cleanup_task.done()
    assert release_calls == 1
    assert gate.release_count == 1
    assert not gate.locked()
    assert not image_path.exists()
    assert not api._pending_ocr_tasks


@pytest.mark.asyncio
async def test_wrapper_creation_cleanup_task_cancellation_is_not_caller_cancellation(
    monkeypatch, tmp_path
):
    class CountingGate:
        def __init__(self):
            self._lock = threading.Lock()
            self.release_count = 0

        def acquire(self, blocking=False):
            return self._lock.acquire(blocking=blocking)

        def release(self):
            self.release_count += 1
            self._lock.release()

        def locked(self):
            return self._lock.locked()

    gate = CountingGate()
    image_path = tmp_path / "independent-cleanup-cancel.jpg"
    image_path.write_bytes(b"image")
    release_started = asyncio.Event()
    release_calls = 0
    cleanup_task = None
    original_create_task = asyncio.create_task

    async def acquire(_key, _lease):
        return True, object()

    async def blocked_release(_key, _token):
        nonlocal cleanup_task, release_calls
        release_calls += 1
        cleanup_task = asyncio.current_task()
        release_started.set()
        await asyncio.Event().wait()

    def fail_wrapper_creation(coro, *args, **kwargs):
        if getattr(coro, "cr_code", None) is api._run_ocr_job_with_lock.__code__:
            raise RuntimeError("wrapper task creation failed")
        return original_create_task(coro, *args, **kwargs)

    monkeypatch.setattr(api, "_ocr_gate", gate)
    monkeypatch.setattr(api, "_acquire_distributed_lock", acquire)
    monkeypatch.setattr(api, "_release_coordination_lock", blocked_release)
    monkeypatch.setattr(api.asyncio, "create_task", fail_wrapper_creation)

    request = original_create_task(api.extract_schedule_with_gate(str(image_path)))
    await release_started.wait()
    assert cleanup_task is not None
    cleanup_task.cancel()
    cancellation_checkpoint = asyncio.Event()
    asyncio.get_running_loop().call_soon(cancellation_checkpoint.set)
    await cancellation_checkpoint.wait()

    with pytest.raises(RuntimeError, match="wrapper task creation failed"):
        await request

    assert cleanup_task.done() and cleanup_task.cancelled()
    assert release_calls == 1
    assert gate.release_count == 1
    assert not gate.locked()
    assert not image_path.exists()
    assert not api._pending_ocr_tasks


@pytest.mark.asyncio
async def test_wrapper_cleanup_uses_same_coroutine_with_loop_task_fallback(
    monkeypatch, tmp_path
):
    class CountingGate:
        def __init__(self):
            self._lock = threading.Lock()
            self.release_count = 0

        def acquire(self, blocking=False):
            return self._lock.acquire(blocking=blocking)

        def release(self):
            self.release_count += 1
            self._lock.release()

        def locked(self):
            return self._lock.locked()

    gate = CountingGate()
    image_path = tmp_path / "cleanup-task-fallback.jpg"
    image_path.write_bytes(b"image")
    release_calls = 0
    failed_cleanup_coroutines = []
    original_create_task = asyncio.create_task

    async def acquire(_key, _lease):
        return True, object()

    async def release(_key, _token):
        nonlocal release_calls
        release_calls += 1

    def fail_standard_cleanup_task(coro, *args, **kwargs):
        if getattr(coro, "cr_code", None) is api._run_ocr_job_with_lock.__code__:
            raise RuntimeError("wrapper task creation failed")
        if getattr(coro, "cr_code", None) is release.__code__:
            failed_cleanup_coroutines.append(coro)
            raise RuntimeError("standard cleanup task creation failed")
        return original_create_task(coro, *args, **kwargs)

    monkeypatch.setattr(api, "_ocr_gate", gate)
    monkeypatch.setattr(api, "_acquire_distributed_lock", acquire)
    monkeypatch.setattr(api, "_release_coordination_lock", release)
    monkeypatch.setattr(api.asyncio, "create_task", fail_standard_cleanup_task)

    with pytest.raises(RuntimeError, match="wrapper task creation failed"):
        await api.extract_schedule_with_gate(str(image_path))

    assert release_calls == 1
    assert len(failed_cleanup_coroutines) == 1
    assert failed_cleanup_coroutines[0].cr_frame is None
    assert gate.release_count == 1
    assert not gate.locked()
    assert not image_path.exists()
    assert not api._pending_ocr_tasks


@pytest.mark.asyncio
async def test_inline_cleanup_cancellation_logs_uncertain_coordination_lock(
    monkeypatch, tmp_path, caplog
):
    class CountingGate:
        def __init__(self):
            self._lock = threading.Lock()
            self.release_count = 0

        def acquire(self, blocking=False):
            return self._lock.acquire(blocking=blocking)

        def release(self):
            self.release_count += 1
            self._lock.release()

        def locked(self):
            return self._lock.locked()

    class FailingLoopTaskFactory:
        def __init__(self):
            self.create_task_calls = 0
            self.coroutines = []

        def create_task(self, coro):
            self.create_task_calls += 1
            self.coroutines.append(coro)
            raise RuntimeError("loop task creation failed")

    gate = CountingGate()
    image_path = tmp_path / "inline-cleanup-cancel.jpg"
    image_path.write_bytes(b"image")
    release_started = asyncio.Event()
    allow_release = asyncio.Event()
    cleanup_coroutine_finished = asyncio.Event()
    cleanup_calls = 0
    task_creation_attempts = 0
    wrapper_coroutines = []
    cleanup_coroutines = []
    failing_loop_task_factory = FailingLoopTaskFactory()
    real_loop = asyncio.get_running_loop()

    async def acquire(_key, _lease):
        return True, object()

    async def blocked_release(_key, _token):
        nonlocal cleanup_calls
        cleanup_calls += 1
        release_started.set()
        try:
            await allow_release.wait()
        finally:
            cleanup_coroutine_finished.set()

    def fail_both_task_factories(coro, *args, **kwargs):
        nonlocal task_creation_attempts
        task_creation_attempts += 1
        if task_creation_attempts == 1:
            wrapper_coroutines.append(coro)
            raise RuntimeError("wrapper task creation failed")
        if task_creation_attempts == 2:
            cleanup_coroutines.append(coro)
            raise RuntimeError("asyncio task creation failed")
        return real_loop.create_task(coro, *args, **kwargs)

    class AsyncioProxy:
        def create_task(self, coro, *args, **kwargs):
            return fail_both_task_factories(coro, *args, **kwargs)

        def get_running_loop(self):
            return failing_loop_task_factory

        def __getattr__(self, name):
            return getattr(asyncio, name)

    monkeypatch.setattr(api, "_ocr_gate", gate)
    monkeypatch.setattr(api, "_acquire_distributed_lock", acquire)
    monkeypatch.setattr(api, "_release_coordination_lock", blocked_release)
    monkeypatch.setattr(api, "asyncio", AsyncioProxy())

    request = real_loop.create_task(api.extract_schedule_with_gate(str(image_path)))
    await release_started.wait()
    assert task_creation_attempts == 2
    assert len(wrapper_coroutines) == 1
    assert wrapper_coroutines[0].cr_frame is None
    assert len(cleanup_coroutines) == 1
    assert failing_loop_task_factory.create_task_calls == 1
    assert failing_loop_task_factory.coroutines[0] is cleanup_coroutines[0]
    assert cleanup_coroutines[0].cr_await is not None
    assert gate.locked()

    request.cancel()
    checkpoint = asyncio.Event()
    real_loop.call_soon(checkpoint.set)
    await checkpoint.wait()
    with pytest.raises(asyncio.CancelledError):
        await request

    assert cleanup_calls == 1
    assert cleanup_coroutines[0].cr_frame is None
    assert cleanup_coroutine_finished.is_set()
    assert not allow_release.is_set()
    assert gate.release_count == 1
    assert not gate.locked()
    assert not image_path.exists()
    assert not api._pending_ocr_tasks
    assert "coordination lock may remain held" in caplog.text


@pytest.mark.asyncio
async def test_ocr_lease_is_renewed_until_worker_finishes(monkeypatch, tmp_path):
    image_path = tmp_path / "image.jpg"
    image_path.write_bytes(b"image")
    renewals = 0

    async def acquire(_key, _token, _lease):
        return True

    async def renew(_key, _token, _lease):
        nonlocal renewals
        renewals += 1
        return True

    async def release(_key, _token):
        return True

    def slow_ocr(_path):
        time.sleep(0.08)
        return None

    monkeypatch.setattr(type(api._redis_store), "enabled", property(lambda _self: True))
    monkeypatch.setattr(api._redis_store, "acquire_lock", acquire)
    monkeypatch.setattr(api._redis_store, "renew_lock", renew)
    monkeypatch.setattr(api._redis_store, "release_lock", release)
    monkeypatch.setattr(api, "OCR_LOCK_RENEW_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(api, "extract_schedule_from_image", slow_ocr)

    assert await api.extract_schedule_with_gate(str(image_path)) is None
    assert renewals >= 1


@pytest.mark.asyncio
async def test_drain_pending_ocr_tasks_has_a_bounded_wait(monkeypatch):
    pending = asyncio.create_task(asyncio.sleep(1))
    api._pending_ocr_tasks.add(pending)
    monkeypatch.setattr(api, "OCR_DRAIN_TIMEOUT_SECONDS", 0.01)

    await api.drain_pending_ocr_tasks()

    assert not pending.done()
    pending.cancel()
    await asyncio.gather(pending, return_exceptions=True)
    api._pending_ocr_tasks.discard(pending)


@pytest.mark.asyncio
async def test_cancellation_during_redis_acquire_releases_local_gate(monkeypatch, tmp_path):
    image_path = tmp_path / "image.jpg"
    image_path.write_bytes(b"image")
    acquire_started = asyncio.Event()
    release_acquire = asyncio.Event()

    async def blocked_acquire(_key, _token, _lease):
        acquire_started.set()
        await release_acquire.wait()
        return True

    monkeypatch.setattr(type(api._redis_store), "enabled", property(lambda _self: True))
    monkeypatch.setattr(api._redis_store, "acquire_lock", blocked_acquire)

    task = asyncio.create_task(api.extract_schedule_with_gate(str(image_path)))
    await acquire_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not api._ocr_gate.locked()
    release_acquire.set()


def test_file_lock_blocks_an_independent_python_process(tmp_path):
    key = f"test-file-lock-{uuid.uuid4().hex}"
    script = (
        "import sys; from app.api import _try_acquire_file_lock, _release_file_lock; "
        f"h=_try_acquire_file_lock({key!r}); print(bool(h), flush=True); "
        "sys.stdin.readline(); _release_file_lock(h) if h else None"
    )
    env = os.environ.copy()
    env.pop("REDIS_URL", None)
    env["PYTHONPATH"] = os.getcwd()
    first = subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=os.getcwd(),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert first.stdout.readline().strip() == "True"
        second = subprocess.run(
            [sys.executable, "-c", script],
            cwd=os.getcwd(),
            env=env,
            input="\n",
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert second.stdout.strip() == "False"
    finally:
        if first.stdin is not None:
            first.stdin.write("\n")
            first.stdin.close()
        first.wait(timeout=10)


def test_file_lock_size_does_not_grow_after_repeated_acquire_release():
    key = f"file-lock-size-{uuid.uuid4().hex}"
    handle = api._try_acquire_file_lock(key)
    assert handle is not None
    lock_path = Path(handle.name)
    initial_size = lock_path.stat().st_size
    api._release_file_lock(handle)

    for _ in range(20):
        handle = api._try_acquire_file_lock(key)
        assert handle is not None
        api._release_file_lock(handle)

    assert lock_path.stat().st_size == initial_size == 1


@pytest.mark.asyncio
async def test_shutdown_drain_timeout_keeps_ocr_resources_until_worker_finishes(
    monkeypatch, tmp_path
):
    image_path = tmp_path / "image.jpg"
    image_path.write_bytes(b"image")
    started = threading.Event()
    release = threading.Event()

    def slow_ocr(_path):
        started.set()
        release.wait(timeout=2)
        return None

    monkeypatch.setattr(api, "extract_schedule_from_image", slow_ocr)
    monkeypatch.setattr(api, "OCR_DRAIN_TIMEOUT_SECONDS", 0.01)
    task = asyncio.create_task(api.extract_schedule_with_gate(str(image_path)))
    assert await asyncio.wait_for(asyncio.to_thread(started.wait), timeout=1)

    await api.drain_pending_ocr_tasks()
    assert api._ocr_gate.locked()
    assert api._try_acquire_file_lock("ocr:global") is None

    release.set()
    await task
    assert not api._ocr_gate.locked()


@pytest.mark.asyncio
async def test_redis_release_exception_still_releases_file_lock(monkeypatch, tmp_path):
    image_path = tmp_path / "image.jpg"
    image_path.write_bytes(b"image")

    async def acquire(_key, _token, _lease):
        return True

    async def release(_key, _token):
        raise RuntimeError("redis release failed")

    async def renew(_key, _token, _lease):
        return True

    monkeypatch.setattr(type(api._redis_store), "enabled", property(lambda _self: True))
    monkeypatch.setattr(api._redis_store, "acquire_lock", acquire)
    monkeypatch.setattr(api._redis_store, "release_lock", release)
    monkeypatch.setattr(api._redis_store, "renew_lock", renew)
    monkeypatch.setattr(api, "extract_schedule_from_image", lambda _path: None)

    assert await api.extract_schedule_with_gate(str(image_path)) is None
    assert await api.extract_schedule_with_gate(str(image_path)) is None


@pytest.mark.asyncio
async def test_heartbeat_exception_marks_lease_lost(monkeypatch):
    lost = asyncio.Event()
    stop = asyncio.Event()

    async def failing_renew(_key, _token, _lease):
        raise RuntimeError("redis heartbeat failed")

    monkeypatch.setattr(api._redis_store, "renew_lock", failing_renew)
    monkeypatch.setattr(api, "OCR_LOCK_RENEW_INTERVAL_SECONDS", 0.01)

    await api._renew_redis_lock_until(stop, lost, "ocr:global", "owner", 1, "OCR")
    assert lost.is_set()


@pytest.mark.asyncio
async def test_ocr_result_is_discarded_after_lease_expiry(monkeypatch, tmp_path):
    image_path = tmp_path / "image.jpg"
    image_path.write_bytes(b"image")

    async def acquire(_key, _token, _lease):
        return True

    async def renew(_key, _token, _lease):
        return False

    async def release(_key, _token):
        return True

    def slow_ocr(_path):
        time.sleep(0.05)
        return {"type": "GROUP_SCHEDULE", "date": "2099-01-01", "groups": {"1.1": {}}}

    monkeypatch.setattr(type(api._redis_store), "enabled", property(lambda _self: True))
    monkeypatch.setattr(api._redis_store, "acquire_lock", acquire)
    monkeypatch.setattr(api._redis_store, "renew_lock", renew)
    monkeypatch.setattr(api._redis_store, "release_lock", release)
    monkeypatch.setattr(api, "OCR_LOCK_RENEW_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(api, "extract_schedule_from_image", slow_ocr)

    assert await api.extract_schedule_with_gate(str(image_path)) is None


@pytest.mark.asyncio
async def test_cancellation_during_release_still_unlocks_file(monkeypatch):
    key = f"release-cancel-{uuid.uuid4().hex}"
    handle = api._try_acquire_file_lock(key)
    assert handle is not None
    release_started = asyncio.Event()

    async def blocked_release(_key, _token):
        release_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(api._redis_store, "release_lock", blocked_release)
    task = asyncio.create_task(api._release_coordination_lock(key, ("owner", handle)))
    await release_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    replacement = api._try_acquire_file_lock(key)
    assert replacement is not None
    api._release_file_lock(replacement)


@pytest.mark.asyncio
async def test_ocr_gate_stays_owned_while_coordination_lock_release_is_blocked(
    monkeypatch, tmp_path
):
    image_path = tmp_path / "first.jpg"
    second_image_path = tmp_path / "second.jpg"
    image_path.write_bytes(b"synthetic image")
    second_image_path.write_bytes(b"synthetic image")

    # Виявляємо залишений стан до початку цього тесту.
    assert not api._ocr_gate.locked()
    assert not api._pending_ocr_tasks

    release_started = asyncio.Event()
    allow_redis_release = asyncio.Event()
    ocr_started = asyncio.Event()
    ocr_calls = 0

    def assert_file_lock_is_held():
        probe = api._try_acquire_file_lock(api.OCR_LOCK_KEY)
        if probe is not None:
            api._release_file_lock(probe)
            pytest.fail("Очікувався захоплений файловий lock")

    async def acquire_lock(_key, _token, _lease):
        return True

    async def blocked_release_lock(_key, _token):
        release_started.set()
        await asyncio.wait_for(allow_redis_release.wait(), timeout=5)
        return True

    async def renew_lock(_key, _token, _lease):
        return True

    def synthetic_ocr(_path):
        nonlocal ocr_calls
        ocr_calls += 1
        ocr_started.set()
        return None

    monkeypatch.setattr(
        type(api._redis_store),
        "enabled",
        property(lambda _self: True),
    )
    monkeypatch.setattr(api._redis_store, "acquire_lock", acquire_lock)
    monkeypatch.setattr(api._redis_store, "release_lock", blocked_release_lock)
    monkeypatch.setattr(api._redis_store, "renew_lock", renew_lock)
    monkeypatch.setattr(api, "extract_schedule_from_image", synthetic_ocr)

    first_task = asyncio.create_task(
        api.extract_schedule_with_gate(str(image_path))
    )

    try:
        await asyncio.wait_for(ocr_started.wait(), timeout=5)
        await asyncio.wait_for(release_started.wait(), timeout=5)

        # OCR завершився, але Redis release навмисно затриманий.
        assert api._ocr_gate.locked()
        assert_file_lock_is_held()

        # Другий запит відхиляється на локальному gate.
        assert await asyncio.wait_for(
            api.extract_schedule_with_gate(str(second_image_path)),
            timeout=5,
        ) is None

        assert ocr_calls == 1
        assert not second_image_path.exists()
        assert api._ocr_gate.locked()
        assert_file_lock_is_held()
    finally:
        # Розблоковуємо release, навіть якщо перевірка вище завершилася помилкою.
        allow_redis_release.set()
        await asyncio.wait_for(first_task, timeout=5)

    assert not api._ocr_gate.locked()

    replacement_lock = api._try_acquire_file_lock(api.OCR_LOCK_KEY)
    assert replacement_lock is not None
    api._release_file_lock(replacement_lock)

    assert not image_path.exists()
    assert not second_image_path.exists()
    assert not api._pending_ocr_tasks
