"""Apply Telegram text updates to a schedule that was read from an image.

The channel publishes one schedule image per day and then short text posts:
"all limits are cancelled", "limits apply again", "groups 4.1 and 4.2 are off".
``parse_schedule_update`` turns such a post into operations and
``apply_schedule_updates`` replays them, oldest first, over the image schedule.
Everything here is plain text processing, so it is cheap on a weak CPU.
"""

import re
from datetime import date, datetime, timedelta
from typing import Dict, Iterable, List, Optional, Set, Tuple

from app.config import GROUP_ORDER
from app.parser import extract_date

Interval = Tuple[int, int]
Schedule = Dict[str, List[Interval]]

# The channel writes the end of the day as 23:59.
DAY_END = 23 * 60 + 59
# A post may come shortly before the slot it talks about.
SLOT_LOOKAHEAD_MINUTES = 60
# Used only when the image has no slot that shows when a named group returns.
DEFAULT_SLOT_MINUTES = 4 * 60
GROUPS_PER_QUEUE = 2

CANCEL_ALL = "cancel_all"
RESTORE = "restore"
GROUPS_OFF = "groups_off"
GROUPS_ON = "groups_on"
EXTEND = "extend"

_TOPIC = re.compile(r"гпв|граф[іи]к|обмежен|стабілізаційн")
_HEADER_TIME = re.compile(r"станом на\s+\d{1,2}[:.]\d{2}")
_DATE = re.compile(r"\b\d{1,2}\.\d{1,2}\.(?:20)?\d{2}(?!\d)")
_GROUP = re.compile(r"(?<![\d:])([1-6])[.,]([12])(?!\d)")
_CLAUSE_END = re.compile(r"[;!\n⚡🔴🟢🔌❗✅•]|\.(?!\d)")
_FROM = re.compile(r"\b(?:з|із|від|о|об)\s+(\d{1,2}):(\d{2})")
_TO = re.compile(r"\b(?:до|по)\s+(\d{1,2}):(\d{2})")
_RANGE = re.compile(r"(?<![\d:])(\d{1,2}:\d{2})\s*[-–—]\s*(\d{1,2}:\d{2})(?![\d:])")
_SIZE = re.compile(r"(\d+(?:[.,]\d)?)\s*черг")
_ONE_QUEUE = re.compile(r"\b(?:одна|одну|однієї|одної)\s+черг")
_CANCEL = re.compile(
    r"відмін|скасован|без\s+(?:\w+\s+)?(?:обмежен|відключен)|не\s+застосовуватим|не\s+діятим"
)
_ALL = re.compile(r"\b(?:всі|всіх|усі|усіх)\b")
_ON = re.compile(r"\b(?:включ|вмика|увімк|вмикн)")
_OFF = re.compile(r"відключ|вимика|вимкн|знеструм|відсутн")
_START = re.compile(
    r"вводят|введен|задіян|застосован|застосовуват|\bді(?:ють|ятимуть)\b|тривають|відновлено дію"
)
_EXTEND = re.compile(r"продовжен")


def _minutes(match: Optional[re.Match]) -> Optional[int]:
    if match is None:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour == 24 and minute == 0:
        return DAY_END
    if hour > 23 or minute > 59:
        return None
    return hour * 60 + minute


def _queue_size(clause: str) -> Optional[float]:
    match = _SIZE.search(clause)
    if match:
        return float(match.group(1).replace(",", "."))
    return 1.0 if _ONE_QUEUE.search(clause) else None


def is_schedule_related(text: str) -> bool:
    return bool(_TOPIC.search(text.lower()))


def parse_schedule_update(text: str, published_at: datetime) -> Optional[dict]:
    """Return the day and operations of an update post, or None.

    ``published_at`` must be in the channel's local time zone.
    """
    if not text or not is_schedule_related(text):
        return None

    lowered = text.lower()
    published_day = published_at.date()
    explicit_date = extract_date(lowered)
    if explicit_date:
        try:
            day = date.fromisoformat(explicit_date)
        except ValueError:
            return None
        if not 0 <= (day - published_day).days <= 1:
            return None
    else:
        day = published_day + timedelta(days=1 if "завтра" in lowered else 0)
    # An update about tomorrow applies from midnight, not from the current time.
    now = published_at.hour * 60 + published_at.minute if day == published_day else 0

    body = _DATE.sub(" ", _HEADER_TIME.sub(" ", lowered))
    operations = _parse_operations(body, now)
    return {"date": day.isoformat(), "operations": operations} if operations else None


