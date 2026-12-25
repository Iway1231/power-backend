from datetime import datetime

import pytest

from app.api import (
    INCOMPLETE_SCHEDULE_NOTE,
    apply_loe_schedule,
    build_group_state,
    build_my_loe_status,
    build_my_naftogaz_status,
    get_my_status,
    is_group_schedule_active,
    is_loe_interval_active,
)
from app.loe_schedule import is_loe_schedule_current, parse_loe_schedule


def test_my_naftogaz_status_for_group_schedule_outage():
    status = {
        "type": "GROUP_SCHEDULE",
        "groups": build_group_state({"2.1": ["08:00-12:00"]}),
        "date": "2026-06-07",
    }

    result = build_my_naftogaz_status(status, "2.1", now=datetime(2026, 6, 7, 9, 0))

    assert result == {
        "operator": "naftogaz",
        "group": "2.1",
        "has_outage": True,
        "status": "OFF",
        "outages": ["08:00-12:00"],
        "active_intervals": ["08:00-12:00"],
        "title": "Зараз є відключення",
        "subtitle": "Група 2.1: 08:00-12:00",
        "details": [
            {"label": "Група", "value": "2.1"},
            {"label": "Дата", "value": "2026-06-07"},
            {"label": "Інтервали", "value": ["08:00-12:00"]},
        ],
        "message": "Є відключення",
        "date": "2026-06-07",
        "source_type": "GROUP_SCHEDULE",
    }


def test_my_naftogaz_status_is_unknown_for_a_group_that_was_not_read():
    status = {
        "type": "GROUP_SCHEDULE",
        "groups": build_group_state({"2.1": ["08:00-12:00"]}),
        "date": "2026-06-07",
    }

    result = build_my_naftogaz_status(status, "2.2")

    assert (result["status"], result["has_outage"]) == ("UNKNOWN", None)
    assert (result["outages"], result["date"]) == ([], "2026-06-07")
    assert "2.2" in result["subtitle"]


def test_my_naftogaz_status_for_a_partly_read_group():
    status = {
        "type": "GROUP_SCHEDULE",
        "groups": build_group_state({"2.1": ["08:00-12:00"]}, ["2.1"]),
        "date": "2026-06-07",
    }

    early = build_my_naftogaz_status(status, "2.1", now=datetime(2026, 6, 7, 7))
    during = build_my_naftogaz_status(status, "2.1", now=datetime(2026, 6, 7, 9))
    after = build_my_naftogaz_status(status, "2.1", now=datetime(2026, 6, 7, 13))

    assert (early["status"], early["incomplete"]) == ("UNKNOWN", True)
    assert early["outages"] == ["08:00-12:00"]
    assert (during["status"], during["incomplete"]) == ("OFF", True)
    assert during["details"][-1]["value"] == INCOMPLETE_SCHEDULE_NOTE
    assert (after["status"], after["has_outage"]) == ("UNKNOWN", None)
    assert "не повністю" in after["subtitle"]


def test_my_naftogaz_status_for_group_schedule_without_outage():
    status = {
        "type": "GROUP_SCHEDULE",
        "groups": build_group_state({"2.1": ["08:00-12:00"], "2.2": []}),
        "date": "2026-06-07",
    }

    result = build_my_naftogaz_status(status, "2.2")

    assert result["has_outage"] is False
    assert result["status"] == "ON"
    assert result["outages"] == []
    assert result["title"] == "Світло має бути"


@pytest.mark.parametrize(
    ("hour", "status", "active"),
    [(9, "ON", []), (20, "OFF", ["20:00-23:00"]), (22, "OFF", ["20:00-23:00"])],
)
def test_my_naftogaz_status_is_off_only_during_the_interval(hour, status, active):
    schedule = {
        "type": "GROUP_SCHEDULE",
        "groups": build_group_state({"2.1": ["20:00-23:00"]}),
        "date": "2026-12-24",
    }

    result = build_my_naftogaz_status(schedule, "2.1", now=datetime(2026, 12, 24, hour, 0))

    assert result["status"] == status
    assert result["has_outage"] is (status == "OFF")
    assert result["active_intervals"] == active
    # The planned hours stay visible before the outage starts.
    assert result["outages"] == ["20:00-23:00"]
    assert result["subtitle"] == "Група 2.1: 20:00-23:00"


