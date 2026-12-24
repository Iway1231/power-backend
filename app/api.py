# app/api.py

import asyncio
from asyncio import to_thread
import json
import logging
import os
import tempfile
import threading
import time
import weakref
from datetime import datetime
from typing import Annotated, Dict, List, Optional

import httpx
from fastapi import APIRouter, HTTPException, Query

from app import config
from app.address_matching import address_matches
from app.config import GROUP_ORDER
from app.group_directory import (
    infer_groups_for_address,
    list_naftogaz_addresses,
    list_naftogaz_groups,
)
from app.image_loader import download_image
from app.loe_api import (
    LOE_CACHE_TTL_SECONDS,
    available_buildings,
    fetch_loe_accounts,
    fetch_loe_cities,
    fetch_loe_streets,
    find_named_item,
    get_loe_cache_status,
    item_names,
    lookup_loe_address,
)
from app.models import PowerStatus
from app.ocr import extract_schedule_from_image
from app.parser import parse_power_text
from app.redis_store import RedisStore, stable_key
from app.telegram_html import fetch_latest_posts
from app.water import get_water_status

logger = logging.getLogger(__name__)

router = APIRouter()
_redis_store = RedisStore(config.SETTINGS.redis_url, config.SETTINGS.redis_key_prefix)

config.DATA_DIR.mkdir(parents=True, exist_ok=True)
FALLBACK_FILE = config.DATA_DIR / "last_status.json"
HISTORY_DIR = config.DATA_DIR / "history"
HISTORY_DIR.mkdir(parents=True, exist_ok=True)

API_V1_PREFIX = "/api/v1"

_status_cache: Optional[dict] = None
_status_cache_time: float = 0
_status_locks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_status_locks_guard = threading.Lock()
_ocr_gate = threading.Lock()
OCR_CACHE_TTL_SECONDS = 7 * 24 * 60 * 60

_ocr_pending_images: set[str] = set()
_ocr_pending_images_guard = threading.Lock()
_ocr_cleanup_retry_delays = (0.05, 0.2, 0.5)
_ocr_cleanup_task: Optional[asyncio.Task[None]] = None

def _remove_ocr_image(image_path: str) -> None:
    try:
        os.unlink(image_path)
    except FileNotFoundError:
        with _ocr_pending_images_guard:
            _ocr_pending_images.discard(image_path)
    except OSError:
        with _ocr_pending_images_guard:
            _ocr_pending_images.add(image_path)
        logger.warning(
            "Could not remove temporary image %s; keeping it tracked for retry",
            image_path,
            exc_info=True,
        )
        _schedule_pending_ocr_cleanup()
    else:
        with _ocr_pending_images_guard:
            _ocr_pending_images.discard(image_path)


def _retry_pending_ocr_image_cleanup() -> None:
    with _ocr_pending_images_guard:
        pending_images = tuple(_ocr_pending_images)
    for image_path in pending_images:
        _remove_ocr_image(image_path)


async def _retry_pending_ocr_image_cleanup_bounded() -> None:
    for delay in _ocr_cleanup_retry_delays:
        await asyncio.sleep(delay)
        _retry_pending_ocr_image_cleanup()
        with _ocr_pending_images_guard:
            if not _ocr_pending_images:
                return


def _finish_pending_ocr_cleanup(task: asyncio.Task[None]) -> None:
    global _ocr_cleanup_task
    if _ocr_cleanup_task is task:
        _ocr_cleanup_task = None
    try:
        task.result()
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.error("Pending OCR image cleanup task failed", exc_info=True)


def _schedule_pending_ocr_cleanup() -> None:
    global _ocr_cleanup_task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    if _ocr_cleanup_task is not None and not _ocr_cleanup_task.done():
        return

    cleanup_coro = _retry_pending_ocr_image_cleanup_bounded()
    try:
        _ocr_cleanup_task = loop.create_task(
            cleanup_coro,
            name="ocr-image-cleanup",
        )
    except RuntimeError:
        cleanup_coro.close()
        logger.warning("Could not schedule pending OCR image cleanup", exc_info=True)
        return
    _ocr_cleanup_task.add_done_callback(_finish_pending_ocr_cleanup)


