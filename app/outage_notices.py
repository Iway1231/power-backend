"""Read posts about outages outside the schedule: accidents, repairs and their end.

Such a post becomes an event. ``build_notices`` turns the events into notices
that say who has no power, when and why. An accident is often reported without
an end, so its end is assumed until the channel says that power is back.
Everything here is plain text processing, so it is cheap on a weak CPU.
"""

import re
from datetime import date, datetime, time, timedelta
from typing import List, Optional, Tuple

from app.address_matching import extract_address_targets, extract_entity_targets
from app.group_directory import list_naftogaz_addresses
from app.parser import extract_partial_groups, extract_planned_groups, outage_intervals
from app.schedule_updates import is_schedule_related

EMERGENCY = "emergency"
REPAIR = "repair"
SWITCHING = "switching"

SCOPE_GROUPS = "GROUPS"
SCOPE_PLACES = "PLACES"
# The post does not say who is affected.
SCOPE_UNKNOWN = "UNKNOWN"
# The post names only objects that no address in the directory belongs to.
SCOPE_OTHER = "OTHER"

# In the channel, accidents without an announced end took from 10 minutes to 8 hours,
# mostly under an hour. Some of them were never reported as finished.
ASSUMED_DURATION = timedelta(hours=3)
# Works are announced a few days ahead.
MAX_DAYS_AHEAD = 21

_MONTHS = "січня лютого березня квітня травня червня липня серпня вересня жовтня листопада грудня"
_MONTH_NUMBERS = {name: number for number, name in enumerate(_MONTHS.split(), 1)}
_DATE = re.compile(
    r"(?<![\d.])(\d{1,2})\.(\d{1,2})\.(20\d{2}|\d{2})(?!\d)"
    rf"|(?<!\d)(\d{{1,2}})\s+({'|'.join(_MONTH_NUMBERS)})(?:\s+(20\d{{2}}))?",
)
_RELATIVE_DAY = re.compile(r"\b(сьогодні|завтра)\b")
_CLOCK = r"(\d{1,2})[:.](\d{2})(?!\d|\.\d)"
_RANGE = re.compile(
    rf"\bз\s+(?:орієнтовно\s+)?{_CLOCK}\s*(?:до|по|-|–|—)\s*(?:орієнтовно\s+)?{_CLOCK}"
)
_START = re.compile(rf"\b(?:з|о|об)\s+{_CLOCK}")
_UNTIL = re.compile(rf"\bдо\s+{_CLOCK}")
_HOURS_IN_WORDS = re.compile(r"(\d{1,2})\s*год\.?\s*(\d{2})\s*хв\.?")
_DURATION = re.compile(
    r"(?:тривал\w*|протягом|орієнтовн\w*|на|час)\D{0,40}?(?:\d+\s*[-–—]\s*)?(\d{1,3})\s*(хв|год)"
)

_NO_POWER = re.compile(
    r"припинен\w*\s+(?:\w+\s+)?електропостачання|аварійн\w+\s+(?:відключен|вимкнен)|знеструмлен"
    r"|відсутнє\s+електропостачання|без\s+світла|аварія\s+на|відключення\s+електроенергії"
    r"|буд(?:е|уть)\s+(?:тимчасово\s+)?відключен|відключен\w*\s+споживачів|тимчасов\w+\s+відключен"
    r"|електропостачання\s+(?:\w+\s+){0,3}припинен|ліквідаці\w\s+аварі\w+"
)
_ONLY_POSSIBLE = re.compile(r"можлив\w+\s+(?:\w+\s+)?відключен")
_PLANNED = re.compile(
    r"припинен\w*\s+(?:\w+\s+)?електропостачання|електропостачання\s+(?:\w+\s+){0,3}припинен"
)
_ACCIDENT = re.compile(r"аварі|авара|причин\w*\W+(?:\w+\W+){0,3}з.?ясов|з.?ясов\w+\W+причин")
_SWITCHING = re.compile(r"перемикан")
_RESTORED = re.compile(
    r"авар\w+\s+(?:\w+\s+)?(?:ліквідован|усунен|усунут)[оау]\b|(?:ліквідован|усунен|усунут)[оау]\s+авар"
    r"|\b(?:всі|усі|всіх|усіх)\s+споживач\w+\s+(?:увімкнен|заживлен|підключен)"
    r"|електропостачання\s+(?:(?!не\b)\w+\s+)?відновлен[оеі]\b|відновлено\s+електропостачання"
    r"|електропостачання\s+(?:(?:для|по|усіх|всіх|(?:під)?черг\w*|груп\w*|споживач\w*|\d\.\d,?|та|і|й)\s+)+"
    r"відновлен[оеі]\b"
)
_EXCEPT_PLACES = re.compile(r"\((?:за винятком|окрім|крім)[^)]*\)", re.IGNORECASE)
_NOT_YET = re.compile(r"\bбуде\s+(?:\w+\s+)?відновлен|орієнтовн\w+\s+час\s+відновлен")