@pytest.mark.parametrize(("hour", "status"), [(9, "ON"), (13, "OFF"), (14, "ON")])
def test_my_naftogaz_planned_outage_is_off_only_during_the_interval(hour, status):
    interval = {"from_time": "13:00", "to_time": "14:00", "naftogaz": {"group": "1.1"}}
    planned = {"type": "PLANNED_OUTAGE", "date": "2026-12-24", "intervals": [interval]}

    result = build_my_naftogaz_status(planned, "1.1", now=datetime(2026, 12, 24, hour, 0))

    assert result["status"] == status
    assert result["has_outage"] is (status == "OFF")
    assert result["intervals"] == [interval]


def test_my_naftogaz_status_ignores_expired_group_schedule_interval():
    status = {
        "type": "GROUP_SCHEDULE",
        "groups": build_group_state({"2.1": ["06:00-08:00"]}),
        "date": "2026-04-11",
    }

    result = build_my_naftogaz_status(status, "2.1", now=datetime(2026, 6, 7, 13, 0))

    assert result["has_outage"] is False
    assert result["status"] == "ON"
    assert result["outages"] == []
    assert result["title"] == "Світло має бути"


def test_expired_group_schedule_is_inactive():
    status = {
        "type": "GROUP_SCHEDULE",
        "groups": build_group_state({"2.1": ["06:00-08:00"]}),
        "date": "2026-04-11",
    }

    assert not is_group_schedule_active(status, now=datetime(2026, 6, 7, 13, 0))


def test_my_naftogaz_status_for_planned_outage_group():
    interval = {
        "from_time": "09:00",
        "to_time": "17:00",
        "status": "OFF",
        "address": "вул. Курортна смт. Шкло",
        "naftogaz": {"group": "1.2"},
    }
    status = {
        "type": "PLANNED_OUTAGE",
        "intervals": [interval],
        "date": "2026-06-07",
    }

    result = build_my_naftogaz_status(status, "1.2", now=datetime(2026, 6, 7, 10))

    assert result["has_outage"] is True
    assert result["status"] == "OFF"
    assert result["intervals"] == [interval]
    assert result["title"] == "Є планове відключення"


def test_my_naftogaz_status_for_unknown_group():
    result = build_my_naftogaz_status({"type": "DAILY_STATUS"}, "9.9")

    assert result["has_outage"] is None
    assert result["message"] == "Невідома група Нафтогазу"
    assert result["title"] == "Невідома група"


def test_my_loe_status_returns_address_groups():
    lookup = {
        "city": "Шкло",
        "street": "1-го травня",
        "building": "1",
        "loe": {
            "gpv": "2.2",
            "gav": "6",
            "sgav": None,
            "achr": "4 (48.8Гц)",
            "gvsp": None,
        },
        "disconnection_task": False,
        "planned_replace_counter": False,
    }

    result = build_my_loe_status(lookup)

    assert result == {
        "operator": "loe",
        "city": "Шкло",
        "street": "1-го травня",
        "building": "1",
        "has_outage": False,
        "status": "UNKNOWN",
        "title": "Групи адреси отримано",
        "subtitle": "ГПВ 2.2, ГАВ 6, АЧР 4 (48.8Гц)",
        "details": [
            {"label": "ГПВ", "value": "2.2"},
            {"label": "ГАВ", "value": "6"},
            {"label": "АЧР", "value": "4 (48.8Гц)"},
        ],
        "message": "Групи адреси отримано",
        "loe": {
            "gpv": "2.2",
            "gav": "6",
            "sgav": None,
            "achr": "4 (48.8Гц)",
            "gvsp": None,
        },
        "disconnection_task": False,
        "planned_replace_counter": False,
    }


