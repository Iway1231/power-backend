"""Accidents, repairs and restorations, checked against real posts from t.me/nya_merezhi."""

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from test_schedule_updates import DAY, IMAGE_POST, NO_OUTAGES, SCHEDULE, channel, my_status

from app import api, ocr, telegram_html
from app.config import GROUP_ORDER
from app.ocr import extract_schedule_from_image
from app.outage_notices import build_notices, day_outages, parse_event
from app.water import fetch_water_posts

__all__ = ["channel"]

KYIV = ZoneInfo("Europe/Kyiv")

GROUPS_ACCIDENT = (
    "⚠️ УВАГА! АВАРІЙНЕ ВІДКЛЮЧЕННЯ ЕЛЕКТРОЕНЕРГІЇ!\n\n"
    "Тимчасово знеструмлені споживачі груп 3.1 та 2.1."
)
SWITCHING_ALL_BUT_TWO = (
    "⚠️ УВАГА!\n\nЗ 14:45 для ліквідації наслідків аварії проводитимуться оперативні перемикання "
    "тривалістю орієнтовно 15 хвилин.\n\n"
    "Буде знеструмлено споживачів усіх груп, окрім груп 1.1 та 1.2.\n\nДякуємо за розуміння!"
)
RESTORED = "Аварію ліквідовано! Всі споживачі увімкнені💡"
REPAIR_OF_BUILDINGS = (
    "⚠️ Увага! Тимчасове припинення електропостачання ⚡️\n\n"
    "У зв’язку з проведенням планових ремонтних робіт на трансформаторній підстанції "
    "06.08.2026 р. з 09:00 до 13:00 буде тимчасово припинено електропостачання таких споживачів:\n"
    "⚡️вул. Т. Шевченка 24\n⚡️вул. Т. Шевченка 26\n⚡️вул. Т. Шевченка 28\n"
    "⚡️Новояворівське вище професійне училище (Т. Шевченка 20)\n\n"
    "Просимо вибачення за тимчасові незручності та дякуємо за розуміння!"
)


def at(value):
    return datetime.fromisoformat(value).replace(tzinfo=KYIV)


def times(event):
    return [tuple(value[5:16] for value in slot) for slot in event["slots"]]


def places(event):
    return {target["street"]: target["buildings"] for target in event["addresses"]}


def test_accident_without_an_end():
    event = parse_event(GROUPS_ACCIDENT, at("2026-12-08T08:09"))

    assert (event["kind"], event["scope"], event["groups"]) == (
        "emergency",
        "GROUPS",
        ["2.1", "3.1"],
    )
    assert times(event) == [("12-08T08:09", "12-08T11:09")]
    assert event["end_estimated"] and not event["end_known"]


def test_switching_for_all_groups_but_two():
    event = parse_event(SWITCHING_ALL_BUT_TWO, at("2026-12-08T14:40"))

    assert event["groups"] == [group for group in GROUP_ORDER if group not in ("1.1", "1.2")]
    assert times(event) == [("12-08T14:45", "12-08T15:00")]
    assert event["reason"] == "Для ліквідації наслідків аварії"
    assert event["end_estimated"] and event["end_known"]


def test_repair_names_only_the_listed_buildings():
    event = parse_event(REPAIR_OF_BUILDINGS, at("2026-08-04T09:07"))

    assert (event["kind"], event["scope"], event["groups"]) == ("repair", "PLACES", [])
    assert places(event) == {"т шевченка": ["20", "24", "26", "28"]}
    assert times(event) == [("08-06T09:00", "08-06T13:00")]
    assert event["reason"] == (
        "У зв’язку з проведенням планових ремонтних робіт на трансформаторній підстанції"
    )
    assert not event["end_estimated"]


