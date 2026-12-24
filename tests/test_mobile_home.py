import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.api import build_mobile_home_response, get_mobile_home


@pytest.fixture
def client(test_app):
    return TestClient(test_app)


def test_build_mobile_home_response_for_electricity_and_water():
    electricity = {
        "operator": "naftogaz",
        "group": "2.1",
        "has_outage": False,
        "status": "ON",
        "title": "Світло має бути",
        "subtitle": "Для групи 2.1 відключень не заплановано",
        "details": [{"label": "Група", "value": "2.1"}],
        "date": "2026-09-11",
    }
    water = {
        "operator": "Новояворівськводоканал",
        "type": "WATER_OUTAGE",
        "message": "Тимчасове припинення водопостачання",
        "date": "2026-09-11",
        "from_time": "10:00",
        "to_time": "17:00",
        "locations": ["вул. Зелена"],
    }

    result = build_mobile_home_response(electricity, water)

    assert result["schema_version"] == "1.0"
    assert result["overall_status"] == "OFF"
    assert result["primary"]["id"] == "electricity"
    assert result["sections"][0]["status"] == "ON"
    assert result["sections"][0]["label"] == "Електроенергія"
    assert result["sections"][1]["id"] == "water"
    assert result["sections"][1]["status"] == "OFF"
    assert result["sections"][1]["details"][3] == {
        "label": "Адреси",
        "value": ["вул. Зелена"],
    }


def test_build_mobile_home_response_without_water_section():
    electricity = {
        "operator": "loe",
        "has_outage": None,
        "title": "Адресу не знайдено",
        "details": [],
    }

    result = build_mobile_home_response(electricity)

    assert result["overall_status"] == "UNKNOWN"
    assert [section["id"] for section in result["sections"]] == ["electricity"]


@pytest.mark.asyncio
async def test_get_mobile_home_uses_personal_status_and_water(monkeypatch):
    async def fake_get_my_status(**kwargs):
        return {
            "operator": kwargs["operator"],
            "group": kwargs["group"],
            "has_outage": False,
            "status": "ON",
            "title": "Світло має бути",
            "details": [],
        }

    async def fake_get_water_status():
        return {
            "operator": "Новояворівськводоканал",
            "type": "WATER_STATUS",
            "has_outage": False,
            "message": "Актуальних повідомлень про відключення води немає",
        }

    monkeypatch.setattr("app.api.get_my_status", fake_get_my_status)
    monkeypatch.setattr("app.api.get_water_status", fake_get_water_status)

    result = await get_mobile_home(operator="naftogaz", group="2.1")

    assert result["overall_status"] == "ON"
    assert len(result["sections"]) == 2
    assert result["sections"][0]["source"]["group"] == "2.1"


@pytest.mark.asyncio
async def test_get_mobile_home_can_skip_water(monkeypatch):
    async def fake_get_my_status(**kwargs):
        return {
            "operator": "naftogaz",
            "has_outage": False,
            "status": "ON",
            "title": "Світло має бути",
        }

    async def fail_get_water_status():
        raise AssertionError("water endpoint should not be called")

    monkeypatch.setattr("app.api.get_my_status", fake_get_my_status)
    monkeypatch.setattr("app.api.get_water_status", fail_get_water_status)

    result = await get_mobile_home(include_water=False)

    assert [section["id"] for section in result["sections"]] == ["electricity"]


def test_mobile_home_route_validates_operator_length(client):
    response = client.get("/api/v1/mobile/home?operator=x")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


@pytest.mark.parametrize(
    "error", [HTTPException(503, "no status for today"), httpx.ConnectError("source is down")]
)
def test_mobile_home_keeps_water_when_electricity_is_unavailable(client, monkeypatch, error):
    async def unavailable(**_kwargs):
        raise error

    async def fake_get_water_status():
        return {"type": "WATER_STATUS", "has_outage": False, "message": "Відключень немає"}

    monkeypatch.setattr("app.api.get_my_status", unavailable)
    monkeypatch.setattr("app.api.get_water_status", fake_get_water_status)

    response = client.get("/api/v1/mobile/home?operator=naftogaz&group=2.1")

    assert response.status_code == 200
    electricity, water = response.json()["sections"]
    assert (electricity["status"], electricity["has_outage"]) == ("UNKNOWN", None)
    assert electricity["source_available"] is False
    assert water["status"] == "ON"
    assert response.json()["overall_status"] == "UNKNOWN"


@pytest.mark.asyncio
async def test_mobile_home_does_not_hide_other_errors(monkeypatch):
    async def not_found(**_kwargs):
        raise HTTPException(404, "city_not_found")

    monkeypatch.setattr("app.api.get_my_status", not_found)

    with pytest.raises(HTTPException):
        await get_mobile_home()