def test_my_loe_status_applies_official_group_schedule():
    status = build_my_loe_status(
        {
            "city": "Новояворівськ",
            "street": "Автомобіліст",
            "building": "8",
            "loe": {"gpv": "2.2"},
            "disconnection_task": False,
            "planned_replace_counter": False,
        }
    )

    result = apply_loe_schedule(
        status,
        {
            "date": "2026-10-17",
            "updated_at": "10:59 17.10.2026",
            "source_url": "https://poweron.loe.lviv.ua/",
            "groups": {"2.2": ["11:00-14:00"]},
        },
        now=datetime(2026, 10, 17, 12, 0),
    )

    assert result["has_outage"] is True
    assert result["status"] == "OFF"
    assert result["outages"] == ["11:00-14:00"]
    assert result["date"] == "2026-10-17"


def test_loe_schedule_is_inactive_before_interval():
    assert not is_loe_interval_active(
        "2026-10-17", "18:00-22:00", now=datetime(2026, 10, 17, 17, 59)
    )


def test_loe_schedule_is_active_during_interval():
    assert is_loe_interval_active("2026-10-17", "18:00-22:00", now=datetime(2026, 10, 17, 19, 0))


def test_loe_schedule_is_inactive_after_interval():
    assert not is_loe_interval_active(
        "2026-10-17", "18:00-22:00", now=datetime(2026, 10, 17, 22, 0)
    )


def test_apply_loe_schedule_keeps_plan_but_reports_current_state():
    status = build_my_loe_status(
        {
            "city": "Новояворівськ",
            "street": "Автомобіліст",
            "building": "8",
            "loe": {"gpv": "2.2"},
            "disconnection_task": False,
            "planned_replace_counter": False,
        }
    )
    schedule = {"date": "2026-10-17", "groups": {"2.2": ["18:00-22:00"]}}

    before = apply_loe_schedule(status, schedule, now=datetime(2026, 10, 17, 17, 59))
    after = apply_loe_schedule(status, schedule, now=datetime(2026, 10, 17, 22, 0))

    assert before["status"] == "ON"
    assert before["active_intervals"] == []
    assert before["intervals"] == ["18:00-22:00"]
    assert after["status"] == "ON"
    assert after["active_intervals"] == []


def test_empty_loe_parser_response_does_not_confirm_power():
    status = build_my_loe_status({"loe": {"gpv": "2.2"}, "disconnection_task": False})

    result = apply_loe_schedule(
        status,
        parse_loe_schedule("<html><body><p>неповна відповідь</p></body></html>"),
        now=datetime(2026, 10, 17, 12, 0),
    )

    assert result["status"] == "UNKNOWN"
    assert result["has_outage"] is None
    assert result["active_intervals"] == []


def test_loe_schedule_without_date_does_not_confirm_power():
    status = build_my_loe_status({"loe": {"gpv": "2.2"}, "disconnection_task": False})

    result = apply_loe_schedule(
        status,
        {"groups": {"2.2": ["11:00-14:00"]}},
        now=datetime(2026, 10, 17, 12, 0),
    )

    assert result["status"] == "UNKNOWN"
    assert result["has_outage"] is None
    assert result["intervals"] == ["11:00-14:00"]
    assert result["active_intervals"] == []


def test_stale_loe_schedule_does_not_confirm_power():
    status = build_my_loe_status({"loe": {"gpv": "2.2"}, "disconnection_task": False})

    result = apply_loe_schedule(
        status,
        {"date": "2026-10-16", "groups": {"2.2": ["11:00-14:00"]}},
        now=datetime(2026, 10, 17, 12, 0),
    )

    assert not is_loe_schedule_current("2026-10-16", datetime(2026, 10, 17, 12, 0))
    assert result["status"] == "UNKNOWN"
    assert result["has_outage"] is None


def test_missing_loe_group_does_not_confirm_power():
    status = build_my_loe_status({"loe": {"gpv": "2.2"}, "disconnection_task": False})

    result = apply_loe_schedule(
        status,
        {"date": "2026-10-17", "groups": {"1.1": ["11:00-14:00"]}},
        now=datetime(2026, 10, 17, 12, 0),
    )

    assert result["status"] == "UNKNOWN"
    assert result["has_outage"] is None
    assert result["intervals"] == []


def test_emergency_loe_outage_survives_invalid_schedule():
    status = build_my_loe_status({"loe": {"gpv": "2.2"}, "disconnection_task": True})

    result = apply_loe_schedule(status, {}, now=datetime(2026, 10, 17, 12, 0))

    assert result["status"] == "OFF"
    assert result["has_outage"] is True


