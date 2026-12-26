import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api import get_app_bootstrap, get_app_config, get_cache_status, get_health
from app.group_directory import list_naftogaz_addresses
from app.loe_api import clear_loe_cache, get_loe_cache_status, set_cached_loe_collection
from app.logging_config import configure_logging


@pytest.fixture
def client(test_app):
    return TestClient(test_app)


@pytest.mark.asyncio
async def test_health_endpoint():
    result = get_health()
    assert result["status"] == "ok"
    assert result["service"] == "power-backend"
    assert result["time"]


def test_loe_cache_status():
    clear_loe_cache()
    set_cached_loe_collection(
        "pw_cities",
        {"pagination": "false"},
        {"hydra:member": [{"id": 1}, {"id": 2}]},
        now=100,
    )

    result = get_loe_cache_status(now=130)

    assert result == {
        "ttl_seconds": 300,
        "directory_ttl_seconds": 86400,
        "entries_count": 1,
        "expired_entries_count": 0,
        "entries": [
            {
                "path": "pw_cities",
                "age_seconds": 30,
                "expires_in_seconds": 86370,
                "items": 2,
            }
        ],
    }


def test_cache_status_endpoint():
    clear_loe_cache()

    assert get_cache_status()["loe"]["entries_count"] == 0


def test_app_config_endpoint():
    result = get_app_config()

    assert result["app"] == {
        "name": "Power Monitor",
        "api_version": "1",
    }
    assert result["operators"][0]["id"] == "naftogaz"
    assert result["operators"][1]["id"] == "loe"
    assert result["endpoints"]["app_bootstrap"] == "/api/v1/app/bootstrap"
    assert result["endpoints"]["personal_status"] == "/api/v1/my-status"
    assert result["endpoints"]["naftogaz_groups"] == "/api/v1/naftogaz/groups"
    assert result["endpoints"]["loe_cities"] == "/api/v1/loe/cities"
    assert result["cache"]["loe_ttl_seconds"] == 300
    assert result["auth"] == {"type": "api_key", "header": "X-API-Key", "required": False}
    assert result["network"]["retryable_statuses"] == [429, 502, 503, 504]


def test_api_v1_app_config_route(client):
    response = client.get("/api/v1/app/config")

    assert response.status_code == 200
    assert response.json()["endpoints"]["personal_status"] == "/api/v1/my-status"


def test_app_bootstrap_endpoint():
    result = get_app_bootstrap()

    assert result["config"]["app"]["api_version"] == "1"
    assert result["config"]["endpoints"]["app_bootstrap"] == "/api/v1/app/bootstrap"
    assert result["naftogaz_groups"]
    assert result["naftogaz_groups"][0]["id"] == "1.1"


def test_api_v1_app_bootstrap_route(client):
    response = client.get("/api/v1/app/bootstrap")

    assert response.status_code == 200
    assert response.json()["naftogaz_groups"][0]["id"] == "1.1"


def test_logs_do_not_keep_the_addresses_that_users_look_up():
    root = logging.getLogger()
    before = root.handlers[:], root.level
    try:
        configure_logging("INFO", "json")
        assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
    finally:
        root.handlers[:], level = before
        root.setLevel(level)
    dockerfile = Path(__file__).parents[1] / "Dockerfile"
    assert '"--no-access-log"' in dockerfile.read_text(encoding="utf-8")


def test_a_building_belongs_to_one_group():
    groups = {}
    for address in list_naftogaz_addresses():
        for building in address["buildings"] or []:
            key = (address["city"], address["name"], building)
            groups.setdefault(key, set()).add(address["group"])

    assert {key: found for key, found in groups.items() if len(found) > 1} == {}


def test_a_street_in_several_groups_names_its_areas():
    areas = {}
    for address in list_naftogaz_addresses():
        if address["type"] == "street" and address["buildings"] is None:
            key = (address.get("city"), address["name"])
            areas.setdefault(key, []).append(address.get("area"))

    repeated = {key: found for key, found in areas.items() if len(found) > 1}
    assert repeated == {("Новояворівськ", "Лісова"): ["Житловий масив К-4", "Житловий масив К1"]}
