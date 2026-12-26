"""A day without a schedule is not the same as a source that failed."""

from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app import api

STATUS = "/api/v1/status"
MY_STATUS = "/api/v1/my-status?operator=naftogaz&group=2.1"


@pytest.fixture(autouse=True)
def channel(monkeypatch, tmp_path):
    """An empty storage and a channel whose posts each test sets."""
    history_dir = tmp_path / "history"
    history_dir.mkdir()
    monkeypatch.setattr(api.config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(api, "HISTORY_DIR", history_dir)
    monkeypatch.setattr(api, "FALLBACK_FILE", tmp_path / "last_status.json")
    monkeypatch.setattr(api, "_status_cache", None)
    monkeypatch.setattr(api, "_no_schedule_seen", None)

    async def redis_get(_key):
        return None

    async def redis_set(_key, _value, _ttl):
        return False

    monkeypatch.setattr(api._redis_store, "get_json", redis_get)
    monkeypatch.setattr(api._redis_store, "set_json", redis_set)

    state = {"posts": [], "error": None}

    async def fetch(**_kwargs):
        if state["error"]:
            raise state["error"]
        return state["posts"]

    async def download(_url):
        image = tmp_path / "image.jpg"
        image.write_bytes(b"image")
        return str(image)

    monkeypatch.setattr(api, "fetch_latest_posts", fetch)
    monkeypatch.setattr(api, "download_image", download)
    return state


@pytest.fixture
def client(test_app):
    return TestClient(test_app)


def published(days_ago=0):
    return (api._current_local_datetime() - timedelta(days=days_ago)).isoformat()


def text_post(text="Доброго дня!", days_ago=0):
    return {"post_id": "1", "text": text, "image": None, "published_at": published(days_ago)}


def image_post(days_ago=0):
    return {
        "post_id": "2",
        "text": "",
        "image": "https://example.test/i.jpg",
        "published_at": published(days_ago),
    }


def ocr_result(date):
    return {"type": "GROUP_SCHEDULE", "date": date, "groups": {"2.1": ["00:00-23:59"]}}


def error_code(response):
    assert response.status_code == 503
    return response.json()["error"]["code"]


async def test_no_schedule_for_today(channel, client):
    channel["posts"] = [text_post()]
    await api.refresh_power_status_once()

    assert error_code(client.get(STATUS)) == "schedule_not_published"
    response = client.get(MY_STATUS)
    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["has_outage"], body["date"]) == ("UNKNOWN", None, None)
    assert (body["group"], body["outages"]) == ("2.1", [])
    assert body["source_available"] is False


async def test_home_screen_section_has_no_schedule_data(channel, client):
    channel["posts"] = [text_post()]
    await api.refresh_power_status_once()

    response = client.get("/api/v1/mobile/home?operator=naftogaz&group=2.1&include_water=false")
    section = response.json()["sections"][0]

    assert (section["status"], section["has_outage"]) == ("UNKNOWN", None)
    assert section["source_available"] is False
    # Without a date and hours the installed app sends no "schedule changed" alert.
    assert (section["date"], section["outages"], section["intervals"]) == (None, [], [])


async def test_wrong_group_is_still_reported_without_a_schedule(channel, client):
    channel["posts"] = [text_post()]
    await api.refresh_power_status_once()

    unknown = client.get("/api/v1/my-status?operator=naftogaz&group=9.9").json()
    missing = client.get("/api/v1/my-status?operator=naftogaz").json()

    assert unknown["title"] == "Невідома група"
    assert missing["title"] == "Не вибрано групу"


@pytest.mark.parametrize("days_ahead", [-1, 1])
async def test_schedule_of_another_day(channel, client, monkeypatch, days_ahead):
    day = (api._current_local_datetime() + timedelta(days=days_ahead)).date().isoformat()
    monkeypatch.setattr(
        api, "extract_schedule_from_image", lambda _path, _published: ocr_result(day)
    )
    channel["posts"] = [image_post()]
    await api.refresh_power_status_once()

    assert error_code(client.get(STATUS)) == "schedule_not_published"


async def test_published_schedule_replaces_the_pending_answer(channel, client, monkeypatch):
    channel["posts"] = [text_post()]
    await api.refresh_power_status_once()
    monkeypatch.setattr(
        api,
        "extract_schedule_from_image",
        lambda _path, _published: ocr_result(api.current_status_date()),
    )
    channel["posts"] = [image_post(), text_post()]
    await api.refresh_power_status_once()

    assert client.get(STATUS).json()["groups"]["2.1"]["status"] == "OFF"
    assert client.get(MY_STATUS).json()["date"] == api.current_status_date()


async def check_failure(client):
    await api.refresh_power_status_once()
    assert error_code(client.get(STATUS)) == "http_error"
    assert error_code(client.get(MY_STATUS)) == "http_error"


async def test_nothing_was_read_yet(client):
    assert error_code(client.get(MY_STATUS)) == "http_error"


async def test_channel_is_down(channel, client):
    channel["error"] = httpx.ConnectError("down")
    await check_failure(client)


async def test_page_without_posts_is_a_failure(client):
    await check_failure(client)


async def test_recent_image_that_was_not_read_is_a_failure(channel, client, monkeypatch):
    monkeypatch.setattr(api, "extract_schedule_from_image", lambda _path, _published: None)
    channel["posts"] = [image_post()]
    await check_failure(client)


async def test_recent_image_without_a_date_is_a_failure(channel, client, monkeypatch):
    monkeypatch.setattr(
        api, "extract_schedule_from_image", lambda _path, _published: ocr_result(None)
    )
    channel["posts"] = [image_post()]
    await check_failure(client)


async def test_recent_schedule_text_that_was_not_understood_is_a_failure(channel, client):
    channel["posts"] = [text_post("Новий графік у незнайомому вигляді")]
    await check_failure(client)


async def test_old_posts_that_were_not_understood_do_not_matter(channel, client, monkeypatch):
    monkeypatch.setattr(api, "extract_schedule_from_image", lambda _path, _published: None)
    channel["posts"] = [text_post("Новий графік у незнайомому вигляді", 2), image_post(2)]
    await api.refresh_power_status_once()

    assert client.get(MY_STATUS).status_code == 200


async def test_pending_answer_expires_when_the_channel_goes_down(channel, client, monkeypatch):
    channel["posts"] = [text_post()]
    await api.refresh_power_status_once()
    channel["error"] = httpx.ConnectError("down")
    await api.refresh_power_status_once()
    assert client.get(MY_STATUS).status_code == 200

    day, checked_at = api._no_schedule_seen
    monkeypatch.setattr(
        api, "_no_schedule_seen", (day, checked_at - api.STATUS_MAX_AGE_SECONDS - 1)
    )
    assert error_code(client.get(MY_STATUS)) == "http_error"


async def test_pending_answer_is_only_for_its_day(channel, client, monkeypatch):
    channel["posts"] = [text_post()]
    await api.refresh_power_status_once()
    monkeypatch.setattr(api, "current_status_date", lambda: "2099-01-01")

    assert error_code(client.get(MY_STATUS)) == "http_error"
