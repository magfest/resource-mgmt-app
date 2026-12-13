"""ZPL for FestOps labels on 4 in x 2 in or 2 in x 3 in stock, or four to a 4 in x 6 in sheet.

Every label reads 2 in tall; the stock sets its reading width. A 4x2 label is 4 in
across the printhead and prints upright. A 2x3 label is 2 in across and 3 in long;
rotation R turns it to read 3 in wide, so its top sits at the highest X. Layout is in
inches, converted to dots per printer: GX430t is 300 dpi, the GX420 series 203 dpi.
A 4x6 sheet is spare shipping stock; it repeats the 2x3 label in a 2 by 2 grid,
each copy placed with ^LH, and the volunteer cuts it into four.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date

SUPPORTED_DPI = (203, 300)
# Sizes are (across the printhead, along the feed), as a printer record stores them.
LABEL_SIZE = (2.0, 3.0)
WIDE_SIZE = (4.0, 2.0)
SHEET_SIZE = (4.0, 6.0)
SUPPORTED_SIZES = {LABEL_SIZE, WIDE_SIZE, SHEET_SIZE}
# A sheet would print four copies of one sign-in credential.
CARD_SIZES = {LABEL_SIZE, WIDE_SIZE}

# Narrow bar width in dots, about 0.01 in at each resolution.
_MODULE_DOTS = {203: 2, 300: 3}
# Code 128 in subset B takes 11 modules a character plus 35 for start, check,
# stop and the final bar. Twenty characters at 3 dots a module is 765 dots; with
# a 10-module quiet zone each side that fits the 840 printable dots of a 2x3
# label at 300 dpi. At 203 dpi, 2-dot modules need 550 of 569. A 4x2 label has
# more room and uses the same modules.
MAX_CODE_LENGTH = 20
_QUIET_MODULES = 10

# Character budgets are for the 2.8 in printable length of a 2x3 label; a wider label
# scales them by its own length. A row value past its budget prints smaller.
ROW_FULL_CHARS = 22
_NUMBER_FULL_CHARS = 14
_TITLE_FULL_CHARS = 14
_FOOTER_FULL_CHARS = 40
_MAX_FIELD_CHARS = 64
# Font 0 width per character over height, measured from a GX430t print of mixed-case
# and capital text. Only the last line uses it; rows keep their older, wider budget.
_LAST_LINE_WIDTH_RATIO = 0.5

# Layout in inches, measured from the top of the label as it is read.
_LABEL_HEIGHT = 2.0
_BASE_SPAN = 3.0 - 2 * 0.1
_MARGIN = 0.1
_BAR_H = 0.33
_NUMBER_H = 0.2
_TITLE_H = 0.22
_ROW_H = 0.15
_ROW_PITCH = 0.2
_FOOTER_H = 0.12
_RULE_H = 0.02
_GAP = 0.05
# Sign-in card bands. The name is the largest type on the card.
_CARD_CAPTION_H = 0.15
_CARD_NAME_H = 0.4
_CARD_NAME_FULL_CHARS = 12
CARD_CAPTION = "FestOps inventory sign-in"


@dataclass(frozen=True)
class LabelSpec:
    code: str
    rows: tuple[tuple[str, str], ...]
    footer: str | None
    title: str | None = None
    # Printed headerless after the rows and never dropped: the spec text at the
    # left, the date right-justified. The date is never cut.
    last_line: str | None = None
    last_date: str | None = None
    # An item label has no rows, so its name may wrap onto more lines at full size.
    title_lines: int = 1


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
    """Return whether the barcode can encode this code exactly."""
    try:
        _barcode_data(code)
    except ValueError:
        return False
    return True


def _fitted(height: int, text: str, full_chars: int) -> int:
    """Return the font height that keeps `text` as wide as `full_chars` characters."""
    if len(text) <= full_chars:
        return height
    return max(1, height * full_chars // len(text))


def _fit_rows(rows, keep: int):
    """Trim rows to `keep`. Serial and Printed stay; Model and Item go first, then Vendor tag.

    Other rows go from the end. A scanned serial and the print date identify the unit.
    Type is the pre-rename name of Item, kept so queued jobs drop the same row first.
    Printed appears only on jobs stored before labels carried a spec line.
    """
    rows = list(rows)
    for label in ("Model", "Item", "Type", "Vendor tag"):
        if len(rows) <= keep:
            break
        for row in rows:
            if row[0] == label:
                rows.remove(row)
                break
    index = len(rows) - 1
    while len(rows) > keep and index >= 0:
        if rows[index][0] in ("Serial", "Printed"):
            index -= 1
        else:
            del rows[index]
            index -= 1
    return rows


def _fit_last_line(text: str, room: int, height: int, floor: int) -> tuple[str, int]:
    """Shrink text from `height` to fit `room` dots; below `floor`, cut it instead."""
    fitted = int(room / (len(text) * _LAST_LINE_WIDTH_RATIO)) if text else height
    if fitted >= floor:
        return text, min(height, fitted)
    return text[:int(room / (floor * _LAST_LINE_WIDTH_RATIO))], floor


def render_label(spec: LabelSpec, dpi: int, width_in: float = 2.0,
                 height_in: float = 3.0) -> str:
    layout = _layout(dpi, width_in, height_in, SUPPORTED_SIZES)
    size = (float(width_in), float(height_in))
    fields = _label_fields(spec, layout)
    lines = ["^XA", "^CI28", f"^PW{_dots(size[0], dpi)}", f"^LL{_dots(size[1], dpi)}"]
    if size == SHEET_SIZE:
        across, along = _dots(LABEL_SIZE[0], dpi), _dots(LABEL_SIZE[1], dpi)
        homes = [(0, 0), (across, 0), (0, along), (across, along)]
    else:
        homes = [(0, 0)]
    for x, y in homes:
        lines.append(f"^LH{x},{y}")
        lines.extend(fields)
    lines.append("^XZ")
    return "\n".join(lines)


def _label_fields(spec: LabelSpec, layout: _Layout) -> list[str]:
    """Return the field commands for one label, relative to its label home."""
    dpi = layout.dpi
    code = _barcode_data(spec.code)
    span = layout.span
    lines = [layout.barcode(code)]

    number_top = _MARGIN + _BAR_H + _GAP
    number = _field(code)
    number_h = _fitted(_dots(_NUMBER_H, dpi), number, layout.full(_NUMBER_FULL_CHARS))
    lines.append(layout.text(number_top, _NUMBER_H, number_h, number))

    row_h = _dots(_ROW_H, dpi)
    row_top = number_top + _NUMBER_H + _GAP
    if spec.title:
        title = _field(spec.title)
        count = max(1, spec.title_lines)
        band = _TITLE_H * count
        title_h = _fitted(_dots(_TITLE_H, dpi), title,
                          layout.full(_TITLE_FULL_CHARS) * count)
        lines.append(layout.text(row_top, band, title_h, title, lines=count))
        row_top += band + _GAP

    # A row must end above the footer rule, or above the bottom margin with no
    # footer. Only a titled label is trimmed; an untitled one keeps its output.
    rows = spec.rows
    if spec.title:
        limit = _LABEL_HEIGHT - _MARGIN
        if spec.footer:
            limit -= _FOOTER_H + _GAP + _RULE_H + _GAP
        fits = int((limit - row_top - _ROW_H) / _ROW_PITCH + 1e-9) + 1
        if spec.last_line or spec.last_date:
            fits -= 1
        rows = _fit_rows(rows, max(0, fits))
    for index, (label, value) in enumerate(rows):
        top = row_top + index * _ROW_PITCH
        value = _field(value)
        value_h = _fitted(row_h, value, layout.full(ROW_FULL_CHARS))
        lines.append(f"{layout.at(top, _ROW_H)}^A0{layout.rot},{row_h},{row_h}"
                     f"^FD{_field(label)}^FS")
        lines.append(layout.text(top, _ROW_H, value_h, value, justify="R"))
    if spec.last_line or spec.last_date:
        top = row_top + len(rows) * _ROW_PITCH
        room = span
        if spec.last_date:
            date = _field(spec.last_date)
            lines.append(layout.text(top, _ROW_H, row_h, date, justify="R"))
            room -= math.ceil(len(date) * _LAST_LINE_WIDTH_RATIO * row_h) + _dots(_GAP, dpi)
        if spec.last_line:
            text, text_h = _fit_last_line(_field(spec.last_line), room, row_h,
                                          _dots(_FOOTER_H, dpi))
            lines.append(layout.text(top, _ROW_H, text_h, text, justify="L", width=room))

    if spec.footer:
        footer_top = _LABEL_HEIGHT - _MARGIN - _FOOTER_H
        rule_top = footer_top - _GAP - _RULE_H
        footer = _field(spec.footer)
        footer_h = _fitted(_dots(_FOOTER_H, dpi), footer, layout.full(_FOOTER_FULL_CHARS))
        lines.append(f"{layout.at(rule_top, _RULE_H)}{layout.rule(_dots(_RULE_H, dpi))}^FS")
        lines.append(layout.text(footer_top, _FOOTER_H, footer_h, footer))
    return lines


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


def render_batch(specs: list[LabelSpec], dpi: int, width_in: float = 2.0,
                 height_in: float = 3.0) -> str:
    return "\n".join(render_label(spec, dpi, width_in, height_in) for spec in specs)
