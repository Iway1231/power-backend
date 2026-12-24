import asyncio
import logging
import os
import threading

import pytest

from app import api


@pytest.mark.asyncio
async def test_pending_image_is_retried_without_another_ocr_request(
    monkeypatch, tmp_path
):
    image_path = tmp_path / "eventual-cleanup.jpg"
    image_path.write_bytes(b"test image")
    attempts = 0
    original_unlink = os.unlink

    async def no_redis_get(_key):
        return None

    async def no_redis_set(_key, _value, _ttl):
        return False

    async def posts(**_kwargs):
        return [{"text": "", "image": "https://example.test/image.jpg"}]

    async def download(_url):
        return str(image_path)

    def transient_unlink(path):
        nonlocal attempts
        if os.fspath(path) == str(image_path):
            attempts += 1
            if attempts < 3:
                raise PermissionError("simulated temporary denial")
        return original_unlink(path)

    monkeypatch.setattr(api._redis_store, "get_json", no_redis_get)
    monkeypatch.setattr(api._redis_store, "set_json", no_redis_set)
    monkeypatch.setattr(api, "fetch_latest_posts", posts)
    monkeypatch.setattr(api, "download_image", download)
    monkeypatch.setattr(api, "extract_schedule_from_image", lambda _path: None)
    monkeypatch.setattr(api.os, "unlink", transient_unlink)

    try:
        with pytest.raises(api.StatusRefreshUnavailable):
            await api._fetch_power_status()

        deadline = asyncio.get_running_loop().time() + 2.5
        while image_path.exists() and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.02)

        assert attempts >= 3
        assert not image_path.exists()
        assert str(image_path) not in api._ocr_pending_images
    finally:
        monkeypatch.setattr(api.os, "unlink", original_unlink)
        if image_path.exists():
            original_unlink(image_path)


@pytest.mark.asyncio
async def test_persistent_unlink_errors_have_bounded_retries(
    monkeypatch, tmp_path
):
    image_path = tmp_path / "persistent-cleanup-error.jpg"
    image_path.write_bytes(b"test image")
    original_unlink = os.unlink
    attempts = 0

    def deny_target(path):
        nonlocal attempts
        if os.fspath(path) == str(image_path):
            attempts += 1
            raise PermissionError("simulated persistent denial")
        return original_unlink(path)

    monkeypatch.setattr(api.os, "unlink", deny_target)
    api._remove_ocr_image(str(image_path))
    cleanup_task = api._ocr_cleanup_task
    assert cleanup_task is not None
    await cleanup_task

    assert attempts == 1 + len(api._ocr_cleanup_retry_delays)
    assert image_path.exists()
    assert str(image_path) in api._ocr_pending_images

    monkeypatch.setattr(api.os, "unlink", original_unlink)
    await api.cleanup_pending_ocr_images()
    assert not image_path.exists()
    assert str(image_path) not in api._ocr_pending_images


def test_retry_removes_stale_pending_entry_when_file_is_already_missing(tmp_path):
    missing_path = str(tmp_path / "already-missing.jpg")
    api._ocr_pending_images.add(missing_path)

    api._retry_pending_ocr_image_cleanup()

    assert missing_path not in api._ocr_pending_images


@pytest.mark.asyncio
async def test_to_thread_creation_failure_releases_ocr_gate(monkeypatch, tmp_path):
    image_path = tmp_path / "to-thread-create-failure.jpg"
    image_path.write_bytes(b"test image")

    def fail_to_thread(_function):
        raise RuntimeError("to_thread creation failed")

    monkeypatch.setattr(api, "to_thread", fail_to_thread)
    try:
        with pytest.raises(RuntimeError, match="to_thread creation failed"):
            await api.extract_schedule_with_gate(str(image_path))
        assert not api._ocr_gate.locked()
    finally:
        if api._ocr_gate.locked():
            api._ocr_gate.release()