@pytest.mark.parametrize(
    ("published", "text", "expected"),
    [
        (
            "2026-07-28T09:51",
            "29.07.2026 р. з 10:00 до 18:00 буде тимчасово припинено електропостачання таких споживачів:\n"
            "⚡️вул. Вербицького, 9а;\n⚡️вул. Вербицького, 3;\n⚡️вул. Шухевича, 8;\n⚡️газова дільниця;\n"
            "⚡️будівельний майданчик на вул. Шухевича;\n⚡️ вул. Шухевича, 11, блок «Б»;\n⚡️ ЦТП № 7.",
            {"вербицького": ["3", "9A"], "шухевича": ["11", "8"]},
        ),
        (
            "2026-09-04T13:37",
            "10.09.2026 з 09:00 до 16:00 буде тимчасово припинено електропостачання за такими адресами та об’єктами:\n\n"
            "📍 вул. Приозерна:\n3а, 3б, 5, 7\n\n📍 вул. Ю. Липи:\n1, 1А, 3\n\n🏢 Також без електропостачання залишаться:\n"
            "• Відділення Укрпошти 81053",
            {"приозерна": ["3A", "3Б", "5", "7"], "ю липи": ["1", "1A", "3"]},
        ),
        (
            "2025-04-09T11:46",
            "10.04.2025 року з 10 год. 00 хв. до 15 год 00 хв. буде припинене електропостачання споживачів групи 3.1 та 2.1\n"
            "⚡️вул. Приозерна 3а, б, в, 5;\n⚡️ вул. 50-річчя УПА 1, 3, 5",
            {"приозерна": ["3A", "3Б", "3В", "5"], "50 річчя упа": ["1", "3", "5"]},
        ),
        (
            "2026-09-23T08:53",
            "25.09.26р. з 9:00 до 12:00 буде тимчасово припинено електропостачання таких споживачів:\n"
            "торгові павільйони по вул. Мазепи та вул. Пасічника;\nвул. Пасічника 1",
            {"пасічника": ["1"]},
        ),
    ],
)
def test_real_address_lists(published, text, expected):
    event = parse_event(text, at(published))

    assert places(event) == expected
    assert event["scope"] == "PLACES"


def test_street_of_a_village_keeps_the_village():
    event = parse_event(
        "5 травня 2026 року з 10:00 до 16:00 буде тимчасово припинено електропостачання у смт Шкло "
        "за такими адресами:\n⚡️вул. Р. Шухевича\n⚡️пров. Новий",
        at("2026-05-04T12:14"),
    )

    assert event["addresses"] == [
        {"street": "р шухевича", "buildings": [], "locality": "шкло", "group": "1.2"},
        {"street": "новий", "buildings": [], "locality": "шкло", "group": "1.2"},
    ]
    # The village itself is not switched off as a whole.
    assert event["entities"] == []


@pytest.mark.parametrize(
    ("published", "text", "expected"),
    [
        (
            "2026-09-04T13:35",
            "07.09.2026 з 08:30 до 09:00 та 08.09.2026 з 16:30 до 17:30 буде тимчасово припинено електропостачання споживачів групи 1.1 та 1.2.",
            [("09-07T08:30", "09-07T09:00"), ("09-08T16:30", "09-08T17:30")],
        ),
        (
            "2026-09-11T09:41",
            "17.09.2026 з 08:30 до 09:00 та з 16:30 до 17:30 буде тимчасово припинено електропостачання споживачів групи 1.1 та 1.2.",
            [("09-17T08:30", "09-17T09:00"), ("09-17T16:30", "09-17T17:30")],
        ),
        (
            "2026-12-08T12:07",
            "У зв’язку з аварійною ситуацією на підстанції завтра 9 грудня з 09:00 до 18:00 буде припинено електропостачання для споживачів груп 1.1 та 1.2.",
            [("12-09T09:00", "12-09T18:00")],
        ),
        (
            "2025-07-27T13:45",
            "У зв’язку з аварійною ситуацією на основній підстанції, з 13:50 орієнтовно на 1 годину буде припинено електропостачання споживачів груп 1.1 та 1.2.",
            [("07-27T13:50", "07-27T14:50")],
        ),
        (
            "2025-08-01T09:43",
            "У зв’язку з ліквідацією наслідків аварійної ситуації, що мала місце 27 липня, сьогодні відбувається перехід на нормальну схему.\n"
            "У період з 14:00 до 14:30 тимчасово буде припинено електропостачання споживачів груп 1.1 та 1.2.",
            [("08-01T14:00", "08-01T14:30")],
        ),
        (
            "2026-10-21T15:21",
            "У зв’язку з проведенням оперативних перемикань сьогодні о 15:30 буде тимчасово відключено електропостачання для груп 1.1 та 1.2.\n"
            "⏳ Орієнтовна тривалість відключення — 10–30 хвилин.",
            [("10-21T15:30", "10-21T16:00")],
        ),
        (
            "2025-03-06T14:54",
            "⚡️ Аварія на підстанції! ⚡️\nВідключено споживачів групи 6.1\nОрієнтовний час ліквідації аварії до 17:30",
            [("03-06T14:54", "03-06T17:30")],
        ),
    ],
)
def test_real_times(published, text, expected):
    event = parse_event(text, at(published))

    assert times(event) == expected
    assert event["scope"] == "GROUPS"


