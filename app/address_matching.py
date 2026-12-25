"""Normalize outage address lists and match them to a saved user address."""

import re
from typing import Optional

from app.group_directory import list_naftogaz_addresses

BUILDING_RE = re.compile(r"\b(\d+[а-яіїєa-zА-ЯІЇЄA-Z]?(?:[-/]\d+[а-яa-zА-ЯA-Z]?)?)\b")

# Posts put every address on its own line, after an emoji or before a semicolon.
# Where a street name ends when the sentence goes on without a comma.
_NAME_END = r"\s(?:смт|с-ще|с\.|сел\w+|житл\w+|житвов\w+|мікрорайон\w*|м\.|буде|просимо)(?=\W|$)"
_LINE_BREAK = re.compile(r"[\n;•⚡📍🏢🏠]\ufe0f?")
_STREET_MARK = r"(?:вул(?:иц[яіюе])?|пров(?:ул\w+)?)\b\.?"
# The number in "50-річчя УПА" belongs to the name. An initial may end with a dot.
_STREET = re.compile(
    rf"{_STREET_MARK}\s*((?:\d+-\w+\s+)?[^\d,:;()\n]+?)\s*(?:\([^)]*\)\s*)?"
    rf"(?=[,:()]|(?<=\s)\d|$|\s(?:та|і|й)\s+{_STREET_MARK}|(?<=\w{{3}})\.(?:\s|$)|{_NAME_END})",
    re.IGNORECASE,
)
_BUILDING_LIST = re.compile(
    r"[\s,:]*(?:буд(?:инк\w+)?\.?\s*)?((?:\d+\s?[А-ЯІЇЄA-Z](?!\w)|\d[\w/-]*|(?<=[,\s])[а-яіїє](?![\w/]))"
    r"(?:\s*(?:,|та|і|й)\s*(?:\d+\s?[А-ЯІЇЄA-Z](?!\w)|\d[\w/-]*|[а-яіїє](?![\w/])))*)",
    re.IGNORECASE,
)
# "Училище (Т. Шевченка 20)": an address without the word "street".
_ADDRESS_IN_BRACKETS = re.compile(r"\(((?:[А-ЯІЇЄҐ]\.\s*)?[А-ЯІЇЄҐ][\w'’-]{3,})\s+(\d+[А-Яа-я]?)\)")
# Kiosks or a building site on a street do not mean the whole street.
_FACILITY = re.compile(r"павільйон|гараж|магазин|майданчик|кіоск|підстанці", re.IGNORECASE)
_SETTLEMENT = re.compile(
    r"(?<!\w)(?:смт|с-ще|селищ\w|сел[оі]|хут\w+|с|х)(?:\.\s*|\s+)([А-ЯІЇЄҐ][\w'’-]+)"
)


def normalize_name(value: Optional[str]) -> str:
    if not value:
        return ""
    normalized = value.casefold().replace("’", "'").replace("`", "'")
    normalized = re.sub(r"\b(вулиця|вул)\.?\b", "", normalized)
    normalized = re.sub(r"[^\wА-Яа-яІіЇїЄєҐґ']+", " ", normalized)
    return " ".join(normalized.split())


def normalize_building(value: Optional[str]) -> str:
    if not value:
        return ""
    normalized = re.sub(r"\s+", "", value).replace("А", "A").replace("а", "A").upper()
    return re.sub(r"(?<=\d)-(?=[A-Z])", "", normalized)


def _building_values(value: str) -> list[str]:
    """Read "3а, б, 5" as 3А, 3Б and 5."""
    values = []
    number = ""
    for item in re.split(r"\s*(?:,|\bта\b|\bі\b|\bй\b)\s*", value):
        item = item.strip()
        if re.fullmatch(r"[а-яіїє]", item, re.IGNORECASE):
            if number:
                values.append(normalize_building(number + item))
            continue
        item = re.sub(r"(?<=\d)[\s-]+(?=[А-ЯІЇЄ]\b)", "", item)
        match = BUILDING_RE.search(item)
        if match:
            number = re.match(r"\d+", match.group(1)).group()
            values.append(normalize_building(match.group(1)))
    return values


def _add_target(
    targets: list[dict], street: str, buildings: list[str], locality: Optional[str]
) -> None:
    street = normalize_name(street)
    if not street:
        return
    values = sorted({item for item in buildings if item})
    for target in targets:
        if target["street"] == street and target.get("locality") == locality:
            # A street named without buildings is affected as a whole.
            if target["buildings"]:
                target["buildings"] = sorted({*target["buildings"], *values}) if values else []
            return
    target = {"street": street, "buildings": values}
    if locality:
        target["locality"] = locality
    targets.append(target)


