import asyncio
import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from app import water
from app.water import (
    build_water_status,
    get_water_status,
    is_water_outage_active,
    is_water_outage_currently_active,
    parse_water_outage,
    refresh_water_status_once,
)


def test_parse_water_outage_with_restoration_time():
    text = """
    Увага!
    09.06.2026 р. з 10:00 буде тимчасово припинено водопостачання
    у районі вул. Зелена, АЗС «WOG», СТ «Приміський садівник»,
    с. Когути та с. Стені.

    Також тимчасово без водопостачання залишаться:
    • Смок Хаус BBQ;
    • відпочинковий комплекс «Криве Озеро»;
    • готель «Ланцелот».

    Орієнтовний час відновлення водопостачання — 17:00.
    """

    result = parse_water_outage(text)

    assert result["type"] == "WATER_OUTAGE"
    assert result["date"] == "2026-06-09"
    assert result["from_time"] == "10:00"
    assert result["to_time"] == "17:00"
    assert "Зелена" in result["locations"]
    assert "Когути" in result["locations"]
    assert "Стені" in result["locations"]
    assert "готель «Ланцелот»" in result["locations"]


def test_parse_water_outage_with_named_date_and_interval():
    text = """
    УВАГА!
    У четвер, 23 квітня, з 10:00 до 13:00 буде тимчасово припинено
    водопостачання.
    """

    result = parse_water_outage(text, "2026-04-22T17:01:00+03:00")

    assert result["date"] == "2026-04-23"
    assert result["from_time"] == "10:00"
    assert result["to_time"] == "13:00"


def test_real_vodocanal_posts_parse_without_inventing_missing_times():
    fixtures = json.loads(
        (Path(__file__).parent / "fixtures" / "vodocanal_nya_posts.json").read_text(
            encoding="utf-8"
        )
    )

    for post in fixtures:
        result = parse_water_outage(post["text"], post["published_at"])
        expected = post["expected"]
        assert result is not None
        assert result["type"] == expected["type"]
        assert result["date"] == expected["date"]
        assert result["from_time"] == expected["from_time"]
        assert result["to_time"] == expected["to_time"]
        assert result["locations"] == expected["locations"]


def test_parse_water_outage_for_stadnyky_repair_notice():
    text = (
        "23 жовтня 2026 року з 10:30 до 16:00 буде тимчасово припинено "
        "водопостачання у с. Стадники через ремонтні роботи."
    )

    result = parse_water_outage(text)

    assert result["date"] == "2026-10-23"
    assert result["from_time"] == "10:30"
    assert result["to_time"] == "16:00"
    assert result["locations"] == ["Стадники"]


def test_water_outage_without_date_is_not_accepted():
    assert parse_water_outage("з 10:30 до 16:00 буде припинено водопостачання") is None


def test_water_outage_with_invalid_time_is_not_accepted():
    text = "23 жовтня 2026 року з 25:30 до 16:00 буде припинено водопостачання"

    assert parse_water_outage(text) is None


def test_unknown_water_location_is_preserved_without_allowlist_filtering():
    result = parse_water_outage(
        "23 жовтня 2026 року з 10:30 до 16:00 буде припинено "
        "водопостачання у с. Невідоме через ремонтні роботи."
    )

    assert result["locations"] == ["Невідоме"]


def test_future_water_outage_is_planned_not_current():
    outage = {
        "date": "2026-10-23",
        "from_time": "10:30",
        "to_time": "16:00",
    }

    assert is_water_outage_active(outage, now=datetime(2026, 10, 23, 9, 0))
    assert not is_water_outage_currently_active(outage, now=datetime(2026, 10, 23, 9, 0))
    assert is_water_outage_currently_active(outage, now=datetime(2026, 10, 23, 12, 0))
    assert not is_water_outage_active(outage, now=datetime(2026, 10, 23, 17, 0))


def test_water_mobile_section_keeps_future_outage_planned():
    from app.api import build_water_mobile_section

    result = build_water_mobile_section(
        {
            "type": "WATER_OUTAGE",
            "has_outage": False,
            "date": "2026-10-23",
            "from_time": "10:30",
            "to_time": "16:00",
        }
    )

    assert result["has_outage"] is False
    assert result["status"] == "ON"
    assert result["title"] == "Заплановане відключення води"


