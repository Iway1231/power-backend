# app/ocr.py

import logging
import os
import re
import tempfile
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np
import pytesseract

from app.config import GROUP_ORDER

logger = logging.getLogger(__name__)

TESSERACT_TIMEOUT_SECONDS = 20
# All tiles share one Tesseract process, so its limit covers the whole batch.
TESSERACT_BATCH_TIMEOUT_SECONDS = 120

# A real schedule fills most tiles. With fewer, the image may be a "no outages"
# notice, which has to be ruled out before the intervals can be trusted.
MIN_GROUPS_FOR_SCHEDULE = 6

# Scales for reading a tile again when its time ranges look garbled.
REREAD_SCALES = (3, 4)

# Hours are printed in black under a grey heading that sometimes touches them.
# Making everything lighter than this range white leaves only the hours.
HOURS_BRIGHTNESS = (20, 170)
HOURS_SCALE = 3

# Every schedule so far was published on its own day or the day before.
SCHEDULE_MAX_DAYS_AHEAD = 2

# Minutes that schedules use. 23:59 is the end of the day.
SCHEDULE_MINUTES = ("00", "30", "59")

# For counting the lines with hours on a card. Black hours stand under a grey
# heading, and the group number is on a bright blue square above both. In the
# other layout the heading and the hours are equally dark, and both are to the
# right of a dark blue square.
BLACK_LIMIT = 100
DARK_LIMIT = 150
GROUP_NUMBER_WIDTH = 0.18
NUMBER_SQUARE_MIN_HEIGHT = 0.2  # Of the card height.
LINE_MIN_PIXELS = 8
LINE_HEIGHT = (0.04, 0.15)  # Of the card height. The square with the number is higher.

# Tiles of groups without outages say "Електроенергія є" on a light blue card.
POWER_ON_RE = re.compile(r"нергія\s+[єеe]\b")
POWER_ON_COLOR = ((90, 15, 215), (112, 110, 255))
# The card covers about 60-75% of its tile. A neighbour's card can cover about 25%.
POWER_ON_MIN_SHARE = 0.4

# Extra OpenMP threads cost much more CPU time than they save on small images.
os.environ.setdefault("OMP_THREAD_LIMIT", "1")

# OpenCV rounds scaled pixels differently on CPUs with and without SSE4.1/AVX.
# One changed pixel level can turn "по" into "о", so use the same code everywhere.
cv2.setUseOptimized(False)

_LOCAL_TESSERACT = Path(__file__).resolve().parent.parent / "tesseract.exe"
if _LOCAL_TESSERACT.exists():
    pytesseract.pytesseract.tesseract_cmd = str(_LOCAL_TESSERACT)
    os.environ.setdefault("TESSDATA_PREFIX", str(_LOCAL_TESSERACT.parent / "tessdata"))

DEBUG_DIR = "debug"
os.makedirs(DEBUG_DIR, exist_ok=True)

ROWS = [
    ("1.1", "1.2"),
    ("2.1", "2.2"),
    ("3.1", "3.2"),
    ("4.1", "4.2"),
    ("5.1", "5.2"),
    ("6.1", "6.2"),
]

Box = Tuple[int, int, int, int]

POSTERS_DIR = Path(__file__).resolve().parent / "posters"
POSTER_MAX_DIFFERENCE = 8

# The page is white and the cards are darker. Shadows need a stricter limit.
CARD_BRIGHTNESS_LIMITS = (243, 235)

TIME_SEPARATORS = [
    "\u043f\u043e",  # по
    "\u0448\u043e",  # шо
    "\u0442\u043e",  # то
    "\u0434\u043e",  # до
    "ho",
    "no",
    "mo",
    "ne",
    "zo",
    "-",
    "\u2013",
    "\u2014",
]
# "по" that was read as another short word or as "10", standing apart from the times
# on the same line.
GARBLED_SEPARATOR = r" (?:[^\W_]?[^\W\d_][^\W_]?|10) "
TIME_RE = re.compile(
    r"(\d{1,2})[:.,] ?(\d{2})\s*(?:"
    + "|".join(re.escape(separator) for separator in TIME_SEPARATORS)
    + "|"
    + GARBLED_SEPARATOR
    + r")\s*(\d{1,2})[:.,] ?(\d{2})"
)


# ======================================================
# PUBLIC ENTRY (API IMPORTS ONLY THIS)
# ======================================================


