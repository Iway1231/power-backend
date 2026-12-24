"""Read water outage notices that are published as pictures."""

import re
from typing import List

import cv2
import numpy as np

from app.ocr import ocr_tiles

# Address plates are white text on dark blue. Tesseract often skips them on the
# full page, so they are cut out, inverted, and read separately.
_PLATE_HSV_LOW = (100, 120, 40)
_PLATE_HSV_HIGH = (125, 255, 150)
_PLATE_MIN_HEIGHT = 18


def read_water_notice(image_path: str) -> dict:
    """Return the notice text and the text of its address plates."""
    image = cv2.imread(image_path)
    if image is None:
        raise ValueError("Water notice image could not be decoded")

    page = image.copy()
    tiles = []
    for x, y, width, height in find_address_plates(image):
        # Skip the map pin on the left and the rounded edges.
        left, right = x + int(height * 0.85), x + width - int(height * 0.15)
        plate = 255 - image[y + 3 : y + height - 3, left:right]
        tiles.append(
            cv2.copyMakeBorder(plate, 10, 10, 12, 12, cv2.BORDER_CONSTANT, value=(235, 235, 235))
        )
        page[y : y + height, x : x + width] = 255

    texts = ocr_tiles([page, *tiles], lang="ukr")
    addresses = [re.sub(r"\s+", " ", text).strip() for text in texts[1:]]
    return {"text": texts[0].strip(), "addresses": [item for item in addresses if item]}


def find_address_plates(image: np.ndarray) -> List[tuple[int, int, int, int]]:
    """Return x, y, width and height of address plates in reading order."""
    image_height = image.shape[0]
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, _PLATE_HSV_LOW, _PLATE_HSV_HIGH)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    solid = cv2.drawContours(np.zeros_like(mask), contours, -1, 255, cv2.FILLED)
    # Cut off thin dark details of the background that touch a plate.
    solid = cv2.morphologyEx(solid, cv2.MORPH_OPEN, np.ones((_PLATE_MIN_HEIGHT, 60), np.uint8))

    plates = []
    contours, _ = cv2.findContours(solid, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for contour in contours:
        x, y, width, height = cv2.boundingRect(contour)
        if _PLATE_MIN_HEIGHT <= height <= image_height * 0.09 and width >= 3 * height:
            plates.append((x, y, width, height))
    return sorted(plates, key=lambda plate: (plate[1] // 10, plate[0]))