def _parse_operations(body: str, now: int) -> List[dict]:
    operations: List[dict] = []
    # "Limits of 1,5 queues from 16:30" is often followed by a separate
    # sentence that names the groups, so its size and time carry over.
    pending: Optional[dict] = None
    pending_used = False
    last_named: Optional[dict] = None
    # "Без електроенергії (відключені) будуть:" says what the next lines mean.
    off_heading = False

    for clause in _CLAUSE_END.split(_RANGE.sub(r"з \1 до \2", body)):
        groups = [f"{a}.{b}" for a, b in _GROUP.findall(clause)]
        clause = _GROUP.sub(" ", clause)
        start, end = _minutes(_FROM.search(clause)), _minutes(_TO.search(clause))
        if end == 0:
            end = DAY_END
        size = _queue_size(clause)
        cancel = bool(_CANCEL.search(clause))
        on, off = bool(_ON.search(clause)), bool(_OFF.search(clause))
        begins = bool(_START.search(clause))

        if cancel and (_ALL.search(clause) or not groups):
            if size is None or _ALL.search(clause):
                operations.append(_operation(CANCEL_ALL, start, end, now))
                pending = None
            else:
                pending, pending_used = {"start": start, "end": end, "cancel": True}, False
            last_named = None
            continue

        if not groups:
            if clause.strip():
                off_heading = off and not on and clause.rstrip().endswith(":")
            if begins and size is not None:
                pending = {"start": start, "end": end, "size": size, "cancel": False}
                pending_used = False
            elif begins:
                operations.append(_operation(RESTORE, start, end, now))
            continue

        has_verb = cancel or on or off or begins or bool(_EXTEND.search(clause))
        if not has_verb and off_heading and start is not None and end is not None:
            has_verb = off = True
        if not has_verb:
            # "включаємо 4.1; 4.2": the list goes on after a separator.
            if last_named is not None:
                last_named["groups"].extend(g for g in groups if g not in last_named["groups"])
            continue

        inherited = pending or {}
        if start is None and end is None:
            start, end = inherited.get("start"), inherited.get("end")
        if _EXTEND.search(clause):
            if end is None:
                continue
            kind = EXTEND
        else:
            kind = GROUPS_ON if cancel or (on and not off) else GROUPS_OFF
        operation = _operation(kind, start, end, now)
        operation["groups"] = list(dict.fromkeys(groups))
        if kind == GROUPS_OFF:
            operation["size"] = size if size is not None else inherited.get("size")
        operations.append(operation)
        last_named = operation
        pending_used = True

    if pending and not pending_used and not pending["cancel"]:
        # Limits start, but nobody says for whom: the image is the best answer.
        operations.append(_operation(RESTORE, pending["start"], pending["end"], now))
    return operations


def _operation(kind: str, start: Optional[int], end: Optional[int], now: int) -> dict:
    return {
        "kind": kind,
        "start": now if start is None else start,
        "explicit_start": start is not None,
        "end": end,
    }


def is_full_cancellation(update: dict) -> bool:
    """Whether nothing is switched off from this update until the end of the day."""
    last = update["operations"][-1]
    return last["kind"] == CANCEL_ALL and last["end"] is None


# ---------------------------------------------------------------- intervals


def _merge(intervals: List[Interval]) -> List[Interval]:
    merged: List[Interval] = []
    for start, end in sorted(item for item in intervals if item[0] < item[1]):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _remove(intervals: List[Interval], start: int, end: int) -> List[Interval]:
    kept = []
    for left, right in intervals:
        kept.append((left, min(right, start)))
        kept.append((max(left, end), right))
    return _merge(kept)


def _keep(intervals: List[Interval], start: int, end: int) -> List[Interval]:
    return _merge([(max(left, start), min(right, end)) for left, right in intervals])


def _parse_interval(value: str) -> Optional[Interval]:
    match = re.fullmatch(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})", value)
    if not match:
        return None
    h1, m1, h2, m2 = map(int, match.groups())
    return h1 * 60 + m1, min(h2 * 60 + m2, DAY_END)


def _format(interval: Interval) -> str:
    start, end = interval
    return f"{start // 60:02d}:{start % 60:02d}-{end // 60:02d}:{end % 60:02d}"


def _slot_at(intervals: List[Interval], moment: int) -> Optional[Interval]:
    """The slot in progress, or the one that is about to start."""
    for start, end in intervals:
        if start - SLOT_LOOKAHEAD_MINUTES <= moment < end:
            return start, end
    return None


# ---------------------------------------------------------------- replay


