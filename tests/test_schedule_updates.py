"""Schedule updates, checked against real posts from t.me/nya_merezhi."""

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app import api
from app.config import GROUP_ORDER
from app.models import PowerStatus
from app.ocr import extract_schedule_from_image
from app.parser import parse_power_text
from app.schedule_updates import apply_schedule_updates, parse_schedule_update

KYIV = ZoneInfo("Europe/Kyiv")


def local(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=KYIV)


def clock(minutes):
    return None if minutes is None else f"{minutes // 60:02d}:{minutes % 60:02d}"


def summarize(update):
    return [
        (op["kind"], clock(op["start"]), clock(op["end"]), op.get("groups"), op.get("size"))
        for op in update["operations"]
    ]


REAL_POSTS = [
    (
        "до 19:00 дію графіка погодинних відключень скасовано.",
        [("cancel_all", "12:00", "19:00", None, None)],
    ),
    (
        "⚡️ Введено обмеження електропостачання. 🔌 Стабілізаційні відключення тривають згідно з графіком на сьогодні.",
        [("restore", "12:00", None, None, None)] * 2,
    ),
    (
        "Зміни до графіку погодинних вимкнень на 01.12.2026! - з 17:00 до 18:00 без стабілізаційних відключень; - з 18:00 до 20:00 відключаємо групу 3.2; - з 20:00 до 22:00 відключаємо групу 4.1. Про можливі зміни повідомимо додатково.",
        [
            ("cancel_all", "17:00", "18:00", None, None),
            ("groups_off", "18:00", "20:00", ["3.2"], None),
            ("groups_off", "20:00", "22:00", ["4.1"], None),
        ],
    ),
    (
        "Оновлення інформації щодо графіку погодинних вимкнень ❗️❗️❗️ До 19:00 без обмежень, далі згідно графіку💡",
        [("cancel_all", "12:00", "19:00", None, None)],
    ),
    (
        "✅❗Відключення скасовано до окремої вказівки НЕК «Укренерго». У разі відновлення дії графіків відключень буде повідомлено додатково.",
        [("cancel_all", "12:00", None, None, None)],
    ),
    (
        "⚡️ по вказівці диспетчера з 17:00 вводяться графіки погодинних вимкнень. ⚡️ З 17:00 будуть відключені черги 2.1 і 2.2. ⚡️ З 18:00 будуть відключені черги 3.1 і 3.2.",
        [
            ("restore", "17:00", None, None, None),
            ("groups_off", "17:00", None, ["2.1", "2.2"], None),
            ("groups_off", "18:00", None, ["3.1", "3.2"], None),
        ],
    ),
    (
        "Оновлена інформація станом на 11:20, 01.12.2026 щодо стабілізаційних відключень: ⚡️ скасовано 1 черга, включаємо 4.1; 4.2",
        [("groups_on", "12:00", None, ["4.1", "4.2"], None)],
    ),
    (
        "Оновлена інформація станом на 11:30, 01.12.2026 щодо стабілізаційних відключень: ⚡️ скасовано всі обмеження, включаємо 5.1.",
        [("cancel_all", "12:00", None, None, None)],
    ),
    (
        "Оновлена інформація станом на 16:00, 01.12.2026: ⚡️ вводяться графіки погодинних вимкнень (ГПВ) згідно графіку на 01.12.2026 р.",
        [("restore", "12:00", None, None, None)],
    ),
    (
        "Повідомляємо, що дію графіка погодинних відключень електроенергії скасовано до окремої вказівки НЕК «Укренерго». Про відновлення дії графіка буде повідомлено додатково.",
        [("cancel_all", "12:00", None, None, None)],
    ),
    (
        "⚡️ з 15:30 вводяться обмеження у обсязі 1,5 черги. Відключаємо згідно ГПВ групу 2.2 та 3.1.",
        [("groups_off", "15:30", None, ["2.2", "3.1"], 1.5)],
    ),
    (
        "⚡️ скасовано обмеження по ГПВ одної черги. Включаємо 3.1 та 3.2.",
        [("groups_on", "12:00", None, ["3.1", "3.2"], None)],
    ),
    (
        "⚠️ Увага! Зміни у ГПВ на 01.12.2026р.! У зв’язку з погіршенням ситуації в енергосистемі за вказівкою НЕК «Укренерго» запроваджуються додаткові обмеження електропостачання. 🔴 Додатково відключаємо групи 3.1 та 3.2 з 12:30 до 16:00. Про подальші зміни повідомимо додатково.",
        [("groups_off", "12:30", "16:00", ["3.1", "3.2"], None)],
    ),
    (
        "За розпорядженням НЕК «Укренерго» сьогодні, з 20:00 до 23:59, застосовуватиметься одна черга графіків погодинних відключень (ГПВ). 🔴 Електропостачання буде відсутнє у споживачів групи 5.1 та 5.2.",
        [("groups_off", "20:00", "23:59", ["5.1", "5.2"], 1.0)],
    ),
    (
        "⚡️ з 10:30 відміна обмежень у розмірі 0,5 черги по ГПВ. Включаємо групу 3.1.",
        [("groups_on", "10:30", None, ["3.1"], None)],
    ),
    (
        "⚡️ у звʼязку з тим що ГПВ у розмірі однієї черги діють і надалі відключаємо групи 4.1, 4.2.",
        [("groups_off", "12:00", None, ["4.1", "4.2"], 1.0)],
    ),
    (
        "⚡️ з 9:00 вводяться графіки ГПВ у розмірі однієї черги. 🔴 з 9:30 відключаємо черги 3.2 і 6.1.",
        [("groups_off", "09:30", None, ["3.2", "6.1"], 1.0)],
    ),
    (
        "⚡️ відміна всіх обмежень по ГПВ до 14:00. З 14:00 будуть застосовані ГПВ відповідно до існуючого графіку на сьогодні.",
        [("cancel_all", "12:00", "14:00", None, None), ("restore", "14:00", None, None, None)],
    ),
    (
        "⚡ Увага! Зміни у графіках погодинних відключень! Відповідно до розпорядження НЕК «Укренерго» застосування обмежень електроспоживання продовжено до 22:00. У зв’язку з цим дію графіків погодинних відключень для груп 1.2, 3.2 та 4.1 продовжено до 22:00.",
        [("extend", "12:00", "22:00", ["1.2", "3.2", "4.1"], None)],
    ),
    (
        "Оновлена інформація станом на 13:50 01.12.2026: ⚡️ відміна всіх обмежень по ГПВ до кінця доби.",
        [("cancel_all", "12:00", None, None, None)],
    ),
    (
        "Оновлена інформація станом на 7:30 01.12.2026: ⚡️ з 8:00 будуть задіяні всі відключення по ГПВ згідно з графіком на сьогодні.",
        [("restore", "08:00", None, None, None)],
    ),
    (
        "Увага! У зв’язку з погіршенням ситуації в енергосистемі України вводяться додаткові обмеження електропостачання. Сьогодні 01.12.26 без електроенергії (відключені) будуть: ⚡️ 16:00–19:00 — групи 1.1, 1.2, 2.1, 2.2 ⚡️ 19:00–22:00 — групи 3.1, 3.2, 4.1, 4.2 ⚡️ 22:00–23:59 — групи 5.1, 5.2, 6.1, 6.2 У разі змін повідомимо додатково. Просимо використовувати електроенергію ощадливо.",
        [
            ("restore", "12:00", None, None, None),
            ("groups_off", "16:00", "19:00", ["1.1", "1.2", "2.1", "2.2"], None),
            ("groups_off", "19:00", "22:00", ["3.1", "3.2", "4.1", "4.2"], None),
            ("groups_off", "22:00", "23:59", ["5.1", "5.2", "6.1", "6.2"], None),
        ],
    ),
]