def extract_schedule_from_image(
    image_path: str, published: Optional[date] = None
) -> Optional[dict]:
    """Read a schedule. ``published`` is the local day of its post, to check the date."""
    img = cv2.imread(image_path)
    if img is None:
        return None

    cards = find_cards(img)
    if cards and len(cards) != len(GROUP_ORDER):
        # Some groups are not on the image, so a card's place does not name its group.
        logger.warning("Expected %d schedule cards, found %d", len(GROUP_ORDER), len(cards))
        return {"groups": {}, "date": None, "confidence": {"date": 0.0, "groups": 0.0}}

    if not cards:
        # Without cards it is usually a poster or a notice. One reading of the page
        # tells which, and then the tiles need not be read at all.
        poster = match_poster(img)
        page_text = "" if poster else read_page(img)
        poster = poster or find_poster(page_text)
        if poster:
            return {
                "groups": {},
                "date": None,
                "confidence": {"date": 0.0, "groups": 0.0},
                "type": "POSTER",
                "poster": poster,
            }
        notice_day = find_no_outages(page_text)
        if notice_day:
            return _no_outages_result(notice_day)

    tiles = split_tiles(img, cards)
    # Equal parts may contain lines of a neighbouring card, so do not count there.
    lines = [count_hour_lines(tile) if cards else 0 for tile in tiles]
    texts = reread_doubtful_tiles(tiles, ocr_tiles(tiles), lines)
    texts = reread_suspicious_hours(tiles, texts, lines)

    # The color alone means nothing on an image that is not a schedule.
    is_schedule = any(extract_intervals(text) or POWER_ON_RE.search(text) for text in texts)

    # A group without outages gets an empty list. A group that could not be read
    # is left out, so that it is never reported as having power.
    groups: Dict[str, List[str]] = {}
    # Groups with some hours read and at least one line that stayed garbled.
    incomplete: List[str] = []
    for group, tile, text, line_count in zip(GROUP_ORDER, tiles, texts, lines, strict=True):
        intervals = extract_intervals(text)

        if intervals or (is_schedule and shows_power_on(tile, text)):
            groups[group] = intervals
        if intervals and has_unread_hours(text, line_count):
            incomplete.append(group)

        logger.debug("[OCR] %s: %s", group, intervals)
        logger.debug("[TXT] %s", text)

    # Reading the full page is the most expensive single step, so skip it when
    # the tiles already show a schedule.
    groups_with_outages = sum(1 for intervals in groups.values() if intervals)
    if cards and groups_with_outages < MIN_GROUPS_FOR_SCHEDULE:
        notice_day = detect_no_outages(img)
        if notice_day:
            return _no_outages_result(notice_day)

    schedule_date = extract_date_strict(img, published)
    groups = restore_rows(groups)
    unread = [group for group in GROUP_ORDER if group not in groups]
    if groups and unread:
        logger.warning("Schedule groups could not be read: %s", ", ".join(unread))
    if incomplete:
        logger.warning("Schedule groups were read only in part: %s", ", ".join(incomplete))

    date_confidence = 1.0 if schedule_date else 0.0
    groups_confidence = 0.9 if groups else 0.5

    return {
        "groups": groups,
        "incomplete": incomplete,
        "date": schedule_date,
        "confidence": {
            "date": date_confidence,
            "groups": groups_confidence,
        },
    }


def _no_outages_result(day: str) -> dict:
    return {
        "groups": {},
        "date": None,
        "confidence": {"date": 0.0, "groups": 0.9},
        "type": "NO_OUTAGES",
        "day": day,
    }


def read_page(img: np.ndarray) -> str:
    """Read the whole picture as one lowercase line."""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    # Telegram pictures are 800 px. Letters of a larger one are big enough already.
    scale = min(2.0, 1600 / max(gray.shape))
    gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    text = pytesseract.image_to_string(
        gray, lang="ukr+eng", config="--psm 6", timeout=TESSERACT_TIMEOUT_SECONDS
    ).lower()
    return re.sub(r"\s+", " ", text)


def detect_no_outages(img: np.ndarray) -> Optional[str]:
    """Return which day a "no outages" notice is about, or None for other images."""
    return find_no_outages(read_page(img))


def find_no_outages(page_text: str) -> Optional[str]:
    """The notice has no date, only "today" or "tomorrow"."""
    if "без стабілізаційних" not in page_text or "відключень" not in page_text:
        return None
    if "завтра" in page_text:
        return "tomorrow"
    return "today" if "сьогодні" in page_text else "unknown"


