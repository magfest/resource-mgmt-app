"""LensRentals orders: uploading a manifest, receiving boxes, and the gear list."""
import pytest

from app import db
from app.inventory import lensrentals as lr
from app.inventory.ledger import Actor, InventoryError
from app.inventory.lr_manifest import Manifest, ManifestBox, Piece
from app.inventory.resolver import KIND_UNKNOWN, resolve
from app.models import ConfigAuditEvent, Department, EventCycle, InvLrBox, InvLrOrder, InvUnit

SAM = Actor(user_id="test:operator")
ALEX = Actor(user_id="test:invadmin")
A, B, C = "1Z999AA10000000001", "1Z999AA10000000002", "1Z999AA10000000003"
FEDEX = "999900000001"
LABEL = "9622001900000000000000" + FEDEX


@pytest.fixture
def org(inv):
    event = EventCycle(code="TST27", name="Test 2027", is_default=True, sort_order=1)
    other = EventCycle(code="TST28", name="Test 2028", sort_order=2)
    arcade = Department(code="ARCADE", name="Arcade")
    studio = Department(code="STUDIO", name="Studio")
    db.session.add_all([event, other, arcade, studio])
    db.session.commit()
    inv.event, inv.other, inv.arcade, inv.studio = event, other, arcade, studio
    return inv


def _box(number, tracking, *pieces, size="9x9x9", carrier="UPS"):
    return ManifestBox(number, size, carrier, tracking, tuple(Piece(*p) for p in pieces))


def _manifest(*boxes, order="1234567"):
    return Manifest(order, boxes)


def _upload(org, *boxes, order="1234567", dept=None, event=None):
    made = lr.apply_upload(_manifest(*boxes, order=order), (event or org.event).id,
                           (dept or org.arcade).id, "test:invadmin")
    db.session.commit()
    return made


def _receive(code, actor=SAM):
    answer = lr.receive_box(code, actor)
    db.session.commit()
    return answer


def _refused(match, call, *args):
    with pytest.raises(InventoryError, match=match) as exc:
        call(*args)
    db.session.rollback()
    return exc.value


def _tracking(order):
    return [box.tracking for box in db.session.get(InvLrOrder, order.id).boxes]


def test_an_upload_makes_an_order_with_its_boxes(org):
    order = _upload(org, _box(2, B), _box(1, A, ("Case", "S000001", 0), ("Lens", "S000002", 1)))
    assert (order.order_number, order.department_id, order.event_cycle_id) == (
        "1234567", org.arcade.id, org.event.id)
    assert _tracking(order) == [A, B]
    assert lr.pieces(order.boxes[0]) == (Piece("Case", "S000001", 0), Piece("Lens", "S000002", 1))
    assert order.uploaded_at is not None and InvUnit.query.count() == 0


@pytest.mark.parametrize("event_id,dept_id,match", [(999, None, "Pick an event"),
                                                   (None, 999, "Pick a department")])
def test_a_new_order_needs_an_event_and_a_department(org, event_id, dept_id, match):
    _refused(match, lr.apply_upload, _manifest(_box(1, A)), event_id or org.event.id,
             dept_id or org.arcade.id, "test:invadmin")
    assert InvLrOrder.query.count() == 0


def test_a_newer_page_updates_the_order_and_keeps_receipts(org):
    order = _upload(org, _box(1, A), _box(2, B), _box(3, C))
    _receive(A)
    _receive(B)
    newer = _manifest(_box(5, A, ("Lens", "S000001", 0), size="1x1x1"), _box(6, FEDEX))
    plan = lr.plan_upload(newer)
    assert plan.order.id == order.id
    assert [b.tracking for b in plan.added] == [FEDEX]
    assert [b.tracking for b in plan.kept] == [A]
    assert [b.tracking for b in plan.removed] == [C]
    assert [b.tracking for b in plan.flagged] == [B]
    assert _tracking(order) == [A, B, C], "planning writes nothing"
    # The department given with an update is ignored.
    lr.apply_upload(newer, org.other.id, org.studio.id, "test:invadmin")
    db.session.commit()
    order = InvLrOrder.query.one()
    boxes = {box.tracking: box for box in order.boxes}
    assert set(boxes) == {A, B, FEDEX} and order.department_id == org.arcade.id
    assert (boxes[A].box_number, boxes[A].size, len(lr.pieces(boxes[A]))) == (5, "1x1x1", 1)
    assert boxes[A].received_at and not boxes[A].off_page
    assert boxes[B].received_at and boxes[B].off_page
    assert lr.box_counts([order.id]) == {order.id: (2, 3)}


