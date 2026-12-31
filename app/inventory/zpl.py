"""ZPL for FestOps labels on 4 in x 2 in or 2 in x 1 in stock, and for sign-in cards.

Inventory labels print upright: text on the left, a QR code on the right with its
code in large type under it. The QR is a ^GFA bitmap from app.inventory.qr_zpl.
Sign-in cards keep a Code 128 barcode and print on 4x2 stock or older 2x3 rolls,
where rotation R turns the card to read 3 in wide. GX430t is 300 dpi, GX420 203.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from app.inventory.qr_zpl import module_dots, qr_graphic

SUPPORTED_DPI = (203, 300)
# Sizes are (across the printhead, along the feed), as a printer record stores them.
LABEL_SIZE = (2.0, 3.0)
WIDE_SIZE = (4.0, 2.0)
SMALL_SIZE = (2.0, 1.0)
SHEET_SIZE = (4.0, 6.0)
# Sizes a new printer may have. 2x3 rolls still print sign-in cards on a printer
# that already has them; the 4x6 sheet holds pick labels only.
SUPPORTED_SIZES = {WIDE_SIZE, SMALL_SIZE, SHEET_SIZE}
INVENTORY_SIZES = {WIDE_SIZE, SMALL_SIZE}
CARD_SIZES = {LABEL_SIZE, WIDE_SIZE}

KIND_ASSET = "asset"
KIND_ITEM = "item"
KIND_CONTAINER = "container"
KIND_PLACE = "place"
KIND_BLANK = "blank"
# These are read from a distance, so they need the larger type of a 4x2 label.
WIDE_ONLY_KINDS = {KIND_CONTAINER, KIND_PLACE}
NOT_INVENTORY_STOCK = "Inventory labels print on 4x2 or 2x1 stock."
NEEDS_WIDE = "Container and place labels print on 4x2 stock."

# Narrow bar width in dots for a sign-in card's Code 128, about 0.01 in at each resolution.
_MODULE_DOTS = {203: 2, 300: 3}
# A card's credential is Code 128; twenty characters fit a 2x3 card at either dpi.
MAX_CODE_LENGTH = 20
_MAX_FIELD_CHARS = 64
# Font 0 width per character over height. 0.5 was measured on a GX430t for mixed
# text; capitals and digits run wider, so code and name fitting uses 0.6.
_CHAR_RATIO = 0.6

# QR module size in inches: 16 dots at 300 dpi on 4x2 stock, 8 on 2x1.
_WIDE_MODULE_IN = 16 / 300
_SMALL_MODULE_IN = 8 / 300
# A QR symbol needs 4 modules clear on every side to scan.
_QUIET_MODULES = 4

# Sign-in card layout in inches, measured from the top of the card as it is read.
_LABEL_HEIGHT = 2.0
_BASE_SPAN = 3.0 - 2 * 0.1
_MARGIN = 0.1
_BAR_H = 0.33
_GAP = 0.05
_CARD_CAPTION_H = 0.15
_CARD_NAME_H = 0.4
_CARD_NAME_FULL_CHARS = 12
CARD_CAPTION = "FestOps inventory sign-in"


@dataclass(frozen=True)
class LabelSpec:
    """What one inventory label shows. `kind` picks the layout."""
    code: str
    kind: str = KIND_BLANK
    title: str | None = None
    rows: tuple[tuple[str, str], ...] = ()
    footer: str | None = None
    caption: str | None = None
    count_by: str | None = None


def _dots(inches: float, dpi: int) -> int:
    return round(inches * dpi)


@dataclass(frozen=True)
class _Layout:
    """One label as read: 2 in tall and `length` in wide, turned (2x3) or upright (4x2)."""
    dpi: int
    length: float
    turned: bool

    @property
    def rot(self) -> str:
        return "R" if self.turned else "N"

    @property
    def margin(self) -> int:
        return _dots(_MARGIN, self.dpi)

    @property
    def span(self) -> int:
        return _dots(self.length, self.dpi) - 2 * self.margin

    def full(self, chars: int) -> int:
        """Scale a 2x3 character budget to this label's printable length."""
        return int(chars * (self.length - 2 * _MARGIN) / _BASE_SPAN + 1e-9)

    def at(self, top_in: float, band_in: float, along: int | None = None) -> str:
        """Return ^FO for a band `top_in` from the top, `along` dots from the left edge."""
        along = self.margin if along is None else along
        if self.turned:
            # The turned label's top is the highest X; a band's origin is its lower edge.
            return f"^FO{_dots(_LABEL_HEIGHT, self.dpi) - _dots(top_in + band_in, self.dpi)},{along}"
        return f"^FO{along},{_dots(top_in, self.dpi)}"

    def rule(self, thickness: int) -> str:
        """Return ^GB for a line across the label's printable length."""
        if self.turned:
            return f"^GB{thickness},{self.span},{thickness}"
        return f"^GB{self.span},{thickness},{thickness}"

    def barcode(self, code: str) -> str:
        """Return the barcode field, centred along the label's length."""
        module = _MODULE_DOTS[self.dpi]
        bar_h = _dots(_BAR_H, self.dpi)
        along = (_dots(self.length, self.dpi) - (11 * len(code) + 35) * module) // 2
        return (f"{self.at(_MARGIN, _BAR_H, along)}^BY{module},3,{bar_h}"
                f"^BC{self.rot},{bar_h},N,N,N^FD{code}^FS")

    def text(self, top_in: float, band_in: float, height: int, value: str,
             lines: int = 1, justify: str = "C", width: int | None = None) -> str:
        width = self.span if width is None else width
        return (f"{self.at(top_in, band_in)}^A0{self.rot},{height},{height}"
                f"^FB{width},{lines},0,{justify}^FD{value}^FS")


