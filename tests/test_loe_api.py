import asyncio

import httpx
import pytest

from app.loe_api import (
    _loe_inflight,
    available_buildings,
    clean_loe_value,
    clear_loe_cache,
    common_loe_groups,
    fetch_loe_collection,
    find_loe_account,
    find_named_item,
    get_cached_loe_collection,
    get_stale_loe_collection,
    parse_loe_account,
    set_cached_loe_collection,
)
from app.redis_store import RedisStore


def test_parse_loe_account_groups():
    account = {
        "buildingName": "2-Рђ",
        "chergGpv": "2.2",
        "chergGav": "6",
        "chergAchr": "4 (48.8Р“С†)",
        "chergGvsp": "РќРµ РІС…РѕРґРёС‚СЊ",
        "chergSgav": "РќРµ РІС…РѕРґРёС‚СЊ",
        "disconnectionTask": False,
        "planedReplaceCounter": False,
    }

    assert parse_loe_account(account) == {
        "building": "2-А",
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


def test_find_loe_account_by_building():
    accounts = [
        {"buildingName": "3", "chergGpv": "2.2"},
        {"buildingName": "2-Рђ", "chergGpv": "2.2"},
    ]

    result = find_loe_account(accounts, "2-А")

    assert result["building"] == "2-А"
    assert result["loe"]["gpv"] == "2.2"


def test_clean_not_included_value():
    assert clean_loe_value("РќРµ РІС…РѕРґРёС‚СЊ") is None


def test_find_named_item_by_decoded_name():
    items = [
        {"id": 1053, "name": "РЁРєР»Рѕ"},
        {"id": 9999, "name": "РќРѕРІРѕСЏРІРѕСЂС–РІСЃСЊРє"},
    ]

    assert find_named_item(items, "Шкло")["id"] == 1053


def test_available_buildings_ignores_empty_values_and_sorts():
    accounts = [
        {"buildingName": "9", "chergGpv": "2.2"},
        {"buildingName": "", "chergGpv": "2.2"},
        {"buildingName": "6-А", "chergGpv": "2.2"},
        {"buildingName": "4", "chergGpv": "2.2"},
    ]

    assert available_buildings(accounts) == ["4", "6-А", "9"]


def test_common_loe_groups_returns_street_default():
    accounts = [
        {"buildingName": "9", "chergGpv": "2.2", "chergGav": "10"},
        {"buildingName": "", "chergGpv": "2.2", "chergGav": "10"},
    ]

    assert common_loe_groups(accounts) == {
        "gpv": "2.2",
        "gav": "10",
        "sgav": None,
        "achr": None,
        "gvsp": None,
    }


def test_loe_cache_returns_copy():
    clear_loe_cache()
    params = {"pagination": "false", "city.id": 1053}
    data = {"hydra:member": [{"id": 1, "name": "Шкло"}]}

    set_cached_loe_collection("pw_streets", params, data, now=100)
    cached = get_cached_loe_collection("pw_streets", params, now=101)
    cached["hydra:member"][0]["name"] = "changed"

    assert get_cached_loe_collection("pw_streets", params, now=102) == data


def test_loe_cache_expires(monkeypatch):
    clear_loe_cache()
    monkeypatch.setattr("app.loe_api.LOE_CACHE_TTL_SECONDS", 300)
    params = {"pagination": "false"}

    set_cached_loe_collection("pw_cities", params, {"hydra:member": []}, now=100)

    assert get_cached_loe_collection("pw_cities", params, now=399) is not None
    assert get_cached_loe_collection("pw_cities", params, now=401) is None
    assert get_stale_loe_collection("pw_cities", params) == {"hydra:member": []}


class FailingAsyncClient:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, *args, **kwargs):
        raise httpx.ConnectError("Lvivoblenergo is unavailable")


@pytest.mark.asyncio
async def test_loe_request_uses_stale_cache_on_http_error(monkeypatch):
    clear_loe_cache()
    params = {"pagination": "false"}
    stale = {"hydra:member": [{"id": 1053, "name": "Шкло"}]}
    set_cached_loe_collection("pw_cities", params, stale, now=0)
    monkeypatch.setattr("app.loe_api.httpx.AsyncClient", FailingAsyncClient)

    result = await fetch_loe_collection("pw_cities", params)

    assert result == stale


@pytest.mark.asyncio
async def test_loe_request_raises_without_cache(monkeypatch):
    clear_loe_cache()
    monkeypatch.setattr("app.loe_api.httpx.AsyncClient", FailingAsyncClient)

    with pytest.raises(httpx.ConnectError):
        await fetch_loe_collection("pw_cities", {"pagination": "false"})


class FakeLoe:
    """Counts upstream requests and holds them until released."""

    def __init__(self, monkeypatch, slots=4, error=None):
        self.requests = []
        self.active = 0
        self.peak = 0
        self.release = asyncio.Event()
        fake = self

        class Client(FailingAsyncClient):
            async def get(self, url, params, headers):
                fake.requests.append(params)
                fake.active += 1
                fake.peak = max(fake.peak, fake.active)
                try:
                    await fake.release.wait()
                finally:
                    fake.active -= 1
                if error is not None:
                    raise error
                data = {"hydra:member": [{"id": params["street.id"]}]}
                return httpx.Response(200, json=data, request=httpx.Request("GET", url))

        clear_loe_cache()
        monkeypatch.setattr("app.loe_api.httpx.AsyncClient", Client)
        monkeypatch.setattr("app.loe_api._loe_upstream_slots", asyncio.Semaphore(slots))
        monkeypatch.setattr("app.loe_api._redis_store", RedisStore(None))
        monkeypatch.setattr("app.loe_api.config.SETTINGS.upstream_retry_attempts", 0)

    def fetch(self, street_id):
        return asyncio.create_task(fetch_loe_collection("pw_accounts", {"street.id": street_id}))


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_different_loe_requests_run_in_parallel_up_to_the_limit(monkeypatch):
    loe = FakeLoe(monkeypatch, slots=3)
    tasks = [loe.fetch(street_id) for street_id in range(8)]
    await settle()
    assert loe.active == 3

    loe.release.set()
    results = await asyncio.gather(*tasks)

    assert [result["hydra:member"][0]["id"] for result in results] == list(range(8))
    assert loe.peak == 3
    assert len(loe.requests) == 8


