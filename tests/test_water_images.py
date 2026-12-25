"""Water notices published as pictures, using real posts from the channel."""

import asyncio
import shutil
from datetime import datetime
from functools import lru_cache
from pathlib import Path

import pytest

from app import api, water
from app.water_locations import app_locations
from app.water_ocr import read_water_notice

IMAGES = Path(__file__).parent / "images" / "water"
UPA = "50-річчя УПА, буд. "
SHEPTYTSKOHO = "А. Шептицького, буд. "


@lru_cache(maxsize=None)
def _read(post_id):
    """Recognize every picture once: OCR takes many seconds on the server's CPU."""
    return read_water_notice(str(IMAGES / f"{post_id}.jpg"))


def _parse(post_id, published_at):
    notice = _read(str(post_id))
    return water.parse_water_outage(notice["text"], published_at, notice["addresses"], True)


@pytest.mark.parametrize(
    ("post_id", "published_at", "date", "from_time", "to_time", "locations"),
    [
        (
            162,
            "2026-11-20T12:38:29+00:00",
            "2026-11-20",
            None,
            "17:30",
            {"Прилбичі"},
        ),
        (
            166,
            "2026-12-15T08:20:49+00:00",
            "2026-12-15",
            None,
            None,
            {SHEPTYTSKOHO + "1", UPA + "5"},
        ),
        (
            167,
            "2026-12-15T08:36:35+00:00",
            "2026-12-15",
            None,
            None,
            {*(SHEPTYTSKOHO + n for n in "1357"), UPA + "5"},
        ),
        (
            168,
            "2026-12-15T09:57:18+00:00",
            "2026-12-15",
            None,
            None,
            {*(SHEPTYTSKOHO + n for n in "1357"), UPA + "3", UPA + "5"},
        ),
        (
            169,
            "2026-12-16T06:12:20+00:00",
            "2026-12-16",
            "09:30",
            "19:00",
            {*(SHEPTYTSKOHO + n for n in "1357"), UPA + "3", UPA + "5"},
        ),
    ],
)
def test_real_picture(post_id, published_at, date, from_time, to_time, locations):
    result = _parse(post_id, published_at)

    assert (result["date"], result["from_time"], result["to_time"]) == (date, from_time, to_time)
    assert set(result["locations"]) == locations


def _photo_post(post_id, published_at):
    return {
        "post_id": f"vodocanal_nya/{post_id}",
        "images": [f"https://cdn.example/{post_id}.jpg"],
        "text": "",
        "published_at": published_at,
    }


@pytest.fixture
def channel(monkeypatch, tmp_path):
    """Serve the given posts and count how often pictures are recognized."""
    state = {"posts": [], "reads": []}

    async def fetch(limit=20):
        return state["posts"]

    async def download(url):
        target = tmp_path / url.rsplit("/", 1)[1]
        shutil.copy(IMAGES / target.name, target)
        return str(target)

    def read(path):
        state["reads"].append(Path(path).stem)
        return _read(Path(path).stem)

    monkeypatch.setattr(water, "fetch_water_posts", fetch)
    monkeypatch.setattr(water, "download_image", download)
    monkeypatch.setattr(water, "read_water_notice", read)
    return state


async def test_picture_sets_the_status_and_is_recognized_once(channel, monkeypatch):
    channel["posts"] = [_photo_post(169, "2026-12-16T06:12:20+00:00")]
    monkeypatch.setattr(water, "_now", lambda: datetime(2026, 12, 16, 12, 0))

    assert await water.refresh_water_status_once()
    assert await water.refresh_water_status_once()

    status = await water.get_water_status()
    assert (status["type"], status["has_outage"]) == ("WATER_OUTAGE", True)
    assert not water.INTERNAL_FIELDS & status.keys()
    assert channel["reads"] == ["169"]
    assert not api._ocr_gate.locked()

    monkeypatch.setattr(water, "_now", lambda: datetime(2026, 12, 16, 19, 1))
    assert (await water.get_water_status())["has_outage"] is False


