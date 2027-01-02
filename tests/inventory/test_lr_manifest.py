"""Reading a saved LensRentals shipping manifest page. Every number here is invented."""
import pytest

from app.inventory.ledger import InventoryError
from app.inventory.lr_manifest import (
    ManifestBox, Piece, from_json, normalize_tracking, parse_manifest, to_json,
)
from tests.inventory.lr_pages import box_row, page, piece_row

UPS = "1Z999AA10000000001"
FEDEX = "999900000001"


def _refused(html, message):
    with pytest.raises(InventoryError) as exc:
        parse_manifest(html)
    assert str(exc.value) == message


def test_boxes_and_nested_pieces():
    found = parse_manifest(page(
        box_row(1, UPS),
        piece_row("Kit Case - Rack &amp; Speaker", "S000001", 0),
        piece_row("Switcher - Deck", "77000001", 1),
        piece_row("Cable - 6-foot", "S000002", 2),
        box_row(2, FEDEX, carrier="FedEx", size="9x9x9"),
        piece_row("Lens - 50mm", "S000003", 0)))
    assert found.order_number == "1234567"
    assert found.boxes == (
        ManifestBox(1, "16x14x25", "UPS", UPS, (
            Piece("Kit Case - Rack & Speaker", "S000001", 0),
            Piece("Switcher - Deck", "77000001", 1), Piece("Cable - 6-foot", "S000002", 2))),
        ManifestBox(2, "9x9x9", "FedEx", FEDEX, (Piece("Lens - 50mm", "S000003", 0),)))


def test_a_fragment_reads_the_same_as_a_whole_page():
    rows = (box_row(1, UPS), piece_row("Lens", "S000001", 0))
    assert parse_manifest(page(*rows, whole=False)) == parse_manifest(page(*rows))


def test_a_piece_with_no_number():
    box, = parse_manifest(page(box_row(1, UPS), piece_row("Strap", "", 0))).boxes
    assert box.pieces == (Piece("Strap", "", 0),)


def test_nothing_else_on_the_page_comes_along():
    found = parse_manifest(page(box_row(1, UPS), piece_row("Lens", "S000001", 0)))
    kept = to_json(found)
    assert "someone@example.com" not in kept and "secret-token" not in kept


@pytest.mark.parametrize("html", ["", "<html><h1>Sign in</h1></html>", "just some text"])
def test_another_page_is_refused(html):
    _refused(html, "This is not a LensRentals shipping manifest.")


def test_an_order_with_no_boxes_is_refused():
    _refused(page(), "No boxes on this page. Has the order shipped?")


def test_a_box_without_a_tracking_number_is_refused():
    _refused(page(box_row(1, UPS), box_row(2, "")),
             "Box 2 has no tracking number. Nothing was saved.")


def test_one_tracking_number_on_two_boxes_is_refused():
    _refused(page(box_row(1, UPS), box_row(2, UPS)),
             f"Boxes 1 and 2 have the same tracking number, {UPS}. Nothing was saved.")


@pytest.mark.parametrize("rows", [
    (piece_row("Lens", "S000001", 0), box_row(1, UPS)),
    (box_row(1, UPS), piece_row("Lens", "S000001", 0, padding=50)),
    (box_row(1, UPS), piece_row("Lens", "S000001", 0, padding=None)),
])
def test_a_layout_it_does_not_know_is_refused(rows):
    _refused(page(*rows), "This page is laid out differently than expected, so its boxes could "
                          "not be read. Nothing was saved. You can add the boxes by hand.")


def test_tracking_numbers_are_compared_without_spaces_or_case():
    assert normalize_tracking(" 1z999 aa1 0000000001 ") == UPS
    assert normalize_tracking(None) == ""


def test_json_goes_there_and_back():
    found = parse_manifest(page(box_row(1, UPS), piece_row("Lens", "S000001", 0)))
    assert from_json(to_json(found)) == found


@pytest.mark.parametrize("text", [
    None, "", "{", "[]", '{"order": "1234567"}', '{"order": 5, "boxes": []}',
    '{"order": "1234567", "boxes": [[1, "", "UPS", "", []]]}',
    '{"order": "1234567", "boxes": [[1, "", "UPS", "1Z999AA10000000001", [["Lens", "S1"]]]]}',
    '{"order": "1234567", "boxes": [["1", "", "UPS", "1Z999AA10000000001", []]]}',
    '{"order": "1234567", "boxes": [[1, "", "UPS", "1Z999AA10000000001", [["x", "", -1]]]]}',
])
def test_changed_json_is_refused(text):
    with pytest.raises(InventoryError):
        from_json(text)