def test_water_mobile_section_does_not_treat_missing_interval_as_available():
    from app.api import build_water_mobile_section

    result = build_water_mobile_section(
        {
            "type": "WATER_OUTAGE",
            "has_outage": None,
            "date": "2026-10-19",
            "to_time": "19:00",
        }
    )

    assert result["has_outage"] is None
    assert result["status"] == "UNKNOWN"


def test_expired_water_outage_is_inactive():
    outage = {
        "date": "2026-06-09",
        "to_time": "17:00",
    }

    assert not is_water_outage_active(
        outage,
        now=datetime(2026, 6, 10, 9, 0),
    )


@pytest.mark.asyncio
async def test_water_status_returns_active_post(monkeypatch):
    async def fake_fetch_water_posts(limit=20):
        return [
            {
                "text": ("09.06.2026 р. з 10:00 до 17:00 буде тимчасово припинено водопостачання."),
                "published_at": "2026-06-09T09:00:00+03:00",
            }
        ]

    monkeypatch.setattr("app.water.fetch_water_posts", fake_fetch_water_posts)
    monkeypatch.setattr(
        "app.water.is_water_outage_active",
        lambda outage: True,
    )
    redis_data = {}

    async def redis_get(key):
        return redis_data.get(key)

    async def redis_set(key, value, _ttl):
        redis_data[key] = value
        return True

    monkeypatch.setattr("app.water._redis_store.get_json", redis_get)
    monkeypatch.setattr("app.water._redis_store.set_json", redis_set)

    assert await refresh_water_status_once()
    result = await get_water_status()

    assert result["type"] == "WATER_OUTAGE"
    assert result["from_time"] == "10:00"


@pytest.mark.asyncio
async def test_water_status_handles_unavailable_channel(monkeypatch):
    async def fake_fetch_water_posts(limit=20):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr("app.water.fetch_water_posts", fake_fetch_water_posts)
    monkeypatch.setattr(
        "app.water._redis_store.get_json", lambda key: asyncio.sleep(0, result=None)
    )

    assert not await refresh_water_status_once()
    result = await get_water_status()

    assert result["type"] == "WATER_STATUS"
    assert result["has_outage"] is None
    assert result["source_available"] is False


def test_parse_water_outage_with_quarter_k4():
    text = (
        "У зв’язку з плановими ремонтними роботами "
        "9 листопада 2026 року з 10:00 до 15:00 "
        "буде тимчасово припинено водопостачання "
        "споживачам кварталу К-4."
    )

    result = parse_water_outage(text)

    assert result is not None
    assert result["date"] == "2026-11-09"
    assert result["from_time"] == "10:00"
    assert result["to_time"] == "15:00"
    assert result["locations"] == ["Житловий масив К-4"]


def test_parse_water_outage_with_quarter_k1():
    text = (
        "9 листопада 2026 року з 10:00 до 15:00 "
        "буде тимчасово припинено водопостачання "
        "споживачам кварталу К1."
    )

    result = parse_water_outage(text)

    assert result is not None
    assert result["locations"] == ["Житловий масив К1"]


def _notice(date, from_time, to_time):
    return {"type": "WATER_OUTAGE", "date": date, "from_time": from_time, "to_time": to_time}


def test_current_outage_wins_over_a_later_one(monkeypatch):
    monkeypatch.setattr(water, "_now", lambda: datetime(2026, 12, 25, 11, 0))
    current = _notice("2026-12-25", "10:00", "16:00")
    later = _notice("2026-12-27", "09:00", "12:00")

    result = build_water_status([later, current])

    assert (result["date"], result["has_outage"]) == ("2026-12-25", True)


def test_notices_with_and_without_a_start_time_can_be_compared(monkeypatch):
    monkeypatch.setattr(water, "_now", lambda: datetime(2026, 12, 25, 11, 0))

    result = build_water_status(
        [_notice("2026-12-25", "15:00", "16:00"), _notice("2026-12-25", None, "19:00")]
    )

    assert result["type"] == "WATER_OUTAGE"


