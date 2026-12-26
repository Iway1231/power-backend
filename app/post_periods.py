"""Find periods of several days in a post: "з 26 по 28 грудня", "до 06:00 27 грудня".

Shared by the electricity and the water channel. Posts that name a single day
are left to the callers, which know the habits of their channel.
"""

import re
from datetime import date, datetime, time, timedelta
from typing import List, NamedTuple, Optional, Tuple

_MONTHS = "січня лютого березня квітня травня червня липня серпня вересня жовтня листопада грудня"
_MONTH_NUMBERS = {name: number for number, name in enumerate(_MONTHS.split(), 1)}
_MONTH = "|".join(_MONTH_NUMBERS)
_TO = r"(?:до|по|-|–|—)"
# "року" and "р." after a date.
_YEAR_WORD = r"(?:\s*(?:року|р\.|р\b))?"
_DAY = re.compile(
    r"(?<![\d.:])(?:"
    r"(?P<day>\d{1,2})\.(?P<month>\d{1,2})(?:\.(?P<year>20\d{2}|\d{2}))?(?![\d:]|\.\d)"
    rf"|(?P<text_day>\d{{1,2}})\s+(?P<name>{_MONTH})\b(?:\s+(?P<text_year>20\d{{2}})(?!\d|:))?"
    rf"){_YEAR_WORD}",
    re.IGNORECASE,
)
# The first days of "26 по 28 грудня" and "26, 27 та 28 грудня".
_RANGE_START = re.compile(rf"(?<![\d.:/])(\d{{1,2}})\s*{_TO}\s*$", re.IGNORECASE)
_LIST_START = re.compile(
    r"(?<![\d.:/])(\d{1,2}(?:\s*,\s*\d{1,2})*)\s*(?:та|і|й)\s*$", re.IGNORECASE
)
_RANGE_LINK = re.compile(rf"\s*{_TO}\s*$", re.IGNORECASE)
_LIST_LINK = re.compile(r"\s*(?:та|і|й)\s*$", re.IGNORECASE)

# Longer "periods" are more likely two unrelated dates.
MAX_DAYS = 14


class DaySpan(NamedTuple):
    """One mention of days and its place in the text."""

    start: int
    end: int
    days: Tuple[date, ...]


def _read_day(match: re.Match, today: Optional[date]) -> Optional[date]:
    day = int(match["day"] or match["text_day"])
    month = int(match["month"]) if match["month"] else _MONTH_NUMBERS[match["name"].lower()]
    year = match["year"] or match["text_year"]
    try:
        if year:
            return date(int(year) if len(year) == 4 else 2000 + int(year), month, day)
        if today is None:
            return None
        # Without a year it is the nearest such day.
        return min(
            (date(today.year + shift, month, day) for shift in (-1, 0, 1)),
            key=lambda candidate: abs(candidate - today),
        )
    except ValueError:
        return None


def _between(first: date, last: date) -> Tuple[date, ...]:
    length = (last - first).days
    if not 0 < length < MAX_DAYS:
        return ()
    return tuple(first + timedelta(days=shift) for shift in range(length + 1))


def _earlier_day(last: date, day: int) -> Optional[date]:
    """The day of the month before ``last``: "30 по 2 січня" starts in December."""
    if day < last.day:
        return last.replace(day=day)
    try:
        return (last.replace(day=1) - timedelta(days=1)).replace(day=day)
    except ValueError:
        return None