async def cleanup_pending_ocr_images() -> None:
    """Wait for bounded retries and make one final cleanup attempt at shutdown."""
    task = _ocr_cleanup_task
    if task is not None and not task.done():
        await asyncio.shield(task)
    _retry_pending_ocr_image_cleanup()



async def extract_schedule_with_gate(image_path: str) -> Optional[dict]:
    """Keep the OCR gate until the worker finishes, including cancellation."""
    _retry_pending_ocr_image_cleanup()
    if not _ocr_gate.acquire(blocking=False):
        logger.warning("Skipping OCR while another OCR task is running")
        return None

    worker_started = threading.Event()
    gate_released = threading.Event()
    gate_release_guard = threading.Lock()

    def release_gate_once() -> None:
        with gate_release_guard:
            if gate_released.is_set():
                return
            gate_released.set()
        _ocr_gate.release()

    def run_ocr_and_release():
        worker_started.set()
        try:
            return extract_schedule_from_image(image_path)
        finally:
            release_gate_once()

    worker_coro = None
    try:
        worker_coro = to_thread(run_ocr_and_release)
        worker_task = asyncio.create_task(worker_coro)
    except BaseException:
        close = getattr(worker_coro, "close", None)
        if close is not None:
            close()
        release_gate_once()
        raise

    try:
        return await asyncio.shield(worker_task)
    except asyncio.CancelledError:
        # Do not let the caller remove the image while the worker may still use it.
        try:
            while not worker_task.done():
                try:
                    await asyncio.shield(worker_task)
                except asyncio.CancelledError:
                    # Repeated request cancellation must not detach the thread.
                    continue
            worker_task.result()
        except asyncio.CancelledError:
            # The worker task itself was cancelled; preserve request cancellation.
            pass
        except Exception:
            logger.error("OCR worker failed while cancellation was pending", exc_info=True)
        finally:
            if not worker_started.is_set():
                release_gate_once()
        raise
    except BaseException:
        if not worker_started.is_set():
            release_gate_once()
        raise


def _is_cacheable_ocr_result(value) -> bool:
    """Кешувати лише структурно коректні результати OCR."""
    if not isinstance(value, dict):
        return False

    if value.get("type") == "NO_OUTAGES":
        return (
            isinstance(value.get("groups"), dict)
            and value["groups"] == {}
            and value.get("date") is None
            and isinstance(value.get("confidence"), dict)
        )

    date = value.get("date")
    groups = value.get("groups")

    if date is not None and not isinstance(date, str):
        return False
    if not isinstance(groups, dict):
        return False

    return bool(date) or bool(groups)


class StatusRefreshUnavailable(RuntimeError):
    pass


def get_status_refresh_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    with _status_locks_guard:
        lock = _status_locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            _status_locks[loop] = lock
        return lock


@router.get("/loe/cities", tags=["addresses"])
async def get_loe_cities():
    cities = await fetch_loe_cities(config.SETTINGS.loe_otg_id)
    return item_names(cities)


@router.get("/loe/streets", tags=["addresses"])
async def get_loe_streets(
    city: Annotated[str, Query(min_length=1, max_length=120)],
):
    cities = await fetch_loe_cities(config.SETTINGS.loe_otg_id)
    city_item = find_named_item(cities, city)
    if not city_item:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "city_not_found",
                "query": city,
                "available": item_names(cities),
            },
        )

    streets = await fetch_loe_streets(city_item["id"])
    return item_names(streets)


@router.get("/loe/buildings", tags=["addresses"])
async def get_loe_buildings(
    city: Annotated[str, Query(min_length=1, max_length=120)],
    street: Annotated[str, Query(min_length=1, max_length=160)],
):
    cities = await fetch_loe_cities(config.SETTINGS.loe_otg_id)
    city_item = find_named_item(cities, city)
    if not city_item:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "city_not_found",
                "query": city,
                "available": item_names(cities),
            },
        )

    streets = await fetch_loe_streets(city_item["id"])
    street_item = find_named_item(streets, street)
    if not street_item:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "street_not_found",
                "city": city,
                "query": street,
                "available": item_names(streets),
            },
        )

    accounts = await fetch_loe_accounts(city_item["id"], street_item["id"])
    return available_buildings(accounts)