def still_unclear(unclear: Iterable[str], updates: List[dict], now: int = 0) -> Set[str]:
    """Return which groups with unread hours stay unclear at ``now`` after the updates.

    A post that names a group is the best source about it. A full cancellation
    makes every group clear for as long as it lasts.
    """
    unread: Schedule = {group: [] for group in GROUP_ORDER}
    unread.update({group: [(0, DAY_END)] for group in unclear})
    unknown: Schedule = {group: list(intervals) for group, intervals in unread.items()}
    for update in updates:
        for operation in update["operations"]:
            if operation["kind"] in (CANCEL_ALL, RESTORE):
                _apply(operation, unread, unknown)
            else:
                for group in operation["groups"]:
                    unknown[group] = []

    moment = min(now, DAY_END - 1)
    return {
        group
        for group, intervals in unknown.items()
        if any(start <= moment < end for start, end in intervals)
    }


def apply_schedule_updates(
    groups: Dict[str, List[str]], updates: List[dict], now: int = 0
) -> Dict[str, List[str]]:
    """Return outage hours per group after replaying updates, oldest first.

    A group missing from ``groups`` could not be read from the image. It stays
    missing in the result unless the updates tell its state at ``now``, given in
    minutes since midnight.
    """
    planned: Schedule = {}
    for group in GROUP_ORDER:
        parsed = [_parse_interval(value) for value in groups.get(group, [])]
        planned[group] = _merge([item for item in parsed if item is not None])

    current: Schedule = {group: list(intervals) for group, intervals in planned.items()}
    for update in updates:
        for operation in update["operations"]:
            _apply(operation, planned, current)

    unknown = still_unclear((group for group in GROUP_ORDER if group not in groups), updates, now)
    return {
        group: [_format(item) for item in current[group]]
        for group in GROUP_ORDER
        if group not in unknown
    }


def _restore(planned: Schedule, current: Schedule, start: int, end: int = DAY_END) -> None:
    for group in GROUP_ORDER:
        current[group] = _merge(
            _remove(current[group], start, end) + _keep(planned[group], start, end)
        )


def _apply(operation: dict, planned: Schedule, current: Schedule) -> None:
    kind, start, end = operation["kind"], operation["start"], operation["end"]
    if end is not None and end <= start and kind != EXTEND:
        return

    if kind == CANCEL_ALL:
        for group in GROUP_ORDER:
            current[group] = _remove(current[group], start, DAY_END if end is None else end)
        if end is not None:
            _restore(planned, current, end)
    elif kind == RESTORE:
        _restore(planned, current, start, DAY_END if end is None else end)
    elif kind == GROUPS_ON:
        for group in operation["groups"]:
            slot = _slot_at(current[group], start)
            until = end if end is not None else slot[1] if slot else None
            if until is not None:
                current[group] = _remove(current[group], start, until)
    elif kind == EXTEND:
        for group in operation["groups"]:
            finished = [item for item in planned[group] + current[group] if item[0] < end]
            since = max((item[1] for item in finished), default=start)
            current[group] = _merge(current[group] + [(since, end)])
    elif kind == GROUPS_OFF:
        _switch_groups_off(operation, planned, current)


def _switch_groups_off(operation: dict, planned: Schedule, current: Schedule) -> None:
    named = {group: _named_slot(group, operation, planned) for group in operation["groups"]}
    window_start = min(slot[0] for slot in named.values())
    window_end = max(slot[1] for slot in named.values())
    size = operation.get("size")
    # "1,5 queues" is three groups. If the post names all of them, every other
    # group has power; if it names fewer, the rest were named earlier.
    names_everyone = size is not None and len(named) >= size * GROUPS_PER_QUEUE

    for group in GROUP_ORDER:
        if group in named:
            current[group] = _merge(
                _remove(current[group], window_start, window_end) + [named[group]]
            )
        elif names_everyone:
            current[group] = _remove(current[group], window_start, window_end)

    if operation["end"] is None:
        # Without a newer post the image is valid again after the named slot.
        for group in GROUP_ORDER:
            current[group] = _merge(current[group] + _keep(planned[group], window_end, DAY_END))


def _named_slot(group: str, operation: dict, planned: Schedule) -> Interval:
    start, end = operation["start"], operation["end"]
    if end is not None:
        return start, end
    slot = _slot_at(planned[group], start)
    if slot is not None:
        return (start if operation["explicit_start"] else max(start, slot[0])), slot[1]
    # The group is off outside its own slot: it returns when the current slot
    # of the other groups ends.
    ends = [item[1] for items in planned.values() for item in items if item[0] <= start < item[1]]
    return start, min(ends) if ends else min(start + DEFAULT_SLOT_MINUTES, DAY_END)