def match_poster(img: np.ndarray) -> Optional[str]:
    """Recognize the channel's usual posters by their look.

    Tesseract 5.5 on the server loses their main words, and a comparison costs
    almost nothing. Copies of one poster differ by less than 1, any other
    picture of the channel by more than 25.
    """
    look = _poster_look(img)
    for kind, reference in _posters():
        if np.abs(look - reference).mean() < POSTER_MAX_DIFFERENCE:
            return kind
    return None


def _poster_look(img: np.ndarray) -> np.ndarray:
    return cv2.resize(img, (16, 16), interpolation=cv2.INTER_AREA).astype(np.int16)


@lru_cache(maxsize=1)
def _posters() -> List[Tuple[str, np.ndarray]]:
    """Posters scaled down to 16x16, named by what they say."""
    return [
        (path.stem.split("-")[0].upper(), cv2.imread(str(path)).astype(np.int16))
        for path in sorted(POSTERS_DIR.glob("*.png"))
    ]


def find_poster(page_text: str) -> Optional[str]:
    """Recognize a poster of a new design by its words.

    White words are often lost, so the dark ones decide.
    """
    if "електропостач" in page_text and "відновлен" in page_text:
        return "RESTORED"
    if "аварійн" in page_text and re.search(r"електро(?:енерг|постач)", page_text):
        return "EMERGENCY"
    if "припинення" in page_text and "електропостач" in page_text:
        return "INTERRUPTION"
    return None


# ======================================================
# DATE
# ======================================================


def extract_date_strict(img: np.ndarray, published: Optional[date] = None) -> Optional[str]:
    """Read the date of the schedule.

    When the day of the post is known, a date that does not fit it counts as
    misread, and the next way of reading is tried.
    """
    h, w, _ = img.shape
    candidates = []
    crops = []
    # The date box is measured on images 800 px high. Larger ones are the same
    # picture with more pixels, so the limits grow and the crops grow less.
    ratio = max(1.0, h / 800)
    pad = round(3 * ratio)

    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (5, 60, 80), (35, 255, 255))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for contour in contours:
        x, y, cw, ch = cv2.boundingRect(contour)
        if 40 < cw / ratio < 180 and 10 < ch / ratio < 60 and y < h * 0.25:
            crop = img[
                max(0, y - pad) : min(h, y + ch + pad), max(0, x - pad) : min(w, x + cw + pad)
            ]
            crops.append(cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY))
    candidates.extend(_scaled_date_crops(crops, 6 / ratio))

    roi = img[int(h * 0.05) : int(h * 0.17), int(w * 0.35) : int(w * 0.65)]
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    gray = cv2.resize(gray, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
    _, thresh = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    candidates.append((thresh, "--psm 7 -c tessedit_char_whitelist=0123456789."))

    wide_roi = img[int(h * 0.04) : int(h * 0.14), int(w * 0.20) : int(w * 0.75)]
    wide_gray = cv2.cvtColor(wide_roi, cv2.COLOR_BGR2GRAY)
    wide_gray = cv2.resize(wide_gray, None, fx=4, fy=4, interpolation=cv2.INTER_CUBIC)
    candidates.append((wide_gray, "--psm 6"))
    # At any one scale Tesseract sees no text at all in some clear dates.
    candidates.extend(_scaled_date_crops(crops, 4 / ratio) + _scaled_date_crops(crops, 3 / ratio))

    for candidate, config in candidates:
        raw = pytesseract.image_to_string(
            candidate, lang="eng", config=config, timeout=TESSERACT_TIMEOUT_SECONDS
        )
        match = re.search(r"(\d{1,2})\D+(\d{1,2})\D+(\d{4})", raw)
        if not match:
            continue

        day = _schedule_day(*map(int, match.groups()), published)
        if day:
            return day.isoformat()
        logger.warning("Ignoring the schedule date %s", match.group())

    return None


def _schedule_day(day: int, month: int, year: int, published: Optional[date]) -> Optional[date]:
    if published is None:
        try:
            return date(year, month, day) if 2020 <= year <= 2030 else None
        except ValueError:
            return None

    # The year is not compared: around New Year the picture may still have the old one.
    for days in range(SCHEDULE_MAX_DAYS_AHEAD + 1):
        possible = published + timedelta(days=days)
        if (possible.day, possible.month) == (day, month):
            return possible
    return None


def _scaled_date_crops(crops: List[np.ndarray], scale: float) -> List[Tuple[np.ndarray, str]]:
    return [
        (
            cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC),
            "--psm 7 -c tessedit_char_whitelist=0123456789.",
        )
        for crop in crops
    ]


