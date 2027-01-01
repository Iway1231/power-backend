from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.api import apply_loe_schedule, build_mobile_home_response
from app.loe_schedule import (
    clear_loe_schedule_cache,
    fetch_loe_schedule,
    parse_loe_item,
    parse_loe_schedule,
    select_loe_schedule,
)


def test_parse_loe_schedule_reads_group_intervals_and_date():
    html = """
    <p>Графік погодинних відключень на 17.10.2026</p>
    <p>Інформація станом на 10:59 17.10.2026</p>
    <p>Група 1.1. Електроенергії немає з 20:00 до 22:30.</p>
    <p>Група 4.2. Електроенергії немає з 10:00 до 12:00, з 21:00 до 22:30.</p>
    <p>Група 5.2. Електроенергії є</p>
    """

    result = parse_loe_schedule(html)

    assert result["date"] == "2026-10-17"
    assert result["updated_at"] == "10:59 17.10.2026"
    assert result["groups"] == {
        "1.1": ["20:00-22:30"],
        "4.2": ["10:00-12:00", "21:00-22:30"],
        "5.2": [],
    }


# Copied from https://api.loe.lviv.ua/api/menu_items on 2026-12-23.
PUBLISHED_ITEM = {
    "id": 238,
    "name": "Today",
    "imageUrl": "/media/6b2abe9e295e1_GPV.png",
    "rawHtml": (
        "<div><p><b>Графік погодинних відключень на 23.12.2026</b></p>\n"
        "<p><b>Інформація станом на 20:16 22.12.2026</b></p>\n"
        "<p>Група 1.1. Електроенергія є.</p>\n"
        "<p>Група 1.2. Електроенергії немає з 17:00 до 20:00.</p>\n</div>"
    ),
}
EMPTY_ITEM = {"id": 256, "name": "Tomorrow", "imageUrl": "", "rawHtml": ""}


def test_parse_loe_item_reads_groups_with_and_without_outages():
    result = parse_loe_item(PUBLISHED_ITEM)

    assert result["date"] == "2026-12-23"
    assert result["updated_at"] == "20:16 22.12.2026"
    assert result["groups"] == {"1.1": [], "1.2": ["17:00-20:00"]}
    assert result["image_url"] == "https://api.loe.lviv.ua/media/6b2abe9e295e1_GPV.png"


def test_select_loe_schedule_prefers_today_then_tomorrow():
    def published(day):
        return {**parse_loe_item(PUBLISHED_ITEM), "date": day}

    empty = parse_loe_item(EMPTY_ITEM)
    today, tomorrow = published("2026-12-23"), published("2026-12-24")
    noon, midnight = datetime(2026, 12, 23, 12), datetime(2026, 12, 24, 0, 5)

    assert select_loe_schedule([today, tomorrow], noon) is today
    assert select_loe_schedule([empty, tomorrow], noon) is tomorrow
    # The items are not switched to the new day yet.
    assert select_loe_schedule([today, tomorrow], midnight) is tomorrow
    assert select_loe_schedule([today, empty], midnight)["date"] is None
    assert select_loe_schedule([empty, empty], noon)["groups"] == {}


@pytest.mark.asyncio
async def test_fetch_loe_schedule_reads_both_items_once(monkeypatch):
    requested = []
    today = datetime.now(ZoneInfo("Europe/Kyiv")).strftime("%d.%m.%Y")
    item = {**PUBLISHED_ITEM, "rawHtml": PUBLISHED_ITEM["rawHtml"].replace("23.12.2026", today)}

    def handler(request):
        requested.append(request.url.path)
        return httpx.Response(200, json=item if request.url.path.endswith("/238") else EMPTY_ITEM)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr("app.loe_schedule.httpx.AsyncClient", lambda **_kwargs: client)
    clear_loe_schedule_cache()
    try:
        first = await fetch_loe_schedule()
        second = await fetch_loe_schedule()
    finally:
        clear_loe_schedule_cache()

    assert first == second
    assert first["groups"]["1.2"] == ["17:00-20:00"]
    assert requested == ["/api/menu_items/238", "/api/menu_items/256"]


async def test_schedule_of_tomorrow_comes_with_the_one_of_today(monkeypatch):
    today = datetime.now(ZoneInfo("Europe/Kyiv"))
    tomorrow = today + timedelta(days=1)

    def handler(request):
        day = today if request.url.path.endswith("/238") else tomorrow
        html = PUBLISHED_ITEM["rawHtml"].replace("23.12.2026", day.strftime("%d.%m.%Y"))
        return httpx.Response(200, json={**PUBLISHED_ITEM, "rawHtml": html})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr("app.loe_schedule.httpx.AsyncClient", lambda **_kwargs: client)
    clear_loe_schedule_cache()
    try:
        schedule = await fetch_loe_schedule()
    finally:
        clear_loe_schedule_cache()

    expected = {"date": tomorrow.date().isoformat(), "outages": ["17:00-20:00"]}
    status = apply_loe_schedule({"loe": {"gpv": "1.2"}}, schedule)
    assert status["date"] == today.date().isoformat()
    assert build_mobile_home_response(status)["sections"][0]["tomorrow"] == expected
    assert apply_loe_schedule({"loe": {"gpv": "9.9"}}, schedule)["tomorrow"] is None


def test_an_unexpected_schedule_answer_is_an_upstream_failure():
    # /my-status catches ValueError and answers without the schedule.
    with pytest.raises(ValueError):
        parse_loe_item([])