def _layout(dpi: int, width_in: float, height_in: float, allowed) -> _Layout:
    """Return the layout for a printer's stock, refusing an unsupported dpi or size."""
    if dpi not in SUPPORTED_DPI:
        raise ValueError(f"Unsupported dpi {dpi}; expected one of {SUPPORTED_DPI}")
    size = (float(width_in), float(height_in))
    if size not in allowed:
        raise ValueError(f"Unsupported label size {width_in} x {height_in} in.")
    if size == WIDE_SIZE:
        return _Layout(dpi, WIDE_SIZE[0], turned=False)
    return _Layout(dpi, LABEL_SIZE[1], turned=True)


def _field(text: str) -> str:
    """Replace ^, ~ and control characters with spaces; cut to 64 characters.

    ZPL reads ^ and ~ as commands even inside field data.
    """
    for ch in ("^", "~", "\r", "\n", "\t"):
        text = text.replace(ch, " ")
    return text[:_MAX_FIELD_CHARS]


def _barcode_data(code: str) -> str:
    """Return the code for the barcode, refusing any value the barcode
    would encode differently.
    """
    if (
        not code
        or len(code) > MAX_CODE_LENGTH
        or any(not 33 <= ord(ch) <= 126 for ch in code)
        or any(ch in code for ch in "^~>")
    ):
        raise ValueError(f"Label code {code!r} cannot be printed as a barcode.")
    return code


def can_print_code(code: str) -> bool:
    """Return whether a label's QR and text can carry this code exactly."""
    try:
        _label_data(code)
    except ValueError:
        return False
    return True


def can_print_tag(tag: str) -> bool:
    """Return whether an asset tag prints unchanged in a label row: 20 printable ASCII characters at most."""
    try:
        _barcode_data(tag)
    except ValueError:
        return False
    return True


