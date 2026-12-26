import re
from typing import List, Optional

GROUP_CONSUMERS = {
    "1.1": "Промзона «Техкомплекс» колишньої «СІРКИ».",
    "1.2": (
        "Промзона «Дирекція» колишньої «СІРКИ», Житловий масив «Дачі», "
        "Житловий масив «Дачі 2», Житловий масив «Гірник», ж/м «Нафтуся», "
        "вул. Курортна, с. Шкло, КТП «Киця» с. Шкло, с. Батоги, с. Ліс, с. Окілки."
    ),
    "2.1": (
        "вул. Січових Стрільців, 1, 2, 4, 6, вул. 50-річчя УПА, 1, 3, 5; "
        "вул. А. Шептицького, 1; вул. С. Бандери, 2, 4, 6, 8."
    ),
    "2.2": (
        "вул. С. Бандери, 10, 12, 14, 16, 18, 20, 24, 26, 28, 30, 32, 34, 21А; "
        "вул. Січових Стрільців, 5, 9, 9А, 11, 13, 15, 20; "
        "вул. Львівська, 13, 15, 17, 19, 21, 23; вул. І. Франка 1, 4, 6, 9."
    ),
    "3.1": (
        "Житловий масив К-4, вул. Джерельна, вул. Золота, вул. Каштанова, "
        "вул. Лісова, с. Стадники; вул. Приозерна, 3а, б, в, г, д, е, 5, 7; "
        "вул. Т. Шевченка, 1, 3, 5, 7, 7Б, 5А, 13, 15, 17, 21, "
        "вул. Ю. Липи 1, 1А, 3, 5, 7, 9."
    ),
    "3.2": (
        "вул. М. Вербицького, 10а, 12, 12А, 16, 18, 20, 22, 24, "
        "вул. Гориня, 2, 4; «Йоха Україна», «Профільпласт»."
    ),
    "4.1": (
        "вул. Р. Шухевича, 12, 11, 6А, 8; вул. М. Вербицького, 3, 9, 9А, 11, 11А, 13, 15, 17, 19; "
        "вул. Ю. Липи, 2, 4, 8-12, 14; вул. Т. Шевченка, 4, 6, 8а, б, в, г, 10, 12, 14, 16."
    ),
    "4.2": "вул. Т. Шевченка 24, 26, 23, 25, 27, с. Старичі вул. Шептицького (Доси).",
    "5.1": (
        "вул. С. Бандери, 1, 3, 5, 7, 9, 11, 13, 15, 17, 19; "
        "вул. Р. Шухевича, 1, 4, 6; вул. М. Вербицького, 1, 1А; "
        "вул. І. Мазепи, 1, 3, 5, 7, 9, 9А; вул. Т. Шевченка, 2."
    ),
    "5.2": "вул. Привокзальна (Промзона м. Новояворівська).",
    "6.1": (
        "вул. Львівська, 1, 3, 5, 7, 9, 11; Житловий масив К1, вул. Героїв Майдану, "
        "вул. Європейська, вул. Лісова, вул. Молодіжна, вул. Сонячна, "
        "Житловий масив «Синє очко»; вул. А. Шептицького, 3, 5, 5А, 7; "
        "вул. Січових Стрільців, 10, 12, 16/2А, 18; вул. Зелена, "
        "ж/м «Приміський садівник», «Криве озеро»."
    ),
    "6.2": "ресторан «Соната», ж/м «Польтраст», «Новояворівськводоканал» ВЗВ-2, «Тепловодосервіс ВЗВ-3».",
}


ADDRESS_KEYWORDS = {
    "1.2": [
        "вул. Курортна",
        "с. Шкло",
        "с. Батоги",
        "с. Ліс",
        "с. Окілки",
        "ж/м Нафтуся",
        "житловий масив Дачі",
        "житловий масив Гірник",
    ],
    "3.1": ["с. Стадники"],
    "4.2": ["с. Старичі"],
}


SETTLEMENT_GROUPS: dict[str, Optional[str]] = {
    "м. Новояворівськ": None,
    "смт. Шкло": "1.2",
    "с-ще Шкло": "1.2",
    "с. Шкло": "1.2",
    "с. Батоги": "1.2",
    "с. Бердихів": None,
    "с. Воля-Добростанська": None,
    "с. Воля-Старицька": None,
    "с. Добростани": None,
    "с. Кам'янобрід": None,
    "с. Кам’янобрід": None,
    "с. Качмарі": None,
    "с. Кертинів": None,
    "с. Когути": None,
    "с. Ліс": "1.2",
    "с. Молошковичі": None,
    "с. Мужиловичі": None,
    "с. Окілки": "1.2",
    "с. Підлуби": None,
    "с. Прилбичі": None,
    "с. Рулево": None,
    "с. Солиги": None,
    "с. Стадники": "3.1",
    "с. Старичі": "4.2",
    "с. Стені": None,
    "с. Терновиця": None,
    "с. Чолгині": None,
}