_REASON_END = (
    r"(?=\s*(?:,?\s*(?:завтра|сьогодні)\b|\(?\d{1,2}[.:]\d{2}|\d{1,2}\s+(?:"
    + "|".join(_MONTH_NUMBERS)
    + r")|[,-]?\s*з\s+\d|,?\s*о\s+\d|,?\s*(?:вимушено\s+|тимчасово\s+)?буд(?:е|уть)\b"
    r"|,?\s*(?:в|у)\s+більшості|запроваджу|проводит|введено|сталося|відбулося|є\s+необхідн|\n|(?<!\bм)(?<!\bс)[.!;⚡](?:\s|\ufe0f|$)|$))"
)
_REASONS = [
    re.compile(pattern + _REASON_END, re.IGNORECASE)
    for pattern in (
        r"\b[ув]\s+зв.?язку\s+(?:з|із|зі)\s+[^\n]+?",
        r"\bвнаслідок\s+[^\n]+?",
        r"\bдля\s+(?:ліквідації|усунення)\s+[^\n]+?",
        r"\bаварія\s+на\s+[^\n]+?",
        r"\b(?:за|по)\s+(?:вказівк\w+|розпорядженням)\s+[^\n]+?",
    )
]
_REASON_MAX_LENGTH = 160


def extract_reason(text: str) -> Optional[str]:
    """Return the reason in the words of the post, or None if it gives none."""
    for pattern in _REASONS:
        match = pattern.search(text)
        if match:
            reason = re.sub(r"\s+", " ", match.group()).strip(" ,-–")
            if len(reason) > _REASON_MAX_LENGTH:
                reason = reason[:_REASON_MAX_LENGTH].rsplit(" ", 1)[0] + "…"
            return reason[0].upper() + reason[1:]
    return None


def parse_event(text: str, published_at: datetime) -> Optional[dict]:
    """Return an outage or a restoration event, or None for other posts.

    ``published_at`` must be in the channel's local time zone. ``text`` should
    keep the line breaks of the post, because addresses are listed one per line.
    """
    lowered = text.lower()
    if is_schedule_related(text) and not _PLANNED.search(lowered):
        # Limits and emergency schedules are read by schedule_updates.
        return None
    if _RESTORED.search(lowered) and not _NOT_YET.search(lowered):
        return {"type": "restored", "groups": extract_planned_groups(text)}
    if not _NO_POWER.search(lowered) or _ONLY_POSSIBLE.search(lowered):
        return None

    slots, known_end = _slots(lowered, published_at)
    if not slots:
        return None
    if _ACCIDENT.search(lowered):
        kind = EMERGENCY
    elif _SWITCHING.search(lowered) and "ремонт" not in lowered:
        kind = SWITCHING
    else:
        kind = REPAIR if _PLANNED.search(lowered) else EMERGENCY
    return {
        "type": "outage",
        "kind": kind,
        "reason": extract_reason(text),
        "slots": [[start.isoformat(), end.isoformat()] for start, end in slots],
        "end_estimated": known_end is not True,
        "end_known": known_end is not None,
        **_scope(text),
    }


