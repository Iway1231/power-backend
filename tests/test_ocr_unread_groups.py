"""Groups that could not be read must not look like groups without outages."""

import cv2
import numpy as np
import pytest

from app import ocr
from app.config import GROUP_ORDER

IMAGE = "tests/images/2025-12-25.jpg"
WITHOUT_OUTAGES = ["3.2", "4.1", "4.2"]
GREY = (232, 232, 232)
BLUE = (247, 234, 205)


def tile_texts(**changes):
    texts = {group: "електроенергії немає\nз 08:00 по 12:00\n" for group in GROUP_ORDER}
    texts.update({group: "електроенергія є\n" for group in WITHOUT_OUTAGES})
    texts.update({name.replace("_", ".").lstrip("g"): text for name, text in changes.items()})
    return [texts[group] for group in GROUP_ORDER]


def read_with(monkeypatch, texts):
    """Read the real image with given texts; a second pass finds nothing new."""
    monkeypatch.setattr(
        ocr, "ocr_tiles", lambda tiles, scale=2: texts if scale == 2 else [""] * len(tiles)
    )
    monkeypatch.setattr(ocr, "extract_date_strict", lambda img, _published: "2025-12-25")
    monkeypatch.setattr(ocr, "detect_no_outages", lambda img: None)
    return ocr.extract_schedule_from_image(IMAGE)["groups"]


def test_real_image_separates_empty_groups_from_groups_with_outages(december_schedule):
    groups = december_schedule["groups"]

    assert list(groups) == GROUP_ORDER
    assert [group for group, hours in groups.items() if not hours] == WITHOUT_OUTAGES


def test_covered_card_of_a_real_image_is_left_out(tmp_path):
    img = cv2.imread(IMAGE)
    img[215:275, 430:640] = GREY  # The text of group 1.2.
    path = str(tmp_path / "covered.png")
    cv2.imwrite(path, img)

    groups = ocr.extract_schedule_from_image(path)["groups"]

    assert [group for group in GROUP_ORDER if group not in groups] == ["1.2"]


@pytest.mark.parametrize("text", ["", "ee\n", "електроенергії немає\n", "з 12200 по 16:00\n"])
def test_unread_group_is_left_out(monkeypatch, text):
    groups = read_with(monkeypatch, tile_texts(g1_2=text))

    assert "1.2" not in groups
    assert groups["3.2"] == []


def test_light_blue_card_is_enough_when_its_text_is_garbled(monkeypatch):
    assert read_with(monkeypatch, tile_texts(g3_2="ел ктр\n"))["3.2"] == []


def test_light_blue_card_with_an_unreadable_outage_is_left_out(monkeypatch):
    assert "3.2" not in read_with(monkeypatch, tile_texts(g3_2="електроенергії немає\n"))


def test_color_alone_does_not_make_a_schedule(monkeypatch):
    assert read_with(monkeypatch, [""] * 12) == {}


def test_unread_tile_is_read_again(monkeypatch):
    calls = []

    def ocr_tiles(tiles, scale):
        calls.append((len(tiles), scale))
        return ["з 08:00 по 12:00\n"] * len(tiles)

    monkeypatch.setattr(ocr, "ocr_tiles", ocr_tiles)
    tiles = [np.full((8, 8, 3), GREY, dtype=np.uint8)] * 12

    result = ocr.reread_doubtful_tiles(tiles, tile_texts(g1_2=""))

    assert ocr.extract_intervals(result[1]) == ["08:00-12:00"]
    assert calls == [(1, 3)]


def test_mostly_unread_image_is_not_read_again(monkeypatch):
    monkeypatch.setattr(ocr, "ocr_tiles", lambda *args: pytest.fail("unexpected second pass"))
    tiles = [np.full((8, 8, 3), GREY, dtype=np.uint8)] * 12
    texts = ["з 08:00 по 12:00"] + [""] * 11

    assert ocr.reread_doubtful_tiles(tiles, texts) == texts


@pytest.mark.parametrize(("color", "expected"), [(BLUE, True), (GREY, False)])
def test_card_color(color, expected):
    assert ocr.shows_power_on(np.full((8, 8, 3), color, dtype=np.uint8), "") is expected