# ======================================================
# OCR / TIME
# ======================================================


def prepare_tile(tile: np.ndarray, scale: int = 2) -> np.ndarray:
    # Cubic scaling keeps small digits sharp. With linear scaling Tesseract
    # misreads some of them, for example 00 as 09.
    gray = cv2.cvtColor(tile, cv2.COLOR_BGR2GRAY)
    return cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)


def ocr_tiles(tiles: List[np.ndarray], scale: int = 2, lang: str = "ukr+eng") -> List[str]:
    """Read all tiles in one Tesseract process so the models load only once."""
    with tempfile.TemporaryDirectory(prefix="power-ocr-") as directory:
        paths = []
        for index, tile in enumerate(tiles):
            path = os.path.join(directory, f"{index}.png")
            if not cv2.imwrite(path, prepare_tile(tile, scale)):
                raise RuntimeError("Could not write an OCR tile")
            paths.append(path)

        batch_path = os.path.join(directory, "tiles.txt")
        with open(batch_path, "w", encoding="utf-8") as batch_file:
            batch_file.write("\n".join(paths) + "\n")

        raw = pytesseract.image_to_string(
            batch_path,
            lang=lang,
            config="--psm 6",
            timeout=TESSERACT_BATCH_TIMEOUT_SECONDS,
        )

    # Depending on its version, Tesseract puts a form feed after every page or
    # only between pages.
    pages = raw.lower().split("\f")
    if len(pages) == len(tiles) + 1 and not pages[-1].strip():
        pages.pop()
    if len(pages) != len(tiles):
        # A shifted page would assign outages to the wrong group.
        raise RuntimeError(f"Expected {len(tiles)} OCR pages, got {len(pages)}")
    return pages


def is_doubtful_text(text: str) -> bool:
    """Return whether a tile seems to contain a time range that was misread."""
    found = extract_intervals(text)
    if "немає" in text and not found:
        return True
    if overlapping(found):
        return True

    for line in text.splitlines():
        # A time range has eight digits. Allow for some of them being garbled.
        if len(re.findall(r"\d", line)) < 5:
            continue
        intervals = extract_intervals(line)
        if not intervals or not all(has_usual_minutes(interval) for interval in intervals):
            return True
    return False


def count_hour_lines(tile: np.ndarray) -> int:
    """Count printed lines with hours, to notice a line that OCR skipped completely."""
    brightness = tile.max(axis=2)
    number_width = int(GROUP_NUMBER_WIDTH * tile.shape[1])
    if not _has_dark_square(brightness[:, :number_width]):
        lines = _count_text_lines(brightness < BLACK_LIMIT)
        if lines:
            return lines
    text_part = brightness[:, number_width:]
    return max(0, _count_text_lines(text_part < DARK_LIMIT) - 1)  # Without the heading.


def _has_dark_square(number_part: np.ndarray) -> bool:
    """Return whether the group number is on a dark square, next to the heading."""
    rows = (number_part < BLACK_LIMIT).mean(axis=1) > 0.3
    return bool(rows.mean() >= NUMBER_SQUARE_MIN_HEIGHT)


def _count_text_lines(ink: np.ndarray) -> int:
    rows = (ink.sum(axis=1) >= LINE_MIN_PIXELS).astype(np.int8)
    edges = np.flatnonzero(np.diff(rows, prepend=0, append=0))
    heights = (edges[1::2] - edges[::2]) / len(ink)
    return int(np.count_nonzero((heights >= LINE_HEIGHT[0]) & (heights <= LINE_HEIGHT[1])))


def has_unread_hours(text: str, line_count: int) -> bool:
    """Return whether some of the printed hours are garbled or missing in the text."""
    if is_doubtful_text(text):
        return True
    intervals = extract_intervals(text)
    return bool(intervals) and len(intervals) < line_count


def shows_power_on(tile: np.ndarray, text: str) -> bool:
    """Return whether a tile clearly says that its group has no outages."""
    if extract_intervals(text) or is_doubtful_text(text):
        return False
    if POWER_ON_RE.search(text):
        return True
    mask = cv2.inRange(cv2.cvtColor(tile, cv2.COLOR_BGR2HSV), *POWER_ON_COLOR)
    return bool(np.count_nonzero(mask) >= POWER_ON_MIN_SHARE * mask.size)