def looks_like_outage(text: str) -> bool:
    """Whether a post that was not understood may still be about an outage."""
    lowered = text.lower()
    return bool(_NO_POWER.search(lowered)) and not _ONLY_POSSIBLE.search(lowered)


def poster_event(kind: str, published_at: datetime) -> Optional[dict]:
    """Return the event of a picture without a caption, which names nobody."""
    if kind == "RESTORED":
        return {"type": "restored", "groups": []}
    if kind != "EMERGENCY":
        return None
    return {
        "type": "outage",
        "kind": EMERGENCY,
        "reason": None,
        "slots": [[published_at.isoformat(), (published_at + ASSUMED_DURATION).isoformat()]],
        "end_estimated": True,
        "end_known": False,
        "scope": SCOPE_UNKNOWN,
        "groups": [],
        "addresses": [],
        "entities": [],
        "except_entities": [],
        "intervals": [],
    }


def _scope(text: str) -> dict:
    # The places come after the verb: before it, "ПЛ 0,4 кВ Гірник" is part of the reason.
    verbs = list(_PLANNED.finditer(text.lower()))
    named = text[verbs[-1].start() :] if verbs else text
    # The directory writes "К-4" but "К1"; posts mix both.
    named = re.sub(r"\bК-?1\b", "К1", re.sub(r"\bК-?4\b", "К-4", named))
    exception = _EXCEPT_PLACES.search(named)
    excluded = extract_entity_targets(exception.group()) if exception else []
    if exception:
        named = named.replace(exception.group(), " ")
    partial = extract_partial_groups(text)
    groups = [group for group in extract_planned_groups(text) if group not in partial]
    addresses = extract_address_targets(named)
    villages = {
        address["name"].casefold(): address["group"]
        for address in list_naftogaz_addresses()
        if address["type"] == "settlement"
    }
    for target in addresses:
        if target.get("locality") in villages:
            # The app saves such a street without its village, but with its group.
            target["group"] = villages[target["locality"]]
    # A village whose streets are listed is not switched off as a whole.
    listed = {target["locality"] for target in addresses if "locality" in target}
    entities = [
        entity
        for entity in extract_entity_targets(named)
        if entity["name"].casefold() not in listed
    ]
    for places in partial.values():
        entities.extend(place for place in places if place not in entities)

    if groups and not addresses:
        scope = SCOPE_GROUPS
    elif addresses or entities:
        scope = SCOPE_PLACES
    elif verbs or re.search(r"споживачів\s*:|адрес|\bс\.\s|\bсел[оі]\b", named.lower()):
        scope = SCOPE_OTHER
    else:
        scope = SCOPE_UNKNOWN

    if scope == SCOPE_UNKNOWN:
        intervals = []
    else:
        intervals = outage_intervals(text, "00:00", "23:59")
        for interval in intervals:
            if excluded:
                interval["except_entities"] = excluded
            if not interval.get("partial"):
                _describe(interval, groups, addresses, entities if not partial else [])
    return {
        "scope": scope,
        "groups": groups if scope == SCOPE_GROUPS else [],
        "addresses": addresses,
        "entities": entities,
        "except_entities": excluded,
        "intervals": intervals,
    }


def _describe(interval: dict, groups: list, addresses: list, entities: list) -> None:
    """Put the places found line by line into an interval of ``outage_intervals``."""
    for key in ("addresses", "address_scope", "entities", "entity_scope"):
        interval.pop(key, None)
    if addresses:
        interval.update(address_scope="ADDRESSES", addresses=addresses)
    if entities:
        interval.update(entity_scope="ENTITIES", entities=entities)
    if groups:
        return
    named = sorted({entity["group"] for entity in entities if entity.get("group")})
    if named and "naftogaz" not in interval:
        interval["naftogaz"] = {"group": named[0]} if len(named) == 1 else {"groups": named}


