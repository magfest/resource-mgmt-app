"""Inventory label layouts: text on the left, a QR on the right with its code under it."""
import re

import pytest

from app.inventory.qr_zpl import qr_graphic
from app.inventory.zpl import (
    NEEDS_WIDE, NOT_INVENTORY_STOCK, LabelSpec, can_print_code, render_batch, render_label,
)

ASSET = LabelSpec("A7K2", "asset", "Lobby TV 3",
                  (("Asset tag", "FEST00001"), ("Serial", "SN-123456"), ("Model", "QN65")),
                  "Return to MAGFest FestOps")
ITEM = LabelSpec("Q01A", "item", "Blue Pen", count_by="box of 12")
CONTAINER = LabelSpec("C01J", "container", "Cables", caption="Tote")
PLACE = LabelSpec("P02K", "place", "Zone B")
BLANK = LabelSpec("C3MX", "blank", "Containers")
_TEXT = re.compile(r"\^FO(\d+),(\d+)\^A0N,(\d+),\d+\^FB(\d+),(\d+),0,[LCR]\^FD([^^]*)\^FS")
_QR = re.compile(r"\^FO(\d+),(\d+)\^GFA,\d+,\d+,(\d+),")


def _texts(zpl):
    return {m[6]: tuple(int(x) for x in m.groups()[:5]) for m in _TEXT.finditer(zpl)}


def _size(zpl):
    return (int(re.search(r"\^PW(\d+)", zpl)[1]), int(re.search(r"\^LL(\d+)", zpl)[1]))


@pytest.mark.parametrize("spec,stock", [
    (ASSET, (4, 2)), (ASSET, (2, 1)), (ITEM, (4, 2)), (ITEM, (2, 1)), (CONTAINER, (4, 2)), (PLACE, (4, 2)),
    (BLANK, (4, 2)), (BLANK, (2, 1))])
@pytest.mark.parametrize("dpi", [300, 203])
def test_every_kind_prints_one_qr_and_its_code_inside_the_label(spec, stock, dpi):
    zpl = render_label(spec, dpi, *stock)
    assert zpl.count("^GFA") == 1 and "^BC" not in zpl
    width, height = _size(zpl)
    assert (width, height) == (round(stock[0] * dpi), round(stock[1] * dpi))
    texts = _texts(zpl)
    assert spec.code in texts
    qr_left, qr_top, _ = (int(x) for x in _QR.search(zpl).groups())
    for value, (left, top, h, box, lines) in texts.items():
        assert left + box <= width and top + h * lines <= height, value
        if value != spec.code:
            assert left + box <= qr_left, f"{value} runs into the QR"
    assert "^GB" not in zpl, "no ruled or filled areas; ribbons break on black fills"


@pytest.mark.parametrize("dpi", [300, 203])
def test_the_code_prints_under_the_qr_in_large_type(dpi):
    zpl = render_label(ASSET, dpi)
    left, top, h, _, _ = _texts(zpl)["A7K2"]
    qr_left, qr_top, _ = (int(x) for x in _QR.search(zpl).groups())
    size = qr_graphic("A7K2", 16 if dpi == 300 else 11)[1]
    assert top >= qr_top + size, "the code sits under the QR, clear of it"
    assert h >= 0.35 * dpi


def test_the_qr_keeps_four_modules_clear_of_the_label_edge():
    zpl = render_label(ASSET, 300)
    qr_left, qr_top, row_bytes = (int(x) for x in _QR.search(zpl).groups())
    assert qr_top == 64 and qr_left + 336 + 64 == 1200


def test_an_asset_label_holds_its_name_tag_serial_model_and_footer():
    texts = _texts(render_label(ASSET, 300))
    for value in ("Lobby TV 3", "Asset tag", "FEST00001", "Serial", "SN-123456", "QN65",
                  "Return to MAGFest FestOps"):
        assert value in texts, value


def test_an_asset_with_too_many_rows_keeps_its_serial():
    rows = tuple((f"Row {n}", f"value {n}") for n in range(6)) + (("Serial", "SN-9"),)
    texts = _texts(render_label(LabelSpec("A7K2", "asset", "TV", rows, "Return"), 300))
    assert "SN-9" in texts and "value 5" not in texts


@pytest.mark.parametrize("stock", [(4, 2), (2, 1)])
def test_item_labels_say_count_by_and_the_unit_as_written(stock):
    texts = _texts(render_label(ITEM, 300, *stock))
    assert "COUNT BY: box of 12" in texts and "Blue Pen" in texts


def test_a_container_label_captions_its_kind_in_capitals():
    assert "TOTE" in _texts(render_label(CONTAINER, 300))


@pytest.mark.parametrize("stock", [(4, 6), (2, 3)])
def test_a_sheet_or_2x3_printer_refuses_an_inventory_label(stock):
    with pytest.raises(ValueError, match=re.escape(NOT_INVENTORY_STOCK)):
        render_label(ITEM, 300, *stock)


def test_a_2x1_asset_label_drops_the_footer_and_keeps_the_details():
    texts = _texts(render_label(ASSET, 300, 2, 1))
    assert {"Lobby TV 3", "Tag: FEST00001", "S/N: SN-123456", "Model: QN65"} <= set(texts)
    assert "Return to MAGFest FestOps" not in texts


def test_a_2x1_asset_label_with_no_details_prints_its_name():
    texts = _texts(render_label(LabelSpec("A7K2", "asset", "Whiteboard 4x6"), 300, 2, 1))
    assert set(texts) == {"Whiteboard 4x6", "A7K2"}


@pytest.mark.parametrize("spec", [CONTAINER, PLACE])
def test_containers_and_places_need_4x2_stock(spec):
    with pytest.raises(ValueError, match=NEEDS_WIDE):
        render_label(spec, 300, 2, 1)


def test_an_unsupported_dpi_is_refused_and_batches_join():
    with pytest.raises(ValueError, match="Unsupported dpi"):
        render_label(ITEM, 600)
    assert render_batch([ITEM, BLANK], 300).count("^XA") == 2


def test_caret_tilde_and_line_breaks_in_names_cannot_break_the_label():
    zpl = render_label(LabelSpec("A7K2", "asset", "TV^XZ~JR\nLobby", (), None), 300)
    assert "TV XZ JR Lobby" in _texts(zpl)
    assert zpl.count("^XZ") == 1


@pytest.mark.parametrize("code", ["", "A^B", "A~B", "A>5B", "CAFÉ-1", "FEST0000001"])
def test_codes_the_label_would_change_are_refused(code):
    assert can_print_code(code) is False
    with pytest.raises(ValueError):
        render_label(LabelSpec(code, "blank"), 300)


@pytest.mark.parametrize("code", ["A7K2", "C-0042", "FEST000001"])
def test_codes_that_fit_the_qr_print_unchanged(code):
    assert can_print_code(code) is True
    assert code in _texts(render_label(LabelSpec(code, "blank"), 300))