def has_usual_minutes(interval: str) -> bool:
    """Schedules use round minutes, and 23:59 for the end of the day."""
    return all(time == "23:59" or int(time.split(":")[1]) % 5 == 0 for time in interval.split("-"))


def overlapping(intervals: List[str]) -> List[str]:
    """Return the intervals that overlap another one, so at least one is misread."""
    return [
        one
        for one in intervals
        if any(one != other and one[:5] < other[6:] and other[:5] < one[6:] for other in intervals)
    ]


def reread_doubtful_tiles(
    tiles: List[np.ndarray], texts: List[str], lines: Optional[List[int]] = None
) -> List[str]:
    """Read only the garbled or unreadable tiles again, at larger scales.

    A new reading is used only when it is clean and keeps every interval that
    was already read reliably. Otherwise the first reading stays. ``lines`` are
    the results of ``count_hour_lines``, or 0 where the number is not known.
    """
    lines = lines or [0] * len(tiles)
    if not any(extract_intervals(text) for text in texts):
        return texts  # Not a schedule, so there is nothing to repair.

    def is_unread(index: int, text: str) -> bool:
        return not extract_intervals(text) and not shows_power_on(tiles[index], text)

    result = list(texts)
    unread = {index for index, text in enumerate(texts) if is_unread(index, text)}
    if len(texts) - len(unread) < MIN_GROUPS_FOR_SCHEDULE:
        # Mostly unreadable, so a large and slow second pass is not worth it.
        unread = set()
    doubtful = [
        index
        for index, text in enumerate(texts)
        if index in unread or has_unread_hours(text, lines[index])
    ]
    for scale in REREAD_SCALES:
        if not doubtful:
            break
        new_texts = ocr_tiles([tiles[index] for index in doubtful], scale)
        unresolved = []
        for index, new_text in zip(doubtful, new_texts, strict=True):
            read = extract_intervals(texts[index])
            reliable = {i for i in read if has_usual_minutes(i)} - set(overlapping(read))
            intervals = set(extract_intervals(new_text))
            says_something = intervals or POWER_ON_RE.search(new_text)
            is_clean = not has_unread_hours(new_text, lines[index])
            if says_something and is_clean and reliable <= intervals:
                result[index] = new_text
            else:
                unresolved.append(index)
        doubtful = unresolved

    return result


def keep_only_hours(tile: np.ndarray) -> np.ndarray:
    gray = cv2.cvtColor(tile, cv2.COLOR_BGR2GRAY)
    levels = np.interp(np.arange(256), HOURS_BRIGHTNESS, (0, 255)).astype(np.uint8)
    return cv2.cvtColor(cv2.LUT(gray, levels), cv2.COLOR_GRAY2BGR)


def reread_suspicious_hours(
    tiles: List[np.ndarray], texts: List[str], lines: Optional[List[int]] = None
) -> List[str]:
    """Read tiles with suspicious hours again, first without the heading, which can garble them.

    These are tiles that are still doubtful and tiles where an interval differs
    from another group's interval only in its start or only in its end, such as
    08:00-13:00 next to 08:00-12:00. So are tiles with a time that no other
    group has, or with minutes that schedules do not use. All that can be correct,
    so the new reading is used only when it consists of hours that other groups
    have too.
    """
    lines = lines or [0] * len(tiles)
    hours = [set(extract_intervals(text)) for text in texts]
    if sum(1 for intervals in hours if intervals) < 2:
        return texts

    others = [
        set().union(*(hours[other] for other in range(len(hours)) if other != index))
        for index in range(len(hours))
    ]

    def is_suspicious(index: int) -> bool:
        known_times = {time for known in others[index] for time in known.split("-")}
        own_times = {time for own in hours[index] for time in own.split("-")}
        return (
            has_unread_hours(texts[index], lines[index])
            or not own_times <= known_times
            or any(time[3:] not in SCHEDULE_MINUTES for time in own_times)
            or any(
                (own[:5] == known[:5]) != (own[6:] == known[6:])
                for own in hours[index] - others[index]
                for known in others[index]
            )
        )

    suspicious = [index for index in range(len(texts)) if is_suspicious(index)]
    if not suspicious:
        return texts

    result = list(texts)

    def read_again(indexes: List[int], again: List[np.ndarray], scale: int) -> List[int]:
        """Use the plausible new readings and return the tiles without one."""
        rejected = []
        for index, new_text in zip(indexes, ocr_tiles(again, scale), strict=True):
            intervals = set(extract_intervals(new_text))
            if (
                not has_unread_hours(new_text, lines[index])
                and len(intervals) >= max(1, len(hours[index]))
                and hours[index] & others[index] <= intervals <= others[index] | hours[index]
            ):
                result[index] = new_text
            else:
                rejected.append(index)
        return rejected

    rejected = read_again(
        suspicious, [keep_only_hours(tiles[index]) for index in suspicious], HOURS_SCALE
    )
    # Grey hours can get lost together with the heading, so try the whole tile too.
    # Doubtful tiles were already read at this scale.
    remaining = [index for index in rejected if not has_unread_hours(texts[index], lines[index])]
    if remaining:
        read_again(remaining, [tiles[index] for index in remaining], REREAD_SCALES[-1])
    return result