@router.get("/loe/lookup", tags=["addresses"])
async def get_loe_lookup(
    city: Annotated[str, Query(min_length=1, max_length=120)],
    street: Annotated[str, Query(min_length=1, max_length=160)],
    building: Annotated[str, Query(min_length=1, max_length=40)],
):
    return await lookup_loe_address(city, street, building, debug=True)


@router.get("/naftogaz/addresses", tags=["addresses"])
def get_naftogaz_addresses(
    group: Annotated[Optional[str], Query(pattern=r"^[1-6]\.[12]$")] = None,
):
    return list_naftogaz_addresses(group)


@router.get("/operators", tags=["service"])
def get_operators():
    return [
        {
            "id": "naftogaz",
            "name": "Нафтогаз Тепло",
            "status_url": f"{API_V1_PREFIX}/my-status?operator=naftogaz&group={{group}}",
            "selection": "group",
        },
        {
            "id": "loe",
            "name": "Львівобленерго",
            "status_url": f"{API_V1_PREFIX}/my-status?operator=loe&city={{city}}&street={{street}}&building={{building}}",
            "selection": "address",
        },
    ]


@router.get("/naftogaz/groups", tags=["addresses"])
def get_naftogaz_groups():
    return list_naftogaz_groups(GROUP_ORDER)


@router.get("/health", tags=["service"])
def get_health():
    return {
        "status": "ok",
        "service": "power-backend",
        "version": config.SETTINGS.app_version,
        "environment": config.SETTINGS.environment,
        "time": datetime.now().isoformat(),
    }


@router.get("/cache/status", tags=["service"])
def get_cache_status():
    return {
        "loe": get_loe_cache_status(),
    }


@router.get("/app/config", tags=["service"])
def get_app_config():
    return {
        "app": {
            "name": "Power Monitor",
            "api_version": "1",
        },
        "operators": get_operators(),
        "endpoints": {
            "operators": f"{API_V1_PREFIX}/operators",
            "app_bootstrap": f"{API_V1_PREFIX}/app/bootstrap",
            "personal_status": f"{API_V1_PREFIX}/my-status",
            "mobile_home": f"{API_V1_PREFIX}/mobile/home",
            "naftogaz_groups": f"{API_V1_PREFIX}/naftogaz/groups",
            "naftogaz_addresses": f"{API_V1_PREFIX}/naftogaz/addresses",
            "loe_cities": f"{API_V1_PREFIX}/loe/cities",
            "loe_streets": f"{API_V1_PREFIX}/loe/streets",
            "loe_buildings": f"{API_V1_PREFIX}/loe/buildings",
            "loe_lookup": f"{API_V1_PREFIX}/loe/lookup",
            "health": f"{API_V1_PREFIX}/health",
        },
        "cache": {
            "loe_ttl_seconds": LOE_CACHE_TTL_SECONDS,
        },
        "auth": {
            "type": "api_key",
            "header": "X-API-Key",
            "required": config.SETTINGS.api_key_required,
        },
        "network": {
            "timeout_seconds": config.SETTINGS.request_timeout_seconds,
            "retryable_statuses": [429, 502, 503, 504],
        },
    }


@router.get("/app/bootstrap", tags=["service"])
def get_app_bootstrap():
    return {
        "config": get_app_config(),
        "naftogaz_groups": get_naftogaz_groups(),
    }


def build_group_state(groups: Dict[str, List[str]]) -> Dict[str, dict]:
    result = {}
    for g in GROUP_ORDER:
        outages = sorted(set(groups.get(g, [])))
        result[g] = {
            "status": "OFF" if outages else "ON",
            "outages": outages,
        }
    return result


