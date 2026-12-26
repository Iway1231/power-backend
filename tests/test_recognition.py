"""The owner learns about posts and schedule images that were not understood."""

import asyncio
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app import api, recognition
from app.config import GROUP_ORDER

UNKNOWN_TEXT = "Графік погодинних вимкнень: слідкуйте за нашими повідомленнями"


@pytest.fixture(autouse=True)
def channel(monkeypatch, tmp_path):
    """An empty storage, and posts and OCR results that each test sets."""
    history_dir = tmp_path / "history"
    history_dir.mkdir()
    monkeypatch.setattr(api.config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(api, "HISTORY_DIR", history_dir)
    monkeypatch.setattr(api, "FALLBACK_FILE", tmp_path / "last_status.json")
    monkeypatch.setattr(api, "_status_cache", None)
    monkeypatch.setattr(api, "_no_schedule_seen", None)
    monkeypatch.setattr(api, "_logged_unknown_posts", {})
    monkeypatch.setattr(recognition, "_latest", {"checked_at": None, "problems": []})

    async def redis_get(_key):
        return None

    async def redis_set(_key, _value, _ttl):
        return False

    monkeypatch.setattr(api._redis_store, "get_json", redis_get)
    monkeypatch.setattr(api._redis_store, "set_json", redis_set)

    # ``ocr`` maps an image address to a result, an exception or a coroutine function.
    state = {"posts": [], "ocr": {}}

    async def fetch(**_kwargs):
        if isinstance(state["posts"], Exception):
            raise state["posts"]
        return state["posts"]

    async def download(url):
        image = tmp_path / f"{url}.jpg"
        image.write_bytes(url.encode())
        return str(image)

    async def recognize(image_path, _cache_key, _published):
        result = state["ocr"][image_path.replace("\\", "/").rsplit("/", 1)[1][:-4]]
        if callable(result):
            return await result()
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(api, "fetch_latest_posts", fetch)
    monkeypatch.setattr(api, "download_image", download)
    monkeypatch.setattr(api, "recognize_image", recognize)
    return state


def post(number, *, text="", image=None, days_ago=0, minutes_ago=0):
    published = api._current_local_datetime() - timedelta(days=days_ago, minutes=minutes_ago)
    return {
        "post_id": f"nya_merezhi/{number}",
        "text": text,
        "image": image,
        "published_at": published.isoformat(),
    }


def schedule(day=0, *, unread=(), incomplete=(), date=True):
    today = datetime.fromisoformat(api.current_status_date())
    return {
        "type": "GROUP_SCHEDULE",
        "groups": {group: ["10:00-12:00"] for group in GROUP_ORDER if group not in unread},
        "incomplete": list(incomplete),
        "date": (today + timedelta(days=day)).date().isoformat() if date else None,
        "confidence": 0.9,
    }


def refresh():
    asyncio.run(api.refresh_power_status_once())
    return [
        (p["post_id"].split("/")[1], p["kind"], p["groups"])
        for p in recognition.latest_report()["problems"]
    ]


def test_everything_read(channel):
    channel["posts"] = [post(1, image="a"), post(2, text="Вітаємо зі святом!")]
    channel["ocr"] = {"a": schedule()}

    assert refresh() == []
    assert recognition.latest_report()["checked_at"]


def test_unknown_text_is_reported_until_it_is_old(channel):
    channel["posts"] = [post(1, text=UNKNOWN_TEXT), post(2, text=UNKNOWN_TEXT, days_ago=3)]

    assert refresh() == [("1", "text", [])]
    assert refresh() == [("1", "text", [])]
    problem = recognition.latest_report()["problems"][0]
    assert problem["text"] == UNKNOWN_TEXT
    assert problem["url"] == "https://t.me/nya_merezhi/1"


@pytest.mark.parametrize(
    "result, kind",
    [
        (RuntimeError("tesseract"), "image_failed"),
        (None, "image_failed"),
        ({"type": "GROUP_SCHEDULE", "groups": {}}, "image_no_schedule"),
        (schedule(date=False), "image_no_date"),
    ],
)
def test_unread_image(channel, result, kind):
    channel["posts"] = [post(1, image="a")]
    channel["ocr"] = {"a": result}

    assert refresh() == [("1", kind, [])]


def test_partly_read_image_names_the_groups(channel):
    channel["posts"] = [post(1, image="a")]
    channel["ocr"] = {"a": schedule(unread=["3.2"], incomplete=["1.1"])}

    assert refresh() == [("1", "image_incomplete", ["1.1", "3.2"])]


def test_tomorrow_is_reported_already_today(channel):
    channel["posts"] = [post(1, image="a")]
    channel["ocr"] = {"a": schedule(day=1, unread=["3.2"])}

    assert refresh() == [("1", "image_incomplete", ["3.2"])]


def test_replaced_and_past_images_do_not_matter(channel):
    channel["posts"] = [
        post(1, image="old", minutes_ago=30),
        post(2, image="new"),
        post(3, image="yesterday", minutes_ago=60),
    ]
    channel["ocr"] = {
        "old": schedule(unread=["3.2"]),
        "new": schedule(),
        "yesterday": schedule(day=-1, unread=["3.2"]),
    }

    assert refresh() == []


def test_problem_disappears_after_a_good_read(channel):
    channel["posts"] = [post(1, image="a")]
    channel["ocr"] = {"a": RuntimeError("busy")}
    assert refresh() == [("1", "image_failed", [])]

    channel["ocr"] = {"a": schedule()}
    assert refresh() == []


def test_refresh_that_ran_out_of_time_reports_the_image(channel, monkeypatch):
    async def never():
        await asyncio.sleep(60)

    settings = api.config.SETTINGS.model_copy(update={"status_refresh_timeout_seconds": 0.2})
    monkeypatch.setattr(api.config, "SETTINGS", settings)
    channel["posts"] = [post(1, image="a")]
    channel["ocr"] = {"a": never}

    assert refresh() == [("1", "image_failed", [])]


@pytest.mark.parametrize("failure", [httpx.ConnectError("down"), []])
def test_unavailable_channel_keeps_the_previous_report(channel, failure):
    channel["posts"] = [post(1, text=UNKNOWN_TEXT)]
    refresh()
    before = recognition.latest_report()

    channel["posts"] = failure
    refresh()

    assert recognition.latest_report() == before


def test_endpoint(channel, test_app):
    client = TestClient(test_app)
    url = "/api/v1/recognition/status"
    assert client.get(url).json() == {"checked_at": None, "problems": []}

    channel["posts"] = [post(1, text=UNKNOWN_TEXT)]
    refresh()

    assert client.get(url).json() == recognition.latest_report()