@pytest.mark.parametrize(
    "text",
    [
        "Оновлена інформація станом на 14:30 03.12.2026:\n⚡️ з 15:00 вводяться ГПВ у обсязі 0,5 черги. О 15:00 буде відключено групу 6.1.",
        "‼️ Увага ‼️\nЗ 10:40 вводяться графіки аварійних відключень!!!\n⚡️ з 10:40 до 12:00 відключаються групи 2.1, 2.2.",
        "🔌 Поступово намагаємося відновити електропостачання.\nНаразі розпочинаємо підключення черг 3.2 та 4.2.\nПісля чого здійснимо перемикання.",
        "❗️Зʼясовуємо причину❗️\nМожливі короткочасні відключення електроенергії по м. Новояворівськ.",
        "Сьогодні особливе свято. Христос Воскрес!",
    ],
    ids=["limits", "emergency-schedule", "switching-on", "only-possible", "holiday"],
)
def test_other_posts_are_not_outages(text):
    assert parse_event(text, at("2026-12-03T14:36")) is None


def test_promise_to_restore_is_not_a_restoration():
    event = parse_event(
        "У зв’язку з аварійною ситуацією буде тимчасово знеструмлено чергу 6.1.\n"
        "⏳ Орієнтовна тривалість відключення — 4 години.\n"
        "🔧 Фахівці вже працюють над усуненням аварії та якнайшвидшим відновленням електропостачання.",
        at("2026-10-28T09:39"),
    )

    assert (event["type"], event["groups"]) == ("outage", ["6.1"])


def event_of(post_id, published, text):
    return {
        **parse_event(text, at(published)),
        "post_id": post_id,
        "url": "",
        "published_at": at(published).isoformat(),
    }


def test_restoration_ends_the_accident_but_not_a_repair():
    repair = (
        "24.12.2026 з 09:00 до 16:00 буде припинено електропостачання споживачів групи 4.1\n"
        "У зв’язку з проведенням ремонтних робіт"
    )
    notices = build_notices(
        [
            event_of("1", f"{DAY}T08:00", repair),
            event_of("2", f"{DAY}T10:00", GROUPS_ACCIDENT),
            event_of("3", f"{DAY}T10:20", RESTORED),
        ]
    )

    assert [notice["restored_at"] for notice in notices] == [None, at(f"{DAY}T10:20").isoformat()]
    assert notices[1]["end"] == at(f"{DAY}T10:20").isoformat()
    assert not notices[1]["end_estimated"]


def test_restoration_may_name_the_groups():
    now = at(f"{DAY}T10:20")
    event = parse_event("Електропостачання черг 2.1 та 3.1 відновлено!", now)
    assert event == {"type": "restored", "groups": ["2.1", "3.1"]}
    for text in (
        "Електропостачання черг 2.1 та 3.1 ще не відновлено",
        "Електропостачання не відновлено",
        "Електропостачання групи 2.1 буде відновлено о 12:00",
    ):
        assert (parse_event(text, now) or {}).get("type") != "restored"