def merge_date(ocr_date: Optional[str], post_date: Optional[str]) -> str:
    if ocr_date:
        return ocr_date
    if post_date:
        return post_date[:10]
    return datetime.now().strftime("%Y-%m-%d")


def is_planned_outage_active(
    parsed: dict,
    now: Optional[datetime] = None,
) -> bool:
    """Return whether a planned outage has a valid, non-expired schedule."""
    if parsed.get("type") != "PLANNED_OUTAGE":
        return True

    date = parsed.get("date")
    intervals = parsed.get("intervals") or []

    if not isinstance(date, str) or not date or not intervals:
        return False

    try:
        schedule_date = datetime.fromisoformat(date).date()
    except ValueError:
        return False

    current = now or datetime.now()
    latest_end = None

    for interval in intervals:
        if not isinstance(interval, dict):
            continue

        to_time = interval.get("to_time")
        if not isinstance(to_time, str) or not to_time:
            continue

        try:
            end_time = datetime.strptime(to_time, "%H:%M").time()
            end_at = datetime.combine(schedule_date, end_time)
        except ValueError:
            continue

        if latest_end is None or end_at > latest_end:
            latest_end = end_at

    if latest_end is None:
        return False

    return latest_end >= current

def is_status_current(status: dict | PowerStatus) -> bool:
    """Reject planned-outage statuses without a valid, active schedule."""
    payload = (
        status.model_dump()
        if isinstance(status, PowerStatus)
        else status
    )
    return is_planned_outage_active(payload)

def is_schedule_interval_active(
    date: Optional[str], interval: str, now: Optional[datetime] = None
) -> bool:
    if not date:
        return True

    try:
        to_time = interval.split("-", 1)[1]
        end_at = datetime.fromisoformat(f"{date}T{to_time}:00")
    except (IndexError, ValueError):
        return True

    now = now or datetime.now()
    return end_at >= now


def active_schedule_intervals(
    date: Optional[str], intervals: List[str], now: Optional[datetime] = None
) -> List[str]:
    return [
        interval for interval in intervals if is_schedule_interval_active(date, interval, now=now)
    ]


def is_group_schedule_active(parsed: dict, now: Optional[datetime] = None) -> bool:
    if parsed.get("type") != "GROUP_SCHEDULE":
        return True

    groups = parsed.get("groups") or {}
    all_outages = []
    for group_status in groups.values():
        all_outages.extend(group_status.get("outages") or [])

    if not all_outages:
        return True

    return bool(active_schedule_intervals(parsed.get("date"), all_outages, now=now))


def _overall_confidence(conf) -> float:
    if isinstance(conf, dict):
        values = [v for v in conf.values() if isinstance(v, (int, float))]
        return min(values) if values else 0.8
    if isinstance(conf, (int, float)):
        return float(conf)
    return 0.8


def build_status_from_ocr(ocr: dict, post_date: Optional[str]) -> Optional[dict]:
    if ocr.get("type") == "NO_OUTAGES":
        date = merge_date(ocr.get("date"), post_date)
        return {
            "type": "DAILY_STATUS",
            "message": "Відключень не заплановано",
            "date": date,
            "confidence": _overall_confidence(ocr.get("confidence", 0.9)),
        }

    raw_groups = ocr.get("groups", {})
    if not raw_groups:
        # Порожній результат OCR не підтверджує відсутність відключень.
        # DAILY_STATUS повертаємо лише для явного типу NO_OUTAGES вище.
        return None

    return {
        "type": "GROUP_SCHEDULE",
        "groups": build_group_state(raw_groups),
        "date": merge_date(ocr.get("date"), post_date),
        "confidence": _overall_confidence(ocr.get("confidence", 0.8)),
    }


def build_detail(label: str, value) -> dict:
    return {
        "label": label,
        "value": value,
    }