# ---------------------------------------------------------------- time


def _at(day: date, hour: str, minute: str, tz) -> Optional[datetime]:
    hours, minutes = int(hour), int(minute)
    if hours == 24 and minutes == 0:
        return datetime.combine(day + timedelta(days=1), time(), tz)
    if hours > 23 or minutes > 59:
        return None
    return datetime.combine(day, time(hours, minutes), tz)


def _days(text: str, published: datetime) -> Optional[List[Tuple[int, date]]]:
    """Days named in the text with their positions."""
    today = published.date()
    days = []
    for match in _DATE.finditer(text):
        day, month, year, text_day, month_name, text_year = match.groups()
        try:
            if day:
                value = date(
                    int(year) if len(year) == 4 else 2000 + int(year), int(month), int(day)
                )
            elif text_year:
                value = date(int(text_year), _MONTH_NUMBERS[month_name], int(text_day))
            else:
                # Without a year it is the nearest such day.
                value = min(
                    (
                        date(today.year + shift, _MONTH_NUMBERS[month_name], int(text_day))
                        for shift in (-1, 0, 1)
                    ),
                    key=lambda candidate: abs(candidate - today),
                )
        except ValueError:
            continue
        days.append((match.start(), value))
    is_dated = bool(days)
    days = [item for item in days if -1 <= (item[1] - today).days <= MAX_DAYS_AHEAD]
    if not days:
        days = [
            (match.start(), today + timedelta(days=match.group(1) == "завтра"))
            for match in _RELATIVE_DAY.finditer(text)
        ]
    # A post that names only past days is not about now.
    return None if is_dated and not days else days


def _slots(
    text: str, published: datetime
) -> Tuple[List[Tuple[datetime, datetime]], Optional[bool]]:
    """Return the outage times and whether their end is exact, approximate or unknown (None)."""
    text = _HOURS_IN_WORDS.sub(r"\1:\2", text)
    days = _days(text, published)
    if days is None:
        return [], None
    tz = published.tzinfo

    def day_at(position: int) -> date:
        before = [day for start, day in days if start < position]
        return before[-1] if before else days[0][1] if days else published.date()

    ranges = list(_RANGE.finditer(text))
    slots = []
    for match in ranges:
        day = day_at(match.start())
        start, end = _at(day, *match.group(1, 2), tz), _at(day, *match.group(3, 4), tz)
        if start is None or end is None:
            continue
        if end <= start:
            end += timedelta(days=1)
        if (start, end) not in slots:
            slots.append((start, end))
    if ranges:
        return slots, True

    start_match = _START.search(text)
    start = published
    if start_match:
        day = day_at(start_match.start())
        start = _at(day, *start_match.groups(), tz)
        if start is None:
            return [], None
    elif days and days[0][1] > published.date():
        # Works on another day without hours: nothing can be shown for certain.
        return [], None

    until = _UNTIL.search(text)
    if until:
        end = _at(start.date(), *until.groups(), tz)
        if end is not None and end > start:
            return [(start, end)], False
    duration = _DURATION.search(text)
    if duration:
        amount = int(duration.group(1))
        length = timedelta(minutes=amount) if duration.group(2) == "хв" else timedelta(hours=amount)
        if timedelta() < length <= timedelta(hours=24):
            return [(start, start + length)], False
    if re.search(r"\b(?:на|протягом)\s+годин[уи]\b", text):
        return [(start, start + timedelta(hours=1))], False
    return [(start, start + ASSUMED_DURATION)], None


# ---------------------------------------------------------------- notices


