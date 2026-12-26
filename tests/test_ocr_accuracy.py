import hashlib
import json

import cv2
import numpy as np
import pytest

from app import ocr

CLEAN = "електроенергії немає\nз 04:00 по 08:00\nз 12:00 по 16:00\n"
GARBLED = "електроенергії немає\nз 04:00 по 08:00\nз 12200 по 16:00\n"
TILES = [np.zeros((8, 8, 3), dtype=np.uint8)] * 2


@pytest.mark.parametrize(
    "date", ["2026-01-18", "2026-01-19", "2026-01-20", "2026-01-21", "2026-01-23"]
)
def test_every_group_matches_the_published_schedule(date):
    with open(f"tests/expected/{date}.json", encoding="utf-8") as file:
        expected = json.load(file)

    result = ocr.extract_schedule_from_image(f"tests/images/{date}.jpg")

    assert result["date"] == date
    assert result["groups"] == expected["groups"]


@pytest.mark.parametrize("post", [195, 232, 251, 264, 417, 435, 494])
def test_channel_image_that_used_to_be_misread(post):
    """Images named after their channel posts, with hours copied from the pictures.

    417, 494: uneven margins. 251, 264: the heading touches the hours.
    232: the first reading skips a whole line. 435: the date is seen only at some scales.
    195: hours until 24:00, and group 5.1 can be read only in part.
    """
    with open(f"tests/expected/channel/{post}.json", encoding="utf-8") as file:
        expected = json.load(file)

    result = ocr.extract_schedule_from_image(f"tests/images/channel/{post}.jpg")

    assert {key: result[key] for key in expected} == expected


@pytest.mark.parametrize("post", [414, 491])
def test_every_card_is_found_despite_uneven_margins(post):
    image = cv2.imread(f"tests/images/channel/{post}.jpg")

    tiles = ocr.split_tiles(image, ocr.find_cards(image))

    # Each of these cards has its own number and one or two lines with hours.
    assert len(tiles) == 12
    expected = {414: [1, 1, 1, 1, 2, 2, 2, 2, 1, 1, 1, 1], 491: [1] * 12}[post]
    assert [ocr.count_hour_lines(tile) for tile in tiles] == expected


def test_lines_are_counted_next_to_a_dark_number_square():
    # On this design the square, the heading, and the hours are equally dark.
    tile = np.full((100, 330, 3), 220, dtype=np.uint8)
    tile[12:42, 14:44] = (90, 46, 36)
    for top in (14, 27, 40):
        tile[top : top + 9, 65:180:4] = 40

    assert ocr.count_hour_lines(tile) == 2


def test_scaled_tile_does_not_depend_on_the_cpu():
    # Tesseract can read a word differently when a single pixel changes. The
    # server's old CPU and the CPUs that run these tests have to give the same.
    tile = np.random.RandomState(0).randint(0, 256, (40, 60, 3), dtype=np.uint8)

    digest = hashlib.sha256(ocr.prepare_tile(tile, 3).tobytes()).hexdigest()

    assert digest.startswith("ac64bb4889845a68")


def test_skipped_line_makes_a_group_incomplete():
    text = "електроенергії немає\nз 08:00 по 12:00\n"

    assert ocr.has_unread_hours(text, 2)
    assert not ocr.has_unread_hours(text, 1)
    assert not ocr.has_unread_hours(text, 0)


@pytest.mark.parametrize("separator", ["о", "що", "10", "n0"])
def test_misread_word_between_two_times_is_accepted(separator):
    assert ocr.extract_intervals(f"з 06:00 {separator} 10:00") == ["06:00-10:00"]


def test_times_of_different_lines_are_not_joined():
    assert ocr.extract_intervals("з 0400 по 08:00\nз 12:00 по 16:00") == ["12:00-16:00"]


def test_image_without_some_groups_is_not_used():
    # The picture starts with group 2.1, so its rows do not match the usual ones.
    result = ocr.extract_schedule_from_image("tests/images/channel/178.jpg")

    assert result["groups"] == {}


@pytest.mark.parametrize(
    "line",
    ["з 12:00) по 16:00", "з 12200 по 16:00", "з 20:(м) по 23:59", "з 16:00 по 20:09"],
)
def test_misread_time_range_is_doubtful(line):
    assert ocr.is_doubtful_text(f"електроенергії немає\nз 04:00 по 08:00\n{line}\n")


@pytest.mark.parametrize(
    "text",
    [
        CLEAN,
        "1.1\nелектроенергії немає\nз 09:30 до 13:00\nз 20:00 по 23:59\n",
        "3.2\nелектроенергія є\n",
        "",
    ],
)
def test_clean_text_is_not_doubtful(text):
    assert not ocr.is_doubtful_text(text)


def test_outage_tile_without_any_time_is_doubtful():
    assert ocr.is_doubtful_text("електроенергії немає\n")


