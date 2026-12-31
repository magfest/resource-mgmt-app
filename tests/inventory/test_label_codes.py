"""The label code registry: normalization, random minting, binding and retirement."""
import pytest

from app import db
from app.inventory import labels
from app.inventory.labels import (
    ALPHABET, CODE_LENGTH, bind, issue, label_code, lookup, mint, old_code, retire, shape,
    unretire,
)
from app.inventory.ledger import InventoryError
from app.models import InvLabelCode, InvLabelPrefix, InvUnitIdentifier, SupplyItem
from tests.inventory.helpers import make_asset


def _draws(monkeypatch, *codes):
    """Make minting draw the bodies of `codes` in order, one symbol at a time."""
    symbols = iter("".join(code[1:] for code in codes))
    monkeypatch.setattr(labels.secrets, "choice", lambda _alphabet: next(symbols))


def test_alphabet_is_crockford_and_length_is_four():
    assert ALPHABET == "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
    assert CODE_LENGTH == 4


@pytest.mark.parametrize("raw,expected", [
    ("c7k2", "C7K2"), ("C-7K2", "C7K2"), (" C 7K2 ", "C7K2"), ("CO1J", "C01J"),
    ("CI1L", "C111"), ("C7K", None), ("C7K22", None), ("CU12", None), ("FEST00001", None),
    ("", None), (None, None),
])
def test_shape(raw, expected):
    assert shape(raw) == expected


def test_label_code_needs_an_active_prefix(app, inv):
    assert label_code("B7K2") is None
    assert label_code("c7k2") == "C7K2"
    db.session.get(InvLabelPrefix, "C").is_active = False
    db.session.flush()
    assert label_code("C7K2") is None


def test_old_code_pads_and_ignores_new_codes():
    assert old_code("c-50 ") == "C-0050"
    assert old_code("U-1") == "U-00001"
    assert old_code("I-101") == "I-0101"
    assert old_code("C7K2") is None
    assert old_code("C-7K2") is None
    assert old_code(None) is None


def test_mint_makes_unassigned_codes_with_the_prefix(app, inv):
    codes = mint("Q", 5)
    assert len(set(codes)) == 5
    assert all(len(c) == 4 and c[0] == "Q" and set(c) <= set(ALPHABET) for c in codes)
    assert {lookup(c).status for c in codes} == {"UNASSIGNED"}


@pytest.mark.parametrize("count", [0, 501])
def test_mint_refuses_counts_outside_one_to_500(app, inv, count):
    with pytest.raises(InventoryError):
        mint("C", count)


def test_mint_refuses_an_unknown_or_inactive_prefix(app, inv):
    with pytest.raises(InventoryError):
        mint("B", 1)
    db.session.get(InvLabelPrefix, "E").is_active = False
    db.session.flush()
    with pytest.raises(InventoryError):
        mint("E", 1)


def test_mint_skips_codes_held_as_identifiers_or_barcodes(app, inv, monkeypatch):
    unit = make_asset(inv.laptop, "A001")
    db.session.add(InvUnitIdentifier(unit_id=unit.id, kind="SERIAL", value="C111",
                                     normalized_value="C111"))
    inv.pens.barcode = "C222"
    db.session.flush()
    _draws(monkeypatch, "C111", "C222", "C333")
    assert mint("C", 1) == ["C333"]


def test_mint_skips_item_label_codes_and_registry_codes(app, inv, monkeypatch):
    inv.pens.label_code = "Q111"
    db.session.add(InvLabelCode(code="Q222", prefix="Q", status="UNASSIGNED"))
    db.session.flush()
    _draws(monkeypatch, "Q111", "Q222", "Q333")
    assert mint("Q", 1) == ["Q333"]


def test_retired_code_is_never_minted_again(app, inv, monkeypatch):
    db.session.add(InvLabelCode(code="C444", prefix="C", status="RETIRED"))
    db.session.flush()
    _draws(monkeypatch, "C444", "C555")
    assert mint("C", 1) == ["C555"]


def test_mint_gives_up_when_every_draw_is_taken(app, inv, monkeypatch):
    db.session.add(InvLabelCode(code="C666", prefix="C", status="RETIRED"))
    db.session.flush()
    monkeypatch.setattr(labels.secrets, "choice", lambda _alphabet: "6")
    with pytest.raises(InventoryError, match="No free C codes are left"):
        mint("C", 1)


def test_bind_activates_an_unassigned_code(app, inv):
    code = mint("C", 1)[0]
    bind(code, "CONTAINER", 9)
    row = lookup(code)
    assert (row.status, row.entity_type, row.entity_id) == ("ACTIVE", "CONTAINER", 9)
    assert row.assigned_at is not None


def test_bind_refuses_retired_and_wrong_entity_type(app, inv):
    code = mint("P", 1)[0]
    with pytest.raises(InventoryError):
        bind(code, "UNIT", 9)
    bind(code, "CONTAINER", 9)
    retire(code)
    with pytest.raises(InventoryError):
        bind(code, "CONTAINER", 10)


def test_bind_refuses_rental_and_expendable_codes(app, inv):
    for letter in ("R", "E"):
        code = mint(letter, 1)[0]
        with pytest.raises(InventoryError, match=f"^{letter} labels are not in use yet.$"):
            bind(code, "UNIT", 9)


def test_issue_binds_in_one_step_and_one_active_code_per_entity(app, inv):
    code = issue("A", "UNIT", 5)
    assert code[0] == "A" and lookup(code).status == "ACTIVE"
    with pytest.raises(InventoryError):
        issue("A", "UNIT", 5)
    assert InvLabelCode.query.filter_by(entity_type="UNIT", entity_id=5).count() == 1


def test_retire_is_final_except_for_undo_of_the_same_entity(app, inv):
    code = issue("A", "UNIT", 5)
    retire(code)
    retire(code)
    assert lookup(code).status == "RETIRED" and lookup(code).retired_at is not None
    with pytest.raises(InventoryError):
        unretire(code, "UNIT", 6)
    unretire(code, "UNIT", 5)
    assert lookup(code).status == "ACTIVE" and lookup(code).retired_at is None


def test_retire_refuses_an_unassigned_code(app, inv):
    with pytest.raises(InventoryError):
        retire(mint("C", 1)[0])