@pytest.mark.asyncio
async def test_create_task_failure_closes_worker_coroutine_and_releases_gate(
    monkeypatch, tmp_path
):
    image_path = tmp_path / "create-task-failure.jpg"
    image_path.write_bytes(b"test image")
    created_coroutines = []

    async def worker_coroutine(_function):
        return None

    def make_worker_coroutine(function):
        coroutine = worker_coroutine(function)
        created_coroutines.append(coroutine)
        return coroutine

    def fail_create_task(coroutine):
        coroutine.close()
        raise RuntimeError("create_task failed")

    monkeypatch.setattr(api, "to_thread", make_worker_coroutine)
    monkeypatch.setattr(api.asyncio, "create_task", fail_create_task)
    try:
        with pytest.raises(RuntimeError, match="create_task failed"):
            await api.extract_schedule_with_gate(str(image_path))
        assert created_coroutines and created_coroutines[0].cr_frame is None
        assert not api._ocr_gate.locked()
    finally:
        for coroutine in created_coroutines:
            coroutine.close()
        if api._ocr_gate.locked():
            api._ocr_gate.release()


@pytest.mark.asyncio
async def test_executor_submission_failure_releases_ocr_gate(monkeypatch, tmp_path):
    image_path = tmp_path / "executor-failure.jpg"
    image_path.write_bytes(b"test image")
    loop = asyncio.get_running_loop()

    def fail_submission(*_args, **_kwargs):
        raise RuntimeError("executor submission failed")

    monkeypatch.setattr(loop, "run_in_executor", fail_submission)
    try:
        with pytest.raises(RuntimeError, match="executor submission failed"):
            await api.extract_schedule_with_gate(str(image_path))
        assert not api._ocr_gate.locked()
    finally:
        if api._ocr_gate.locked():
            api._ocr_gate.release()


@pytest.mark.asyncio
async def test_fastapi_lifespan_waits_for_pending_ocr_cleanup(
    monkeypatch, tmp_path, test_app
):
    image_path = tmp_path / "lifespan-cleanup.jpg"
    image_path.write_bytes(b"test image")
    attempts = 0
    original_unlink = os.unlink

    def transient_unlink(path):
        nonlocal attempts
        if os.fspath(path) == str(image_path):
            attempts += 1
            if attempts == 1:
                raise PermissionError("one temporary denial")
        return original_unlink(path)

    monkeypatch.setattr(api.os, "unlink", transient_unlink)
    async with test_app.router.lifespan_context(test_app):
        api._remove_ocr_image(str(image_path))
        assert image_path.exists()

    assert attempts >= 2
    assert not image_path.exists()
    assert str(image_path) not in api._ocr_pending_images


@pytest.mark.asyncio
async def test_permission_error_tracks_image_and_retries_cleanup(
    monkeypatch, tmp_path, caplog
):
    image_path = tmp_path / "permission-denied.jpg"
    image_path.write_bytes(b"test image")

    async def no_redis_get(_key):
        return None

    async def no_redis_set(_key, _value, _ttl):
        return False

    async def posts(**_kwargs):
        return [{"text": "", "image": "https://example.test/image.jpg"}]

    async def download(_url):
        return str(image_path)

    def no_ocr(_path):
        return None

    monkeypatch.setattr(api._redis_store, "get_json", no_redis_get)
    monkeypatch.setattr(api._redis_store, "set_json", no_redis_set)
    monkeypatch.setattr(api, "fetch_latest_posts", posts)
    monkeypatch.setattr(api, "download_image", download)
    monkeypatch.setattr(api, "extract_schedule_from_image", no_ocr)

    original_unlink = os.unlink

    def deny_target(path):
        if os.fspath(path) == str(image_path):
            raise PermissionError("simulated unlink denial")
        return original_unlink(path)

    with monkeypatch.context() as patch:
        patch.setattr(api.os, "unlink", deny_target)
        with caplog.at_level(logging.WARNING, logger="app.api"):
            with pytest.raises(api.StatusRefreshUnavailable):
                await api._fetch_power_status()

    assert image_path.exists()
    assert not api._ocr_gate.locked()
    assert "Could not remove temporary image" in caplog.text
    assert str(image_path) in api._ocr_pending_images

    api._retry_pending_ocr_image_cleanup()
    assert not image_path.exists()
    assert str(image_path) not in api._ocr_pending_images