NAFTOGAZ_ADDRESSES = [
    {
        "group": "1.1",
        "type": "industrial_zone",
        "name": "Промзона «Техкомплекс» колишньої «СІРКИ»",
        "buildings": None,
    },
    {
        "group": "1.2",
        "type": "industrial_zone",
        "name": "Промзона «Дирекція» колишньої «СІРКИ»",
        "buildings": None,
    },
    {
        "group": "1.2",
        "type": "residential_area",
        "name": "Житловий масив «Дачі»",
        "buildings": None,
    },
    {
        "group": "1.2",
        "type": "residential_area",
        "name": "Житловий масив «Дачі 2»",
        "buildings": None,
    },
    {
        "group": "1.2",
        "type": "residential_area",
        "name": "Житловий масив «Гірник»",
        "buildings": None,
    },
    {"group": "1.2", "type": "residential_area", "name": "ж/м «Нафтуся»", "buildings": None},
    {"group": "1.2", "type": "street", "name": "Курортна", "settlement": "Шкло", "buildings": None},
    {
        "group": "1.2",
        "type": "facility",
        "name": "КТП «Киця»",
        "settlement": "Шкло",
        "buildings": None,
    },
    {"group": "1.2", "type": "settlement", "name": "Шкло", "buildings": None},
    {"group": "1.2", "type": "settlement", "name": "Батоги", "buildings": None},
    {"group": "1.2", "type": "settlement", "name": "Ліс", "buildings": None},
    {"group": "1.2", "type": "settlement", "name": "Окілки", "buildings": None},
    {
        "group": "2.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Січових Стрільців",
        "buildings": ["1", "2", "4", "6"],
    },
    {
        "group": "2.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "50-річчя УПА",
        "buildings": ["1", "3", "5"],
    },
    {
        "group": "2.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "А. Шептицького",
        "buildings": ["1"],
    },
    {
        "group": "2.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "С. Бандери",
        "buildings": ["2", "4", "6", "8"],
    },
    {
        "group": "2.2",
        "type": "street",
        "city": "Новояворівськ",
        "name": "С. Бандери",
        "buildings": [
            "10",
            "12",
            "14",
            "16",
            "18",
            "20",
            "21А",
            "24",
            "26",
            "28",
            "30",
            "32",
            "34",
        ],
    },
    {
        "group": "2.2",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Січових Стрільців",
        "buildings": ["5", "9", "9А", "11", "13", "15", "20"],
    },
    {
        "group": "2.2",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Львівська",
        "buildings": ["13", "15", "17", "19", "21", "23"],
    },
    {
        "group": "2.2",
        "type": "street",
        "city": "Новояворівськ",
        "name": "І. Франка",
        "buildings": ["1", "4", "6", "9"],
    },
    {"group": "3.1", "type": "residential_area", "name": "Житловий масив К-4", "buildings": None},
    {
        "group": "3.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Джерельна",
        "buildings": None,
    },
    {
        "group": "3.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Золота",
        "buildings": None,
    },
    {
        "group": "3.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Каштанова",
        "buildings": None,
    },
    {
        "group": "3.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Лісова",
        "area": "Житловий масив К-4",
        "buildings": None,
    },
    {"group": "3.1", "type": "settlement", "name": "Стадники", "buildings": None},
    {
        "group": "3.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Приозерна",
        "buildings": ["3А", "3Б", "3В", "3Г", "3Д", "3Е", "5", "7"],
    },
    {
        "group": "3.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Т. Шевченка",
        "buildings": ["1", "3", "5", "5А", "7", "7Б", "13", "15", "17", "21"],
    },
    {
        "group": "3.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Ю. Липи",
        "buildings": ["1", "1А", "3", "5", "7", "9"],
    },
    {
        "group": "3.2",
        "type": "street",
        "city": "Новояворівськ",
        "name": "М. Вербицького",
        "buildings": ["10А", "12", "12А", "16", "18", "20", "22", "24"],
    },
    {
        "group": "3.2",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Гориня",
        "buildings": ["2", "4"],
    },
    {"group": "3.2", "type": "facility", "name": "Йоха Україна", "buildings": None},
    {"group": "3.2", "type": "facility", "name": "Профільпласт", "buildings": None},
    {
        "group": "4.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Р. Шухевича",
        "buildings": ["6А", "8", "11", "12"],
    },
    {
        "group": "4.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "М. Вербицького",
        "buildings": ["3", "9", "9А", "11", "11А", "13", "15", "17", "19"],
    },
    {
        "group": "4.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Ю. Липи",
        # "8-12" in the operator's list; building 9 is named in group 3.1.
        "buildings": ["2", "4", "8", "10", "11", "12", "14"],
    },
    {
        "group": "4.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Т. Шевченка",
        "buildings": ["4", "6", "8А", "8Б", "8В", "8Г", "10", "12", "14", "16"],
    },
    {
        "group": "4.2",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Т. Шевченка",
        "buildings": ["23", "24", "25", "26", "27"],
    },
    {
        "group": "4.2",
        "type": "street",
        "name": "Шептицького",
        "settlement": "Старичі",
        "note": "Доси",
        "buildings": None,
    },
    {"group": "4.2", "type": "settlement", "name": "Старичі", "buildings": None},
    {
        "group": "5.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "С. Бандери",
        "buildings": ["1", "3", "5", "7", "9", "11", "13", "15", "17", "19"],
    },
    {
        "group": "5.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Р. Шухевича",
        "buildings": ["1", "4", "6"],
    },
    {
        "group": "5.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "М. Вербицького",
        "buildings": ["1", "1А"],
    },
    {
        "group": "5.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "І. Мазепи",
        "buildings": ["1", "3", "5", "7", "9", "9А"],
    },
    {
        "group": "5.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Т. Шевченка",
        "buildings": ["2"],
    },
    {
        "group": "5.2",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Привокзальна",
        "note": "Промзона м. Новояворівська",
        "buildings": None,
    },
    {
        "group": "6.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Львівська",
        "buildings": ["1", "3", "5", "7", "9", "11"],
    },
    {"group": "6.1", "type": "residential_area", "name": "Житловий масив К1", "buildings": None},
    {
        "group": "6.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Героїв Майдану",
        "buildings": None,
    },
    {
        "group": "6.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Європейська",
        "buildings": None,
    },
    {
        "group": "6.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Лісова",
        "area": "Житловий масив К1",
        "buildings": None,
    },
    {
        "group": "6.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Молодіжна",
        "buildings": None,
    },
    {
        "group": "6.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Сонячна",
        "buildings": None,
    },
    {
        "group": "6.1",
        "type": "residential_area",
        "name": "Житловий масив «Синє очко»",
        "buildings": None,
    },
    {
        "group": "6.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "А. Шептицького",
        "buildings": ["3", "5", "5А", "7"],
    },
    {
        "group": "6.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Січових Стрільців",
        "buildings": ["10", "12", "16/2А", "18"],
    },
    {
        "group": "6.1",
        "type": "street",
        "city": "Новояворівськ",
        "name": "Зелена",
        "buildings": None,
    },
    {
        "group": "6.1",
        "type": "residential_area",
        "name": "ж/м «Приміський садівник»",
        "buildings": None,
    },
    {"group": "6.1", "type": "residential_area", "name": "Криве озеро", "buildings": None},
    {"group": "6.2", "type": "facility", "name": "ресторан «Соната»", "buildings": None},
    {"group": "6.2", "type": "residential_area", "name": "ж/м «Польтраст»", "buildings": None},
    {"group": "6.2", "type": "facility", "name": "Новояворівськводоканал ВЗВ-2", "buildings": None},
    {"group": "6.2", "type": "facility", "name": "Тепловодосервіс ВЗВ-3", "buildings": None},
]