def extract_intervals(text: str) -> List[str]:
    found = set()

    for h1, m1, h2, m2 in TIME_RE.findall(text):
        start = fix_time(h1, m1)
        end = fix_time(h2, m2)
        if start and end:
            interval = f"{start}-{end}"
            if is_valid_interval(interval):
                found.add(interval)

    return sorted(found)


def fix_time(h: str, m: str) -> Optional[str]:
    try:
        h = int(h)
        m = int(m)

        if h == 24 and m == 0:
            return "23:59"  # How the channel usually writes the end of the day.
        if 0 <= h <= 23 and 0 <= m <= 59:
            return f"{h:02d}:{m:02d}"
    except (ValueError, TypeError):
        pass
    return None


def is_valid_interval(interval: str) -> bool:
    match = re.fullmatch(r"(\d{2}:\d{2})-(\d{2}:\d{2})", interval)
    if not match:
        return False

    start = _time_to_minutes(match.group(1))
    end = _time_to_minutes(match.group(2))
    return start is not None and end is not None and end > start


def _time_to_minutes(value: str) -> Optional[int]:
    try:
        hour, minute = (int(part) for part in value.split(":", 1))
    except (AttributeError, TypeError, ValueError):
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


# ======================================================
# GRID
# ======================================================


def split_tiles(img: np.ndarray, cards: Optional[List[Box]] = None) -> List[np.ndarray]:
    """Cut the image into one tile per group, in the order of GROUP_ORDER."""
    if cards:
        return [img[y : y + h, x : x + w] for x, y, w, h in cards]

    # The margins differ between images, so equal parts are only a guess.
    h, w, _ = img.shape
    grid = img[int(h * 0.17) : h, 0:w]
    gh, gw, _ = grid.shape

    tiles = []
    for r in range(6):
        for c in range(2):
            tiles.append(grid[r * gh // 6 : (r + 1) * gh // 6, c * gw // 2 : (c + 1) * gw // 2])
    return tiles


def find_cards(img: np.ndarray) -> Optional[List[Box]]:
    """Find the grey or blue group cards on the white page, row by row.

    Returns None unless the cards form at least three full rows of two.
    """
    height, width, _ = img.shape
    darkest_channel = img.min(axis=2)
    boxes: List[Box] = []
    for limit in CARD_BRIGHTNESS_LIMITS:
        mask = (darkest_channel < limit).astype(np.uint8)
        # Cut thin bridges, such as shadows, between neighbouring cards.
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
        _, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=4)
        for x, y, w, h in stats[1:, :4].tolist():
            if not (0.3 * width < w < 0.52 * width and 0.07 * height < h < 0.2 * height):
                continue
            if not any(abs(x - box[0]) < w / 2 and abs(y - box[1]) < h / 2 for box in boxes):
                boxes.append((x, y, w, h))
        if len(boxes) >= len(GROUP_ORDER):
            break

    if len(boxes) < 6 or len(boxes) % 2:
        return None
    boxes.sort(key=lambda box: box[1])
    rows = [sorted(boxes[i : i + 2]) for i in range(0, len(boxes), 2)]
    for left, right in rows:
        if abs(left[1] - right[1]) > left[3] / 2 or left[0] + left[2] / 2 > right[0]:
            return None
    return [box for row in rows for box in row]


def restore_rows(groups: Dict[str, List[str]]) -> Dict[str, List[str]]:
    # Missing OCR data is ambiguous; do not copy a neighbor's schedule into it.
    return {group: list(intervals) for group, intervals in groups.items()}