def format_loe_subtitle(loe: Optional[dict]) -> str:
    if not loe:
        return "Групи адреси не знайдено"

    labels = {
        "gpv": "ГПВ",
        "gav": "ГАВ",
        "sgav": "СГАВ",
        "achr": "АЧР",
        "gvsp": "ГВСП",
    }
    parts = [f"{label} {loe[key]}" for key, label in labels.items() if loe.get(key)]
    return ", ".join(parts) if parts else "Групи адреси не знайдено"


def build_loe_details(loe: Optional[dict]) -> List[dict]:
    if not loe:
        return []

    labels = {
        "gpv": "ГПВ",
        "gav": "ГАВ",
        "sgav": "СГАВ",
        "achr": "АЧР",
        "gvsp": "ГВСП",
    }
    return [build_detail(label, loe[key]) for key, label in labels.items() if loe.get(key)]


def build_personal_status_error(
    operator: str, message: str, title: str, subtitle: str, details: Optional[List[dict]] = None
) -> dict:
    return {
        "operator": operator,
        "has_outage": None,
        "status": "UNKNOWN",
        "title": title,
        "subtitle": subtitle,
        "details": details or [],
        "message": message,
    }


def infer_status(has_outage) -> str:
    if has_outage is True:
        return "OFF"
    if has_outage is False:
        return "ON"
    return "UNKNOWN"


def build_mobile_section(
    section_id: str,
    label: str,
    status: dict,
    operator: str,
) -> dict:
    has_outage = status.get("has_outage")
    normalized_status = status.get("status") or infer_status(has_outage)
    source_available = status.get("source_available", True)

    return {
        "id": section_id,
        "label": label,
        "operator": operator,
        "has_outage": has_outage,
        "status": normalized_status,
        "title": status.get("title") or status.get("message") or label,
        "subtitle": status.get("subtitle") or status.get("message") or "",
        "details": status.get("details") or [],
        "date": status.get("date"),
        "outages": status.get("outages") or [],
        "intervals": status.get("intervals") or [],
        "source_available": source_available,
        "source": status,
    }


def build_water_mobile_section(status: dict) -> dict:
    is_outage = status.get("type") == "WATER_OUTAGE"
    has_outage = status.get("has_outage")
    if has_outage is None and is_outage:
        has_outage = True

    normalized = {
        **status,
        "has_outage": has_outage,
        "status": "OFF" if is_outage else infer_status(has_outage),
        "title": "Є відключення води" if is_outage else "Вода є",
        "subtitle": status.get("message") or "",
        "details": [
            build_detail("Дата", status.get("date")),
            build_detail("Початок", status.get("from_time")),
            build_detail("Відновлення", status.get("to_time")),
            build_detail("Адреси", status.get("locations") or []),
        ],
    }
    return build_mobile_section(
        "water",
        "Вода",
        normalized,
        "Новояворівськводоканал",
    )


def build_mobile_home_response(electricity: dict, water: Optional[dict] = None) -> dict:
    electricity_section = build_mobile_section(
        "electricity",
        "Електроенергія",
        electricity,
        electricity.get("operator") or config.OPERATOR,
    )
    sections = [electricity_section]

    if water is not None:
        sections.append(build_water_mobile_section(water))

    if any(section["has_outage"] is True for section in sections):
        overall_status = "OFF"
    elif any(section["has_outage"] is None for section in sections):
        overall_status = "UNKNOWN"
    else:
        overall_status = "ON"

    return {
        "schema_version": "1.0",
        "updated_at": datetime.now().isoformat(),
        "overall_status": overall_status,
        "sections": sections,
        "primary": electricity_section,
    }


