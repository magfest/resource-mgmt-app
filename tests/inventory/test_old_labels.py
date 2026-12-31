"""Old labels keep scanning at every station and say which label replaces them."""
import pytest

from app import db
from app.inventory import labels
from app.inventory.ledger import (
    Actor, InventoryError, add_unit, create_container, recode_container, retire_identifier,
)
from app.inventory.moves import move_scan
from app.inventory.pick_scan import pick_scan
from app.inventory.printing import unit_number
from app.inventory.resolver import NO_LONGER_USED
from app.inventory.shifts import start_shift
from app.inventory.unit_station import give_unit_number
from app.models import EventCycle, InvCheck, InvLabelAlias, InvUnitIdentifier
from app.models.constants import INV_IDENT_FESTOPS_LABEL
from tests.inventory.helpers import enrolled_client, make_container, print_codes

ACTOR = Actor(user_id="test:operator")
_n = [0]


def _rid():
    _n[0] += 1
    return f"old-{_n[0]}"


def _bin(inv, code="C01J"):
    print_codes(code)
    return create_container(code, inv.kinds["BIN"], ACTOR)


def _alias(old, entity_type, entity_id, new_code):
    db.session.add(InvLabelAlias(old_code=old, old_kind="LABEL", entity_type=entity_type,
                                 entity_id=entity_id, new_code=new_code))
    db.session.commit()


def _client(client, station):
    device = enrolled_client(client, station_code=station)
    start_shift(device, "test:operator")
    db.session.commit()
    return client


def _post(client, path, **body):
    return client.post(f"/inv/scan/api/{path}",
                       json={"client_request_id": _rid(), **body}).get_json()


def _numbered(inv):
    unit = add_unit(inv.laptop, None, ACTOR, [], name="TV-X-020")
    give_unit_number(unit)
    db.session.commit()
    return unit


def test_old_container_label_at_count_opens_the_recoded_container(app, client, inv):
    tote = _bin(inv)
    _alias("C-0042", "CONTAINER", tote.id, "C01J")
    _client(client, "COUNT")
    answer = _post(client, "count/start", container_code="C-0042")
    assert answer["ok"] is True and answer["code"] == "C01J"
    assert answer["note"] == "Old label: replace it with C01J."


def test_old_label_at_move_moves_and_advises(app, client, inv):
    pallet = make_container(inv, "C018")
    tote = _bin(inv)
    _alias("C-0042", "CONTAINER", tote.id, "C01J")
    first = move_scan("C-0042", None, ACTOR, None)
    assert first["destination"]["code"] == "C01J"
    assert first["message"].endswith(" Old label: replace it with C01J.")
    placed = move_scan("C-0042", pallet, ACTOR, None)
    assert placed["message"] == "C01J is on C018. Old label: replace it with C01J."
    assert db.session.get(type(tote), tote.id).parent_id == pallet.id


def test_old_label_at_pick_adds_the_tote_and_advises(alloc, inv):
    from app.inventory.picking import pick_for
    from tests.inventory.helpers import supply_order
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 40)])
    pick = pick_for(order)
    tote = _bin(inv)
    _alias("C-0042", "CONTAINER", tote.id, "C01J")
    answer = pick_scan("C-0042", pick.code, None, ACTOR)
    assert answer["tote"] == "C01J"
    assert answer["message"] == "C01J added to this order. Old label: replace it with C01J."


def test_old_asset_label_at_the_unit_station_opens_its_check(app, client, inv):
    db.session.add(EventCycle(code="SMF2027", name="SMF 2027", is_active=True, is_default=True))
    unit = _numbered(inv)
    code = unit_number(unit)
    _alias("U-00007", "UNIT", unit.id, code)
    _client(client, "UNIT")
    answer = _post(client, "unit/scan", code="U-00007")
    assert answer["ok"] is True and answer["unit_id"] == unit.id
    assert answer["note"] == f"Old label: replace it with {code}."
    assert InvCheck.query.count() == 1


def test_old_label_at_find_shows_its_card_and_advises(app, client, inv):
    tote = _bin(inv)
    _alias("C-0042", "CONTAINER", tote.id, "C01J")
    _client(client, "LOOKUP")
    answer = _post(client, "resolve", code="C-0042")
    assert answer["ok"] is True and answer["kind"] == "CONTAINER"
    assert answer["note"] == "Old label: replace it with C01J."


