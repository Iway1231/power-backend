import json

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
