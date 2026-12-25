import asyncio
import logging
import re
import time
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from bs4 import BeautifulSoup
from fastapi import APIRouter

from app import config
from app.http_retry import get_with_retry
from app.image_loader import download_image
from app.redis_store import RedisStore, stable_key
from app.water_locations import app_locations
from app.water_ocr import read_water_notice

WATER_CHANNEL_URL = config.WATER_CHANNEL_URL

router = APIRouter(prefix="/water", tags=["water"])
_redis_store = RedisStore(config.SETTINGS.redis_url, config.SETTINGS.redis_key_prefix)
_water_refresh_lock = asyncio.Lock()
logger = logging.getLogger(__name__)

IMAGE_MAX_AGE = timedelta(days=3)
RECOGNITION_TTL_SECONDS = 7 * 24 * 60 * 60
RECOGNITION_RETRY_SECONDS = 60 * 60
_recognized: dict[str, dict] = {}
_recognition_tasks: dict[str, asyncio.Task] = {}
_recognition_retry_at: dict[str, float] = {}

# Used to work out the status, not part of the API response.
INTERNAL_FIELDS = {"since", "open_ended", "published_at"}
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

OUTAGE_RE = re.compile(
    r"припинен\w*\s+(?:водопостачання|подач[уі]\s+води)"
    r"|(?:водопостачання|подач[ау]\s+води)\s+(?:[^\s.!?]+\s+){0,6}(?:припинен[оа]|відсутн[єя])"
    r"|(?:без|відсутн[єя]|перекрито)\s+водопостачання"
    r"|відключення\s+вод(?:и|опостачання)"
    r"|води\s+не\s+буде",
    re.IGNORECASE,
)
# The end is unknown: "до усунення неполадок", "після ліквідації аварії".
OPEN_ENDED_RE = re.compile(
    r"(?:до|після)\s+(?:\w+\s+)?(?:усунення|ліквідації|завершення|відновлення)"
    r"|(?<!буде\s)(?:тимчасово\s+)(?:припинен[оа]|перекрито|відсутн[єя])",
    re.IGNORECASE,
)
RESTORED_RE = re.compile(
    r"(?<!буде\s)(?:водопостачання|подачу\s+води|роботу\s+станції)\s+"
    r"(?:повністю\s+|вже\s+)?(?:відновлено|поновлено)"
    r"|(?<!буде\s)(?:відновлено|поновлено)\s+(?:водопостачання|подачу\s+води)"
    r"|графіки\s+водопостачання\s+скасовано",
    re.IGNORECASE,
)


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
        images = [
            match.group(1)
            for photo in message.select("a.tgme_widget_message_photo_wrap")
            if (match := re.search(r"url\('([^']+)'\)", photo.get("style", "")))
        ]
        posts.append(
            {
                "post_id": message.get("data-post"),
                "images": images,
                "text": text_element.get_text("\n", strip=True) if text_element else "",
                "published_at": date_element["datetime"] if date_element else None,
            }
        )

    return posts


