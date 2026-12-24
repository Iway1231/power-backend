import asyncio

import pytest

from app import api


@pytest.mark.asyncio
async def test_cached_ocr_skips_image_download(monkeypatch):
    monkeypatch.setattr(api, "_status_cache", None)
    monkeypatch.setattr(api, "_status_cache_time", 0)

    post = {
        "post_id": "nya_merezhi/375",
        "text": "",
        "image": "https://example.test/image.jpg",
        "published_at": "2099-01-01",
    }
    cached_ocr = {
        "date": "2099-01-01",
        "groups": {"1.1": ["08:00-12:00"]},
        "confidence": {"date": 1.0, "groups": 0.9},
    }

    async def get_json(key):
        assert key.startswith("ocr:v1:")
        return cached_ocr

    async def unexpected_download(_url):
        pytest.fail("Зображення не повинно завантажуватися при cache hit")

    async def unexpected_set(*_args):
        pytest.fail("Готовий OCR не потрібно записувати повторно")

    monkeypatch.setattr(api._redis_store, "get_json", get_json)
    monkeypatch.setattr(api._redis_store, "set_json", unexpected_set)
    monkeypatch.setattr(
        api, "fetch_latest_posts",
        lambda limit=20: asyncio.sleep(0, result=[post]),
    )
    monkeypatch.setattr(api, "parse_power_text", lambda _text: None)
    monkeypatch.setattr(api, "download_image", unexpected_download)
    monkeypatch.setattr(api, "is_group_schedule_active", lambda _parsed: True)
    monkeypatch.setattr(api, "save_status", lambda parsed: parsed)

    result = await api._fetch_power_status()

    assert result["type"] == "GROUP_SCHEDULE"
    assert result["date"] == "2099-01-01"


@pytest.mark.asyncio
async def test_successful_ocr_is_cached(monkeypatch, tmp_path):
    monkeypatch.setattr(api, "_status_cache", None)
    monkeypatch.setattr(api, "_status_cache_time", 0)

    image_path = tmp_path / "image.jpg"
    image_path.write_bytes(b"test image")
    post = {
        "post_id": "nya_merezhi/376",
        "text": "",
        "image": "https://example.test/image.jpg",
        "published_at": "2099-01-01",
    }
    ocr_result = {
        "date": "2099-01-01",
        "groups": {"1.1": ["08:00-12:00"]},
        "confidence": {"date": 1.0, "groups": 0.9},
    }
    writes = []

    async def no_cache(_key):
        return None

    async def save_cache(key, value, ttl):
        writes.append((key, value, ttl))
        return True

    async def download(_url):
        return str(image_path)

    async def extract(_path):
        return ocr_result

    monkeypatch.setattr(api._redis_store, "get_json", no_cache)
    monkeypatch.setattr(api._redis_store, "set_json", save_cache)
    monkeypatch.setattr(
        api, "fetch_latest_posts",
        lambda limit=20: asyncio.sleep(0, result=[post]),
    )
    monkeypatch.setattr(api, "parse_power_text", lambda _text: None)
    monkeypatch.setattr(api, "download_image", download)
    monkeypatch.setattr(api, "extract_schedule_with_gate", extract)
    monkeypatch.setattr(api, "is_group_schedule_active", lambda _parsed: True)
    monkeypatch.setattr(api, "save_status", lambda parsed: parsed)

    result = await api._fetch_power_status()

    assert result["type"] == "GROUP_SCHEDULE"
    assert len(writes) == 1
    key, value, ttl = writes[0]
    assert key.startswith("ocr:v1:")
    assert value == ocr_result
    assert ttl == 7 * 24 * 60 * 60
    assert not image_path.exists()


def test_empty_ocr_result_is_not_cacheable():
    assert not api._is_cacheable_ocr_result(None)
    assert not api._is_cacheable_ocr_result({})
    assert not api._is_cacheable_ocr_result(
        {"date": None, "groups": {}, "confidence": {}}
    )
    assert not api._is_cacheable_ocr_result(
        {"type": "NO_OUTAGES", "groups": {}, "date": None}
    )
    assert api._is_cacheable_ocr_result(
        {
            "type": "NO_OUTAGES",
            "groups": {},
            "date": None,
            "confidence": {"date": 0.0, "groups": 0.9},
        }
    )


