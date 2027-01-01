"""Read the current hourly outage schedule published by Lvivoblenergo."""

import re
import time
from datetime import date, datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from bs4 import BeautifulSoup

from app import config
from app.http_retry import get_with_retry
from app.loe_api import _ssl_context

SCHEDULE_URL = "https://poweron.loe.lviv.ua/"
# The page itself is empty until its scripts load these two items. The list that
# holds them (/api/menus?type=photo-grafic) also carries a 4 MB archive.
API_ORIGIN = "https://api.loe.lviv.ua"
SCHEDULE_ITEMS = {"today": 238, "tomorrow": 256}
GROUP_RE = re.compile(
    r"^Група\s+(?P<group>\d+\.\d+)\.\s+"
    r"Електроенергі[їя]\s+(?P<state>є|немає)"
    r"(?:\s+(?P<ranges>.*?))?\.?$",
    re.IGNORECASE,
)
INTERVAL_RE = re.compile(r"з\s+(\d{2}:\d{2})\s+до\s+(\d{2}:\d{2})", re.IGNORECASE)
DATE_RE = re.compile(r"на\s+(\d{2}\.\d{2}\.\d{4})")
UPDATED_RE = re.compile(r"станом\s+на\s+(.+)$", re.IGNORECASE)

_cached_schedule: Optional[dict] = None
_cached_at = 0.0


async def fetch_loe_schedule() -> dict:
    """Return the schedule of today or, until it is published, of tomorrow.

    ``tomorrow`` holds tomorrow's schedule when it is published besides today's.
    """
    global _cached_schedule, _cached_at

    now = time.time()
    if _cached_schedule is not None and now - _cached_at < config.LOE_CACHE_TTL_SECONDS:
        return dict(_cached_schedule)

    schedules = []
    async with httpx.AsyncClient(
        timeout=config.REQUEST_TIMEOUT_SECONDS,
        verify=_ssl_context(),
    ) as client:
        for item_id in SCHEDULE_ITEMS.values():
            response = await get_with_retry(
                lambda item_id=item_id: client.get(
                    f"{API_ORIGIN}/api/menu_items/{item_id}",
                    headers={"Accept": "application/json"},
                ),
                retries=config.SETTINGS.upstream_retry_attempts,
                backoff_seconds=config.SETTINGS.upstream_retry_backoff_seconds,
            )
            schedules.append(parse_loe_item(response.json()))

    schedule = select_loe_schedule(schedules)
    schedule = {**schedule, "tomorrow": _next_day_schedule(schedules, schedule["date"])}
    _cached_schedule = schedule
    _cached_at = now
    return dict(schedule)


def parse_loe_item(item: dict) -> dict:
    if not isinstance(item, dict):
        raise ValueError("Unexpected Lvivoblenergo schedule response")
    schedule = parse_loe_schedule(item.get("rawHtml") or "")
    image_path = item.get("imageUrl")
    if image_path:
        schedule["image_url"] = f"{API_ORIGIN}{image_path}"
    return schedule


def select_loe_schedule(schedules: list[dict], now: Optional[datetime] = None) -> dict:
    """Prefer today's schedule, whichever item holds it, then tomorrow's.

    Around midnight the items may not have been switched to the new day yet.
    """
    today = _local_now(now).date()
    for day in (today, today + timedelta(days=1)):
        for schedule in schedules:
            if schedule["date"] == day.isoformat() and schedule["groups"]:
                return schedule
    return parse_loe_schedule("")


def _next_day_schedule(schedules: list[dict], day: Optional[str]) -> Optional[dict]:
    if day is None:
        return None
    next_day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    for schedule in schedules:
        if schedule["date"] == next_day and schedule["groups"]:
            return {"date": next_day, "groups": schedule["groups"]}
    return None


def parse_loe_schedule(html: str) -> dict:
    soup = BeautifulSoup(html, "lxml")
    paragraphs = [node.get_text(" ", strip=True) for node in soup.select("p")]
    groups: dict[str, list[str]] = {}
    date = None
    updated_at = None
    image_url = None

    for text in paragraphs:
        if date is None:
            date_match = DATE_RE.search(text)
            if date_match:
                try:
                    date = datetime.strptime(date_match.group(1), "%d.%m.%Y").date().isoformat()
                except ValueError:
                    pass

        if updated_at is None:
            updated_match = UPDATED_RE.search(text)
            if updated_match:
                updated_at = updated_match.group(1)

        match = GROUP_RE.match(text)
        if not match:
            continue
        groups[match.group("group")] = [
            f"{start}-{end}" for start, end in INTERVAL_RE.findall(match.group("ranges") or "")
        ]

    image = soup.select_one('a[href*="/media/"]')
    if image:
        image_url = image.get("href")

    return {
        "source_url": SCHEDULE_URL,
        "image_url": image_url,
        "date": date,
        "updated_at": updated_at,
        "groups": groups,
    }


def is_loe_schedule_current(schedule_date: Optional[str], now: Optional[datetime] = None) -> bool:
    """Return whether the published schedule is for the current local day."""
    if not schedule_date:
        return False

    try:
        published_date = date.fromisoformat(schedule_date)
    except ValueError:
        return False

    return published_date == _local_now(now).date()


def _local_now(now: Optional[datetime] = None) -> datetime:
    try:
        timezone = ZoneInfo(config.TIMEZONE)
    except ZoneInfoNotFoundError:
        timezone = None

    current = now or (datetime.now(timezone) if timezone else datetime.now())
    if timezone and current.tzinfo is not None:
        current = current.astimezone(timezone)
    return current


def clear_loe_schedule_cache() -> None:
    global _cached_schedule, _cached_at
    _cached_schedule = None
    _cached_at = 0.0