@pytest.mark.asyncio
async def test_identical_loe_requests_share_one_call_but_not_the_result(monkeypatch):
    loe = FakeLoe(monkeypatch)
    tasks = [loe.fetch(1) for _ in range(5)]
    await settle()
    loe.release.set()
    results = await asyncio.gather(*tasks)

    assert len(loe.requests) == 1
    results[0]["hydra:member"].clear()
    assert results[1]["hydra:member"] == [{"id": 1}]
    assert _loe_inflight == {}


@pytest.mark.asyncio
async def test_disconnected_client_does_not_cancel_loe_request_for_others(monkeypatch):
    loe = FakeLoe(monkeypatch)
    first, second = loe.fetch(1), loe.fetch(1)
    await settle()
    first.cancel()
    await settle()
    loe.release.set()

    assert (await second)["hydra:member"] == [{"id": 1}]
    assert first.cancelled()
    assert len(loe.requests) == 1


@pytest.mark.asyncio
async def test_failed_loe_request_reaches_every_waiter_and_can_be_repeated(monkeypatch):
    loe = FakeLoe(monkeypatch, error=httpx.ConnectError("down"))
    loe.release.set()
    results = await asyncio.gather(loe.fetch(1), loe.fetch(1), return_exceptions=True)

    assert all(isinstance(result, httpx.ConnectError) for result in results)
    assert len(loe.requests) == 1
    assert _loe_inflight == {}

    with pytest.raises(httpx.ConnectError):
        await loe.fetch(1)
    assert len(loe.requests) == 2


class FakeRedis:
    def __init__(self):
        self.values = {}

    async def get_json(self, key):
        return self.values.get(key, (None, None))[0]

    async def set_json(self, key, value, ttl_seconds):
        self.values[key] = value, ttl_seconds
        return True


class FakeUpstream:
    """Answers every request at once with the given body and records the paths."""

    def __init__(self, monkeypatch, body=None, content=None):
        self.paths = []
        self.body = {"hydra:member": [{"id": 1}]} if body is None else body
        self.redis = FakeRedis()
        fake = self

        class Client(FailingAsyncClient):
            async def get(self, url, params, headers):
                fake.paths.append(url.rsplit("/", 1)[-1])
                kwargs = {"json": fake.body} if content is None else {"content": content}
                return httpx.Response(200, request=httpx.Request("GET", url), **kwargs)

        clear_loe_cache()
        monkeypatch.setattr("app.loe_api.httpx.AsyncClient", Client)
        monkeypatch.setattr("app.loe_api._redis_store", self.redis)
        monkeypatch.setattr("app.loe_api.time.time", lambda: self.now)
        self.now = 1_000_000.0


@pytest.mark.asyncio
async def test_city_and_street_lists_outlive_outage_groups(monkeypatch):
    upstream = FakeUpstream(monkeypatch)
    paths = ["pw_cities", "pw_streets", "pw_accounts"]
    for path in paths:
        await fetch_loe_collection(path, {})

    upstream.now += 301
    for path in paths:
        await fetch_loe_collection(path, {})
    assert upstream.paths == [*paths, "pw_accounts"]

    upstream.now += 86400
    await fetch_loe_collection("pw_streets", {})
    assert upstream.paths[-1] == "pw_streets"


@pytest.mark.asyncio
async def test_empty_city_list_is_kept_only_briefly(monkeypatch):
    upstream = FakeUpstream(monkeypatch, body={"hydra:member": []})
    await fetch_loe_collection("pw_cities", {})
    assert [ttl for _, ttl in upstream.redis.values.values()] == [300]

    upstream.now += 301
    upstream.body = {"hydra:member": [{"id": 1}]}
    assert await fetch_loe_collection("pw_cities", {}) == upstream.body


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [b"<html>busy</html>", b"[]", b'{"error": "busy"}'])
async def test_unusable_loe_response_is_an_upstream_error_and_not_cached(monkeypatch, content):
    upstream = FakeUpstream(monkeypatch, content=content)
    with pytest.raises(httpx.HTTPError):
        await fetch_loe_collection("pw_cities", {})
    assert upstream.redis.values == {}
    assert get_stale_loe_collection("pw_cities", {}) is None


@pytest.mark.asyncio
async def test_restart_uses_redis_without_extending_the_lifetime(monkeypatch):
    upstream = FakeUpstream(monkeypatch)
    await fetch_loe_collection("pw_accounts", {})
    upstream.now += 200
    clear_loe_cache()  # a restart loses memory, Redis stays
    await fetch_loe_collection("pw_accounts", {})
    assert len(upstream.paths) == 1

    upstream.now += 101
    await fetch_loe_collection("pw_accounts", {})
    assert len(upstream.paths) == 2


def test_find_named_item_ignores_a_blank_name():
    items = [{"id": 1, "name": "Шкло"}]

    assert find_named_item(items, " ") is None
    assert find_named_item(items, ".") is None