@pytest.mark.parametrize(("text", "expected"), REAL_POSTS)
def test_real_posts_are_understood(text, expected):
    update = parse_schedule_update(text, local("2026-12-01T12:00"))

    assert update["date"] == "2026-12-01"
    assert summarize(update) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Графік погодинних відключень на завтра. Ситуація в енергосистемі може змінюватися, тому протягом доби можливі зміни. Слідкуйте за оновленнями.",
        "⚡ Увага! Зміни у графіках погодинних відключень!",
        "Аварійне відключення споживачів групи 6.1. Причину зʼясовуємо.",
        "💡Додатково вмикаємо чергу 3.1",
        "Оновлена інформація станом на 7:00 15.11.2026: ⚡️ відміна всіх обмежень по ГПВ.",
    ],
    ids=["caption", "heading", "emergency", "no-topic", "other-day"],
)
def test_other_posts_do_not_change_the_schedule(text):
    assert parse_schedule_update(text, local("2026-12-01T12:00")) is None


@pytest.mark.parametrize(
    ("hours", "start", "end"),
    [
        ("17:00-19:30", "17:00", "19:30"),
        ("17:30 – 19:30", "17:30", "19:30"),
        ("з 17:30—19:30", "17:30", "19:30"),
        ("22:00-00:00", "22:00", "23:59"),
    ],
)
def test_hours_can_be_written_with_a_dash(hours, start, end):
    text = f"Відключаємо групу 3.1 по ГПВ {hours}."
    update = parse_schedule_update(text, local("2026-12-01T12:00"))

    assert summarize(update) == [("groups_off", start, end, ["3.1"], None)]