def test_repeated_post_is_one_notice():
    notices = build_notices(
        [
            event_of("148", f"{DAY}T10:00", GROUPS_ACCIDENT),
            event_of("149", f"{DAY}T11:00", GROUPS_ACCIDENT),
        ]
    )

    assert [(notice["id"], notice["end"][11:16]) for notice in notices] == [("148", "14:00")]


def test_accident_over_midnight_is_on_both_days():
    days = day_outages(build_notices([event_of("1", f"{DAY}T23:00", GROUPS_ACCIDENT)]))

    assert {
        day: [(i["from_time"], i["to_time"]) for i in items[0]["status"]["intervals"]]
        for day, items in days.items()
    } == {DAY: [("23:00", "23:59")], "2026-12-25": [("00:00", "02:00")]}


# ------------------------------------------------------------- full refresh


def post(number, clock, text="", image=None):
    return {
        "post_id": f"nya_merezhi/{number}",
        "text": " ".join(text.split()),
        "lines": text,
        "image": image,
        "published_at": at(f"{DAY}T{clock}").isoformat(),
    }


def notices_at(monkeypatch, group):
    return [(n["id"][-3:], bool(n["restored_at"])) for n in api.current_notices(group)]


def test_accident_and_its_end(channel, monkeypatch):
    accident = post(540, "10:00", GROUPS_ACCIDENT)

    status = channel([IMAGE_POST, accident], "10:10", ocr=NO_OUTAGES)
    assert my_status(status, "3.1", "10:10")[0] == "OFF"
    assert my_status(status, "4.1", "10:10")[0] == "ON"
    assert notices_at(monkeypatch, "3.1") == [("540", False)]
    assert notices_at(monkeypatch, "4.1") == []

    status = channel([IMAGE_POST, accident, post(541, "10:20", RESTORED)], "10:25", ocr=NO_OUTAGES)
    assert my_status(status, "3.1", "10:25")[0] == "ON"
    assert notices_at(monkeypatch, "3.1") == [("540", True)]


def test_end_of_an_accident_on_a_day_without_a_schedule(channel):
    accident = post(540, "10:00", GROUPS_ACCIDENT)
    assert my_status(channel([accident], "10:10"), "3.1", "10:10")[0] == "OFF"

    status = channel([accident, post(541, "10:20", RESTORED)], "10:25")

    assert my_status(status, "3.1", "10:25")[0] == "ON"


def test_posters_without_a_caption(channel, monkeypatch):
    poster = post(540, "14:19", image="https://example.test/accident.jpg")
    accident = {"groups": {}, "type": "POSTER", "poster": "EMERGENCY"}

    with pytest.raises(api.StatusRefreshUnavailable):
        channel([poster], "14:25", ocr=accident)

    # Nobody is named, so every group is told and none is shown as switched off.
    assert notices_at(monkeypatch, "1.1") == notices_at(monkeypatch, "6.2") == [("540", False)]
    notice = api.current_notices("1.1")[0]
    assert (notice["scope"], notice["end_known"]) == ("UNKNOWN", False)

    with pytest.raises(api.StatusRefreshUnavailable):
        channel([poster, post(541, "14:58", RESTORED)], "15:00", ocr=accident)
    assert notices_at(monkeypatch, "1.1") == [("540", True)]


def test_notice_survives_a_restart_and_leaving_the_page(channel, monkeypatch):
    repair = post(
        500,
        "08:00",
        "26.12.2026 з 09:00 до 13:00 буде припинено електропостачання споживачів групи 4.1",
    )
    channel([IMAGE_POST, repair], "08:10")
    monkeypatch.setattr(api, "_outage_events", None)

    channel([IMAGE_POST, post(540, "12:00", GROUPS_ACCIDENT)], "12:10")

    assert [n["id"][-3:] for n in api.current_notices("4.1")] == ["500"]
    stored = asyncio.run(api.load_dated_status("2026-12-26"))
    assert [i["reason"] for i in stored.intervals] == [None]