def _fitted(height: int, text: str, full_chars: int) -> int:
    """Return the font height that keeps `text` as wide as `full_chars` characters."""
    if len(text) <= full_chars:
        return height
    return max(1, height * full_chars // len(text))


def _qr_fits(code: str) -> bool:
    try:
        qr_graphic(code, 1)
    except ValueError:
        return False
    return True


def _label_data(code: str) -> str:
    """Return the code for a label's QR, refusing one the QR or the text would change."""
    try:
        _barcode_data(code)
    except ValueError:
        raise ValueError(f"A label cannot print code {code!r}.") from None
    if not _qr_fits(code):
        raise ValueError(f"Label code {code!r} is too long for the label's QR code.")
    return code


def _fit(height: int, width: int, text: str, lines: int = 1) -> int:
    """Return the largest font height up to `height` that keeps `text` inside `lines` lines."""
    if not text:
        return height
    return max(1, min(height, int(width * lines / (len(text) * _CHAR_RATIO))))


@dataclass(frozen=True)
class _Upright:
    """An inventory label as printed: `width` by `height` dots, QR block on the right."""
    dpi: int
    width: int
    height: int
    module: int

    @property
    def quiet(self) -> int:
        return _QUIET_MODULES * self.module

    @property
    def qr_size(self) -> int:
        return 21 * self.module

    @property
    def qr_left(self) -> int:
        return self.width - self.quiet - self.qr_size

    @property
    def text_left(self) -> int:
        return _dots(0.1 if self.width > 700 else 0.06, self.dpi)

    @property
    def text_width(self) -> int:
        """Room for text: from the left margin to the QR's quiet zone."""
        return self.qr_left - self.quiet - self.text_left

    def text(self, top: int, height: int, value: str, lines: int = 1,
             justify: str = "L", left: int | None = None, width: int | None = None) -> str:
        left = self.text_left if left is None else left
        width = self.text_width if width is None else width
        value = _field(value)
        h = _fit(height, width, value, lines)
        return f"^FO{left},{top}^A0N,{h},{h}^FB{width},{lines},0,{justify}^FD{value}^FS"

    def qr(self, code: str) -> list[str]:
        """The QR with its code under it in the largest type that fits."""
        graphic, size = qr_graphic(code, self.module)
        block = size + 2 * self.quiet
        code_top = 2 * self.quiet + size
        room = self.height - code_top - _dots(0.03, self.dpi)
        return [f"^FO{self.qr_left},{self.quiet}{graphic}^FS",
                self.text(code_top, room, code, justify="C", left=self.qr_left - self.quiet,
                          width=block)]


def _upright(dpi: int, size: tuple[float, float]) -> _Upright:
    inches = _WIDE_MODULE_IN if size == WIDE_SIZE else _SMALL_MODULE_IN
    return _Upright(dpi, _dots(size[0], dpi), _dots(size[1], dpi), module_dots(dpi, inches))


def _fit_rows(rows, keep: int):
    """Trim rows to `keep`. Model goes first, then rows from older jobs, then any but Serial.

    Item, Type and Details come from jobs queued before the current asset layout.
    """
    rows = list(rows)
    for label in ("Model", "Item", "Type", "Details", "Vendor tag"):
        if len(rows) <= keep:
            return rows
        rows = [row for row in rows if row[0] != label]
    kept = [row for row in rows if row[0] == "Serial"]
    others = [row for row in rows if row[0] != "Serial"][:max(0, keep - len(kept))]
    return [row for row in rows if row in kept or row in others][:keep]


_SHORT_ROW_LABELS = {"Asset tag": "Tag", "Vendor tag": "Vendor", "Serial": "S/N"}


def _small_asset_fields(spec: LabelSpec, lay: _Upright) -> list[str]:
    """The 2x1 asset label: the name in up to 2 lines, then up to 3 rows. No footer fits."""
    dpi = lay.dpi
    fields = []
    if spec.title:
        fields.append(lay.text(_dots(0.08, dpi), _dots(0.16, dpi), spec.title, lines=2))
    for index, (label, value) in enumerate(_fit_rows(spec.rows, 3)):
        fields.append(lay.text(_dots(0.45 + index * 0.165, dpi), _dots(0.13, dpi),
                               f"{_SHORT_ROW_LABELS.get(label, label)}: {value}"))
    return fields


def _asset_fields(spec: LabelSpec, lay: _Upright) -> list[str]:
    """Layout A: the name, then the asset tag, serial and model, then the footer."""
    if lay.width <= 700:
        return _small_asset_fields(spec, lay)
    dpi = lay.dpi
    fields = []
    top = _dots(0.1, dpi)
    if spec.title:
        fields.append(lay.text(top, _dots(0.3, dpi), spec.title))
    row_h, pitch = _dots(0.18, dpi), _dots(0.27, dpi)
    row_top = _dots(0.5, dpi)
    footer_h = _dots(0.13, dpi)
    footer_top = lay.height - _dots(0.1, dpi) - footer_h
    fits = max(0, (footer_top - _dots(0.05, dpi) - row_top - row_h) // pitch + 1)
    for index, (label, value) in enumerate(_fit_rows(spec.rows, fits)):
        top = row_top + index * pitch
        label, value = _field(label), _field(value)
        label_w = int(len(label) * _CHAR_RATIO * row_h * 0.8) + _dots(0.08, dpi)
        fields.append(lay.text(top, int(row_h * 0.8), label, width=label_w))
        fields.append(lay.text(top, row_h, value, justify="R",
                               left=lay.text_left + label_w, width=lay.text_width - label_w))
    if spec.footer:
        fields.append(lay.text(footer_top, footer_h, spec.footer))
    return fields


def _item_fields(spec: LabelSpec, lay: _Upright) -> list[str]:
    """The name in up to 3 lines on 4x2 or 2 on 2x1, then COUNT BY and the unit."""
    dpi = lay.dpi
    wide = lay.width > 700
    lines = 3 if wide else 2
    line_h = _dots(0.28 if wide else 0.16, dpi)
    top = _dots(0.1 if wide else 0.08, dpi)
    fields = []
    if spec.title:
        fields.append(lay.text(top, line_h, spec.title, lines=lines))
    if spec.count_by:
        count_top = top + lines * line_h + _dots(0.1 if wide else 0.06, dpi)
        fields.append(lay.text(count_top, _dots(0.22 if wide else 0.14, dpi),
                               f"COUNT BY: {spec.count_by}"))
    return fields


def _container_fields(spec: LabelSpec, lay: _Upright) -> list[str]:
    """The kind as a caption (TOTE, BIN), then the name in up to 2 lines."""
    dpi = lay.dpi
    fields = []
    if spec.caption:
        fields.append(lay.text(_dots(0.15, dpi), _dots(0.4, dpi), spec.caption.upper()))
    if spec.title:
        fields.append(lay.text(_dots(0.7, dpi), _dots(0.3, dpi), spec.title, lines=2))
    return fields


def _place_fields(spec: LabelSpec, lay: _Upright) -> list[str]:
    if not spec.title:
        return []
    return [lay.text(_dots(0.15, lay.dpi), _dots(0.4, lay.dpi), spec.title, lines=3)]


def _blank_fields(spec: LabelSpec, lay: _Upright) -> list[str]:
    """An unbound label names what its prefix is for, such as Containers."""
    if not spec.title:
        return []
    wide = lay.width > 700
    return [lay.text(_dots(0.15 if wide else 0.08, lay.dpi),
                     _dots(0.35 if wide else 0.2, lay.dpi), spec.title)]


_KIND_FIELDS = {KIND_ASSET: _asset_fields, KIND_ITEM: _item_fields,
                KIND_CONTAINER: _container_fields, KIND_PLACE: _place_fields,
                KIND_BLANK: _blank_fields}


def render_label(spec: LabelSpec, dpi: int, width_in: float = 4.0,
                 height_in: float = 2.0) -> str:
    """Render one inventory label for a printer's stock.

    Raises:
        ValueError: The dpi, the stock or the code cannot print this label.
    """
    if dpi not in SUPPORTED_DPI:
        raise ValueError(f"Unsupported dpi {dpi}; expected one of {SUPPORTED_DPI}")
    size = (float(width_in), float(height_in))
    if size not in INVENTORY_SIZES:
        raise ValueError(NOT_INVENTORY_STOCK)
    if size == SMALL_SIZE and spec.kind in WIDE_ONLY_KINDS:
        raise ValueError(NEEDS_WIDE)
    code = _label_data(spec.code)
    lay = _upright(dpi, size)
    lines = ["^XA", "^CI28", f"^PW{lay.width}", f"^LL{lay.height}", "^LH0,0"]
    lines.extend(_KIND_FIELDS[spec.kind](spec, lay))
    lines.extend(lay.qr(code))
    lines.append("^XZ")
    return "\n".join(lines)


def render_card(name: str, code: str, printed: date, dpi: int, width_in: float = 2.0,
                height_in: float = 3.0) -> str:
    """Render a sign-in card: barcode, caption, name, print date.

    The code appears only as barcode data. Printing it as text would let anyone
    who sees the card read the credential. A card prints on 2x3 or 4x2 stock; a
    4x6 sheet would make four copies of one credential.
    """
    layout = _layout(dpi, width_in, height_in, CARD_SIZES)
    code = _barcode_data(code)
    lines = ["^XA", "^CI28", f"^PW{_dots(width_in, dpi)}", f"^LL{_dots(height_in, dpi)}",
             "^LH0,0", layout.barcode(code)]

    top = _MARGIN + _BAR_H + _GAP
    cap_h = _dots(_CARD_CAPTION_H, dpi)
    lines.append(layout.text(top, _CARD_CAPTION_H, cap_h, CARD_CAPTION))
    top += _CARD_CAPTION_H + _GAP

    text = _field(name)
    name_h = _fitted(_dots(_CARD_NAME_H, dpi), text, layout.full(_CARD_NAME_FULL_CHARS))
    lines.append(layout.text(top, _CARD_NAME_H, name_h, text))
    top += _CARD_NAME_H + _GAP

    lines.append(layout.text(top, _CARD_CAPTION_H, cap_h, f"Printed {printed.isoformat()}"))
    lines.append("^XZ")
    return "\n".join(lines)


def render_batch(specs: list[LabelSpec], dpi: int, width_in: float = 4.0,
                 height_in: float = 2.0) -> str:
    return "\n".join(render_label(spec, dpi, width_in, height_in) for spec in specs)
