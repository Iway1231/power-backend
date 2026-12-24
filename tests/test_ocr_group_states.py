import asyncio
import json
import time

import numpy as np
import pytest

from app import api, ocr
from app.config import GROUP_ORDER
from app.models import PowerStatus


def test_ocr_keeps_recognized_empty_groups_and_marks_unreadable_groups_unknown(monkeypatch):
    monkeypatch.setattr(ocr.cv2, "imread", lambda _path: np.zeros((30, 30, 3), dtype=np.uint8))
    monkeypatch.setattr(ocr, "extract_date_strict", lambda _img: "2026-10-23")
    monkeypatch.setattr(ocr, "detect_no_outages", lambda _img: False)
    monkeypatch.setattr(
        ocr,
        "_split_tiles_with_verified_grid",
        lambda _img: (list(range(len(GROUP_ORDER))), True),
    )
    tile_texts = {
        0: "1.1 з 08:00 по 12:00",
        1: "1.2 відключень не заплановано",
    }
    monkeypatch.setattr(ocr, "ocr_tile", lambda tile: tile_texts.get(tile, ""))

    result = ocr.extract_schedule_from_image("schedule.jpg")

    assert result["groups"] == {"1.1": ["08:00-12:00"], "1.2": []}
    assert result["recognized_groups"] == ["1.1", "1.2"]
    status = api.build_status_from_ocr(result, None)
    assert status["groups"]["1.1"] == {"status": "OFF", "outages": ["08:00-12:00"]}
    assert status["groups"]["1.2"] == {"status": "ON", "outages": []}
    assert status["groups"]["2.1"] == {"status": "UNKNOWN", "outages": []}
    assert (
        PowerStatus(
            city="Новояворівськ",
            operator="Нафтогаз Тепло",
            date=status["date"],
            **{key: status[key] for key in ("type", "groups", "confidence")},
        )
        .groups["2.1"]
        .status
        == "UNKNOWN"
    )


def test_all_recognized_groups_with_no_intervals_are_on_and_cacheable():
    result = {
        "date": "2026-10-23",
        "groups": {group: [] for group in GROUP_ORDER},
        "recognized_groups": list(GROUP_ORDER),
    }

    status = api.build_status_from_ocr(result, None)

    assert all(group["status"] == "ON" for group in status["groups"].values())
    assert api._is_cacheable_ocr_result(result)


def test_partial_recognition_is_unknown_and_not_cacheable():
    result = {
        "date": "2026-10-23",
        "groups": {"1.1": ["08:00-12:00"], "1.2": []},
        "recognized_groups": ["1.1", "1.2"],
    }

    status = api.build_status_from_ocr(result, None)

    assert status["groups"]["1.1"]["status"] == "OFF"
    assert status["groups"]["1.2"]["status"] == "ON"
    assert status["groups"]["2.1"]["status"] == "UNKNOWN"
    assert not api._is_cacheable_ocr_result(result)


def test_personal_status_does_not_treat_unrecognized_queue_as_power_on():
    schedule = {
        "type": "GROUP_SCHEDULE",
        "date": "2026-10-23",
        "groups": api.build_group_state({"1.1": []}, ["1.1"]),
    }

    status = api.build_my_naftogaz_status(schedule, "1.2")

    assert status["status"] == "UNKNOWN"
    assert status["has_outage"] is None


def test_ocr_cache_rejects_unknown_or_missing_recognized_groups():
    result = {
        "date": "2026-10-23",
        "groups": {group: [] for group in GROUP_ORDER},
        "recognized_groups": [*GROUP_ORDER[:-1], "9.9"],
    }

    assert not api._is_cacheable_ocr_result(result)


def test_no_outages_requires_an_image_date_for_cache_and_does_not_use_post_date():
    result = {"type": "NO_OUTAGES", "date": None, "groups": {}, "confidence": 0.9}

    status = api.build_status_from_ocr(result, "2026-10-23T08:00:00+03:00")

    assert status["date"] is None
    assert not api._is_cacheable_ocr_result(result)


def test_dated_no_outages_result_is_cacheable():
    result = {
        "type": "NO_OUTAGES",
        "date": "2026-10-23",
        "groups": {},
        "confidence": 0.9,
    }

    assert api._is_cacheable_ocr_result(result)


def test_real_image_grid_and_empty_queue_cells_are_recognized_by_ocr():
    image = ocr.cv2.imread("tests/images/2025-12-25.jpg")
    tiles, grid_verified = ocr._split_tiles_with_verified_grid(image)

    assert grid_verified
    assert len(tiles) == len(GROUP_ORDER)
    for group in ("3.2", "4.1", "4.2"):
        tile = tiles[GROUP_ORDER.index(group)]
        text = ocr.ocr_tile(tile)
        intervals = ocr.extract_intervals(text)
        assert not intervals
        assert ocr._tile_recognizes_group(text, group, tile, grid_verified, intervals)


