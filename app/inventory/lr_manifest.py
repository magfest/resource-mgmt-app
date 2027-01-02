"""Read the boxes out of a saved LensRentals shipping manifest page.

The page is one flat table: a box row, then a row per piece whose left padding is
its depth. Checked against three saved pages, all UPS, December 2026. A layout that
does not match is refused whole, because a half-read box is worse than none. The
page also holds the saver's email and session token; only the Manifest leaves here.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from html.parser import HTMLParser

from app.inventory.ledger import InventoryError

NOT_A_MANIFEST = "This is not a LensRentals shipping manifest."
NO_BOXES = "No boxes on this page. Has the order shipped?"
UNKNOWN_LAYOUT = ("This page is laid out differently than expected, so its boxes could not be "
                  "read. Nothing was saved. You can add the boxes by hand.")
BAD_JSON = "That preview could not be read. Upload the page again."
BAD_TRACKING = "A tracking number is 8 to 40 letters and digits."

_ORDER = re.compile(r"Shipping Manifest for Order #\s*(\d{1,32})\b")
_BOX = re.compile(r"Box #\s*(\d{1,6})\W*(.*)")
_PADDING = re.compile(r"padding-left:\s*(\d+)px")
_TRACKING = re.compile(r"[0-9A-Z]{8,40}")
FIRST_INDENT, INDENT_STEP = 35, 30
MAX_SIZE = MAX_CARRIER = 32
MAX_NAME, MAX_NUMBER = 300, 128
MAX_BOXES, MAX_PIECES = 200, 3000


@dataclass(frozen=True)
class Piece:
    """One thing in a box. `level` is its depth: a lens in a case in a box is 1."""
    name: str
    number: str
    level: int


@dataclass(frozen=True)
class ManifestBox:
    number: int
    size: str
    carrier: str
    tracking: str
    pieces: tuple[Piece, ...] = ()


@dataclass(frozen=True)
class Manifest:
    order_number: str
    boxes: tuple[ManifestBox, ...]


def normalize_tracking(raw: str | None) -> str:
    """Return a tracking number as stored: uppercase, with no spaces."""
    return "".join((raw or "").split()).upper()


def _clean(text: str) -> str:
    return " ".join(text.split())


class _Reader(HTMLParser):
    """Collects the h1 text and, for each table row, its cells.

    The first cell's <small> repeats the number for phones, so it is kept apart
    from the name.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.heading = ""
        self.rows: list[dict] = []
        self._in_heading = self._in_small = False
        self._row = None

    def handle_starttag(self, tag, attrs):
        if tag == "h1":
            self._in_heading = True
        elif tag == "tr":
            self._row = {"padding": None, "cells": [], "small": ""}
            self.rows.append(self._row)
        elif tag == "td" and self._row is not None:
            if not self._row["cells"]:
                found = _PADDING.search(dict(attrs).get("style") or "")
                self._row["padding"] = int(found[1]) if found else None
            self._row["cells"].append("")
        elif tag == "small":
            self._in_small = True

    def handle_endtag(self, tag):
        if tag == "h1":
            self._in_heading = False
        elif tag == "small":
            self._in_small = False
        elif tag in ("tr", "table"):
            self._row = None

    def handle_data(self, data):
        if self._in_heading:
            self.heading += data
        elif self._row is not None and self._row["cells"]:
            if self._in_small and len(self._row["cells"]) == 1:
                self._row["small"] += data
            else:
                self._row["cells"][-1] += data


def _level(padding: int | None) -> int:
    if padding is None or padding < FIRST_INDENT or (padding - FIRST_INDENT) % INDENT_STEP:
        raise InventoryError(UNKNOWN_LAYOUT)
    return (padding - FIRST_INDENT) // INDENT_STEP


