"""ZPL for pick labels, which fill a whole 4 in x 6 in sheet.

A kickoff label reads 6 in wide and 4 in tall, sideways off the roll. It uses the
turned convention of the 2x3 label in zpl.py: rotation R, the label's top at the
highest X, and a band's origin at its lower edge. QR codes print unrotated; a
square reads the same either way.
"""
from __future__ import annotations

from app.inventory.zpl import SHEET_SIZE, SUPPORTED_DPI, _dots, _field

_ACROSS = SHEET_SIZE[0]
_MARGIN = 0.25
# Room kept for the QR. A 45-character public ID needs version 4 at level Q,
# 33 modules; at magnification 10 that is 1.63 in at 203 dpi.
_QR_BOX = 1.8
_QR_MAGNIFICATION = 10
_TEXT_WIDTH = 6.0 - 2 * _MARGIN - _QR_BOX - 0.2
# Font 0 width per character over height, with room to spare; see zpl.py.
_WIDTH_RATIO = 0.55
_MAX_QR_CHARS = 64

KICKOFF_TITLE = "PICK THIS ORDER"


def can_encode(code: str | None) -> bool:
    """Return whether a CT60 types this QR value exactly.

    Measured on a CT60 in December 2026: a value starting with http:// or https://
    opens Chrome instead of typing, and only printable ASCII without spaces, Tab
    or line breaks types correctly. ZPL reads ^ and ~ as commands.
    """
    if not code or len(code) > _MAX_QR_CHARS:
        return False
    if code.lower().startswith(("http://", "https://")):
        return False
    return all(33 <= ord(ch) <= 126 and ch not in "^~" for ch in code)


def _qr_data(code: str) -> str:
    if not can_encode(code):
        raise ValueError(f"Pick code {code!r} cannot be printed as a QR code.")
    return code


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


class _Sideways:
    """Place fields on a 4x6 sheet read 6 in wide, measured from the read top-left."""

    def __init__(self, dpi: int):
        self.dpi = dpi

    def at(self, top_in: float, band_in: float, left_in: float) -> str:
        return f"^FO{_dots(_ACROSS - top_in - band_in, self.dpi)},{_dots(left_in, self.dpi)}"

    def text(self, top_in: float, band_in: float, value: str, left_in: float = _MARGIN,
             width_in: float = _TEXT_WIDTH) -> str:
        value = _field(value)
        width = _dots(width_in, self.dpi)
        # Shrink a long value to fit one line; ^FB would print a second line over the first.
        height = min(_dots(band_in, self.dpi),
                     int(width / max(len(value), 1) / _WIDTH_RATIO))
        return (f"{self.at(top_in, band_in, left_in)}^A0R,{height},{height}"
                f"^FB{width},1,0,L^FD{value}^FS")

    def rule(self, top_in: float, left_in: float = _MARGIN, width_in: float = _TEXT_WIDTH) -> str:
        thickness = _dots(0.03, self.dpi)
        return (f"{self.at(top_in, 0.03, left_in)}"
                f"^GB{thickness},{_dots(width_in, self.dpi)},{thickness}^FS")

    def qr(self, top_in: float, left_in: float, code: str) -> str:
        return (f"{self.at(top_in, _QR_BOX, left_in)}^BQN,2,{_QR_MAGNIFICATION}"
                f"^FDQA,{_qr_data(code)}^FS")


def _sheet_start(dpi: int, width_in: float, height_in: float) -> list[str]:
    if dpi not in SUPPORTED_DPI:
        raise ValueError(f"Unsupported dpi {dpi}; expected one of {SUPPORTED_DPI}")
    if (float(width_in), float(height_in)) != SHEET_SIZE:
        raise ValueError("Pick labels print only on 4 x 6 in stock.")
    return ["^XA", "^CI28", f"^PW{_dots(width_in, dpi)}", f"^LL{_dots(height_in, dpi)}",
            "^LH0,0"]