def find_day_spans(text: str, today: Optional[date]) -> List[DaySpan]:
    """Return every mention of days in the order of the text.

    ``today`` is the day of the post, used for dates without a year. A day and
    a month in digits without a year ("28.12") counts only at the start of a range.
    """
    spans: List[DaySpan] = []
    matches = list(_DAY.finditer(text))
    skip = False
    for number, match in enumerate(matches):
        if skip:
            skip = False
            continue
        following = matches[number + 1] if number + 1 < len(matches) else None
        link = text[match.end() : following.start()] if following else ""
        found = _read_day(match, today)
        next_day = _read_day(following, today) if following else None
        if following and next_day and not (match["year"] or match["text_year"]):
            # "28.12 – 02.01.2027": the first date takes its year from the second.
            found = _read_day(match, next_day)
        has_year = bool(following and (following["year"] or following["name"]))
        if found and next_day and has_year:
            if _RANGE_LINK.fullmatch(link) and _between(found, next_day):
                spans.append(DaySpan(match.start(), following.end(), _between(found, next_day)))
                skip = True
                continue
            if _LIST_LINK.fullmatch(link) and 0 < (next_day - found).days < MAX_DAYS:
                spans.append(DaySpan(match.start(), following.end(), (found, next_day)))
                skip = True
                continue
        if found is None or not (match["year"] or match["name"]):
            continue
        start, days = match.start(), (found,)
        before = text[: match.start()]
        if match["name"]:
            range_start, list_start = _RANGE_START.search(before), _LIST_START.search(before)
            if range_start:
                first = _earlier_day(found, int(range_start.group(1)))
                if first and _between(first, found):
                    start, days = range_start.start(), _between(first, found)
            elif list_start:
                # Consecutive days only: "буд. 5 та 26 грудня" names a building.
                listed = [int(day) for day in re.findall(r"\d+", list_start.group(1))]
                expected = list(range(found.day - len(listed), found.day))
                if listed == expected and expected[0] > 0:
                    start = list_start.start()
                    days = tuple(found.replace(day=day) for day in listed) + (found,)
        spans.append(DaySpan(start, match.end(), days))
    return spans


_CLOCK = r"(\d{1,2})[:.](\d{2})(?!\d|\.\d)"
_MARK = r"<(\d+)>"
# "з 09:00 26 грудня до 17:00 28 грудня"
_TIME_FIRST = re.compile(
    rf"\b(?:з|із)\s+{_CLOCK}\s*,?\s*{_MARK}\s*,?\s*{_TO}\s*{_CLOCK}\s*,?\s*{_MARK}"
)
# "з 26 грудня 09:00 до 28 грудня 17:00", also with "з" and "о" before the hours
_DAY_FIRST = re.compile(
    rf"{_MARK}\s*,?\s*(?:(?:з|із|о|об)\s+)?{_CLOCK}\s*,?\s*{_TO}\s*{_MARK}\s*,?\s*(?:(?:о|об|до)\s+)?{_CLOCK}"
)
# "26 грудня з 22:00 до 06:00 27 грудня", but not "... 27 грудня з 10:00", a second notice
_AROUND = re.compile(
    rf"{_MARK}\s*,?\s*(?:з|із)\s+{_CLOCK}\s*{_TO}\s*{_CLOCK}\s*,?\s*{_MARK}(?!\s*,?\s*(?:з|із|о|об)\s+\d)"
)


def clock_on(day: date, hour: str, minute: str) -> Optional[datetime]:
    """A time of the day; 24:00 is the next midnight."""
    hours, minutes = int(hour), int(minute)
    if hours == 24 and minutes == 0:
        return datetime.combine(day + timedelta(days=1), time())
    if hours > 23 or minutes > 59:
        return None
    return datetime.combine(day, time(hours, minutes))


def find_continuous_period(text: str, today: Optional[date]) -> Optional[Tuple[datetime, datetime]]:
    """Return one outage that starts on a named day and ends on a later named day."""
    text = text.lower().replace("<", " ")
    spans = [span for span in find_day_spans(text, today) if len(span.days) == 1]
    marked, position = "", 0
    for number, span in enumerate(spans):
        marked += f"{text[position : span.start]}<{number}>"
        position = span.end
    marked += text[position:]

    found = None
    if match := _TIME_FIRST.search(marked):
        hour, minute, first, end_hour, end_minute, last = match.groups()
        found = (first, hour, minute, last, end_hour, end_minute)
    elif match := _DAY_FIRST.search(marked):
        first, hour, minute, last, end_hour, end_minute = match.groups()
        found = (first, hour, minute, last, end_hour, end_minute)
    elif match := _AROUND.search(marked):
        first, hour, minute, end_hour, end_minute, last = match.groups()
        found = (first, hour, minute, last, end_hour, end_minute)
    if not found:
        return None
    first_day, last_day = spans[int(found[0])].days[0], spans[int(found[3])].days[0]
    start, end = clock_on(first_day, *found[1:3]), clock_on(last_day, *found[4:6])
    if start is None or end is None or not 0 < (last_day - first_day).days < MAX_DAYS:
        return None
    return start, end