def parse_manifest(html: str) -> Manifest:
    """Return the order number and boxes on the page, or refuse the whole page."""
    reader = _Reader()
    reader.feed(html)
    reader.close()
    order = _ORDER.search(_clean(reader.heading))
    if order is None:
        raise InventoryError(NOT_A_MANIFEST)
    boxes: list[tuple] = []
    for row in reader.rows:
        cells = [_clean(cell) for cell in row["cells"]]
        if not any(cells) and not _clean(row["small"]):
            continue
        number = (cells[1] if len(cells) > 1 else "") or _clean(row["small"])
        box = _BOX.fullmatch(cells[0])
        if box is not None:
            carrier, dash, tracking = number.partition(" - ")
            if not dash:
                carrier, tracking = "", number
            boxes.append((int(box[1]), box[2], carrier, normalize_tracking(tracking), []))
        elif not boxes or not cells[0]:
            raise InventoryError(UNKNOWN_LAYOUT)
        else:
            boxes[-1][4].append(Piece(cells[0], number, _level(row["padding"])))
    return _checked(Manifest(order[1], tuple(ManifestBox(*box[:4], tuple(box[4]))
                                             for box in boxes)))


def _checked(manifest: Manifest) -> Manifest:
    """Refuse a manifest that could not be saved whole."""
    if not manifest.boxes:
        raise InventoryError(NO_BOXES)
    if (len(manifest.boxes) > MAX_BOXES
            or sum(len(box.pieces) for box in manifest.boxes) > MAX_PIECES):
        raise InventoryError(f"RMS reads up to {MAX_BOXES} boxes and {MAX_PIECES} pieces.")
    seen: dict[str, int] = {}
    for box in manifest.boxes:
        if not box.tracking:
            raise InventoryError(f"Box {box.number} has no tracking number. Nothing was saved.")
        if box.tracking in seen:
            raise InventoryError(f"Boxes {seen[box.tracking]} and {box.number} have the same "
                                 f"tracking number, {box.tracking}. Nothing was saved.")
        seen[box.tracking] = box.number
        if (_TRACKING.fullmatch(box.tracking) is None or len(box.size) > MAX_SIZE
                or len(box.carrier) > MAX_CARRIER
                or any(len(p.name) > MAX_NAME or len(p.number) > MAX_NUMBER
                       for p in box.pieces)):
            raise InventoryError(UNKNOWN_LAYOUT)
    return manifest


def check_tracking(raw: str | None) -> str:
    """Return a typed tracking number as stored, or refuse it."""
    tracking = normalize_tracking(raw)
    if _TRACKING.fullmatch(tracking) is None:
        raise InventoryError(BAD_TRACKING)
    return tracking


def pieces_json(pieces) -> str:
    return json.dumps([[p.name, p.number, p.level] for p in pieces], ensure_ascii=False)


def _piece(row) -> Piece:
    name, number, level = row
    if not isinstance(name, str) or not isinstance(number, str) or type(level) is not int \
            or not name or not 0 <= level <= 50:
        raise ValueError
    return Piece(name, number, level)


def pieces_from_json(text: str) -> tuple[Piece, ...]:
    return tuple(_piece(row) for row in json.loads(text))


def to_json(manifest: Manifest) -> str:
    """Write a manifest for the preview form to carry."""
    return json.dumps({"order": manifest.order_number, "boxes": [
        [b.number, b.size, b.carrier, b.tracking, [[p.name, p.number, p.level] for p in b.pieces]]
        for b in manifest.boxes]}, ensure_ascii=False)


def from_json(text: str | None) -> Manifest:
    """Read a manifest back from the form, checking it as if it were new."""
    try:
        data = json.loads(text or "")
        order = data["order"]
        if not isinstance(order, str) or re.fullmatch(r"[0-9]{1,32}", order) is None:
            raise ValueError
        boxes = []
        for number, size, carrier, tracking, pieces in data["boxes"]:
            if type(number) is not int or not 0 <= number <= 999999 \
                    or not all(isinstance(v, str) for v in (size, carrier, tracking)):
                raise ValueError
            boxes.append(ManifestBox(number, size, carrier, normalize_tracking(tracking),
                                     tuple(_piece(row) for row in pieces)))
    except (ValueError, TypeError, KeyError, RecursionError):
        raise InventoryError(BAD_JSON) from None
    return _checked(Manifest(order, tuple(boxes)))