def extract_address_targets(text: str, city: Optional[str] = None) -> list[dict]:
    """Extract street/building targets from Telegram outage text.

    The parser intentionally keeps unknown facilities out of address matching.
    A street without buildings means the whole street is affected. ``locality``
    is the settlement that the text names for the street. It is not called
    "city" because app 1.0.4 would then match everyone in that settlement.
    """
    if not text:
        return []

    targets: list[dict] = []
    heading_locality: Optional[str] = None
    # A street in a heading: its buildings are on the next lines.
    open_street: Optional[tuple[str, Optional[str]]] = None
    open_buildings: list[str] = []

    for line in _LINE_BREAK.split(text):
        line = line.strip(" \t\ufe0f")
        if not line:
            continue
        if open_street:
            numbers = _BUILDING_LIST.fullmatch(line.strip(" .;:"))
            if numbers:
                open_buildings.extend(_building_values(numbers.group(1)))
                continue
            # A heading without a list means the whole street.
            _add_target(targets, open_street[0], open_buildings, open_street[1])
            open_street, open_buildings = None, []

        streets = list(_STREET.finditer(line))
        settlement = _SETTLEMENT.search(line)
        if settlement and streets and "," in line[streets[0].end() : settlement.start()]:
            # "вул. Шевченка 23, с. Солуги": the next item, not the street's village.
            settlement = None
        locality = normalize_name(settlement.group(1)) if settlement else heading_locality
        if settlement and "адрес" in line.lower():
            # "у смт Шкло за такими адресами:" is about the lines below too.
            heading_locality = locality
        for index, match in enumerate(streets):
            numbers = _BUILDING_LIST.match(line, match.end())
            if numbers:
                buildings = _building_values(numbers.group(1))
                _add_target(targets, match.group(1), buildings, locality)
                continue
            if _FACILITY.search(line[: match.start()]):
                continue
            is_last = index == len(streets) - 1
            if is_last and line.rstrip().endswith(":"):
                open_street = (match.group(1), locality)
            else:
                _add_target(targets, match.group(1), [], locality)
        for match in _ADDRESS_IN_BRACKETS.finditer(line):
            _add_target(targets, match.group(1), _building_values(match.group(2)), locality)

    if open_street:
        _add_target(targets, open_street[0], open_buildings, open_street[1])
    normalized_city = normalize_name(city)
    if normalized_city:
        targets = [{**target, "city": normalized_city} for target in targets]
    return targets


def extract_entity_targets(text: str) -> list[dict]:
    """Extract settlements and residential areas named in an outage post."""
    if not text:
        return []

    normalized_text = normalize_name(text)
    normalized_text = re.sub(r"\bж\s+м\s+", "", normalized_text)

    addresses = list(list_naftogaz_addresses())
    candidates: list[tuple[int, int, int]] = []
    for index, address in enumerate(addresses):
        if address.get("type") not in {"settlement", "residential_area"}:
            continue

        name = normalize_name(address.get("name") or "")
        name = re.sub(r"^(?:житловий масив|ж\s+м)\s+", "", name).strip()
        if not name:
            continue

        pattern = r"(?<!\w)" + re.escape(name) + r"(?!\w)"
        candidates.extend(
            (match.start(), match.end(), index) for match in re.finditer(pattern, normalized_text)
        )

    # Prefer the longest match when names overlap, e.g. "Дачі 2" over "Дачі".
    selected: list[tuple[int, int, int]] = []
    for candidate in sorted(candidates, key=lambda item: (-(item[1] - item[0]), item[0])):
        if any(candidate[0] < end and start < candidate[1] for start, end, _ in selected):
            continue
        selected.append(candidate)

    selected_indexes = {index for _, _, index in selected}
    return [
        {"type": address["type"], "name": address.get("name") or "", "group": address["group"]}
        for index, address in enumerate(addresses)
        if index in selected_indexes
    ]


def find_group_places(text: str, group: str) -> list[dict]:
    """Find the places of a group that are quoted in the text, like «Дачі».

    Returns nothing if any quoted name is unknown: missing an affected place is
    worse than warning the whole group.
    """
    places = []
    for quoted in re.findall(r"«([^»]+)»", text):
        name = normalize_name(quoted)
        found = [
            address
            for address in list_naftogaz_addresses(group)
            if name in map(normalize_name, re.findall(r"«([^»]+)»", address.get("name") or ""))
        ]
        if not found:
            return []
        places.extend(
            {"type": address["type"], "name": address["name"], "group": group} for address in found
        )
    return places


def same_street(first: Optional[str], second: Optional[str]) -> bool:
    """Compare names that may be written with an initial, in full, or with the surname alone."""
    left, right = normalize_name(first).split(), normalize_name(second).split()
    if not left or not right or left[-1] != right[-1]:
        return False
    return len(left) == 1 or len(right) == 1 or left[0][0] == right[0][0]


def address_matches(
    target: dict,
    city: Optional[str],
    street: Optional[str],
    building: Optional[str],
) -> bool:
    """Return true when a parsed target covers a user's selected address."""
    if target.get("city") and normalize_name(target["city"]) != normalize_name(city):
        return False
    if city and target.get("locality") and target["locality"] != normalize_name(city):
        return False
    if not same_street(target.get("street"), street):
        return False
    buildings = {normalize_building(value) for value in target.get("buildings", [])}
    return not buildings or normalize_building(building) in buildings