def test_a_flagged_box_is_cleared_when_it_is_listed_again(org):
    _upload(org, _box(1, A), _box(2, B))
    _receive(B)
    _upload(org, _box(1, A))
    assert InvLrBox.query.filter_by(tracking=B).one().off_page
    _upload(org, _box(1, A), _box(2, B))
    assert not InvLrBox.query.filter_by(tracking=B).one().off_page


def test_a_box_received_after_the_preview_is_not_deleted(org):
    _upload(org, _box(1, A), _box(2, B))
    assert [b.tracking for b in lr.plan_upload(_manifest(_box(1, A))).removed] == [B]
    _receive(B)
    _upload(org, _box(1, A))
    box = InvLrBox.query.filter_by(tracking=B).one()
    assert box.received_at and box.off_page


def test_a_tracking_number_on_another_order_stops_the_whole_upload(org):
    _upload(org, _box(1, A))
    clash = _manifest(_box(1, C), _box(2, A), order="7654321")
    for call in (lambda: lr.plan_upload(clash),
                 lambda: lr.apply_upload(clash, org.event.id, org.studio.id, "test:invadmin")):
        _refused(f"{A} is already on order 1234567", call)
    assert InvLrOrder.query.count() == 1 and InvLrBox.query.count() == 1


def test_a_box_is_received_by_its_ups_number(org):
    _upload(org, _box(1, A), _box(2, B))
    answer = _receive(A.lower())
    box = InvLrBox.query.filter_by(tracking=A).one()
    assert answer == {"box_id": box.id, "department": "Arcade", "order_number": "1234567",
                      "box_number": 1, "received": 1, "total": 2}
    assert box.received_at and box.received_by_user_id == "test:operator"


def test_a_long_fedex_barcode_matches_by_its_ending(org):
    _upload(org, _box(1, FEDEX, carrier="FedEx"))
    assert _receive(LABEL)["box_number"] == 1


def test_only_an_all_digit_scan_matches_by_its_ending(org):
    _upload(org, _box(1, FEDEX), _box(2, A))
    assert lr.find_box("X" + LABEL) is None
    assert lr.find_box("00" + A) is None
    assert lr.find_box(FEDEX[1:]) is None
    assert lr.find_box("") is None


def test_a_scan_ending_in_two_numbers_is_refused(org):
    _upload(org, _box(1, FEDEX), _box(2, "000" + FEDEX))
    _refused("This matches more than one box", lr.receive_box, LABEL, SAM)
    assert lr.find_box("000" + FEDEX).box_number == 2, "an exact number always wins"


def test_a_repeat_scan_names_the_box_and_changes_nothing(org):
    _upload(org, _box(1, A), _box(2, B))
    _receive(A)
    first = InvLrBox.query.filter_by(tracking=A).one().received_at
    refused = _refused("Already received", lr.receive_box, A, ALEX)
    assert (refused.already["department"], refused.already["order_number"],
            refused.already["box_number"], refused.already["received"]) == (
        "Arcade", "1234567", 1, 1)
    box = InvLrBox.query.filter_by(tracking=A).one()
    assert box.received_at == first and box.received_by_user_id == "test:operator"


def test_an_unknown_box_and_a_piece_inside_find_nothing(org):
    _upload(org, _box(1, A, ("Lens", "S0000019", 0)))
    for code in (B, "S0000019", None):
        _refused("Not on a LensRentals order. Set it aside and tell an inventory admin.",
                 lr.receive_box, code, SAM)
    assert resolve("S0000019").kind == KIND_UNKNOWN


def test_undo_takes_back_only_the_receipt_this_person_made(org):
    _upload(org, _box(1, A), _box(2, B))
    box_id = _receive(A)["box_id"]
    _refused("someone else", lr.undo_box, box_id, ALEX)
    answer = lr.undo_box(box_id, SAM)
    db.session.commit()
    assert (answer["received"], answer["total"]) == (0, 2)
    _refused("not marked as received", lr.undo_box, box_id, SAM)
    _refused("not marked as received", lr.undo_box, 999, SAM)
    _receive(A, ALEX)
    _refused("someone else", lr.undo_box, box_id, SAM)
    assert db.session.get(InvLrBox, box_id).received_at


def test_an_admin_marks_a_box_by_hand(org):
    order = _upload(org, _box(1, A))
    box = order.boxes[0]
    lr.set_received(box, True, ALEX)
    db.session.commit()
    assert box.received_at and box.received_by_user_id == "test:invadmin"
    first = box.received_at
    lr.set_received(box, True, SAM)
    assert box.received_at == first and box.received_by_user_id == "test:invadmin"
    lr.set_received(box, False, ALEX)
    db.session.commit()
    assert box.received_at is None and box.received_by_user_id is None
    assert [e.action for e in ConfigAuditEvent.query.order_by(ConfigAuditEvent.id)
            if e.entity_type == "inv_lr_box"] == ["RECEIVED", "NOT_RECEIVED"]


