import asyncio
import copy
import re
import ssl
import time
from functools import lru_cache
from typing import Any, Optional

import httpx

from app import config
from app.http_retry import get_with_retry
from app.redis_store import RedisStore, stable_key

BASE_URL = "https://power-api.loe.lviv.ua/api"
NOT_INCLUDED_TEXT = "Не входить"
LOE_CACHE_TTL_SECONDS = config.LOE_CACHE_TTL_SECONDS
# City and street names almost never change. Accounts hold the outage groups, so
# they keep the short lifetime.
LOE_DIRECTORY_CACHE_TTL_SECONDS = config.SETTINGS.loe_directory_cache_ttl_seconds
DIRECTORY_PATHS = frozenset({"pw_cities", "pw_streets"})
_LOE_CACHE: dict[tuple, tuple[float, dict]] = {}
_redis_store = RedisStore(config.SETTINGS.redis_url, config.SETTINGS.redis_key_prefix)
# Requests in progress, so identical lookups share one upstream call.
_loe_inflight: dict[tuple, asyncio.Task[dict]] = {}
_loe_upstream_slots = asyncio.Semaphore(config.SETTINGS.loe_max_concurrent_requests)


@lru_cache(maxsize=1)
def _ssl_context() -> ssl.SSLContext:
    """Load CA certificates once: it is CPU-heavy and blocks the event loop."""
    return httpx.create_ssl_context()


async def fetch_loe_cities(otg_id: Optional[int] = None) -> list[dict]:
    params = {
        "pagination": "false",
    }
    if otg_id is not None:
        params["otg.id"] = otg_id
    data = await fetch_loe_collection("pw_cities", params)
    return data.get("hydra:member", [])


async def fetch_loe_streets(city_id: int) -> list[dict]:
    params = {
        "pagination": "false",
        "city.id": city_id,
    }
    data = await fetch_loe_collection("pw_streets", params)
    return data.get("hydra:member", [])


async def fetch_loe_accounts(city_id: int, street_id: int) -> list[dict]:
    params = {
        "pagination": "false",
        "city.id": city_id,
        "street.id": street_id,
    }
    data = await fetch_loe_collection("pw_accounts", params)
    return data.get("hydra:member", [])


async def fetch_loe_collection(path: str, params: dict) -> dict:
    cached = get_cached_loe_collection(path, params)
    if cached is not None:
        return cached

    # No await between the cache check and registering the task, so identical
    # requests cannot start a second refresh.
    key = get_loe_cache_key(path, params)
    task = _loe_inflight.get(key)
    if task is None:
        task = asyncio.create_task(_refresh_loe_collection(path, params))
        _loe_inflight[key] = task
        task.add_done_callback(lambda done: _forget_inflight(key, done))

    # A client that disconnects must not cancel the request others wait for.
    return copy.deepcopy(await asyncio.shield(task))


def _forget_inflight(key: tuple, task: asyncio.Task) -> None:
    if _loe_inflight.get(key) is task:
        del _loe_inflight[key]
    if not task.cancelled():
        # Mark the error as seen even if every waiting client has disconnected.
        task.exception()


async def _refresh_loe_collection(path: str, params: dict) -> dict:
    # "loe2" entries also hold the time of the upstream response, so a copy taken
    # from Redis does not start a new lifetime.
    shared_key = stable_key("loe2", repr(get_loe_cache_key(path, params)))
    shared = await _redis_store.get_json(shared_key)
    if isinstance(shared, dict) and is_loe_collection(shared.get("data")):
        cached_at = shared.get("cached_at")
        if isinstance(cached_at, (int, float)):
            set_cached_loe_collection(path, params, shared["data"], now=cached_at)
            cached = get_cached_loe_collection(path, params)
            if cached is not None:
                return cached

    headers = {
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://poweron.loe.lviv.ua/",
    }
    try:
        # The slot is kept during retry pauses, so a struggling upstream gets fewer requests.
        async with (
            _loe_upstream_slots,
            httpx.AsyncClient(
                timeout=config.REQUEST_TIMEOUT_SECONDS,
                verify=_ssl_context(),
            ) as client,
        ):
            response = await get_with_retry(
                lambda: client.get(f"{BASE_URL}/{path}", params=params, headers=headers),
                retries=config.SETTINGS.upstream_retry_attempts,
                backoff_seconds=config.SETTINGS.upstream_retry_backoff_seconds,
            )
            data = parse_loe_collection(response)
    except httpx.HTTPError:
        stale = get_stale_loe_collection(path, params)
        if stale is not None:
            return stale
        raise

    now = time.time()
    set_cached_loe_collection(path, params, data, now=now)
    await _redis_store.set_json(
        shared_key, {"cached_at": now, "data": data}, get_loe_cache_ttl(path, data)
    )
    return data