def test_home_screen_gets_the_notices_without_a_schedule(channel, monkeypatch):
    with pytest.raises(api.StatusRefreshUnavailable):
        channel(
            [post(540, "14:19", image="https://example.test/a.jpg")],
            "14:25",
            ocr={"groups": {}, "type": "POSTER", "poster": "EMERGENCY"},
        )

    async def pending():
        raise api.SchedulePendingError()

    monkeypatch.setattr(api, "get_power_status", pending)
    home = asyncio.run(api.get_mobile_home(group="2.1", include_water=False))

    assert home["primary"]["status"] == "UNKNOWN"
    assert [n["kind"] for n in home["primary"]["notices"]] == ["emergency"]


def test_schedule_change_carries_its_reason(channel):
    update = post(
        541,
        "09:00",
        "У зв’язку з погіршенням ситуації в енергосистемі за вказівкою НЕК «Укренерго» запроваджуються додаткові обмеження.\n"
        "🔴 Додатково відключаємо групи 3.1 та 3.2 з 12:30 до 16:00.",
    )
    cancel = post(542, "10:00", "⚡️ відміна всіх обмежень по ГПВ до окремої вказівки.")

    changed = channel([IMAGE_POST, update], "09:05", ocr=SCHEDULE)["change"]
    cancelled = channel([IMAGE_POST, update, cancel], "10:05", ocr=SCHEDULE)["change"]

    assert changed["reason"] == (
        "У зв’язку з погіршенням ситуації в енергосистемі за вказівкою НЕК «Укренерго»"
    )
    assert not changed["cancelled"]
    assert cancelled["cancelled"]


@pytest.mark.parametrize(
    ("number", "expected"), [(484, "EMERGENCY"), (486, "RESTORED")], ids=["accident", "restored"]
)
def test_real_posters_are_recognized_without_reading(number, expected, monkeypatch):
    monkeypatch.setattr(ocr, "read_page", lambda _img: pytest.fail("Tesseract was started"))
    result = extract_schedule_from_image(f"tests/images/channel/{number}.jpg")

    assert (result["type"], result["poster"]) == ("POSTER", expected)


@pytest.mark.parametrize(
    ("words", "expected"),
    [
        ("аварійне | і \\ електроенергії wy", "EMERGENCY"),
        ("тепло електропостачання відновленої пи", "RESTORED"),
        ("тимчасове припинення електропостачання", "INTERRUPTION"),
        ("вітаємо з днем енергетика", None),
    ],
)
def test_poster_of_a_new_design_is_recognized_by_its_words(words, expected):
    assert ocr.find_poster(words) == expected


def test_post_text_keeps_its_lines(monkeypatch):
    page = (
        '<div class="tgme_widget_message" data-post="nya_merezhi/1">'
        '<div class="tgme_widget_message_text"><b>1</b>7.09.2026<br/>вул. Зелена</div>'
        '<time datetime="2026-09-11T06:41:01+00:00"></time></div>'
    )

    async def respond(*_args, **_kwargs):
        return type("Response", (), {"text": page})()

    monkeypatch.setattr(telegram_html, "get_with_retry", respond)
    parsed = asyncio.run(telegram_html.fetch_latest_posts())[0]

    assert parsed["lines"] == "17.09.2026\nвул. Зелена"


async def test_answer_to_a_post_is_read_without_its_quote(monkeypatch):
    page = (
        '<div class="tgme_widget_message" data-post="nya_merezhi/2">'
        '<a class="tgme_widget_message_reply" href="https://t.me/nya_merezhi/1">'
        '<div class="tgme_widget_message_text js-message_reply_text">Аварійне відключення</div></a>'
        '<div class="tgme_widget_message_text js-message_text">Електропостачання відновлено</div>'
        '<time datetime="2026-09-11T06:41:01+00:00"></time></div>'
    )

    async def respond(*_args, **_kwargs):
        return type("Response", (), {"text": page})()

    monkeypatch.setattr(telegram_html, "get_with_retry", respond)
    monkeypatch.setattr("app.water.get_with_retry", respond)

    for posts in (await telegram_html.fetch_latest_posts(), await fetch_water_posts()):
        assert [post["text"] for post in posts] == ["Електропостачання відновлено"]