def test_all_outages_are_listed_and_the_old_fields_repeat_the_first(monkeypatch):
    monkeypatch.setattr(water, "_now", lambda: datetime(2026, 12, 25, 11, 0))

    def notice(place, hours, published_at, date="2026-12-25"):
        return {
            **_notice(date, *hours),
            "locations": [place],
            "published_at": published_at,
            "since": None,
            "open_ended": False,
        }

    result = build_water_status(
        [
            notice("Прилбичі", ("09:00", "12:00"), "2026-12-24T10:00:00+02:00", "2026-12-27"),
            notice("Зелена", ("10:00", "13:00"), "2026-12-24T10:00:00+02:00"),
            notice("Когути", ("10:00", "16:00"), "2026-12-24T18:00:00+02:00"),
            notice("Стені", ("08:00", "10:00"), "2026-12-24T18:00:00+02:00"),
        ]
    )

    notices = result.pop("notices")
    assert result == notices[0]
    assert [(item["locations"], item["has_outage"]) for item in notices] == [
        (["Когути"], True),
        (["Зелена"], True),
        (["Прилбичі"], False),
    ]
    assert not water.INTERNAL_FIELDS & set().union(*notices)


def test_list_of_notices_is_empty_without_outages_and_absent_from_the_mobile_section():
    from app.api import build_water_mobile_section

    status = build_water_status([])

    assert status["notices"] == []
    assert "notices" not in build_water_mobile_section(status)["source"]


def test_water_clock_is_local_even_when_the_server_runs_in_utc(monkeypatch):
    from datetime import timezone
    from zoneinfo import ZoneInfo

    expected = datetime.now(timezone.utc).astimezone(ZoneInfo("Europe/Kyiv")).replace(tzinfo=None)

    assert abs((water._now() - expected).total_seconds()) < 5


async def test_status_stays_known_without_redis_and_follows_the_clock(monkeypatch):
    async def fake_fetch(limit=20):
        return [
            {
                "text": "25.12.2026 з 10:00 до 16:00 буде припинено водопостачання у с. Стадники.",
                "published_at": "2026-12-24T12:00:00+02:00",
            }
        ]

    monkeypatch.setattr(water, "fetch_water_posts", fake_fetch)
    monkeypatch.setattr(water, "_now", lambda: datetime(2026, 12, 25, 9, 59))
    assert await refresh_water_status_once()
    assert (await get_water_status())["has_outage"] is False

    # No new refresh happens, only time passes.
    monkeypatch.setattr(water, "_now", lambda: datetime(2026, 12, 25, 10, 1))
    assert (await get_water_status())["has_outage"] is True

    monkeypatch.setattr(water, "_now", lambda: datetime(2026, 12, 25, 16, 1))
    assert (await get_water_status())["type"] == "WATER_STATUS"


def _parts(text, now, published_at="2026-12-25T10:00:00+02:00"):
    """The answer for one post at a moment: date, hours and whether the water is off."""
    notices = water.collect_notices([{"text": text, "published_at": published_at}], {})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(water, "_now", lambda: datetime.fromisoformat(now))
        return [
            (item["date"][5:], item["from_time"], item["to_time"], item["has_outage"])
            for item in build_water_status(notices)["notices"]
        ]


@pytest.fixture
def before_the_outage(monkeypatch):
    monkeypatch.setattr(water, "_now", lambda: datetime(2026, 12, 25, 11, 0))


OFF_TEXT = "буде тимчасово припинено водопостачання у с. Стадники."


@pytest.mark.parametrize(
    "hours", ["26 грудня з 22:00 до 06:00", "з 22:00 26 грудня до 06:00 27 грудня"]
)
def test_night_outage_is_split_at_midnight(before_the_outage, hours):
    text = f"{hours} {OFF_TEXT}"
    evening, morning = ("12-26", "22:00", "23:59"), ("12-27", "00:00", "06:00")

    assert _parts(text, "2026-12-26T15:00") == [(*evening, False), (*morning, False)]
    assert _parts(text, "2026-12-26T23:59:30") == [(*evening, True), (*morning, False)]
    assert _parts(text, "2026-12-27T03:00") == [(*morning, True)]
    assert _parts(text, "2026-12-27T06:00") == []