def build_my_naftogaz_status(
    status: dict,
    group: str,
    now: Optional[datetime] = None,
    city: Optional[str] = None,
    street: Optional[str] = None,
    building: Optional[str] = None,
) -> dict:
    if group not in GROUP_ORDER:
        return {
            "operator": "naftogaz",
            "group": group,
            "has_outage": None,
            "title": "Невідома група",
            "subtitle": "Перевірте вибрану групу Нафтогазу",
            "details": [build_detail("Група", group)],
            "message": "Невідома група Нафтогазу",
            "source": status,
        }

    if status.get("type") == "GROUP_SCHEDULE":
        group_status = (status.get("groups") or {}).get(group, {})
        outages = active_schedule_intervals(
            status.get("date"), group_status.get("outages") or [], now=now
        )
        has_outage = bool(outages)
        return {
            "operator": "naftogaz",
            "group": group,
            "has_outage": has_outage,
            "status": "OFF" if has_outage else "ON",
            "outages": outages,
            "title": "Зараз є відключення" if has_outage else "Світло має бути",
            "subtitle": f"Група {group}: {', '.join(outages)}"
            if has_outage
            else f"Для групи {group} відключень не заплановано",
            "details": [
                build_detail("Група", group),
                build_detail("Дата", status.get("date")),
                build_detail("Інтервали", outages),
            ],
            "message": "Є відключення" if has_outage else "Відключень не заплановано",
            "date": status.get("date"),
            "source_type": status.get("type"),
        }

    if status.get("type") == "PLANNED_OUTAGE":
        matching_intervals = []
        for interval in status.get("intervals") or []:
            naftogaz = interval.get("naftogaz") or {}
            group_match = naftogaz.get("group") == group or group in (naftogaz.get("groups") or [])
            if not group_match:
                group_match = any(
                    (settlement.get("naftogaz") or {}).get("group") == group
                    for settlement in interval.get("settlements") or []
                )
            address_targets = interval.get("addresses") or []
            if address_targets and city and street and building:
                if any(
                    address_matches(target, city, street, building) for target in address_targets
                ):
                    matching_intervals.append(interval)
                continue
            if group_match:
                matching_intervals.append(interval)

        has_outage = bool(matching_intervals)
        return {
            "operator": "naftogaz",
            "group": group,
            "has_outage": has_outage,
            "status": "OFF" if has_outage else "ON",
            "intervals": matching_intervals,
            "title": "Є планове відключення" if has_outage else "Світло має бути",
            "subtitle": f"Для групи {group} знайдено планове відключення"
            if has_outage
            else f"Для групи {group} планового відключення не знайдено",
            "details": [
                build_detail("Група", group),
                build_detail("Дата", status.get("date")),
                build_detail("Інтервали", matching_intervals),
            ],
            "message": "Є планове відключення"
            if has_outage
            else "Для цієї групи планового відключення не знайдено",
            "date": status.get("date"),
            "source_type": status.get("type"),
        }

    return {
        "operator": "naftogaz",
        "group": group,
        "has_outage": False,
        "status": "ON",
        "outages": [],
        "title": "Світло має бути",
        "subtitle": status.get("message") or "Відключень не заплановано",
        "details": [
            build_detail("Група", group),
            build_detail("Дата", status.get("date")),
        ],
        "message": status.get("message") or "Відключень не заплановано",
        "date": status.get("date"),
        "source_type": status.get("type"),
    }


def build_my_loe_status(lookup: Optional[dict]) -> dict:
    if not lookup:
        return {
            "operator": "loe",
            "has_outage": None,
            "title": "Адресу не знайдено",
            "subtitle": "Перевірте населений пункт, вулицю і будинок",
            "details": [],
            "message": "Адресу Львівобленерго не знайдено",
        }

    if lookup.get("error"):
        return {
            "operator": "loe",
            "has_outage": None,
            "title": "Адресу не знайдено",
            "subtitle": "Перевірте населений пункт, вулицю і будинок",
            "details": [],
            "message": "Адресу Львівобленерго не знайдено",
            "error": lookup.get("error"),
            "error_details": lookup,
        }

    has_outage = bool(lookup.get("disconnection_task"))
    loe = lookup.get("loe")
    return {
        "operator": "loe",
        "city": lookup.get("city"),
        "street": lookup.get("street"),
        "building": lookup.get("building"),
        "has_outage": has_outage,
        "status": "OFF" if has_outage else "UNKNOWN",
        "title": "Є активне відключення" if has_outage else "Групи адреси отримано",
        "subtitle": format_loe_subtitle(loe),
        "details": build_loe_details(loe),
        "message": "Є активне завдання на відключення" if has_outage else "Групи адреси отримано",
        "loe": loe,
        "disconnection_task": lookup.get("disconnection_task"),
        "planned_replace_counter": lookup.get("planned_replace_counter"),
    }


