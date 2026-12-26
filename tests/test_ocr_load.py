import asyncio
import threading

import numpy as np
import pytest

from app import api, ocr


@pytest.fixture
def one_image_post(monkeypatch, tmp_path):
    """Serve one captionless post whose image never changes."""
    monkeypatch.setattr(api, "HISTORY_DIR", tmp_path / "history")
    monkeypatch.setattr(api.config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(api, "FALLBACK_FILE", tmp_path / "last_status.json")
    monkeypatch.setattr(api._redis_store, "get_json", lambda key: asyncio.sleep(0, result=None))
    monkeypatch.setattr(api._redis_store, "set_json", lambda *args: asyncio.sleep(0, result=True))
    post = {
        "post_id": "channel/1",
        "text": "",
        "image": "https://example.test/1.jpg",
        "published_at": f"{api.current_status_date()}T08:00:00+03:00",
    }
    monkeypatch.setattr(api, "fetch_latest_posts", lambda limit=20: asyncio.sleep(0, result=[post]))
    downloads = 0

    async def download(_url):
        nonlocal downloads
        downloads += 1
        path = tmp_path / f"download-{downloads}.jpg"
        path.write_bytes(b"same image")
        return str(path)

    monkeypatch.setattr(api, "download_image", download)


def count_ocr(monkeypatch, run):
    calls = []

    def extract(path, _published):
        calls.append(path)
        return run()

    monkeypatch.setattr(api, "extract_schedule_from_image", extract)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        {"type": "NO_OUTAGES", "groups": {}, "date": None, "confidence": 0.9},
        {"groups": {"1.1": ["08:00-12:00"]}, "date": None, "confidence": 0.9},
        {"groups": {}, "date": None, "confidence": 0.5},
    ],
    ids=["no-outages", "undated", "unrelated-image"],
)
async def test_image_without_usable_schedule_is_recognized_once(
    monkeypatch, one_image_post, result
):
    calls = count_ocr(monkeypatch, lambda: result)

    for _ in range(3):
        assert not await api.refresh_power_status_once()

    assert len(calls) == 1


@pytest.mark.asyncio
async def test_result_is_kept_when_refresh_times_out(monkeypatch, one_image_post):
    release = threading.Event()
    result = {
        "groups": {"1.1": ["00:00-23:59"]},
        "date": api.current_status_date(),
        "confidence": 1.0,
    }

    def slow():
        release.wait(timeout=5)
        return result

    calls = count_ocr(monkeypatch, slow)
    monkeypatch.setattr(api.config.SETTINGS, "status_refresh_timeout_seconds", 0.2)

    assert not await api.refresh_power_status_once()
    pending = list(api._ocr_tasks)
    release.set()
    await asyncio.gather(*pending)
    monkeypatch.setattr(api.config.SETTINGS, "status_refresh_timeout_seconds", 5)

    assert await api.refresh_power_status_once()
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_failed_ocr_is_retried_only_after_a_delay(monkeypatch, one_image_post):
    def fail():
        raise RuntimeError("Tesseract process timeout")

    calls = count_ocr(monkeypatch, fail)

    await api.refresh_power_status_once()
    await api.refresh_power_status_once()
    assert len(calls) == 1

    for key in api._ocr_retry_at:
        api._ocr_retry_at[key] = 0
    await api.refresh_power_status_once()
    assert len(calls) == 2


def test_blank_tiles_keep_their_position():
    image = ocr.cv2.imread("tests/images/2026-01-18.jpg")
    tile = ocr.split_tiles(image)[0]
    blank = np.full_like(tile, 255)

    texts = ocr.ocr_tiles([blank, tile, blank])

    assert [ocr.extract_intervals(text) for text in texts] == [
        [],
        ["00:00-04:00", "08:00-12:00", "16:00-20:00"],
        [],
    ]


@pytest.mark.parametrize("raw", ["a\f\fc\f", "a\f\fc"], ids=["after-pages", "between-pages"])
def test_page_separator_styles(monkeypatch, raw):
    monkeypatch.setattr(ocr.pytesseract, "image_to_string", lambda *args, **kwargs: raw)

    assert ocr.ocr_tiles([np.zeros((8, 8, 3), dtype=np.uint8)] * 3) == ["a", "", "c"]


def test_missing_page_is_an_error_instead_of_shifted_groups(monkeypatch):
    monkeypatch.setattr(ocr.pytesseract, "image_to_string", lambda *args, **kwargs: "one\f")

    with pytest.raises(RuntimeError):
        ocr.ocr_tiles([np.zeros((8, 8, 3), dtype=np.uint8)] * 3)


@pytest.mark.parametrize(("found", "full_page_reads"), [(12, 0), (6, 0), (5, 1), (0, 1)])
def test_full_page_is_read_only_without_a_clear_schedule(monkeypatch, found, full_page_reads):
    texts = ["08:00 по 12:00"] * found + [""] * (12 - found)
    reads = []
    monkeypatch.setattr(
        ocr, "ocr_tiles", lambda tiles, scale=2: texts if scale == 2 else [""] * len(tiles)
    )
    monkeypatch.setattr(ocr, "detect_no_outages", lambda img: bool(reads.append(1)))
    monkeypatch.setattr(ocr, "extract_date_strict", lambda img, _published: "2026-01-18")

    result = ocr.extract_schedule_from_image("tests/images/2026-01-18.jpg")

    assert len(result["groups"]) == found
    assert len(reads) == full_page_reads


def test_no_outages_notice_with_a_time_range_is_not_a_schedule(monkeypatch):
    texts = ["08:00 по 12:00"] + [""] * 11
    monkeypatch.setattr(ocr, "ocr_tiles", lambda tiles, scale=2: texts[: len(tiles)])
    monkeypatch.setattr(ocr, "detect_no_outages", lambda img: True)

    result = ocr.extract_schedule_from_image("tests/images/2026-01-18.jpg")

    assert result["type"] == "NO_OUTAGES"
    assert result["groups"] == {}
