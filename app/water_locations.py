"""Convert places from water notices to the names used in the Android app.

The app shows a notice when the user's saved address contains one of its
locations, for example "Новояворівськ, 50-річчя УПА, буд. 5" contains
"50-річчя УПА, буд. 5". Notices write the same address as "вул. 50-ліття УПА, 5".
"""

import re
from difflib import get_close_matches
from typing import Optional

from app.group_directory import NAFTOGAZ_ADDRESSES, SETTLEMENT_GROUPS

BUILDING_RE = re.compile(r"(?:буд\.?\s*)?(\d+(?:[/-]\d+)?\s?[А-Яа-яІі]?)(?!\w)", re.IGNORECASE)
_SETTLEMENT_PREFIX = r"(?:с-ще|смт|село|с|м)\b\.?\s*"

_SETTLEMENTS = {re.sub(rf"^{_SETTLEMENT_PREFIX}", "", name) for name in SETTLEMENT_GROUPS}
_STREETS = {
    address["name"]
    for address in NAFTOGAZ_ADDRESSES
    if address["type"] == "street" and not address.get("settlement")
}


_SETTLEMENTS_BY_KEY = {name.casefold(): name for name in _SETTLEMENTS}


def _capitalize(name: str) -> str:
    """Recognized text is lowercase; leave normally written names alone."""
    return name.title() if name.islower() else name


def _street_key(name: str) -> str:
    """Drop initials and spelling variants: "А. Шептицького" -> "шептицького"."""
    name = re.sub(r"(\d+)-?(?:ліття|річчя)", r"\1-річчя", name.casefold())
    words = [word for word in re.findall(r"[\w'’-]+", name) if len(word) > 1]
    return " ".join(words)


_STREETS_BY_KEY = {_street_key(name): name for name in _STREETS}


def app_street(name: str) -> str:
    key = _street_key(name)
    if key in _STREETS_BY_KEY:
        return _STREETS_BY_KEY[key]
    # "вул. Стрільців" is short for "Січових Стрільців".
    partial = [known for known in _STREETS_BY_KEY if key and known.split()[-1] == key]
    if len(partial) == 1:
        return _STREETS_BY_KEY[partial[0]]
    close = get_close_matches(key, _STREETS_BY_KEY, n=1, cutoff=0.85)
    return _STREETS_BY_KEY[close[0]] if close else _capitalize(name.strip(" .:-"))


def app_settlement(name: str) -> str:
    # Allow for grammatical cases and misread letters.
    close = get_close_matches(name.casefold(), _SETTLEMENTS_BY_KEY, n=1, cutoff=0.75)
    return _SETTLEMENTS_BY_KEY[close[0]] if close else _capitalize(name)


def _leading_settlement(item: str) -> Optional[tuple[str, str]]:
    """Return the settlement at the start of the text and what follows it."""
    match = re.match(rf"^{_SETTLEMENT_PREFIX}([^\W\d_][\w'’-]+)", item, re.IGNORECASE)
    if match:
        return app_settlement(match.group(1)), item[match.end() :]
    match = re.match(r"^[^\W\d_][\w'’-]+", item)
    if not match:
        return None
    close = get_close_matches(match.group(0).casefold(), _SETTLEMENTS_BY_KEY, n=1, cutoff=0.8)
    return (_SETTLEMENTS_BY_KEY[close[0]], item[match.end() :]) if close else None


def _building(value: str) -> Optional[str]:
    match = BUILDING_RE.match(value.strip())
    return re.sub(r"\s", "", match.group(1)).upper() if match else None


def app_locations(items: list[str]) -> list[str]:
    """Join building numbers with their street and use the app's names.

    `items` is a comma-separated list such as ["вул. Львівська", "3", "5"].
    """
    result: list[str] = []
    street: Optional[str] = None
    street_has_buildings = False

    def close_street() -> None:
        if street and not street_has_buildings:
            result.append(street)

    for item in items:
        item = item.strip()
        if not item:
            continue
        street_match = re.search(r"\bвул(?:иц[іяю])?\b\.?\s*(.+)", item, re.IGNORECASE)
        building = _building(item)
        if street_match:
            close_street()
            name = street_match.group(1)
            number = re.search(r"(?<=\D)\s(?:буд\.?\s*)?(\d+[А-Яа-я]?)$", name)
            street = app_street(name[: number.start()] if number else name)
            street_has_buildings = bool(number)
            if number:
                result.append(f"{street}, буд. {number.group(1).upper()}")
        elif building and street:
            result.append(f"{street}, буд. {building}")
            street_has_buildings = True
        else:
            close_street()
            street = None
            settlement = _leading_settlement(item)
            if settlement is None:
                result.append(item)
                continue
            name, rest = settlement
            result.append(name)
            if re.search(r"\w", rest):
                break  # The list is over and an ordinary sentence follows.
    close_street()
    return list(dict.fromkeys(result))