def test_my_loe_status_uses_disconnection_task_as_outage():
    lookup = {
        "city": "Шкло",
        "street": "1-го травня",
        "building": "1",
        "loe": {"gpv": "2.2"},
        "disconnection_task": True,
        "planned_replace_counter": False,
    }

    result = build_my_loe_status(lookup)

    assert result["has_outage"] is True
    assert result["status"] == "OFF"
    assert result["title"] == "Є активне відключення"
    assert result["message"] == "Є активне завдання на відключення"


def test_my_loe_status_returns_lookup_errors():
    result = build_my_loe_status({"error": "building_not_found", "available_buildings": ["1"]})

    assert result["has_outage"] is None
    assert result["error"] == "building_not_found"
    assert result["details"] == []
    assert result["error_details"]["available_buildings"] == ["1"]


@pytest.mark.asyncio
async def test_get_my_status_for_loe(monkeypatch):
    async def fake_lookup_loe_address(city, street, building, debug=False):
        return {
            "city": city,
            "street": street,
            "building": building,
            "loe": {"gpv": "2.2"},
            "disconnection_task": False,
            "planned_replace_counter": False,
        }

    monkeypatch.setattr("app.api.lookup_loe_address", fake_lookup_loe_address)

    result = await get_my_status(
        "loe",
        city="Шкло",
        street="1-го Травня",
        building="1",
    )

    assert result["operator"] == "loe"
    assert result["city"] == "Шкло"
    assert result["loe"] == {"gpv": "2.2"}


@pytest.mark.asyncio
async def test_get_my_status_missing_naftogaz_group(monkeypatch):
    async def fake_get_power_status():
        class FakeStatus:
            def dict(self):
                return {"type": "DAILY_STATUS"}

        return FakeStatus()

    monkeypatch.setattr("app.api.get_power_status", fake_get_power_status)

    result = await get_my_status("naftogaz")

    assert result == {
        "operator": "naftogaz",
        "has_outage": None,
        "status": "UNKNOWN",
        "title": "Не вибрано групу",
        "subtitle": "Оберіть групу Нафтогазу для перевірки статусу",
        "details": [],
        "message": "Для Нафтогазу потрібно передати group",
    }


@pytest.mark.asyncio
async def test_get_my_status_missing_loe_address():
    result = await get_my_status("loe", city="Шкло")

    assert result["operator"] == "loe"
    assert result["has_outage"] is None
    assert result["status"] == "UNKNOWN"
    assert result["title"] == "Не вибрано адресу"
    assert result["details"] == [
        {"label": "Населений пункт", "value": "Шкло"},
        {"label": "Вулиця", "value": None},
        {"label": "Будинок", "value": None},
    ]


@pytest.mark.asyncio
async def test_get_my_status_unknown_operator():
    result = await get_my_status("other")

    assert result == {
        "operator": "other",
        "has_outage": None,
        "status": "UNKNOWN",
        "title": "Невідомий оператор",
        "subtitle": "Оберіть Нафтогаз Тепло або Львівобленерго",
        "details": [{"label": "Оператор", "value": "other"}],
        "message": "Підтримуються operator=naftogaz і operator=loe",
    }


def test_my_naftogaz_status_matches_multi_group_entity_notice():
    now = datetime(2026, 8, 10, 10)
    status = {
        "type": "PLANNED_OUTAGE",
        "date": "2026-08-10",
        "intervals": [
            {
                "from_time": "09:00",
                "to_time": "13:00",
                "status": "OFF",
                "entity_scope": "ENTITIES",
                "entities": [
                    {"type": "settlement", "name": "Стадники", "group": "3.1"},
                    {"type": "residential_area", "name": "Житловий масив К1", "group": "6.1"},
                ],
                "naftogaz": {"groups": ["3.1", "6.1"]},
            }
        ],
    }

    assert build_my_naftogaz_status(status, "3.1", now=now)["has_outage"] is True
    assert build_my_naftogaz_status(status, "6.1", now=now)["has_outage"] is True
    assert build_my_naftogaz_status(status, "2.1", now=now)["has_outage"] is False
