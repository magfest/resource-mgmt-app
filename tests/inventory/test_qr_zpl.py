"""QR codes drawn as ZPL ^GFA graphics."""
import math
import re

import pytest
import segno

from app.inventory.qr_zpl import module_dots, qr_graphic

_HEADER = re.compile(r"^\^GFA,(\d+),(\d+),(\d+),([0-9A-F:]+)$")


def _parse(field):
    total, total_again, row_bytes, data = _HEADER.match(field).groups()
    return int(total), int(total_again), int(row_bytes), data


def _expand(data, row_bytes):
    """Hex rows with each ZPL `:` replaced by the row before it."""
    rows, i = [], 0
    while i < len(data):
        if data[i] == ":":
            rows.append(rows[-1])
            i += 1
        else:
            rows.append(data[i:i + 2 * row_bytes])
            i += 2 * row_bytes
    return rows


def _dots(field, width):
    """The bitmap as rows of 0/1, one per printed dot."""
    _, _, row_bytes, data = _parse(field)
    rows = [bytes.fromhex(row) for row in _expand(data, row_bytes)]
    return [[(row[x // 8] >> (7 - x % 8)) & 1 for x in range(width)] for row in rows]


def test_the_graphic_for_c01j_at_16_dots_is_336_dots_wide():
    field, width = qr_graphic("C01J", 16)
    assert width == 336
    total, total_again, row_bytes, data = _parse(field)
    assert row_bytes == math.ceil(336 / 8) == 42
    assert total == total_again == row_bytes * 336
    assert len("".join(_expand(data, row_bytes))) == 2 * total


def test_a_repeated_row_is_sent_once_so_a_500_label_batch_stays_small():
    field, _ = qr_graphic("C01J", 16)
    _, _, row_bytes, data = _parse(field)
    assert data.count(":") == 21 * 15, "each module row prints 16 times and is sent once"
    assert len(field) < 2500


def test_every_module_prints_as_a_solid_block_matching_the_symbol():
    field, width = qr_graphic("C01J", 16)
    dots = _dots(field, width)
    matrix = segno.make_qr("C01J", version=1, error="h").matrix
    assert len(dots) == len(matrix) * 16
    for r, row in enumerate(matrix):
        for c, dark in enumerate(row):
            block = {dots[y][x] for y in range(r * 16, r * 16 + 16)
                     for x in range(c * 16, c * 16 + 16)}
            assert block == {1 if dark else 0}, (r, c)


def test_an_odd_module_size_pads_each_row_to_whole_bytes():
    field, width = qr_graphic("A7K2", 11)
    assert width == 231
    _, _, row_bytes, _ = _parse(field)
    assert row_bytes == 29
    assert all(bit == 0 for row in _dots(field, 232) for bit in row[231:])


def test_a_code_too_long_for_version_1_at_level_h_is_refused():
    with pytest.raises(ValueError):
        qr_graphic("C01JC01JC01JC01J", 16)


@pytest.mark.parametrize("dpi,inches,expected", [
    (300, 16 / 300, 16), (203, 16 / 300, 11), (300, 8 / 300, 8), (203, 8 / 300, 5),
    (203, 1 / 300, 2),
])
def test_module_dots_rounds_to_the_printer_and_never_drops_below_two(dpi, inches, expected):
    assert module_dots(dpi, inches) == expected