def test_every_part_tells_the_whole_outage(before_the_outage, monkeypatch):
    text = f"26 грудня з 22:00 до 06:00 {OFF_TEXT}"
    notices = water.collect_notices(
        [{"text": text, "published_at": "2026-12-25T10:00:00+02:00"}], {}
    )
    status = build_water_status(notices)

    assert not water.INTERNAL_FIELDS & set().union(*status["notices"])
    for part in status["notices"]:
        assert (part["starts_at"], part["ends_at"]) == (
            "2026-12-26T22:00:00",
            "2026-12-27T06:00:00",
        )


@pytest.mark.parametrize("end", ["24:00", "00:00"])
def test_outage_until_midnight(before_the_outage, end):
    text = f"26 грудня з 20:00 до {end} {OFF_TEXT}"

    assert _parts(text, "2026-12-26T21:00") == [("12-26", "20:00", "23:59", True)]
    assert _parts(text, "2026-12-27T00:00") == []


def test_outage_with_hours_for_several_days(before_the_outage):
    text = f"З 26 по 28 грудня з 09:00 до 17:00 {OFF_TEXT}"

    assert [part[0] for part in _parts(text, "2026-12-25T12:00")] == ["12-26", "12-27", "12-28"]
    assert _parts(text, "2026-12-27T12:00") == [
        ("12-27", "09:00", "17:00", True),
        ("12-28", "09:00", "17:00", False),
    ]
    assert _parts(text, "2026-12-27T20:00") == [("12-28", "09:00", "17:00", False)]


@pytest.mark.parametrize(
    ("days", "first", "last"),
    [
        ("з 09:00 26 грудня до 17:00 28 грудня", "09:00", "17:00"),
        ("З 26.12.2026 по 28.12.2026", "00:00", "23:59"),
    ],
)
def test_outage_that_goes_on_for_days(before_the_outage, days, first, last):
    text = f"{days} {OFF_TEXT}"

    assert _parts(text, "2026-12-27T03:00") == [
        ("12-27", "00:00", "23:59", True),
        ("12-28", "00:00", last, False),
    ]
    assert _parts(text, "2026-12-25T12:00")[0] == ("12-26", first, "23:59", False)


OPEN_ENDED = "Через аварію до усунення пошкоджень припинено водопостачання у с. Стадники."


def test_outage_without_an_end_outlives_midnight(before_the_outage):
    assert _parts(OPEN_ENDED, "2026-12-25T23:00") == [("12-25", None, None, True)]
    assert _parts(OPEN_ENDED, "2026-12-26T09:00") == [("12-26", "00:00", None, True)]
    # After a day nobody knows, and after three it is forgotten.
    assert _parts(OPEN_ENDED, "2026-12-26T12:00") == [("12-26", None, None, None)]
    assert _parts(OPEN_ENDED, "2026-12-28T12:00") == []


@pytest.mark.parametrize(
    ("text", "is_over"),
    [
        (OPEN_ENDED, True),
        (f"з 09:00 25 грудня до 17:00 28 грудня {OFF_TEXT}", True),
        # Tomorrow's hours stay.
        (f"З 25 по 28 грудня з 09:00 до 17:00 {OFF_TEXT}", False),
        (f"27 грудня з 09:00 до 17:00 {OFF_TEXT}", False),
    ],
)
def test_restoration_on_the_next_day(monkeypatch, text, is_over):
    monkeypatch.setattr(water, "_now", lambda: datetime(2026, 12, 26, 9, 0))
    posts = [
        {"text": text, "published_at": "2026-12-25T10:00:00+02:00"},
        {"text": "Водопостачання відновлено.", "published_at": "2026-12-26T08:00:00+02:00"},
    ]

    assert (water.collect_notices(posts, {}) == []) is is_over


def test_building_numbers_are_not_days(before_the_outage):
    text = f"26 грудня з 09:00 до 17:00 {OFF_TEXT} Адреси: Зелена 5, 7 та 12"

    assert [part[0] for part in _parts(text, "2026-12-25T12:00")] == ["12-26"]


def test_misread_hours_are_not_a_night_outage(before_the_outage):
    assert _parts(f"26 грудня з 10:00 до 09:00 {OFF_TEXT}", "2026-12-26T12:00") == []