def test_update_about_tomorrow_covers_the_whole_day():
    update = parse_schedule_update(
        "Завтра відміна всіх обмежень по ГПВ.", local("2026-12-01T21:00")
    )

    assert update["date"] == "2026-12-02"
    assert summarize(update) == [("cancel_all", "00:00", None, None, None)]


def replay(groups, posts):
    updates = [parse_schedule_update(text, local(published)) for published, text in posts]
    result = apply_schedule_updates(groups, updates)
    return {group: outages for group, outages in result.items() if outages}


DECEMBER_3 = {
    **dict.fromkeys(["1.1", "1.2", "2.1"], ["18:30-21:00"]),
    **dict.fromkeys(["2.2", "3.1", "3.2"], ["08:00-11:30"]),
    **dict.fromkeys(["4.1", "4.2", "5.1"], ["11:30-15:00"]),
    **dict.fromkeys(["5.2", "6.1", "6.2"], ["15:00-18:30"]),
}
DECEMBER_3_POSTS = [
    (
        "2026-12-03T11:33",
        "Оновлена інформація станом на 11:30, 03.12.2026: ⚡️ на даний діють графіки ГПВ у обсязі 1 черги. Відключаємо групу 4.1 і 5.1.",
    ),
    (
        "2026-12-03T12:16",
        "Оновлена інформація станом на 12:15 03.12.2026: ⚡️ відміна ГПВ. Включаємо групи  4.1 і 5.1.",
    ),
    (
        "2026-12-03T14:36",
        "Оновлена інформація станом на 14:30 03.12.2026: ⚡️ з 15:00 вводяться ГПВ у обсязі 0,5 черги. О 15:00 буде відключено групу 6.1.",
    ),
    (
        "2026-12-03T15:39",
        "Оновлена інформація станом на 15:35 03.12.2026: ⚡️ з 16:00 вводяться ГПВ у обсязі 1,5 черги. З 16:00 буде відключено групу 5.2 і 6.2.",
    ),
    (
        "2026-12-03T16:48",
        "Оновлена інформація станом на 16:45 03.12.2026: ⚡️ відміна ГПВ однієї черги. Включаємо групи 6.1 і 6.2.",
    ),
    (
        "2026-12-03T18:01",
        "Оновлена інформація станом на 18:00 03.12.2026: ⚡️ відміна всіх обмежень по ГПВ.",
    ),
]