def is_loe_collection(data: Any) -> bool:
    return isinstance(data, dict) and isinstance(data.get("hydra:member"), list)


def parse_loe_collection(response: httpx.Response) -> dict:
    """Treat an unusable body as an upstream failure, so it is never cached."""
    try:
        data = response.json()
    except ValueError as exc:
        raise httpx.DecodingError("Invalid JSON", request=response.request) from exc
    if not is_loe_collection(data):
        raise httpx.DecodingError("Unexpected response shape", request=response.request)
    return data


def get_loe_cache_ttl(path: str, data: dict) -> int:
    # An empty directory is more likely an upstream problem than the truth.
    if path in DIRECTORY_PATHS and data.get("hydra:member"):
        return LOE_DIRECTORY_CACHE_TTL_SECONDS
    return LOE_CACHE_TTL_SECONDS


def get_loe_cache_key(path: str, params: dict) -> tuple:
    return path, tuple(sorted((key, str(value)) for key, value in params.items()))


def get_cached_loe_collection(
    path: str, params: dict, now: Optional[float] = None
) -> Optional[dict]:
    key = get_loe_cache_key(path, params)
    cached = _LOE_CACHE.get(key)
    if not cached:
        return None

    cached_at, data = cached
    now = time.time() if now is None else now
    if now - cached_at > get_loe_cache_ttl(path, data):
        return None

    return copy.deepcopy(data)


def get_stale_loe_collection(path: str, params: dict) -> Optional[dict]:
    cached = _LOE_CACHE.get(get_loe_cache_key(path, params))
    if not cached:
        return None

    _, data = cached
    return copy.deepcopy(data)


def set_cached_loe_collection(
    path: str, params: dict, data: dict, now: Optional[float] = None
) -> None:
    key = get_loe_cache_key(path, params)
    cached_at = time.time() if now is None else now
    _LOE_CACHE[key] = cached_at, copy.deepcopy(data)


def clear_loe_cache() -> None:
    _LOE_CACHE.clear()


def get_loe_cache_status(now: Optional[float] = None) -> dict:
    """Describe the cache without the parameters: they tell which streets were looked up."""
    now = time.time() if now is None else now
    entries = []
    expired_count = 0

    for (path, _params), (cached_at, data) in _LOE_CACHE.items():
        ttl_seconds = get_loe_cache_ttl(path, data)
        age_seconds = max(0, int(now - cached_at))
        expires_in_seconds = max(0, int(ttl_seconds - age_seconds))
        if expires_in_seconds == 0 and age_seconds > ttl_seconds:
            expired_count += 1

        entries.append(
            {
                "path": path,
                "age_seconds": age_seconds,
                "expires_in_seconds": expires_in_seconds,
                "items": len(data.get("hydra:member", [])) if isinstance(data, dict) else None,
            }
        )

    return {
        "ttl_seconds": LOE_CACHE_TTL_SECONDS,
        "directory_ttl_seconds": LOE_DIRECTORY_CACHE_TTL_SECONDS,
        "entries_count": len(_LOE_CACHE),
        "expired_entries_count": expired_count,
        "entries": entries,
    }