@router.get("/status", response_model=PowerStatus, tags=["outages"])
async def get_power_status():
    cached = await _redis_store.get_json("status:power")
    if isinstance(cached, dict) and is_status_current(cached):
        return PowerStatus(**cached)

    lock = get_status_refresh_lock()
    try:
        await asyncio.wait_for(
            lock.acquire(),
            timeout=config.SETTINGS.status_refresh_timeout_seconds,
        )
    except asyncio.TimeoutError as exc:
        fallback = load_fallback_status()
        if fallback is not None and is_status_current(fallback):
            logger.warning("Serving last known power status while refresh is busy")
            return fallback
        raise HTTPException(
            status_code=503,
            detail="Power status refresh timed out",
        ) from exc

    try:
        cached = await _redis_store.get_json("status:power")
        if isinstance(cached, dict) and is_status_current(cached):
            return PowerStatus(**cached)

        try:
            result = await asyncio.wait_for(
                _fetch_power_status(),
                timeout=config.SETTINGS.status_refresh_timeout_seconds,
            )
        except (httpx.HTTPError, asyncio.TimeoutError, StatusRefreshUnavailable) as exc:
            fallback = load_fallback_status()
            if fallback is not None and is_status_current(fallback):
                logger.warning(
                    "Serving last known power status after refresh failure: %s",
                    exc,
                )
                return fallback

            if isinstance(exc, StatusRefreshUnavailable):
                result = build_daily_status()
            else:
                raise HTTPException(
                    status_code=503,
                    detail="Power status refresh timed out",
                ) from exc

        await _redis_store.set_json(
            "status:power", result.model_dump(), config.STATUS_CACHE_TTL_SECONDS
        )
        return result
    finally:
        lock.release()

def build_daily_status() -> PowerStatus:
    return PowerStatus(
        city=config.CITY_NAME,
        operator=config.OPERATOR,
        type="DAILY_STATUS",
        message="Відключень не заплановано",
        date=datetime.now().strftime("%Y-%m-%d"),
        updatedAt=datetime.now().isoformat(),
        confidence=1.0,
    )


def load_fallback_status() -> Optional[PowerStatus]:
    try:
        with FALLBACK_FILE.open("r", encoding="utf-8") as file:
            payload = json.load(file)
        return PowerStatus(**payload)
    except (OSError, TypeError, ValueError):
        return None


async def _fetch_power_status():
    global _status_cache, _status_cache_time

    now = time.time()
    if _status_cache and (now - _status_cache_time) < config.STATUS_CACHE_TTL_SECONDS:
        return PowerStatus(**_status_cache)

    posts = await fetch_latest_posts(limit=20)
    valid_result = False

    for post in reversed(posts):
        parsed_text = parse_power_text(post.get("text", ""))
        if parsed_text:
            valid_result = True
            if not is_planned_outage_active(parsed_text):
                continue
            return save_status(parsed_text)

        try:
            image_url = post.get("image")
            if not image_url:
                continue

            post_id = post.get("post_id")
            cache_key = (
                stable_key("ocr:v1", f"{post_id}\n{image_url}")
                if isinstance(post_id, str) and post_id
                else None
            )

            ocr = None
            if cache_key:
                cached_ocr = await _redis_store.get_json(cache_key)
                if _is_cacheable_ocr_result(cached_ocr):
                    ocr = cached_ocr
                    logger.debug("Using cached OCR for Telegram post %s", post_id)

            if ocr is None:
                image_path = await download_image(image_url)
                try:
                    ocr = await extract_schedule_with_gate(image_path)
                finally:
                    _remove_ocr_image(image_path)

                if cache_key and _is_cacheable_ocr_result(ocr):
                    await _redis_store.set_json(
                        cache_key, ocr, OCR_CACHE_TTL_SECONDS
                    )

            if not ocr:
                continue

            parsed_image = build_status_from_ocr(ocr, post.get("published_at"))
            if not parsed_image:
                continue
            valid_result = True
            if not is_group_schedule_active(parsed_image):
                continue

            return save_status(parsed_image)

        except Exception as e:
            logger.error("OCR error: %s", e, exc_info=True)

    if not valid_result:
        raise StatusRefreshUnavailable("No valid status was produced by the upstream source")
    return build_daily_status()