def build_notices(events: List[dict]) -> List[dict]:
    """Combine events into notices, oldest first.

    Every event has ``post_id``, ``url`` and ``published_at`` besides its own fields.
    """
    notices: List[dict] = []
    for event in sorted(events, key=lambda item: datetime.fromisoformat(item["published_at"])):
        published = datetime.fromisoformat(event["published_at"])
        if event["type"] == "restored":
            for notice in notices:
                _restore(notice, event["groups"], published)
            continue
        for number, (start, end) in enumerate(event["slots"]):
            notice = {
                "id": event["post_id"] + (f"-{number + 1}" if number else ""),
                "start": start,
                "end": end,
                "restored_at": None,
                **{
                    key: event[key]
                    for key in (
                        "url",
                        "published_at",
                        "kind",
                        "reason",
                        "end_estimated",
                        "end_known",
                        "scope",
                        "groups",
                        "addresses",
                        "entities",
                        "except_entities",
                        "intervals",
                    )
                },
            }
            if not any(_is_repeated(known, notice) for known in notices):
                notices.append(notice)
    return notices


def _is_repeated(known: dict, notice: dict) -> bool:
    """The channel often posts the same notice again; keep the first one."""
    if any(known[key] != notice[key] for key in ("scope", "groups", "addresses", "entities")):
        return False
    if known["restored_at"]:
        return False
    if (known["start"], known["end"]) == (notice["start"], notice["end"]):
        return True
    ongoing = datetime.fromisoformat(notice["start"]) < datetime.fromisoformat(known["end"])
    if known["kind"] == notice["kind"] and ongoing and known["end_estimated"]:
        # A repeated report without the hours means that the outage goes on.
        if datetime.fromisoformat(notice["end"]) > datetime.fromisoformat(known["end"]):
            known["end"] = notice["end"]
        known["end_known"] = notice["end_known"]
        known["reason"] = known["reason"] or notice["reason"]
        return True
    return False


def _restore(notice: dict, groups: List[str], at: datetime) -> None:
    """End an accident that is going on. Planned repairs keep their announced hours."""
    if notice["kind"] == REPAIR or notice["restored_at"]:
        return
    start, end = (datetime.fromisoformat(notice[key]) for key in ("start", "end"))
    if not start <= at < end:
        return
    if groups and set(groups) < set(notice["groups"]):
        # Only some of the groups are back.
        left = [group for group in notice["groups"] if group not in groups]
        notice["groups"] = left
        notice["intervals"] = [
            {**interval, "naftogaz": {"group": left[0]} if len(left) == 1 else {"groups": left}}
            for interval in notice["intervals"]
        ]
        return
    if groups and not set(groups) & set(notice["groups"]):
        return
    notice.update(
        end=at.isoformat(), restored_at=at.isoformat(), end_estimated=False, end_known=True
    )


def day_outages(notices: List[dict]) -> dict:
    """Return the outages of every day in the shape of a planned outage status."""
    days: dict = {}
    for notice in notices:
        start, end = (datetime.fromisoformat(notice[key]) for key in ("start", "end"))
        day = start.date()
        while notice["intervals"] and (
            day == start.date() or datetime.combine(day, time(), end.tzinfo) < end
        ):
            from_time = f"{start:%H:%M}" if day == start.date() else "00:00"
            to_time = f"{end:%H:%M}" if day == end.date() else "23:59"
            details = {
                "notice_id": notice["id"],
                "kind": notice["kind"],
                "reason": notice["reason"],
                "end_estimated": notice["end_estimated"],
                "end_known": notice["end_known"],
            }
            intervals = [
                {**interval, "from_time": from_time, "to_time": to_time, **details}
                for interval in notice["intervals"]
                if from_time < to_time
            ]
            days.setdefault(day.isoformat(), []).append(
                {
                    "status": {
                        "type": "PLANNED_OUTAGE",
                        "message": "Тимчасове припинення електропостачання",
                        "intervals": intervals,
                        "date": day.isoformat(),
                        "confidence": 1.0,
                    },
                    "published_at": notice["restored_at"] or notice["published_at"],
                    "restored": notice["restored_at"] is not None,
                }
            )
            day += timedelta(days=1)
    return days


def public_notice(notice: dict) -> dict:
    """The notice for the app, without the intervals that /status already has."""
    return {key: value for key, value in notice.items() if key != "intervals"}
