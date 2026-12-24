# app/ocr.py

import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Dict, List, Optional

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

# Tiles of groups without outages say "Електроенергія є" on a light blue card.
POWER_ON_RE = re.compile(r"нергія\s+[єеe]\b")
POWER_ON_COLOR = ((90, 15, 215), (112, 70, 255))
# The card covers about 60-75% of its tile. A neighbour's card can cover about 25%.
POWER_ON_MIN_SHARE = 0.4

# Extra OpenMP threads cost much more CPU time than they save on small images.
os.environ.setdefault("OMP_THREAD_LIMIT", "1")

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
TIME_RE = re.compile(
    r"(\d{1,2})[:.,](\d{2})\s*(?:"
    + "|".join(re.escape(separator) for separator in TIME_SEPARATORS)
    + r")\s*(\d{1,2})[:.,](\d{2})"
)


# ======================================================
# PUBLIC ENTRY (API IMPORTS ONLY THIS)
# ======================================================


def extract_schedule_from_image(image_path: str) -> Optional[dict]:
    img = cv2.imread(image_path)
    if img is None:
        return None

    tiles = split_tiles(img)
    texts = reread_doubtful_tiles(tiles, ocr_tiles(tiles))

    # The color alone means nothing on an image that is not a schedule.
    is_schedule = any(extract_intervals(text) or POWER_ON_RE.search(text) for text in texts)

    # A group without outages gets an empty list. A group that could not be read
    # is left out, so that it is never reported as having power.
    groups: Dict[str, List[str]] = {}
    for group, tile, text in zip(GROUP_ORDER, tiles, texts, strict=True):
        intervals = extract_intervals(text)

        if intervals or (is_schedule and shows_power_on(tile, text)):
            groups[group] = intervals

        logger.debug("[OCR] %s: %s", group, intervals)
        logger.debug("[TXT] %s", text)

    # Reading the full page is the most expensive single step, so skip it when
    # the tiles already show a schedule.
    groups_with_outages = sum(1 for intervals in groups.values() if intervals)
    notice_day = detect_no_outages(img) if groups_with_outages < MIN_GROUPS_FOR_SCHEDULE else None
    if notice_day:
        return {
            "groups": {},
            "date": None,
            "confidence": {"date": 0.0, "groups": 0.9},
            "type": "NO_OUTAGES",
            "day": notice_day,
        }

    date = extract_date_strict(img)
    groups = restore_rows(groups)
    unread = [group for group in GROUP_ORDER if group not in groups]
    if groups and unread:
        logger.warning("Schedule groups could not be read: %s", ", ".join(unread))

    date_confidence = 1.0 if date else 0.0
    groups_confidence = 0.9 if groups else 0.5

    return {
        "groups": groups,
        "date": date,
        "confidence": {
            "date": date_confidence,
            "groups": groups_confidence,
        },
    }


def detect_no_outages(img: np.ndarray) -> Optional[str]:
    """Return which day a "no outages" notice is about, or None for other images.

    The notice has no date, only "today" or "tomorrow".
    """
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    gray = cv2.resize(gray, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    text = pytesseract.image_to_string(
        gray, lang="ukr+eng", config="--psm 6", timeout=TESSERACT_TIMEOUT_SECONDS
    ).lower()
    normalized = re.sub(r"\s+", " ", text)
    if "без стабілізаційних" not in normalized or "відключень" not in normalized:
        return None
    if "завтра" in normalized:
        return "tomorrow"
    return "today" if "сьогодні" in normalized else "unknown"


# ======================================================
# DATE
# ======================================================


def extract_date_strict(img: np.ndarray) -> Optional[str]:
    h, w, _ = img.shape
    candidates = []

    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (5, 60, 80), (35, 255, 255))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for contour in contours:
        x, y, cw, ch = cv2.boundingRect(contour)
        if 40 < cw < 180 and 10 < ch < 60 and y < h * 0.25:
            crop = img[max(0, y - 3) : min(h, y + ch + 3), max(0, x - 3) : min(w, x + cw + 3)]
            gray_crop = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
            gray_crop = cv2.resize(gray_crop, None, fx=6, fy=6, interpolation=cv2.INTER_CUBIC)
            candidates.append((gray_crop, "--psm 7 -c tessedit_char_whitelist=0123456789."))

    roi = img[int(h * 0.05) : int(h * 0.17), int(w * 0.35) : int(w * 0.65)]
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    gray = cv2.resize(gray, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
    _, thresh = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    candidates.append((thresh, "--psm 7 -c tessedit_char_whitelist=0123456789."))

    wide_roi = img[int(h * 0.04) : int(h * 0.14), int(w * 0.20) : int(w * 0.75)]
    wide_gray = cv2.cvtColor(wide_roi, cv2.COLOR_BGR2GRAY)
    wide_gray = cv2.resize(wide_gray, None, fx=4, fy=4, interpolation=cv2.INTER_CUBIC)
    candidates.append((wide_gray, "--psm 6"))

    for candidate, config in candidates:
        raw = pytesseract.image_to_string(
            candidate, lang="eng", config=config, timeout=TESSERACT_TIMEOUT_SECONDS
        )
        match = re.search(r"(\d{1,2})\D+(\d{1,2})\D+(\d{4})", raw)
        if not match:
            continue

        d, m, y = map(int, match.groups())
        if 1 <= d <= 31 and 1 <= m <= 12 and 2020 <= y <= 2030:
            return f"{y:04d}-{m:02d}-{d:02d}"

    return None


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
    if "немає" in text and not extract_intervals(text):
        return True

    for line in text.splitlines():
        # A time range has eight digits. Allow for some of them being garbled.
        if len(re.findall(r"\d", line)) < 5:
            continue
        intervals = extract_intervals(line)
        if not intervals or not all(has_usual_minutes(interval) for interval in intervals):
            return True
    return False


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


def reread_doubtful_tiles(tiles: List[np.ndarray], texts: List[str]) -> List[str]:
    """Read only the garbled or unreadable tiles again, at larger scales.

    A new reading is used only when it is clean and keeps every interval that
    was already read reliably. Otherwise the first reading stays.
    """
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
        index for index, text in enumerate(texts) if index in unread or is_doubtful_text(text)
    ]
    for scale in REREAD_SCALES:
        if not doubtful:
            break
        new_texts = ocr_tiles([tiles[index] for index in doubtful], scale)
        unresolved = []
        for index, new_text in zip(doubtful, new_texts, strict=True):
            reliable = {i for i in extract_intervals(texts[index]) if has_usual_minutes(i)}
            intervals = set(extract_intervals(new_text))
            says_something = intervals or POWER_ON_RE.search(new_text)
            if says_something and not is_doubtful_text(new_text) and reliable <= intervals:
                result[index] = new_text
            else:
                unresolved.append(index)
        doubtful = unresolved

    if doubtful:
        names = ", ".join(GROUP_ORDER[index] for index in doubtful)
        logger.warning("Schedule times are still unclear for groups: %s", names)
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


def split_tiles(img: np.ndarray) -> List[np.ndarray]:
    h, w, _ = img.shape
    grid = img[int(h * 0.17) : h, 0:w]
    gh, gw, _ = grid.shape

    tiles = []
    for r in range(6):
        for c in range(2):
            tiles.append(grid[r * gh // 6 : (r + 1) * gh // 6, c * gw // 2 : (c + 1) * gw // 2])
    return tiles


def restore_rows(groups: Dict[str, List[str]]) -> Dict[str, List[str]]:
    # Missing OCR data is ambiguous; do not copy a neighbor's schedule into it.
    return {group: list(intervals) for group, intervals in groups.items()}
