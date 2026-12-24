import asyncio
import logging
import re
import time
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from bs4 import BeautifulSoup
from fastapi import APIRouter

from app import config
from app.http_retry import get_with_retry
from app.redis_store import RedisStore

WATER_CHANNEL_URL = config.WATER_CHANNEL_URL

router = APIRouter(prefix="/water", tags=["water"])
_redis_store = RedisStore(config.SETTINGS.redis_url, config.SETTINGS.redis_key_prefix)
_water_refresh_lock = asyncio.Lock()
logger = logging.getLogger(__name__)

NOTICES_KEY = "water:notices:v1"
# The refresh runs every 5 minutes. Keep the last good result through a few
# failed refreshes instead of reporting an unknown status between them.
NOTICES_TTL_SECONDS = 30 * 60
# Works without Redis too: (time.monotonic() when it expires, notices).
_memory_notices: Optional[tuple[float, list[dict]]] = None

MONTHS = {
    "січня": 1,
    "лютого": 2,
    "березня": 3,
    "квітня": 4,
    "травня": 5,
    "червня": 6,
    "липня": 7,
    "серпня": 8,
    "вересня": 9,
    "жовтня": 10,
    "листопада": 11,
    "грудня": 12,
}


async def fetch_water_posts(limit: int = 20) -> list[dict]:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 Chrome/126.0 Safari/537.36"
        ),
    }
    async with httpx.AsyncClient(
        timeout=config.REQUEST_TIMEOUT_SECONDS,
        headers=headers,
        follow_redirects=True,
    ) as client:
        response = await get_with_retry(
            lambda: client.get(WATER_CHANNEL_URL),
            retries=config.SETTINGS.upstream_retry_attempts,
            backoff_seconds=config.SETTINGS.upstream_retry_backoff_seconds,
        )

    soup = BeautifulSoup(response.text, "lxml")
    posts = []

    for message in soup.select("div.tgme_widget_message")[:limit]:
        text_element = message.select_one(".tgme_widget_message_text")
        date_element = message.select_one("time[datetime]")
        posts.append(
            {
                "text": text_element.get_text("\n", strip=True) if text_element else "",
                "published_at": date_element["datetime"] if date_element else None,
            }
        )

    return posts


def parse_water_outage(text: str, published_at: Optional[str] = None) -> Optional[dict]:
    if not text or not re.search(
        r"(припинен[оа]\s+водопостачання|без\s+водопостачання|води\s+не\s+буде)",
        text,
        re.IGNORECASE,
    ):
        return None

    date = extract_water_date(text, published_at) or published_date(published_at)
    from_time, to_time = extract_water_times(text)
    explicit_interval = re.search(
        r"(?:з|із)\s*\d{1,2}:\d{2}\s*(?:до|по|-|–|—)\s*\d{1,2}:\d{2}",
        text,
        re.IGNORECASE,
    )

    if not date or (explicit_interval and (not from_time or not to_time)):
        return None
    if not from_time and not to_time:
        return None

    return {
        "operator": "Новояворівськводоканал",
        "type": "WATER_OUTAGE",
        "message": "Тимчасове припинення водопостачання",
        "date": date,
        "from_time": from_time,
        "to_time": to_time,
        "locations": extract_water_locations(text),
        "source": "telegram",
        "channel": "vodocanal_nya",
        "confidence": 1.0 if to_time else 0.9,
    }


def extract_water_date(text: str, published_at: Optional[str] = None) -> Optional[str]:
    dotted = re.search(r"\b(\d{1,2})[.\-/](\d{1,2})[.\-/](20\d{2})\b", text)
    if dotted:
        day, month, year = map(int, dotted.groups())
        try:
            return datetime(year, month, day).date().isoformat()
        except ValueError:
            return None

    named = re.search(
        r"\b(\d{1,2})\s+(" + "|".join(MONTHS) + r")(?:\s+(20\d{2}))?",
        text,
        re.IGNORECASE,
    )
    if not named:
        return None

    day = int(named.group(1))
    month = MONTHS[named.group(2).lower()]
    year = int(named.group(3)) if named.group(3) else published_year(published_at)
    if not year:
        return None

    try:
        return datetime(year, month, day).date().isoformat()
    except ValueError:
        return None


def published_year(published_at: Optional[str]) -> Optional[int]:
    if not published_at:
        return None
    try:
        return datetime.fromisoformat(published_at.replace("Z", "+00:00")).year
    except ValueError:
        return None