def fake_readings(monkeypatch, readings):
    calls = []

    def ocr_tiles(tiles, scale):
        calls.append((len(tiles), scale))
        return [readings[scale]] * len(tiles)

    monkeypatch.setattr(ocr, "ocr_tiles", ocr_tiles)
    return calls


def test_clean_tiles_are_not_read_again(monkeypatch):
    calls = fake_readings(monkeypatch, {})

    assert ocr.reread_doubtful_tiles(TILES, [CLEAN, CLEAN]) == [CLEAN, CLEAN]
    assert calls == []


def test_only_the_doubtful_tile_is_read_again(monkeypatch):
    calls = fake_readings(monkeypatch, {3: CLEAN})

    assert ocr.reread_doubtful_tiles(TILES, [CLEAN, GARBLED]) == [CLEAN, CLEAN]
    assert calls == [(1, 3)]


def test_first_reading_stays_when_no_scale_helps(monkeypatch):
    lost_interval = "електроенергії немає\nз 12:00 по 16:00\n"
    calls = fake_readings(monkeypatch, {3: GARBLED, 4: lost_interval})

    assert ocr.reread_doubtful_tiles(TILES, [CLEAN, GARBLED]) == [CLEAN, GARBLED]
    assert calls == [(1, 3), (1, 4)]


def test_unrelated_image_is_not_read_again(monkeypatch):
    calls = fake_readings(monkeypatch, {})

    ocr.reread_doubtful_tiles(TILES, ["телефон 0671234567", ""])

    assert calls == []


def reread_first_tile(monkeypatch, own, others, new_text):
    calls = fake_readings(monkeypatch, {ocr.HOURS_SCALE: new_text, 4: new_text})
    texts = ocr.reread_suspicious_hours(TILES, [own, others])
    return ocr.extract_intervals(texts[0]), calls


def test_hours_almost_like_those_of_another_group_are_read_again(monkeypatch):
    hours, calls = reread_first_tile(
        monkeypatch, "з 08:00 по 13:00", "з 08:00 по 12:00", "з 08:00 по 12:00"
    )

    assert hours == ["08:00-12:00"]
    assert calls[0] == (2, ocr.HOURS_SCALE)


def test_own_hours_stay_when_the_new_reading_has_unusual_ones(monkeypatch):
    hours, _ = reread_first_tile(
        monkeypatch, "з 08:00 по 13:00", "з 08:00 по 12:00", "з 08:00 по 18:00"
    )

    assert hours == ["08:00-13:00"]


def test_garbled_line_is_repaired_only_without_losing_hours(monkeypatch):
    garbled = "з 12200 по 16:00\nз 20:00 по 23:59"
    others = "з 12:00 по 16:00\nз 20:00 по 23:59"

    assert reread_first_tile(monkeypatch, garbled, others, others)[0] == [
        "12:00-16:00",
        "20:00-23:59",
    ]
    assert reread_first_tile(monkeypatch, garbled, others, "з 12:00 по 16:00")[0] == ["20:00-23:59"]


def test_different_hours_are_not_read_again(monkeypatch):
    calls = fake_readings(monkeypatch, {})
    around = "з 08:00 по 12:00\nз 16:00 по 20:00"
    texts = [around, "з 12:00 по 16:00", around]

    assert ocr.reread_suspicious_hours(TILES[:1] * 3, texts) == texts
    assert calls == []


def test_time_that_no_other_group_has_is_read_again(monkeypatch):
    hours, _ = reread_first_tile(
        monkeypatch,
        "з 08:00 по 12:00\nз 18:30 по 20:00",
        "з 08:00 по 12:00\nз 16:30 по 20:00",
        "з 08:00 по 12:00\nз 16:30 по 20:00",
    )

    assert hours == ["08:00-12:00", "16:30-20:00"]


def test_overlapping_hours_are_doubtful():
    text = "електроенергії немає\nз 01:00 по 18:00\nз 04:00 по 07:30\n"

    assert ocr.is_doubtful_text(text)
    assert not ocr.is_doubtful_text("з 04:00 по 08:00\nз 08:00 по 12:00\n")


def test_overlapping_hours_are_replaced_by_a_clean_reading(monkeypatch):
    fake_readings(monkeypatch, {3: CLEAN})
    overlapping = "електроенергії немає\nз 03:00 по 23:59\nз 12:00 по 16:00\n"

    assert ocr.reread_doubtful_tiles(TILES, [CLEAN, overlapping]) == [CLEAN, CLEAN]


def test_whole_tile_is_read_when_hours_alone_are_lost(monkeypatch):
    others = "з 16:30 по 20:00"
    calls = fake_readings(monkeypatch, {ocr.HOURS_SCALE: "", 4: others})

    texts = ocr.reread_suspicious_hours(TILES, ["з 18:30 по 20:00", others])

    assert ocr.extract_intervals(texts[0]) == ["16:30-20:00"]
    assert [scale for _, scale in calls] == [ocr.HOURS_SCALE, 4]