async def lookup_loe_address(
    city_name: str,
    street_name: str,
    building: str,
    otg_id: Optional[int] = None,
    debug: bool = False,
) -> Optional[dict]:
    cities = await fetch_loe_cities(otg_id if otg_id is not None else config.SETTINGS.loe_otg_id)
    city = find_named_item(cities, city_name)
    if not city:
        if debug:
            return {
                "error": "city_not_found",
                "query": city_name,
                "available": item_names(cities),
            }
        return None

    streets = await fetch_loe_streets(city["id"])
    street = find_named_item(streets, street_name)
    if not street:
        if debug:
            return {
                "error": "street_not_found",
                "city": decode_mojibake(city.get("name")),
                "query": street_name,
                "available": item_names(streets),
            }
        return None

    accounts = await fetch_loe_accounts(city["id"], street["id"])
    account = find_loe_account(accounts, building)
    if not account:
        if debug:
            return {
                "error": "building_not_found",
                "city": decode_mojibake(city.get("name")),
                "street": decode_mojibake(street.get("name")),
                "query": building,
                "available_buildings": available_buildings(accounts),
                "street_default": common_loe_groups(accounts),
            }
        return None

    account["city"] = decode_mojibake(city.get("name"))
    account["street"] = decode_mojibake(street.get("name"))
    return account


def item_names(items: list[dict]) -> list[str]:
    return [decode_mojibake(item.get("name")) for item in items if item.get("name")]


def available_buildings(accounts: list[dict]) -> list[str]:
    buildings = {
        parsed["building"]
        for parsed in (parse_loe_account(account) for account in accounts)
        if parsed["building"]
    }
    return sorted(buildings, key=building_sort_key)


def common_loe_groups(accounts: list[dict]) -> Optional[dict]:
    groups = [parse_loe_account(account)["loe"] for account in accounts]
    if not groups:
        return None

    first = groups[0]
    if all(group == first for group in groups):
        return first

    return None


def building_sort_key(value: str) -> tuple[int, str]:
    match = re.match(r"(\d+)", value)
    if match:
        return int(match.group(1)), value
    return 999999, value


def parse_loe_account(account: dict[str, Any]) -> dict:
    return {
        "building": decode_mojibake(account.get("buildingName")) or None,
        "loe": {
            "gpv": clean_loe_value(account.get("chergGpv")),
            "gav": clean_loe_value(account.get("chergGav")),
            "sgav": clean_loe_value(account.get("chergSgav")),
            "achr": clean_loe_value(account.get("chergAchr")),
            "gvsp": clean_loe_value(account.get("chergGvsp")),
        },
        "disconnection_task": bool(account.get("disconnectionTask")),
        "planned_replace_counter": bool(account.get("planedReplaceCounter")),
    }


def find_loe_account(accounts: list[dict], building: str) -> Optional[dict]:
    normalized_building = normalize_building(building)
    for account in accounts:
        if normalize_building(decode_mojibake(account.get("buildingName"))) == normalized_building:
            return parse_loe_account(account)
    return None


def find_named_item(items: list[dict], query: str) -> Optional[dict]:
    normalized_query = normalize_name(query)
    if not normalized_query:
        return None
    for item in items:
        name = decode_mojibake(item.get("name"))
        if normalize_name(name) == normalized_query:
            return item

    for item in items:
        name = decode_mojibake(item.get("name"))
        if normalized_query in normalize_name(name):
            return item

    return None


def clean_loe_value(value: Any) -> Optional[str]:
    value = decode_mojibake(value)
    if not value:
        return None
    if value.casefold() == NOT_INCLUDED_TEXT.casefold():
        return None
    return value


def decode_mojibake(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)

    try:
        return value.encode("cp1251").decode("utf-8")
    except UnicodeError:
        return value


def normalize_building(value: Any) -> str:
    value = decode_mojibake(value)
    value = value.replace("А", "A").replace("а", "A")
    value = value.replace(" ", "").replace("_", "-").upper()
    return value


def normalize_name(value: Any) -> str:
    value = decode_mojibake(value).casefold()
    value = value.replace("’", "'").replace("`", "'")
    value = value.replace("вулиця", "вул.").replace("село", "с.")
    value = value.replace("смт", "с-ще")
    return " ".join(value.replace(".", " ").split())