def render_kickoff(code: str, fields: dict, dpi: int, width_in: float = 4.0,
                   height_in: float = 6.0) -> str:
    """Render a kickoff label: what the order is, when it is picked up, and how big it is."""
    sheet = _Sideways(dpi)
    lines = _sheet_start(dpi, width_in, height_in)
    lines.append(sheet.qr(0.5, 6.0 - _MARGIN - _QR_BOX, code))
    lines.append(sheet.text(0.3, 0.28, f"{KICKOFF_TITLE} · {fields.get('event', '')}"))
    lines.append(sheet.text(0.7, 0.5, fields.get("department", "")))
    lines.append(sheet.text(1.35, 0.32, fields.get("public_id", code)))
    lines.append(sheet.rule(1.8))
    pickup = fields.get("pickup")
    lines.append(sheet.text(2.0, 0.26, f"Pickup {pickup}" if pickup else "Pickup time not set"))
    if fields.get("printers_only"):
        lines.append(sheet.text(2.4, 0.26, "Printers only"))
    else:
        lines.append(sheet.text(2.4, 0.26, f"{_plural(fields.get('line_count', 0), 'line')} · "
                                           f"{_plural(fields.get('item_count', 0), 'item')}"))
    extras = []
    if fields.get("printer_count"):
        extras.append(_plural(fields["printer_count"], "printer"))
    if fields.get("at_pickup_count"):
        extras.append(f"{_plural(fields['at_pickup_count'], 'line')} at pickup")
    if extras:
        lines.append(sheet.text(2.8, 0.26, " · ".join(extras)))
    lines.append("^XZ")
    return "\n".join(lines)


# A tote label folds on the sheet's centre line over the tote's top edge. Each half
# reads with its top at the fold: the bottom half upright, the top half turned 180
# degrees, so both read upright once folded.
_FOLD = SHEET_SIZE[1] / 2
_TOTE_MARGIN = 0.2
_TOTE_WIDTH = SHEET_SIZE[0] - 2 * _TOTE_MARGIN
_TOTE_QR_BOX = 1.3
_TOTE_QR_LEFT = SHEET_SIZE[0] - _TOTE_MARGIN - _TOTE_QR_BOX
_BESIDE_QR = _TOTE_QR_LEFT - _TOTE_MARGIN - 0.1
_ROOM_ROWS = 3


class _Half:
    """Place fields on one half of a tote label, measured from that half's read top-left."""

    def __init__(self, dpi: int, turned: bool):
        self.dpi = dpi
        self.turned = turned

    def at(self, top: int, tall: int, left: int, wide: int) -> str:
        """Return ^FO for a box in dots; ^FO is the box's top-left as the printer feeds it."""
        if self.turned:
            return (f"^FO{_dots(SHEET_SIZE[0], self.dpi) - left - wide},"
                    f"{_dots(_FOLD, self.dpi) - top - tall}")
        return f"^FO{left},{_dots(_FOLD, self.dpi) + top}"

    def text(self, top_in: float, band_in: float, value: str,
             width_in: float = _TOTE_WIDTH) -> str:
        value = _field(value)
        wide = _dots(width_in, self.dpi)
        height = min(_dots(band_in, self.dpi), int(wide / max(len(value), 1) / _WIDTH_RATIO))
        rot = "I" if self.turned else "N"
        return (f"{self.at(_dots(top_in, self.dpi), height, _dots(_TOTE_MARGIN, self.dpi), wide)}"
                f"^A0{rot},{height},{height}^FB{wide},1,0,L^FD{value}^FS")

    def qr(self, top_in: float, code: str) -> str:
        box = _dots(_TOTE_QR_BOX, self.dpi)
        return (f"{self.at(_dots(top_in, self.dpi), box, _dots(_TOTE_QR_LEFT, self.dpi), box)}"
                f"^BQN,2,{_QR_MAGNIFICATION}^FDQA,{_qr_data(code)}^FS")


def _room_rows(rooms: list[str]) -> list[str]:
    rows = [f"Printer: {room}" for room in rooms]
    if len(rows) > _ROOM_ROWS:
        more = len(rows) - (_ROOM_ROWS - 1)
        rows = rows[:_ROOM_ROWS - 1] + [f"+{_plural(more, 'more printer')}"]
    return rows


def _tote_half(half: _Half, code: str, fields: dict) -> list[str]:
    pickup = fields.get("pickup")
    lines = [
        half.text(0.25, 0.4, fields.get("department", "")),
        half.text(0.75, 0.3, f"Pickup {pickup}" if pickup else "Pickup time not set"),
        half.text(1.2, 0.35, f"Tote {fields.get('tote_code', code)}", _BESIDE_QR),
        half.text(1.65, 0.28, fields.get("public_id", ""), _BESIDE_QR),
        half.qr(1.2, code),
    ]
    for row, text in enumerate(_room_rows(fields.get("printer_rooms") or [])):
        lines.append(half.text(2.05 + row * 0.27, 0.24, text, _BESIDE_QR))
    return lines


def render_tote(code: str, fields: dict, dpi: int, width_in: float = 4.0,
                height_in: float = 6.0) -> str:
    """Render a folded tote label: two identical halves, each with the tote's QR."""
    lines = _sheet_start(dpi, width_in, height_in)
    lines.extend(_tote_half(_Half(dpi, turned=False), code, fields))
    lines.extend(_tote_half(_Half(dpi, turned=True), code, fields))
    lines.append("^XZ")
    return "\n".join(lines)