async def test_supply_restored_picture_ends_an_outage_without_an_end_time(channel, monkeypatch):
    channel["posts"] = [
        _photo_post(166, "2026-12-15T08:20:49+00:00"),
        _photo_post(168, "2026-12-15T09:57:18+00:00"),
    ]
    monkeypatch.setattr(water, "_now", lambda: datetime(2026, 12, 15, 12, 30))
    assert await water.refresh_water_status_once()
    status = await water.get_water_status()
    assert status["has_outage"] is True
    assert UPA + "3" in status["locations"]  # The newest notice wins.

    channel["posts"].append(_photo_post(149, "2026-12-15T11:00:00+00:00"))
    assert await water.refresh_water_status_once()
    assert (await water.get_water_status())["type"] == "WATER_STATUS"


async def test_old_and_captioned_pictures_are_not_recognized(channel, monkeypatch):
    captioned = _photo_post(169, "2026-12-16T06:12:20+00:00") | {"text": "Час оплатити рахунки!"}
    channel["posts"] = [_photo_post(162, "2026-11-20T12:38:29+00:00"), captioned]
    monkeypatch.setattr(water, "_now", lambda: datetime(2026, 12, 16, 12, 0))

    assert await water.refresh_water_status_once()
    assert channel["reads"] == []


async def test_failed_picture_keeps_other_notices_and_is_not_retried_at_once(channel, monkeypatch):
    text = "16.12.2026 з 10:00 до 14:00 буде припинено водопостачання у с. Стадники."
    channel["posts"] = [
        {"post_id": "a", "images": [], "text": text, "published_at": "2026-12-15T10:00:00+00:00"},
        _photo_post(169, "2026-12-16T06:12:20+00:00"),
    ]
    monkeypatch.setattr(water, "_now", lambda: datetime(2026, 12, 16, 12, 0))
    calls = []

    def broken(path):
        calls.append(path)
        raise RuntimeError("tesseract failed")

    monkeypatch.setattr(water, "read_water_notice", broken)

    assert await water.refresh_water_status_once()
    assert await water.refresh_water_status_once()

    assert (await water.get_water_status())["locations"] == ["Стадники"]
    assert len(calls) == 1
    assert not api._ocr_gate.locked()


async def test_recognition_survives_a_refresh_timeout(channel, monkeypatch):
    channel["posts"] = [_photo_post(169, "2026-12-16T06:12:20+00:00")]
    monkeypatch.setattr(water, "_now", lambda: datetime(2026, 12, 16, 12, 0))

    async with api.get_status_refresh_lock():  # The electricity refresh is running.
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(water.refresh_water_status_once(), timeout=0.05)
        assert channel["reads"] == []

    await asyncio.gather(*water._recognition_tasks.values())
    assert await water.refresh_water_status_once()
    assert (await water.get_water_status())["has_outage"] is True
    assert channel["reads"] == ["169"]


def test_misread_date_is_not_replaced_with_the_publication_date():
    text = "іо грудня з 09:30 до 19:00 буде припинено водопостачання"

    assert water.parse_water_outage(text, "2026-12-16T06:12:20+00:00", None, True) is None


@pytest.mark.parametrize(
    ("published_at", "text_date", "expected"),
    [
        ("2026-12-31T10:00:00+00:00", "2 січня", "2027-01-02"),
        ("2026-12-24T10:00:00+00:00", "завтра", "2026-12-25"),
        ("2026-12-24T22:30:00+00:00", "сьогодні", "2026-12-25"),  # 00:30 in Kyiv.
    ],
)
def test_dates_follow_the_publication_time(published_at, text_date, expected):
    text = f"{text_date} з 10:00 до 13:00 буде припинено водопостачання"

    assert water.parse_water_outage(text, published_at)["date"] == expected


def test_supply_schedule_hours_are_not_an_outage():
    text = (
        "сьогодні, 12 листопада 2026 року, о 22:00, буде припинено водопостачання. "
        "Графік водопостачання: 13 листопада з 06:30 до 09:00 водопостачання буде відновлено."
    )

    result = water.parse_water_outage(text, "2026-11-12T15:31:04+00:00")

    assert (result["from_time"], result["to_time"]) == ("22:00", None)


def test_locations_use_the_app_names():
    items = ["вул. Львівська", "3", "5а", "вул. Стрільців", "буд. 12", "с. Прилбичі"]

    assert app_locations(items) == [
        "Львівська, буд. 3",
        "Львівська, буд. 5А",
        "Січових Стрільців, буд. 12",
        "Прилбичі",
    ]