@router.get("/my-status", tags=["outages"])
async def get_my_status(
    operator: Annotated[str, Query(min_length=2, max_length=40)],
    group: Annotated[Optional[str], Query(max_length=10)] = None,
    city: Annotated[Optional[str], Query(max_length=120)] = None,
    street: Annotated[Optional[str], Query(max_length=160)] = None,
    building: Annotated[Optional[str], Query(max_length=40)] = None,
):
    normalized_operator = operator.lower().strip()

    if normalized_operator in ("naftogaz", "нафтогаз"):
        status = (await get_power_status()).dict()
        if not group and city and street and building:
            inferred_groups = infer_groups_for_address(f"{city} {street} {building}")
            if len(inferred_groups) == 1:
                group = inferred_groups[0]
        if not group:
            return build_personal_status_error(
                "naftogaz",
                "Для Нафтогазу потрібно передати group",
                "Не вибрано групу",
                "Оберіть групу Нафтогазу для перевірки статусу",
            )
        return build_my_naftogaz_status(status, group, city=city, street=street, building=building)

    if normalized_operator in ("loe", "львівобленерго", "lvivoblenergo"):
        if not city or not street or not building:
            return build_personal_status_error(
                "loe",
                "Для Львівобленерго потрібно передати city, street і building",
                "Не вибрано адресу",
                "Оберіть населений пункт, вулицю і будинок",
                [
                    build_detail("Населений пункт", city),
                    build_detail("Вулиця", street),
                    build_detail("Будинок", building),
                ],
            )

        lookup = await lookup_loe_address(city, street, building, debug=True)
        return build_my_loe_status(lookup)

    return build_personal_status_error(
        operator,
        "Підтримуються operator=naftogaz і operator=loe",
        "Невідомий оператор",
        "Оберіть Нафтогаз Тепло або Львівобленерго",
        [build_detail("Оператор", operator)],
    )


@router.get("/mobile/home", tags=["outages"])
async def get_mobile_home(
    operator: Annotated[str, Query(min_length=2, max_length=40)] = "naftogaz",
    group: Annotated[Optional[str], Query(max_length=10)] = None,
    city: Annotated[Optional[str], Query(max_length=120)] = None,
    street: Annotated[Optional[str], Query(max_length=160)] = None,
    building: Annotated[Optional[str], Query(max_length=40)] = None,
    include_water: bool = True,
):
    electricity = await get_my_status(
        operator=operator,
        group=group,
        city=city,
        street=street,
        building=building,
    )
    water = await get_water_status() if include_water else None
    return build_mobile_home_response(electricity, water)


def save_status(parsed: dict) -> PowerStatus:
    global _status_cache, _status_cache_time

    status = {
        "city": config.CITY_NAME,
        "operator": config.OPERATOR,
        "type": parsed["type"],
        "message": parsed.get("message"),
        "groups": parsed.get("groups"),
        "intervals": parsed.get("intervals"),
        "date": parsed["date"],
        "updatedAt": datetime.now().isoformat(),
        "confidence": parsed.get("confidence", 1.0),
    }

    _status_cache = status
    _status_cache_time = time.time()

    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(
            dir=config.DATA_DIR,
            prefix="status-",
            suffix=".json",
        )
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(status, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, FALLBACK_FILE)
        tmp_path = None
    except OSError:
        logger.warning("Failed to persist status to %s", FALLBACK_FILE)
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass
            except OSError:
                logger.warning("Failed to remove temporary status file %s", tmp_path)

    return PowerStatus(**status)