@pytest.mark.asyncio
async def test_post_without_id_uses_ocr_without_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(api, "_status_cache", None)
    monkeypatch.setattr(api, "_status_cache_time", 0)

    image_path = tmp_path / "no-id.jpg"
    image_path.write_bytes(b"test image")
    post = {
        "text": "",
        "image": "https://example.test/no-id.jpg",
        "published_at": "2099-01-01",
    }
    ocr_result = {
        "date": "2099-01-01",
        "groups": {"1.1": ["08:00-12:00"]},
        "confidence": {"date": 1.0, "groups": 0.9},
    }
    calls = []

    async def unexpected_cache_get(_key):
        calls.append("get")
        pytest.fail("Без post_id OCR-кеш не повинен читатися")

    async def unexpected_cache_set(*_args):
        calls.append("set")
        pytest.fail("Без post_id OCR-кеш не повинен записуватися")

    async def download(_url):
        return str(image_path)

    async def extract(_path):
        return ocr_result

    monkeypatch.setattr(api._redis_store, "get_json", unexpected_cache_get)
    monkeypatch.setattr(api._redis_store, "set_json", unexpected_cache_set)
    monkeypatch.setattr(
        api, "fetch_latest_posts",
        lambda limit=20: asyncio.sleep(0, result=[post]),
    )
    monkeypatch.setattr(api, "parse_power_text", lambda _text: None)
    monkeypatch.setattr(api, "download_image", download)
    monkeypatch.setattr(api, "extract_schedule_with_gate", extract)
    monkeypatch.setattr(api, "is_group_schedule_active", lambda _parsed: True)
    monkeypatch.setattr(api, "save_status", lambda parsed: parsed)

    result = await api._fetch_power_status()

    assert result["type"] == "GROUP_SCHEDULE"
    assert result["date"] == "2099-01-01"
    assert calls == []
    assert not image_path.exists()


@pytest.mark.parametrize(
    "value",
    [
        {"type": "NO_OUTAGES"},
        {
            "type": "NO_OUTAGES",
            "groups": {},
            "date": None,
            "confidence": None,
        },
        {
            "type": "NO_OUTAGES",
            "groups": {"1.1": ["08:00-12:00"]},
            "date": None,
            "confidence": {"groups": 0.9},
        },
        {"date": 123, "groups": {"1.1": []}},
        {"date": "2099-01-01", "groups": []},
    ],
)
def test_malformed_ocr_results_are_not_cacheable(value):
    assert not api._is_cacheable_ocr_result(value)


def test_no_outages_ocr_result_is_cacheable():
    assert api._is_cacheable_ocr_result(
        {
            "type": "NO_OUTAGES",
            "groups": {},
            "date": None,
            "confidence": {"date": 0.0, "groups": 0.9},
        }
    )


@pytest.mark.asyncio
async def test_status_succeeds_when_ocr_cache_write_fails(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(api, "_status_cache", None)
    monkeypatch.setattr(api, "_status_cache_time", 0)

    image_path = tmp_path / "redis-failure.jpg"
    image_path.write_bytes(b"test image")

    post = {
        "post_id": "nya_merezhi/377",
        "text": "",
        "image": "https://example.test/redis-failure.jpg",
        "published_at": "2099-01-01",
    }
    ocr_result = {
        "date": "2099-01-01",
        "groups": {"1.1": ["08:00-12:00"]},
        "confidence": {"date": 1.0, "groups": 0.9},
    }

    async def no_cache(_key):
        return None

    async def failed_cache_write(*_args):
        return False

    async def download(_url):
        return str(image_path)

    async def extract(_path):
        return ocr_result

    monkeypatch.setattr(api._redis_store, "get_json", no_cache)
    monkeypatch.setattr(api._redis_store, "set_json", failed_cache_write)
    monkeypatch.setattr(
        api,
        "fetch_latest_posts",
        lambda limit=20: asyncio.sleep(0, result=[post]),
    )
    monkeypatch.setattr(api, "parse_power_text", lambda _text: None)
    monkeypatch.setattr(api, "download_image", download)
    monkeypatch.setattr(api, "extract_schedule_with_gate", extract)
    monkeypatch.setattr(api, "is_group_schedule_active", lambda _parsed: True)
    monkeypatch.setattr(api, "save_status", lambda parsed: parsed)

    result = await api._fetch_power_status()

    assert result["type"] == "GROUP_SCHEDULE"
    assert result["date"] == "2099-01-01"
    assert not image_path.exists()