@pytest.mark.asyncio
async def test_partial_ocr_builds_response_without_entering_full_status_cache(
    monkeypatch, tmp_path
):
    status_date = api.current_status_date()
    image_path = tmp_path / "partial.jpg"
    image_path.write_bytes(b"partial image")
    partial_result = {
        "date": status_date,
        "groups": {"1.1": ["18:00-22:00"], "1.2": []},
        "recognized_groups": ["1.1", "1.2"],
        "confidence": {"date": 1.0, "groups": 2 / 12},
    }
    redis_writes = []
    status_writes = []

    async def extract(_path):
        api._remove_ocr_image(str(image_path))
        return partial_result

    async def save_status(*args):
        status_writes.append(args)

    async def redis_set(*args):
        redis_writes.append(args)

    monkeypatch.setattr(api, "extract_schedule_with_gate", extract)
    monkeypatch.setattr(api, "save_dated_status", save_status)
    monkeypatch.setattr(api._redis_store, "get_json", lambda _key: asyncio.sleep(0, result=None))
    monkeypatch.setattr(api._redis_store, "set_json", redis_set)

    result = await api._process_image_post(
        {"post_id": "partial", "image": "https://example.test/partial.jpg"},
        str(image_path),
    )

    assert result["groups"]["1.1"]["status"] == "OFF"
    assert result["groups"]["1.2"]["status"] == "ON"
    assert result["groups"]["2.1"]["status"] == "UNKNOWN"
    assert not api._is_cacheable_ocr_result(partial_result)
    assert not status_writes
    assert not redis_writes


@pytest.mark.asyncio
async def test_partial_ocr_does_not_replace_a_previous_full_dated_status(
    monkeypatch, tmp_path
):
    data_dir = tmp_path / "data"
    history_dir = data_dir / "history"
    history_dir.mkdir(parents=True)
    monkeypatch.setattr(api.config, "DATA_DIR", data_dir)
    monkeypatch.setattr(api, "HISTORY_DIR", history_dir)
    monkeypatch.setattr(api._redis_store, "set_json", lambda *args: asyncio.sleep(0, result=True))
    monkeypatch.setattr(api._redis_store, "get_json", lambda _key: asyncio.sleep(0, result=None))
    status_date = api.current_status_date()
    previous = {
        "type": "GROUP_SCHEDULE",
        "date": status_date,
        "groups": api.build_group_state(
            {"1.1": ["08:00-12:00"]}, recognized_groups=list(GROUP_ORDER)
        ),
        "confidence": 1.0,
    }
    await api.save_dated_status(previous, f"{status_date}T09:00:00+03:00")
    previous_record = json.loads((history_dir / f"{status_date}.json").read_text())

    image_path = tmp_path / "partial-newer.jpg"
    image_path.write_bytes(b"partial schedule")
    post = {
        "post_id": "partial-newer",
        "image": "https://example.test/partial-newer.jpg",
        "published_at": f"{status_date}T12:00:00+03:00",
    }
    partial = {
        "date": status_date,
        "groups": {"1.1": [], "1.2": ["18:00-22:00"]},
        "recognized_groups": ["1.1", "1.2"],
        "confidence": {"date": 1.0, "groups": 2 / 12},
    }

    async def download(_url):
        return str(image_path)

    async def extract(_path):
        api._remove_ocr_image(str(image_path))
        return partial

    monkeypatch.setattr(api, "fetch_latest_posts", lambda limit=20: asyncio.sleep(0, result=[post]))
    monkeypatch.setattr(api, "download_image", download)
    monkeypatch.setattr(api, "extract_schedule_with_gate", extract)
    monkeypatch.setattr(api._redis_store, "get_json", lambda _key: asyncio.sleep(0, result=None))
    monkeypatch.setattr(api._redis_store, "set_json", lambda *args: asyncio.sleep(0, result=True))

    result = await api._fetch_power_status()

    after_record = json.loads((history_dir / f"{status_date}.json").read_text())
    assert result["groups"]["1.1"]["outages"] == ["08:00-12:00"]
    assert after_record == previous_record


@pytest.mark.asyncio
async def test_partial_status_response_is_available_without_persisting_it(monkeypatch):
    status_date = api.current_status_date()
    partial = {
        "type": "GROUP_SCHEDULE",
        "date": status_date,
        "groups": api.build_group_state({"1.1": []}, ["1.1"]),
        "confidence": 0.1,
    }
    monkeypatch.setattr(api, "_status_cache", None)
    monkeypatch.setattr(api, "load_dated_status", lambda _date: asyncio.sleep(0, result=None))
    monkeypatch.setattr(api._redis_store, "get_json", lambda _key: asyncio.sleep(0, result=None))
    monkeypatch.setattr(api, "load_fallback_status", lambda: None)
    monkeypatch.setattr(api, "_partial_status_response", partial)
    monkeypatch.setattr(api, "_partial_status_response_time", time.monotonic())

    result = await api.get_cached_power_status()

    assert result.groups["1.1"].status == "ON"
    assert result.groups["1.2"].status == "UNKNOWN"


@pytest.mark.asyncio
async def test_refresh_hands_partial_status_to_api_without_writing_full_cache(monkeypatch):
    status_date = api.current_status_date()
    partial = {
        "type": "GROUP_SCHEDULE",
        "date": status_date,
        "groups": api.build_group_state({"1.1": []}, ["1.1"]),
        "updatedAt": "2026-10-24T10:00:00+03:00",
        "confidence": 0.1,
    }
    saved = []
    redis_writes = []
    monkeypatch.setattr(api, "_status_cache", None)
    monkeypatch.setattr(api, "_status_cache_time", 0)
    monkeypatch.setattr(api, "_partial_status_response", None)
    monkeypatch.setattr(api, "_partial_status_response_time", 0)
    monkeypatch.setattr(api, "_fetch_power_status", lambda: asyncio.sleep(0, result=partial))
    monkeypatch.setattr(api, "_save_legacy_status", lambda value: saved.append(value))
    monkeypatch.setattr(
        api._redis_store,
        "set_json",
        lambda *args: (redis_writes.append(args), asyncio.sleep(0, result=True))[1],
    )

    assert await api.refresh_power_status_once()

    assert not saved
    assert not redis_writes
    assert api._partial_status_response == partial