def list_naftogaz_addresses(group: Optional[str] = None) -> List[dict]:
    if not group:
        return NAFTOGAZ_ADDRESSES

    return [address for address in NAFTOGAZ_ADDRESSES if address["group"] == group]


def list_naftogaz_groups(group_order: List[str]) -> List[dict]:
    return [
        {
            "id": group,
            "name": f"Група {group}",
            "addresses": list_naftogaz_addresses(group),
        }
        for group in group_order
    ]


def infer_groups_for_address(address: str) -> List[str]:
    if not address:
        return []

    normalized_address = normalize_address(address)
    matched = []

    for group, keywords in ADDRESS_KEYWORDS.items():
        for keyword in keywords:
            if normalize_address(keyword) in normalized_address:
                matched.append(group)
                break

    return sorted(set(matched))


def infer_settlements_for_address(address: str) -> List[dict]:
    if not address:
        return []

    normalized_address = normalize_address(address)
    matched = []

    for settlement, group in SETTLEMENT_GROUPS.items():
        if normalize_address(settlement) in normalized_address:
            settlement_match = {
                "name": settlement,
            }
            if group:
                settlement_match["naftogaz"] = {"group": group}
            matched.append(settlement_match)

    return matched


def normalize_address(value: str) -> str:
    value = value.lower().replace("’", "'").replace("`", "'")
    value = value.replace("«", "").replace("»", "")
    value = re.sub(r"\s+", " ", value)
    return value.strip(" .")