def test_whole_real_day_with_growing_and_shrinking_limits():
    assert replay(DECEMBER_3, DECEMBER_3_POSTS) == {
        **dict.fromkeys(["2.2", "3.1", "3.2"], ["08:00-11:30"]),
        "4.1": ["11:30-12:16"],
        "4.2": ["11:30-11:33"],
        "5.1": ["11:30-12:16"],
        "5.2": ["16:00-18:01"],
        "6.1": ["15:00-16:48"],
        "6.2": ["16:00-16:48"],
    }


def test_schedule_returns_after_the_named_slot():
    result = replay(DECEMBER_3, DECEMBER_3_POSTS[1:3])

    assert result["6.1"] == ["15:00-18:30"]
    assert "5.2" not in result and "6.2" not in result
    assert result["1.1"] == ["18:30-21:00"]


def test_real_day_with_consecutive_partial_limits():
    schedule = {
        "1.1": ["13:00-16:30", "20:00-23:59"],
        "2.2": ["09:30-13:00", "16:30-20:00"],
        "3.1": ["06:00-09:30", "13:00-16:30", "20:00-23:59"],
        "4.1": ["09:30-13:00", "16:30-20:00"],
        "4.2": ["09:30-13:00", "16:30-20:00"],
        "6.1": ["06:00-09:30", "13:00-16:30"],
        "6.2": ["06:00-09:30", "16:30-20:00"],
    }
    posts = [
        ("2026-12-15T12:58", "⚡️ відміна всіх обмежень по ГПВ до окремої вказівки."),
        (
            "2026-12-15T15:11",
            "⚡️ з 15:30 вводяться ГПВ у розмірі однієї черги; 🔴 з 15:30 будуть відключені групи 3.1 і 6.1.",
        ),
        (
            "2026-12-15T16:08",
            "⚡️ з 16:30 вводяться ГПВ у розмірі 1,5 черги; 🔴 з 16:30 будуть відключені групи 4.1, 4.2, 6.2.",
        ),
    ]

    assert replay(schedule, posts) == {
        "1.1": ["20:00-23:59"],
        "2.2": ["09:30-12:58"],
        "3.1": ["06:00-09:30", "15:30-16:30", "20:00-23:59"],
        "4.1": ["09:30-12:58", "16:30-20:00"],
        "4.2": ["09:30-12:58", "16:30-20:00"],
        "6.1": ["06:00-09:30", "15:30-16:30"],
        "6.2": ["06:00-09:30", "16:30-20:00"],
    }


def test_extension_continues_the_last_slot():
    result = replay(
        {"1.2": ["08:00-12:00", "16:00-20:00"], "2.1": ["16:00-20:00"]},
        [("2026-12-14T19:50", "дію графіків відключень для груп 1.2 продовжено до 22:00.")],
    )

    assert result == {"1.2": ["08:00-12:00", "16:00-22:00"], "2.1": ["16:00-20:00"]}


# ------------------------------------------------------------- full refresh

DAY = "2026-12-24"
IMAGE_POST = {
    "post_id": "nya_merezhi/530",
    "text": "",
    "image": "https://example.test/530.jpg",
    "published_at": "2026-12-23T19:33:50+00:00",
}
EMERGENCY_POST = {
    "post_id": "nya_merezhi/531",
    "text": "⚠️ Увага! Аварійна ситуація! Тимчасове припинення електропостачання ⚡️ У зв’язку з виконанням аварійно-ремонтних робіт на підстанції 24.12.2026 р. з 13:00 до 14:00 буде тимчасово припинено електропостачання споживачів гр. 1.1.(Промзона «Техкомплекс») та частково споживачів гр. 1.2 (Промзона «Дирекція» житлові масиви «Дачі», «Дачі 2», «Гірник»)",
    "image": None,
    "published_at": "2026-12-24T10:53:30+00:00",
}
SCHEDULE = {
    "groups": {
        **{group: [] for group in GROUP_ORDER},
        "1.1": ["16:00-20:00"],
        "2.1": ["08:00-12:00"],
    },
    "date": DAY,
}
HOURS = {"1.1": ["16:00-20:00"], "2.1": ["08:00-12:00"]}
# Only group 1.1 was read from this image.
PARTLY_READ = {"groups": {"1.1": ["16:00-20:00"]}, "date": DAY}