def published_date(published_at: Optional[str]) -> Optional[str]:
    if not published_at:
        return None
    try:
        return datetime.fromisoformat(published_at.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return None


def extract_water_times(text: str) -> tuple[Optional[str], Optional[str]]:
    interval = re.search(
        r"(?:з|із)\s*(\d{1,2}:\d{2})\s*(?:до|по|-|–|—)\s*(\d{1,2}:\d{2})",
        text,
        re.IGNORECASE,
    )
    if interval:
        return normalize_time(interval.group(1)), normalize_time(interval.group(2))

    start = re.search(r"(?:з|із)\s*(\d{1,2}:\d{2})", text, re.IGNORECASE)
    restoration = re.search(
        r"(?:час\s+відновлення|відновлення\s+водопостачання|час\s+ліквідації\s+аварії).*?(\d{1,2}:\d{2})",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    return (
        normalize_time(start.group(1)) if start else None,
        normalize_time(restoration.group(1)) if restoration else None,
    )


def normalize_time(value: str) -> Optional[str]:
    try:
        hour, minute = map(int, value.split(":"))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return f"{hour:02d}:{minute:02d}"
    except (AttributeError, ValueError):
        pass
    return None


def extract_water_locations(text: str) -> list[str]:
    blocks = []
    patterns = [
        (
            r"водопостачання\s+у\s+районі\s*(.+?)"
            r"(?=також|орієнтовн|просимо|дякуємо|$)"
        ),
        (
            r"водопостачання\s+(?:у|в)\s+(?!зв[’'ʼ]язку\b)(.+?)"
            r"(?=через|у\s+зв[’'ʼ]язку|споживачам|орієнтовн|просимо|дякуємо|$)"
        ),
        (
            r"води\s+не\s+буде\s+у:?\s*(.+?)"
            r"(?=також|орієнтовн|просимо|дякуємо|$)"
        ),
        (
            r"без\s+водопостачання\s+залишаться:?\s*(.+?)"
            r"(?=орієнтовн|просимо|дякуємо|$)"
        ),
        (
            r"за\s+адресами:?\s*(.+?)"
            r"(?=орієнтовн|просимо|дякуємо|$)"
        ),
    ]

    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE | re.DOTALL)
        if match:
            blocks.append(match.group(1))

    locations = []

    # Extract known residential quarters from water outage notices.
    quarter_aliases = {
        "К-4": "Житловий масив К-4",
        "К1": "Житловий масив К1",
    }
    quarter_pattern = r"\b(?:кварталу|квартал)\s+(К\s*-\s*4|К\s*1)\b"

    for match in re.finditer(quarter_pattern, text, re.IGNORECASE):
        code = re.sub(r"\s+", "", match.group(1)).upper()
        if code in quarter_aliases:
            location = quarter_aliases[code]
            if location not in locations:
                locations.append(location)

    for block in blocks:
        cleaned = re.sub(r"[•▪●]", ",", block)
        cleaned = re.sub(r"\s+(?:та|і)\s+", ",", cleaned, flags=re.IGNORECASE)
        for item in re.split(r"[,;\n]+", cleaned):
            location = re.sub(r"\s+", " ", item).strip(" .:-")
            location = re.sub(r"^а\s+також\s+", "", location, flags=re.IGNORECASE)
            if location and location not in locations:
                locations.append(location)

    return locations


def _now() -> datetime:
    """Return the local wall-clock time; containers usually run in UTC."""
    try:
        return datetime.now(ZoneInfo(config.TIMEZONE)).replace(tzinfo=None)
    except ZoneInfoNotFoundError:
        return datetime.now()


def is_water_outage_active(outage: dict, now: Optional[datetime] = None) -> bool:
    now = now or _now()
    date = outage.get("date")
    to_time = outage.get("to_time") or "23:59"
    try:
        ends_at = datetime.fromisoformat(f"{date}T{to_time}:00")
    except (TypeError, ValueError):
        return True
    return ends_at >= now


def is_water_outage_currently_active(outage: dict, now: Optional[datetime] = None) -> bool:
    """Return whether a valid water outage is active at the supplied moment."""
    date = outage.get("date")
    from_time = outage.get("from_time")
    to_time = outage.get("to_time")
    if not date or not from_time or not to_time:
        return False

    try:
        starts_at = datetime.fromisoformat(f"{date}T{from_time}:00")
        ends_at = datetime.fromisoformat(f"{date}T{to_time}:00")
    except (TypeError, ValueError):
        return False

    if ends_at <= starts_at:
        return False
    current = now or _now()
    return starts_at <= current < ends_at


def build_water_status(notices: list[dict]) -> dict:
    """Pick the notice that matters now: a current outage, then the nearest one.

    This runs on every request, so an outage starts and ends on time even
    between refreshes.
    """
    relevant = []
    for notice in notices:
        if not is_water_outage_active(notice):
            continue
        has_times = notice.get("from_time") and notice.get("to_time")
        has_outage = is_water_outage_currently_active(notice) if has_times else None
        relevant.append({**notice, "has_outage": has_outage})

    if relevant:
        return min(
            relevant,
            key=lambda item: (
                item["has_outage"] is not True,
                item["date"],
                item.get("from_time") or "",
            ),
        )

    return {
        "operator": "Новояворівськводоканал",
        "type": "WATER_STATUS",
        "has_outage": False,
        "message": "Актуальних повідомлень про відключення води немає",
        "channel": "vodocanal_nya",
    }


async def _load_notices() -> Optional[list[dict]]:
    if _memory_notices is not None and time.monotonic() < _memory_notices[0]:
        return _memory_notices[1]
    cached = await _redis_store.get_json(NOTICES_KEY)
    return cached if isinstance(cached, list) else None


@router.get("/status")
async def get_cached_water_status():
    notices = await _load_notices()
    if notices is not None:
        return build_water_status(notices)
    return {
        "operator": "Новояворівськводоканал",
        "type": "WATER_STATUS",
        "has_outage": None,
        "message": "Очікується оновлення даних водоканалу",
        "channel": "vodocanal_nya",
        "source_available": False,
    }


async def get_water_status():
    return await get_cached_water_status()


async def refresh_water_status_once() -> bool:
    """Refresh water notices for the shared background refresh loop."""
    global _memory_notices
    if _water_refresh_lock.locked():
        logger.info("Skipping water refresh while another refresh is running")
        return False

    async with _water_refresh_lock:
        try:
            posts = await fetch_water_posts(limit=20)
        except httpx.HTTPError as exc:
            logger.warning("Water Telegram channel is unavailable: %s", exc)
            return False
        notices = await _collect_notices(posts)
        _memory_notices = (time.monotonic() + NOTICES_TTL_SECONDS, notices)
        await _redis_store.set_json(NOTICES_KEY, notices, NOTICES_TTL_SECONDS)
        return True


async def _collect_notices(posts: list[dict]) -> list[dict]:
    notices = []
    for post in posts:
        notice = parse_water_outage(post.get("text", ""), post.get("published_at"))
        if notice and is_water_outage_active(notice):
            notices.append(notice)
    return notices