@pytest.mark.asyncio
async def test_cancelled_request_waits_for_worker_and_logs_late_ocr_error(
    monkeypatch, tmp_path, caplog
):
    caplog.set_level(logging.DEBUG, logger="app.api")
    started = threading.Event()
    allow_failure = threading.Event()
    image_path = tmp_path / "late-ocr-error.jpg"
    image_path.write_bytes(b"test image")
    loop = asyncio.get_running_loop()
    unhandled = []
    original_exception_handler = loop.get_exception_handler()

    def exception_handler(_loop, context):
        unhandled.append(context)

    def fail_after_release(path):
        assert os.path.exists(path)
        started.set()
        assert allow_failure.wait(timeout=5)
        raise RuntimeError("late OCR failure")

    monkeypatch.setattr(api, "extract_schedule_from_image", fail_after_release)
    loop.set_exception_handler(exception_handler)

    async def request():
        try:
            await api.extract_schedule_with_gate(str(image_path))
        finally:
            api._remove_ocr_image(str(image_path))

    task = asyncio.create_task(request())
    try:
        deadline = loop.time() + 3
        while not started.is_set() and loop.time() < deadline:
            await asyncio.sleep(0.01)
        assert started.is_set(), "OCR worker did not start"

        task.cancel()
        await asyncio.sleep(0)
        assert not task.done(), "request returned before the OCR worker finished"
        assert image_path.exists()
        assert api._ocr_gate.locked()

        allow_failure.set()
        deadline = loop.time() + 2
        while not task.done() and loop.time() < deadline:
            await asyncio.sleep(0.01)
        if not task.done():
            for frame in task.get_stack():
                print(
                    f"pending request task at {frame.f_code.co_filename}:"
                    f"{frame.f_lineno} in {frame.f_code.co_name}",
                    flush=True,
                )
            raise AssertionError("cancelled request did not finish after OCR worker ended")
        with pytest.raises(asyncio.CancelledError):
            task.result()
        await asyncio.sleep(0)

        assert not image_path.exists()
        assert not api._ocr_gate.locked()
        matching = [
            record
            for record in caplog.records
            if "OCR worker failed while cancellation was pending" in record.message
        ]
        assert matching
        assert matching[-1].levelno == logging.ERROR
        assert matching[-1].exc_info is not None
        assert matching[-1].exc_info[1].args == ("late OCR failure",)
        assert not unhandled
    finally:
        allow_failure.set()
        loop.set_exception_handler(original_exception_handler)


@pytest.mark.asyncio
async def test_repeated_cancellation_keeps_image_until_worker_finishes(
    monkeypatch, tmp_path
):
    started = threading.Event()
    allow_finish = threading.Event()
    image_path = tmp_path / "repeated-cancel.jpg"
    image_path.write_bytes(b"test image")

    def slow_ocr(path):
        assert os.path.exists(path)
        started.set()
        assert allow_finish.wait(timeout=5)
        assert os.path.exists(path)

    monkeypatch.setattr(api, "extract_schedule_from_image", slow_ocr)

    async def request():
        try:
            await api.extract_schedule_with_gate(str(image_path))
        finally:
            api._remove_ocr_image(str(image_path))

    task = asyncio.create_task(request())
    try:
        deadline = asyncio.get_running_loop().time() + 3
        while not started.is_set() and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        assert started.is_set(), "OCR worker did not start"

        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0.05)

        assert not task.done(), "repeated cancellation detached the active OCR worker"
        assert image_path.exists(), "image was removed while OCR still read it"
        assert api._ocr_gate.locked()

        allow_finish.set()
        deadline = asyncio.get_running_loop().time() + 2
        while not task.done() and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        assert task.done(), "request did not finish after the OCR worker ended"
        with pytest.raises(asyncio.CancelledError):
            task.result()
        assert not image_path.exists()
        assert not api._ocr_gate.locked()
    finally:
        allow_finish.set()