def test_moving_an_order_keeps_its_receipts(org):
    order = _upload(org, _box(1, A))
    _receive(A)
    lr.update_order(order, org.other.id, org.studio.id, " Call first ", "test:invadmin")
    db.session.commit()
    assert (order.event_cycle_id, order.department_id, order.notes) == (
        org.other.id, org.studio.id, "Call first")
    assert lr.box_counts([order.id]) == {order.id: (1, 1)}
    assert ConfigAuditEvent.query.filter_by(entity_type="inv_lr_order", action="UPDATE").count() == 1


def test_nothing_received_can_be_deleted(org):
    order = _upload(org, _box(1, A), _box(2, B))
    _receive(A)
    _refused("received", lr.delete_order, order, "x")
    _refused("received", lr.delete_box, InvLrBox.query.filter_by(tracking=A).one())
    lr.delete_box(InvLrBox.query.filter_by(tracking=B).one())
    db.session.commit()
    assert _tracking(order) == [A]
    lr.set_received(order.boxes[0], False, ALEX)
    lr.delete_order(order, "x")
    db.session.commit()
    assert InvLrOrder.query.count() == 0 and InvLrBox.query.count() == 0


def test_an_order_and_boxes_typed_by_hand(org):
    order = lr.create_order(org.event.id, org.arcade.id, " #7654321 ", "", "test:invadmin")
    box = lr.add_box(order, 1, " 9999 0000 0001 ", "Two lenses")
    db.session.commit()
    assert (order.order_number, order.uploaded_at) == ("7654321", None)
    assert (box.tracking, box.notes, lr.pieces(box)) == (FEDEX, "Two lenses", ())
    lr.update_box(box, 3, A, None)
    db.session.commit()
    assert (box.box_number, box.tracking, box.notes) == (3, A, None)
    _refused("already in RMS", lr.create_order, org.event.id, org.arcade.id, "7654321", None, "x")
    _refused("Enter the order number", lr.create_order, org.event.id, org.arcade.id, " # ", None, "x")
    _refused("8 to 40", lr.add_box, order, 2, "12", None)
    _refused("already on order 7654321", lr.add_box, order, 2, A, None)
    _refused("box number", lr.add_box, order, None, B, None)


def test_uploading_over_a_hand_typed_order_keeps_its_receipts_and_notes(org):
    order = lr.create_order(org.event.id, org.arcade.id, "1234567", "Call first", "test:invadmin")
    lr.add_box(order, 1, A, "Dented")
    db.session.commit()
    _receive(A)
    _upload(org, _box(4, A, ("Lens", "S000001", 0)))
    box = InvLrBox.query.one()
    assert (box.box_number, box.notes, box.order.notes) == (4, "Dented", "Call first")
    assert box.received_at and box.order.uploaded_at


def test_orders_and_summaries_belong_to_one_department_and_event(org):
    _upload(org, _box(1, A), _box(2, B))
    _upload(org, _box(1, C), order="222")
    _upload(org, _box(1, FEDEX), order="333", dept=org.studio)
    _upload(org, _box(1, "999900000002"), order="444", event=org.other)
    lr.create_order(org.event.id, org.arcade.id, "555", None, "x")
    db.session.commit()
    _receive(A)
    assert [o.order_number for o in lr.department_orders(org.event.id, org.arcade.id)] == [
        "1234567", "222", "555"]
    assert lr.summary_lines(org.event.id) == {
        org.arcade.id: ["LensRentals 1234567: 1 of 2 boxes here",
                        "LensRentals 222: 0 of 1 box here", "LensRentals 555: no boxes yet"],
        org.studio.id: ["LensRentals 333: 0 of 1 box here"]}


def test_gear_rows_list_every_piece_in_page_order(org):
    order = _upload(org, _box(1, A, ("Case", "S000001", 0), ("Lens", "S000002", 1)), _box(2, B))
    _receive(B)
    rows = lr.gear_rows([order])
    assert len(lr.GEAR_HEADER) == 7
    assert rows[:2] == [["1234567", 1, A, "", 0, "Case", "S000001"],
                        ["1234567", 1, A, "", 1, "Lens", "S000002"]]
    assert rows[2][:3] == ["1234567", 2, B] and rows[2][3] and rows[2][4:] == ["", "", ""]