def parse_water_outage(
    text: str,
    published_at: Optional[str] = None,
    addresses: Optional[list[str]] = None,
    from_image: bool = False,
) -> Optional[dict]:
    """Parse a notice; `addresses` are the address plates found on a picture."""
    if not text or not OUTAGE_RE.search(text):
        return None

    date = extract_water_date(text, published_at)
    if not date:
        # A misread date on a picture must not silently become today.
        if from_image and not re.search(r"сьогодні", text, re.IGNORECASE):
            return None
        date = published_date(published_at)
    from_time, to_time = extract_water_times(text)
    explicit_interval = re.search(
        r"(?:з|із)\s*\d{1,2}:\d{2}\s*(?:до|по|-|–|—)\s*\d{1,2}:\d{2}",
        _without_supply_schedule(text),
        re.IGNORECASE,
    )

    if not date or (explicit_interval and (not from_time or not to_time)):
        return None

    # A notice without a start time that is published on the day of the outage
    # describes an outage that is already going on.
    since = None
    if not from_time and published_date(published_at) == date:
        since = _local_datetime(published_at).strftime("%H:%M")
    open_ended = not to_time and bool(OPEN_ENDED_RE.search(text))
    if not from_time and not to_time and not (since and open_ended):
        return None

    locations = water_locations_from_plates(addresses) if addresses else []
    return {
        "operator": "Новояворівськводоканал",
        "type": "WATER_OUTAGE",
        "message": "Тимчасове припинення водопостачання",
        "date": date,
        "from_time": from_time,
        "to_time": to_time,
        "locations": locations or extract_water_locations(text),
        "source": "telegram",
        "channel": "vodocanal_nya",
        "confidence": 0.8 if from_image else 1.0 if to_time else 0.9,
        "since": since,
        "open_ended": open_ended,
        "published_at": published_at,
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
        published = _local_datetime(published_at)
        if published and re.search(r"\bзавтра\b", text, re.IGNORECASE):
            return (published + timedelta(days=1)).date().isoformat()
        return None

    day = int(named.group(1))
    month = MONTHS[named.group(2).lower()]
    year = int(named.group(3)) if named.group(3) else published_year(published_at)
    if not year:
        return None

    try:
        result = datetime(year, month, day)
        published = _local_datetime(published_at)
        if not named.group(3) and published and (published - result).days > 180:
            # "2 січня" in a post from late December is about the next year.
            result = result.replace(year=year + 1)
        return result.date().isoformat()
    except ValueError:
        return None


def _local_datetime(value: Optional[str]) -> Optional[datetime]:
    """Convert a Telegram timestamp to local wall-clock time."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(ZoneInfo(config.TIMEZONE)).replace(tzinfo=None)
        return parsed
    except (ValueError, ZoneInfoNotFoundError):
        return None


def published_year(published_at: Optional[str]) -> Optional[int]:
    published = _local_datetime(published_at)
    return published.year if published else None


def published_date(published_at: Optional[str]) -> Optional[str]:
    published = _local_datetime(published_at)
    return published.date().isoformat() if published else None


def _without_supply_schedule(text: str) -> str:
    """Hours in a supply schedule are when water is on, not off."""
    return re.split(r"графік\s+водопостачання", text, maxsplit=1, flags=re.IGNORECASE)[0]


def extract_water_times(text: str) -> tuple[Optional[str], Optional[str]]:
    text = _without_supply_schedule(text)
    interval = re.search(
        r"(?:з|із)\s*(\d{1,2}:\d{2})\s*(?:до|по|-|–|—)\s*(\d{1,2}:\d{2})",
        text,
        re.IGNORECASE,
    )
    if interval:
        return normalize_time(interval.group(1)), normalize_time(interval.group(2))

    start = re.search(r"\b(?:з|із|о)\s*(\d{1,2}:\d{2})", text, re.IGNORECASE)
    restoration = re.search(
        r"(?:час\s+відновлення|відновлення\s+водопостачання|час\s+ліквідації\s+аварії).*?(\d{1,2}:\d{2})",
        text,
        re.IGNORECASE | re.DOTALL,
    ) or re.search(r"\bдо\s+(\d{1,2}:\d{2})", text, re.IGNORECASE)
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


def water_locations_from_plates(plates: list[str]) -> list[str]:
    """Turn recognized address plates into locations, dropping OCR noise."""
    items = []
    for plate in plates:
        # A single "3" is often read as the letter "З".
        plate = re.sub(r"(?<=[\s,])[зЗ](?=\s*(?:,|$))", "3", plate)
        items.extend(re.split(r"\s*[,;]\s*", plate))
    return app_locations(
        [item for item in items if re.search(r"\bвул\b|\bс\.|^\s*\d", item, re.IGNORECASE)]
    )


def extract_water_locations(text: str) -> list[str]:
    # Telegram and OCR break lines inside phrases; keep only real list breaks.
    text = re.sub(r"\s*\n\s*(?!\s*(?:[•▪●📍]|вул|с\.\s))", " ", text)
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

    patterns.append(r"подач[уа]\s+води\s+(?:у|в)\s+(.+?)(?=через|орієнтовн|просимо|дякуємо|$)")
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
    quarter_pattern = r"\bквартал[уі]?\s+(?:забудови\s+)?([КK]\s*-?\s*[14])\b"

    for match in re.finditer(quarter_pattern, text, re.IGNORECASE):
        code = "К-4" if match.group(1).endswith("4") else "К1"
        if code in quarter_aliases:
            location = quarter_aliases[code]
            if location not in locations:
                locations.append(location)

    for block in blocks:
        items = []
        cleaned = re.sub(r"[•▪●📍]", ",", block)
        cleaned = re.sub(r"\s+(?:та|і)\s+", ",", cleaned, flags=re.IGNORECASE)
        for item in re.split(r"[,;\n]+", cleaned):
            location = re.sub(r"\s+", " ", item).strip(" .:-")
            if not re.match(r"квартал", location, re.IGNORECASE):
                items.append(re.sub(r"^а\s+також\s+", "", location, flags=re.IGNORECASE))
        for location in app_locations(items):
            if location not in locations:
                locations.append(location)

    if not locations:
        # Without a list, the notice is about the village it addresses or names.
        village = re.search(r"мешканці\s+((?:с\.|села)\s*[\w'’-]+)", text, re.IGNORECASE)
        village = village or re.search(r"\b(с\.\s*[\w'’-]+)", text, re.IGNORECASE)
        if village:
            locations = app_locations([village.group(1)])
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
    from_time = outage.get("from_time") or outage.get("since")
    to_time = outage.get("to_time") or ("23:59" if outage.get("open_ended") else None)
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

    Outages in different places can overlap, so `notices` holds all of them in
    the same order. App versions up to 1.0.4 read only the fields of the first.

    This runs on every request, so an outage starts and ends on time even
    between refreshes.
    """
    relevant = []
    for notice in notices:
        if not is_water_outage_active(notice):
            continue
        starts = notice.get("from_time") or notice.get("since")
        ends = notice.get("to_time") or notice.get("open_ended")
        has_outage = is_water_outage_currently_active(notice) if starts and ends else None
        relevant.append({**notice, "has_outage": has_outage})

    if relevant:
        # Newer posts repeat and extend older ones, so they win a tie.
        relevant.sort(key=lambda item: item.get("published_at") or "", reverse=True)
        relevant.sort(
            key=lambda item: (
                item["has_outage"] is not True,
                item["date"],
                item.get("from_time") or "",
            )
        )
        public = [
            {key: value for key, value in item.items() if key not in INTERNAL_FIELDS}
            for item in relevant
        ]
        return {**public[0], "notices": public}

    return {
        "operator": "Новояворівськводоканал",
        "type": "WATER_STATUS",
        "has_outage": False,
        "message": "Актуальних повідомлень про відключення води немає",
        "channel": "vodocanal_nya",
        "notices": [],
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
        "notices": [],
    }


async def get_water_status():
    return await get_cached_water_status()


async def refresh_water_status_once() -> bool:
    """Refresh water notices for the shared background refresh loop."""
    if _water_refresh_lock.locked():
        logger.info("Skipping water refresh while another refresh is running")
        return False

    async with _water_refresh_lock:
        try:
            posts = await fetch_water_posts(limit=20)
        except httpx.HTTPError as exc:
            logger.warning("Water Telegram channel is unavailable: %s", exc)
            return False
        # Publish what the text posts say first: reading pictures can take
        # longer than the refresh is allowed to run on a slow processor.
        photo_posts = [post for post in posts if _needs_recognition(post)]
        recognized = {}
        for post in photo_posts:
            for url in post["images"]:
                cached = await _cached_notice(url)
                if cached is not None:
                    recognized.setdefault(post["post_id"], []).append(cached)
        await _save_notices(collect_notices(posts, recognized))

        # Newest first, so the current notice is available soonest.
        for post in reversed(photo_posts):
            if post["post_id"] in recognized:
                continue
            for url in post["images"]:
                try:
                    result = await _recognize_notice(url)
                except Exception:
                    logger.warning("Could not read water notice %s", post["post_id"], exc_info=True)
                    continue
                if result is not None:
                    recognized.setdefault(post["post_id"], []).append(result)
            await _save_notices(collect_notices(posts, recognized))
        return True


async def _save_notices(notices: list[dict]) -> None:
    global _memory_notices
    _memory_notices = (time.monotonic() + NOTICES_TTL_SECONDS, notices)
    await _redis_store.set_json(NOTICES_KEY, notices, NOTICES_TTL_SECONDS)


def _needs_recognition(post: dict) -> bool:
    """Only recent pictures without a caption: a caption already has the text."""
    published = _local_datetime(post.get("published_at"))
    return bool(
        post.get("images")
        and not post.get("text")
        and published
        and _now() - published <= IMAGE_MAX_AGE
    )


def _notice_cache_key(url: str) -> str:
    # If Telegram ever reissues the URL, the picture is just read once more.
    # Bump the version whenever recognition changes.
    return stable_key("water-ocr:v1", url)


async def _cached_notice(url: str) -> Optional[dict]:
    key = _notice_cache_key(url)
    if key in _recognized:
        return _recognized[key]
    cached = await _redis_store.get_json(key)
    if isinstance(cached, dict) and isinstance(cached.get("text"), str):
        _recognized[key] = cached
        return cached
    return None


async def _recognize_notice(url: str) -> Optional[dict]:
    """Recognize a picture once, even if the refresh times out meanwhile."""
    key = _notice_cache_key(url)
    if key in _recognition_tasks:
        return await asyncio.shield(_recognition_tasks[key])
    if time.monotonic() < _recognition_retry_at.get(key, 0):
        return None
    task = asyncio.create_task(_download_and_recognize(url, key))
    _recognition_tasks[key] = task
    task.add_done_callback(lambda done: _finish_recognition(key, done))
    return await asyncio.shield(task)


def _finish_recognition(key: str, task: asyncio.Task) -> None:
    _recognition_tasks.pop(key, None)
    if task.cancelled():
        return
    if task.exception() is not None:
        _recognition_retry_at[key] = time.monotonic() + RECOGNITION_RETRY_SECONDS
        while len(_recognition_retry_at) > 64:
            _recognition_retry_at.pop(next(iter(_recognition_retry_at)))


async def _download_and_recognize(url: str, key: str) -> dict:
    image_path = await download_image(url)
    started = time.perf_counter()
    result = await _run_when_ocr_is_free(image_path)
    logger.info("Water notice recognized in %.3fs", time.perf_counter() - started)
    _recognized[key] = result
    while len(_recognized) > 64:
        _recognized.pop(next(iter(_recognized)))
    await _redis_store.set_json(key, result, RECOGNITION_TTL_SECONDS)
    return result


async def _run_when_ocr_is_free(image_path: str) -> dict:
    """Let the electricity schedule go first: the server has two weak cores."""
    # app.api imports this module, so its OCR gate is only available at run time.
    from app import api

    def work() -> dict:
        try:
            return read_water_notice(image_path)
        finally:
            api._ocr_gate.release()
            api._remove_ocr_image(image_path)

    try:
        while api.get_status_refresh_lock().locked() or not api._ocr_gate.acquire(blocking=False):
            await asyncio.sleep(1)
    except BaseException:
        api._remove_ocr_image(image_path)
        raise
    return await asyncio.to_thread(work)


def collect_notices(posts: list[dict], recognized: dict[str, list[dict]]) -> list[dict]:
    """Parse posts in the order they were published and apply restorations."""
    notices: list[dict] = []
    for post in sorted(posts, key=lambda item: item.get("published_at") or ""):
        published_at = post.get("published_at")
        pictures = recognized.get(post.get("post_id"), [])
        sources = [(post.get("text", ""), None, False)] if post.get("text") else []
        sources += [(item["text"], item.get("addresses"), True) for item in pictures]
        for text, addresses, from_image in sources:
            notice = parse_water_outage(text, published_at, addresses, from_image)
            if notice:
                if is_water_outage_active(notice):
                    notices.append(notice)
            elif RESTORED_RE.search(text) and not OUTAGE_RE.search(text):
                notices = [n for n in notices if not _is_ended_by(n, text, published_at)]
    return notices


def _is_ended_by(notice: dict, text: str, published_at: Optional[str]) -> bool:
    """Return whether a "supply restored" post is about this notice."""
    published = _local_datetime(published_at)
    if published is None or notice["date"] != published.date().isoformat():
        return False
    if (notice.get("from_time") or "00:00") > published.strftime("%H:%M"):
        return False  # It has not started yet.
    village = re.search(r"\bс\.\s*(\w{4})", text, re.IGNORECASE)
    if village and notice["locations"]:
        return village.group(1).casefold() in " ".join(notice["locations"]).casefold()
    return True
