"""Pick records: one order per tote per event, one pick per code per event."""
import pytest
from sqlalchemy.exc import IntegrityError

from app import db
from app.models import InvPick, InvPickTote
from app.models.constants import (
    INV_JOB_PICK_ORDER, INV_JOB_PICK_TOTE, INV_JOB_TYPES, INV_STATION_PICK, INV_STATIONS,
)
from tests.inventory.helpers import make_container, supply_order


def _pick(alloc, dept, code, event=None):
    pick = InvPick(event_cycle_id=(event or alloc.event).id, department_id=dept.id, code=code)
    db.session.add(pick)
    db.session.flush()
    return pick


def _tote(pick, container):
    tote = InvPickTote(pick_id=pick.id, container_id=container.id,
                       event_cycle_id=pick.event_cycle_id, added_by_user_id="test:operator")
    db.session.add(tote)
    db.session.flush()
    return tote


def test_a_tote_joins_one_pick_per_event(alloc, inv):
    tote = make_container(inv, "C-0050", kind="BIN")
    first = _pick(alloc, alloc.alpha, "TST27-ALPHA-SUP-1")
    second = _pick(alloc, alloc.beta, "TST27-BETA-SUP-1")
    _tote(first, tote)
    with pytest.raises(IntegrityError):
        _tote(second, tote)


def test_the_same_tote_serves_a_later_event(alloc, inv):
    tote = make_container(inv, "C-0050", kind="BIN")
    _tote(_pick(alloc, alloc.alpha, "TST27-ALPHA-SUP-1"), tote)
    _tote(_pick(alloc, alloc.alpha, "TST28-ALPHA-SUP-1", event=alloc.other_event), tote)
    assert InvPickTote.query.count() == 2


def test_pick_code_is_unique_per_event(alloc):
    _pick(alloc, alloc.alpha, "TST27-ALPHA-SUP-1")
    with pytest.raises(IntegrityError):
        _pick(alloc, alloc.alpha, "TST27-ALPHA-SUP-1")


def test_pick_at_pickup_defaults_false(inv):
    assert inv.pens.pick_at_pickup is False


def test_pick_station_and_label_types_are_registered():
    assert INV_STATION_PICK in INV_STATIONS
    assert {INV_JOB_PICK_ORDER, INV_JOB_PICK_TOTE} <= set(INV_JOB_TYPES)


def test_supply_order_helper_builds_one_order_with_lines(alloc, inv):
    order = supply_order(alloc, alloc.alpha, [(inv.pens, 40), (alloc.tv, 2)],
                         pickup_time="Tuesday Evening (after 6 PM)")
    approved = sorted(line.supply_detail.quantity_approved for line in order.lines)
    assert approved == [2, 40]
    assert order.status == "FINALIZED" and order.public_id == "TST27-ALPHA-SUP-1"