def test_first_scan_of_the_new_code_marks_the_old_label_replaced(app, client, inv):
    tote = _bin(inv)
    _alias("C-0042", "CONTAINER", tote.id, "C01J")
    _client(client, "LOOKUP")
    _post(client, "resolve", code="C-0042")
    db.session.expire_all()
    assert db.session.get(InvLabelAlias, "C-0042").relabeled_at is None
    answer = _post(client, "resolve", code="C01J")
    assert "note" not in answer
    db.session.expire_all()
    assert db.session.get(InvLabelAlias, "C-0042").relabeled_at is not None


def test_relabel_note_marks_only_on_the_new_code(app, inv):
    from app.inventory.resolver import resolve
    tote = _bin(inv)
    _alias("C-0042", "CONTAINER", tote.id, "C01J")
    db.session.add(InvLabelAlias(old_code="C-0043", old_kind="LABEL", entity_type="CONTAINER",
                                 entity_id=tote.id, new_code="C01J"))
    assert labels.relabel_note(resolve("C-0042")) == "Old label: replace it with C01J."
    assert labels.relabel_note(resolve("C01J")) is None
    rows = InvLabelAlias.query.filter_by(entity_id=tote.id).all()
    assert len(rows) == 2 and all(r.relabeled_at is not None for r in rows)


def test_a_serial_scan_does_not_mark_the_old_label_replaced(app, inv):
    from app.inventory.ledger import add_identifier
    from app.inventory.resolver import resolve
    unit = _numbered(inv)
    add_identifier(unit, "SERIAL", "SN-OLD-1")
    _alias("U-00007", "UNIT", unit.id, unit_number(unit))
    assert labels.relabel_note(resolve("SN-OLD-1")) is None
    assert db.session.get(InvLabelAlias, "U-00007").relabeled_at is None


def test_recoded_container_old_c_code_leads_to_its_place(app, inv):
    tote = _bin(inv, "C01K")
    new = recode_container(tote, inv.kinds["LOCATION"], ACTOR)
    db.session.commit()
    answer = move_scan("C01K", None, ACTOR, None)
    assert answer["destination"]["code"] == new
    assert answer["message"].endswith(f" Old label: replace it with {new}.")


def _refused_at(station, code, client, alloc, inv):
    """The message each station answers `code` with."""
    if station == "MOVE":
        with pytest.raises(InventoryError) as raised:
            move_scan(code, None, ACTOR, None)
        return str(raised.value)
    if station == "PICK":
        from app.inventory.picking import pick_for
        from tests.inventory.helpers import supply_order
        pick = pick_for(supply_order(alloc, alloc.alpha, [(inv.pens, 40)]))
        with pytest.raises(InventoryError) as raised:
            pick_scan(code, pick.code, None, ACTOR)
        return str(raised.value)
    if station == "COUNT":
        _client(client, "COUNT")
        answer = _post(client, "count/start", container_code=code)
    elif station == "UNIT":
        _client(client, "UNIT")
        answer = _post(client, "unit/scan", code=code)
    else:
        _client(client, "LOOKUP")
        answer = _post(client, "resolve", code=code)
    assert answer["ok"] is False
    return answer["message"]


STATIONS = ["MOVE", "COUNT", "UNIT", "PICK", "FIND"]


@pytest.mark.parametrize("station", STATIONS)
def test_unbound_old_code_says_label_no_longer_used(station, app, client, alloc, inv):
    assert _refused_at(station, "C-0999", client, alloc, inv) == NO_LONGER_USED


@pytest.mark.parametrize("station", STATIONS)
def test_retired_code_is_refused_at_every_station(station, app, client, alloc, inv):
    unit = _numbered(inv)
    code = unit_number(unit)
    retire_identifier(InvUnitIdentifier.query.filter_by(
        unit_id=unit.id, kind=INV_IDENT_FESTOPS_LABEL).one())
    db.session.commit()
    assert _refused_at(station, code, client, alloc, inv) == \
        f"{code} is retired. Ask an inventory admin."