REPAIR_ON = (
    "У зв’язку з ремонтними роботами {} буде тимчасово припинено електропостачання "
    "таких споживачів:\nс. Старичі"
)


@pytest.mark.parametrize(
    ("days", "expected"),
    [
        (
            "З 28 по 30 грудня з 09:00 до 17:00",
            [(f"12-{day}T09:00", f"12-{day}T17:00") for day in (28, 29, 30)],
        ),
        (
            "28.12.2026-30.12.2026 з 9:00 до 17:00",
            [(f"12-{day}T09:00", f"12-{day}T17:00") for day in (28, 29, 30)],
        ),
        (
            "28 та 29 грудня з 09:00 до 17:00",
            [(f"12-{day}T09:00", f"12-{day}T17:00") for day in (28, 29)],
        ),
        (
            "з 30 грудня по 2 січня з 09:00 до 17:00",
            [(f"{day}T09:00", f"{day}T17:00") for day in ("12-30", "12-31", "01-01", "01-02")],
        ),
        ("з 09:00 28 грудня до 17:00 30 грудня", [("12-28T09:00", "12-30T17:00")]),
        ("28 грудня з 22:00 до 06:00 29 грудня", [("12-28T22:00", "12-29T06:00")]),
    ],
)
def test_repair_for_several_days(days, expected):
    event = parse_event(REPAIR_ON.format(days), at("2026-12-25T12:00"))

    assert times(event) == expected
    assert not event["end_estimated"]


HOURS_FOR_A_GROUP = "Електроенергії немає з 13:00 по 15:00 24.12.2026 для груп 3.1"


def test_hours_in_a_text_are_added_to_the_schedule(channel):
    status = channel([IMAGE_POST, post(540, "11:00", HOURS_FOR_A_GROUP)], "12:00")

    assert status["type"] == "GROUP_SCHEDULE"
    assert my_status(status, "3.1", "14:00")[0] == "OFF"
    assert my_status(status, "2.1", "10:00") == ("OFF", ["08:00-12:00"])
    assert my_status(status, "1.1", "14:00") == ("ON", ["16:00-20:00"])


@pytest.mark.parametrize("refreshed_before", [False, True])
def test_hours_for_nobody_do_not_replace_the_schedule(channel, refreshed_before):
    text = post(540, "11:00", "Електроенергії немає з 13:00 по 15:00 24.12.2026")
    if refreshed_before:
        channel([IMAGE_POST], "11:00")
    else:
        # The schedule wins also when its image is read later than the text.
        assert channel([text], "11:00")["type"] == "HOURLY_SCHEDULE"
    status = channel([IMAGE_POST, text], "12:00")

    assert status["type"] == "GROUP_SCHEDULE"
    assert my_status(status, "2.1", "10:00") == ("OFF", ["08:00-12:00"])


def test_hours_with_power_are_not_an_outage():
    text = "Електроенергія є з 08:00 по 12:00, електроенергії немає з 12:00 по 16:00, група 2.1"

    assert times(parse_event(text, at("2026-12-24T07:00"))) == [("12-24T12:00", "12-24T16:00")]


def test_schedule_of_tomorrow_is_available_without_one_for_today(channel):
    published = {**IMAGE_POST, "published_at": "2026-12-24T18:00:00+00:00"}
    tomorrow = "2026-12-25"
    channel([published], "21:00", ocr={**SCHEDULE, "date": tomorrow})

    answer = asyncio.run(api.get_tomorrow_power_status())

    assert answer["date"] == tomorrow
    assert answer["status"].groups["2.1"].outages == ["08:00-12:00"]


def test_schedule_of_tomorrow_that_is_not_published(channel):
    channel([IMAGE_POST], "12:00")

    assert asyncio.run(api.get_tomorrow_power_status()) == {"date": "2026-12-25", "status": None}