def text_post(published_at, text):
    return {"post_id": published_at, "text": text, "image": None, "published_at": published_at}


@pytest.fixture
def channel(monkeypatch, tmp_path):
    """Refresh from given posts at a given Kyiv time on 24 December 2026."""
    (tmp_path / "history").mkdir()
    monkeypatch.setattr(api, "HISTORY_DIR", tmp_path / "history")
    monkeypatch.setattr(api.config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(api._redis_store, "get_json", lambda key: asyncio.sleep(0, result=None))
    monkeypatch.setattr(api._redis_store, "set_json", lambda *args: asyncio.sleep(0, result=True))
    downloads = []

    async def download(url):
        downloads.append(url)
        path = tmp_path / "download.jpg"
        path.write_bytes(url.encode())
        return str(path)

    monkeypatch.setattr(api, "download_image", download)
    real_now = api._current_local_datetime

    def refresh(posts, at, ocr=SCHEDULE):
        now = local(f"{DAY}T{at}")
        monkeypatch.setattr(api, "current_status_date", lambda _now=None: DAY)
        monkeypatch.setattr(
            api, "_current_local_datetime", lambda value=None: real_now(value or now)
        )
        monkeypatch.setattr(
            api, "fetch_latest_posts", lambda limit=20: asyncio.sleep(0, result=posts)
        )

        def recognize(_path, _published):
            if isinstance(ocr, Exception):
                raise ocr
            return ocr

        monkeypatch.setattr(api, "extract_schedule_from_image", recognize)
        api._ocr_memory_cache.clear()
        api._ocr_retry_at.clear()
        result = asyncio.run(api._fetch_power_status())
        return result if isinstance(result, dict) else result.model_dump()

    refresh.downloads = downloads
    return refresh


def outages(status):
    return {g: v["outages"] for g, v in status["groups"].items() if v["outages"]}


def test_emergency_is_shown_next_to_the_schedule(channel):
    status = channel([IMAGE_POST, EMERGENCY_POST], "12:55")

    assert status["type"] == "GROUP_SCHEDULE"
    assert outages(status) == HOURS
    mine = api.build_my_naftogaz_status(status, "1.1", now=local(f"{DAY}T12:55"))
    assert mine["outages"] == ["13:00-14:00", "16:00-20:00"]
    other = api.build_my_naftogaz_status(status, "3.1", now=local(f"{DAY}T12:55"))
    assert other["has_outage"] is False

    later = channel([IMAGE_POST, EMERGENCY_POST], "17:00")

    assert outages(later) == HOURS
    assert not later["intervals"]


def test_partly_affected_group_is_limited_to_its_named_places():
    whole, partial = parse_power_text(EMERGENCY_POST["text"])["intervals"]

    assert whole["naftogaz"] == {"group": "1.1"}
    assert "entities" not in whole
    assert partial["naftogaz"] == {"group": "1.2"}
    # The app compares these with the address names from /naftogaz/groups.
    assert [place["name"] for place in partial["entities"]] == [
        "Промзона «Дирекція» колишньої «СІРКИ»",
        "Житловий масив «Дачі»",
        "Житловий масив «Дачі 2»",
        "Житловий масив «Гірник»",
    ]


@pytest.mark.parametrize("places", ["(масиви «Дачі», «Невідомий»)", ""], ids=["unknown", "none"])
def test_partly_affected_group_without_known_places_is_fully_off(places):
    text = f"24.12.2026 р. з 13:00 до 14:00 буде припинено електропостачання частково споживачів гр. 1.2 {places}"

    (interval,) = parse_power_text(text)["intervals"]

    assert interval["naftogaz"] == {"group": "1.2"}
    assert "entities" not in interval


@pytest.mark.parametrize(
    ("city", "street", "expected"),
    [
        ("Новояворівськ", "Житловий масив «Дачі»", "OFF"),
        ("Новояворівськ", "Житловий масив «Гірник»", "OFF"),
        ("Новояворівськ", "ж/м «Нафтуся»", "ON"),
        ("Шкло", "Курортна", "ON"),
    ],
)
def test_only_named_places_of_a_partly_affected_group_are_off(channel, city, street, expected):
    status = channel([IMAGE_POST, EMERGENCY_POST], "12:55", ocr=NO_OUTAGES)

    mine = api.build_my_naftogaz_status(
        status, "1.2", now=local(f"{DAY}T13:05"), city=city, street=street, building="1"
    )

    assert mine["status"] == expected


def test_cancellation_and_restart_change_the_day(channel):
    cancel = text_post(f"{DAY}T06:00:00+00:00", "⚡️ відміна всіх обмежень по ГПВ.")
    restart = text_post(
        f"{DAY}T08:00:00+00:00",
        "⚡️ з 11:00 будуть задіяні всі відключення по ГПВ згідно з графіком на сьогодні.",
    )

    cancelled = channel([IMAGE_POST, cancel], "08:30")
    assert outages(cancelled) == {}
    restarted = channel([IMAGE_POST, cancel, restart], "10:05")
    assert outages(restarted) == {"1.1": ["16:00-20:00"], "2.1": ["11:00-12:00"]}
    assert restarted["message"] == "Графік змінено за повідомленням від 10:00"


def test_new_image_replaces_earlier_updates(channel):
    cancel = text_post(f"{DAY}T06:00:00+00:00", "⚡️ відміна всіх обмежень по ГПВ.")
    new_image = {**IMAGE_POST, "published_at": f"{DAY}T07:00:00+00:00"}

    assert outages(channel([cancel, new_image], "09:30")) == HOURS


def test_updates_use_the_saved_schedule_when_ocr_fails(channel):
    channel([IMAGE_POST], "07:00")
    cancel = text_post(f"{DAY}T10:00:00+00:00", "⚡️ відміна всіх обмежень по ГПВ.")

    status = channel([IMAGE_POST, cancel], "12:05", ocr=RuntimeError("timeout"))

    assert outages(status) == {"2.1": ["08:00-12:00"]}


def test_captioned_schedule_image_is_read(channel):
    post = {**IMAGE_POST, "text": "Графік погодинних відключень на завтра. Можливі зміни."}

    assert outages(channel([post], "07:00")) == HOURS


def test_unrelated_and_old_images_are_not_downloaded(channel):
    greeting = {**IMAGE_POST, "text": "Вітаємо зі святом!", "image": "https://example.test/a.jpg"}
    old = {
        **IMAGE_POST,
        "image": "https://example.test/b.jpg",
        "published_at": "2026-12-19T17:00:00+00:00",
    }

    channel([old, IMAGE_POST, greeting], "07:00")

    assert channel.downloads == [IMAGE_POST["image"]]


@pytest.mark.parametrize(("day", "published"), [("tomorrow", "23T19:33"), ("today", "24T06:00")])
def test_undated_no_outages_notice_is_dated_by_its_post(channel, day, published):
    notice = {"type": "NO_OUTAGES", "day": day, "groups": {}, "date": None, "confidence": 0.9}
    post = {**IMAGE_POST, "published_at": f"2026-12-{published}:00+00:00"}

    status = channel([post], "09:00", ocr=notice)

    assert (status["type"], status["date"]) == ("DAILY_STATUS", DAY)


def test_unknown_post_keeps_the_schedule_and_is_logged_once(channel, caplog):
    unknown = text_post(f"{DAY}T06:00:00+00:00", "Графік ГПВ може змінитися з 10:00.")

    for _ in range(2):
        assert outages(channel([IMAGE_POST, unknown], "08:30")) == HOURS

    assert sum("was not understood" in message for message in caplog.messages) == 1


def states(status, *groups):
    return [status["groups"][group]["status"] for group in groups]


def test_groups_that_were_not_read_are_unknown(channel):
    status = channel([IMAGE_POST], "09:00", ocr=PARTLY_READ)

    assert states(status, "1.1", "1.2", "6.2") == ["OFF", "UNKNOWN", "UNKNOWN"]
    PowerStatus(**status)


def test_emergency_is_shown_for_a_group_that_was_not_read(channel):
    status = channel([IMAGE_POST, EMERGENCY_POST], "12:55", ocr=PARTLY_READ)

    assert my_status(status, "1.2", "12:55") == ("UNKNOWN", ["13:00-14:00"])
    assert my_status(status, "1.2", "13:05") == ("OFF", ["13:00-14:00"])


def test_text_post_tells_the_state_of_the_groups_it_names(channel):
    # Published at 11:00 Kyiv time.
    post = text_post(
        f"{DAY}T09:00:00+00:00",
        "⚡️ з 11:00 вводяться ГПВ у розмірі 1,5 черги; 🔴 з 11:00 будуть відключені групи 3.1 і 4.1.",
    )

    status = channel([IMAGE_POST, post], "11:05", ocr=PARTLY_READ)

    assert states(status, "3.1", "4.1", "3.2") == ["OFF", "OFF", "UNKNOWN"]


def test_unread_groups_have_power_only_while_limits_are_cancelled(channel):
    cancel = text_post(f"{DAY}T06:00:00+00:00", "⚡️ відміна всіх обмежень по ГПВ.")
    restart = text_post(
        f"{DAY}T08:00:00+00:00",
        "⚡️ з 11:00 будуть задіяні всі відключення по ГПВ згідно з графіком на сьогодні.",
    )

    assert states(channel([IMAGE_POST, cancel], "08:30", ocr=PARTLY_READ), "1.2") == ["ON"]
    posts = [IMAGE_POST, cancel, restart]
    assert states(channel(posts, "10:30", ocr=PARTLY_READ), "1.2") == ["ON"]
    assert states(channel(posts, "11:00", ocr=PARTLY_READ), "1.2") == ["UNKNOWN"]


def test_every_group_is_known_after_a_no_outages_notice_and_an_update(channel):
    notice = {"type": "NO_OUTAGES", "day": "tomorrow", "groups": {}, "date": None}
    post = text_post(f"{DAY}T09:00:00+00:00", "⚡️ з 11:00 відключаємо групу 3.1 по ГПВ.")

    status = channel([IMAGE_POST, post], "11:05", ocr=notice)

    assert states(status, "3.1", "3.2") == ["OFF", "ON"]


def test_partly_read_group_keeps_its_hours_and_is_marked(channel):
    ocr = {**PARTLY_READ, "incomplete": ["1.1"]}
    named = text_post(f"{DAY}T09:00:00+00:00", "⚡️ з 11:00 відключаємо групу 1.1 по ГПВ.")
    other = text_post(f"{DAY}T09:00:00+00:00", "⚡️ з 11:00 відключаємо групу 3.1 по ГПВ.")
    cancel = text_post(f"{DAY}T09:00:00+00:00", "⚡️ відміна всіх обмежень по ГПВ.")

    def is_marked(*posts):
        status = PowerStatus(**channel([IMAGE_POST, *posts], "11:05", ocr=ocr))
        return status.groups["1.1"].incomplete

    assert is_marked()
    assert is_marked(other)
    assert not is_marked(named)
    assert not is_marked(cancel)


# ------------------------------------------ "tomorrow without outages" image

NO_OUTAGES = {
    "type": "NO_OUTAGES",
    "day": "tomorrow",
    "groups": {},
    "date": None,
    "confidence": 0.9,
}


def test_real_no_outages_image_is_recognized():
    result = extract_schedule_from_image("tests/images/channel/530.jpg")

    assert (result["type"], result["day"], result["groups"]) == ("NO_OUTAGES", "tomorrow", {})


@pytest.mark.parametrize(
    ("published", "expected"),
    [
        ("2026-12-23T19:33:50+00:00", "2026-12-24"),
        ("2026-12-23T21:59:00+00:00", "2026-12-24"),
        ("2026-12-23T22:01:00+00:00", "2026-12-25"),
    ],
    ids=["evening", "before-midnight-in-kyiv", "after-midnight-in-kyiv"],
)
def test_no_outages_image_covers_the_day_after_its_post(published, expected):
    assert api.build_status_from_ocr(NO_OUTAGES, published)["date"] == expected


def test_reused_no_outages_image_gets_a_new_date(channel):
    yesterday = {**IMAGE_POST, "post_id": "a"}
    today = {
        **IMAGE_POST,
        "post_id": "b",
        "image": "https://example.test/532.jpg",
        "published_at": f"{DAY}T19:00:00+00:00",
    }

    status = channel([yesterday, today], "21:05", ocr=NO_OUTAGES)

    assert (status["type"], status["date"]) == ("DAILY_STATUS", DAY)
    tomorrow = asyncio.run(api.load_dated_status("2026-12-25"))
    assert (tomorrow.type, tomorrow.date) == ("DAILY_STATUS", "2026-12-25")


def test_limits_can_start_on_a_day_without_outages(channel):
    limits = text_post(
        f"{DAY}T12:40:00+00:00",
        "⚡️ з 15:00 вводяться ГПВ у обсязі 0,5 черги. Відключаємо групу 3.2.",
    )

    status = channel([IMAGE_POST, limits], "14:45", ocr=NO_OUTAGES)

    assert outages(status) == {"3.2": ["15:00-19:00"]}
    assert {value["status"] for g, value in status["groups"].items() if g != "3.2"} == {"ON"}


def my_status(status, group, at):
    result = api.build_my_naftogaz_status(status, group, now=local(f"{DAY}T{at}"))
    return result["status"], result.get("outages")


def test_emergency_on_a_day_without_outages(channel):
    status = channel([IMAGE_POST, EMERGENCY_POST], "12:55", ocr=NO_OUTAGES)

    assert (status["type"], status["date"]) == ("DAILY_STATUS", DAY)
    assert my_status(status, "1.1", "12:55") == ("ON", ["13:00-14:00"])
    assert my_status(status, "1.1", "13:05") == ("OFF", ["13:00-14:00"])
    assert my_status(status, "1.1", "14:05") == ("ON", [])
    assert my_status(status, "3.1", "12:55") == ("ON", [])

    later = channel([IMAGE_POST, EMERGENCY_POST], "14:05", ocr=NO_OUTAGES)

    assert not later["intervals"]
    assert my_status(later, "1.1", "14:05") == ("ON", [])


def test_emergency_does_not_touch_the_next_day(channel):
    tomorrow = {**IMAGE_POST, "post_id": "b", "published_at": f"{DAY}T10:55:00+00:00"}

    channel([tomorrow, EMERGENCY_POST], "12:56", ocr=NO_OUTAGES)

    assert not asyncio.run(api.load_dated_status("2026-12-25")).intervals


def test_emergency_without_a_schedule_leaves_other_groups_on(channel):
    status = channel([EMERGENCY_POST], "12:55")

    assert status["type"] == "PLANNED_OUTAGE"
    assert my_status(status, "1.1", "12:55")[0] == "ON"
    assert my_status(status, "1.1", "13:05")[0] == "OFF"
    assert my_status(status, "3.1", "12:55")[0] == "ON"
    assert my_status(status, "1.1", "14:05")[0] == "ON"
