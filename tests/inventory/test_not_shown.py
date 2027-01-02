"""Lists say how much they show, what they leave out, and how to see it."""
import re
from datetime import datetime
from html import unescape

from app import db
from app.inventory.ledger import Actor, add_unit, move_unit
from app.models import InvFlag, InvUnit
from app.routes.inventory import admin_flags, admin_movements, admin_printers
from tests.inventory.helpers import login, make_container

ACTOR = Actor(user_id="test:invadmin")


def _text(client, path):
    html = client.get(path).get_data(as_text=True).split("<h1", 1)[1]
    html = re.sub(r"<(script|style).*?</\1>", " ", html, flags=re.S)
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split()).replace(" .", ".")


def _assets(inv, n):
    units = [add_unit(inv.laptop, None, ACTOR, [], name=f"Laptop {i}") for i in range(n)]
    db.session.commit()
    return units


def test_items_name_the_inactive_ones(client, inv):
    inv.wap.is_active = False
    db.session.commit()
    login(client, "test:invadmin")
    text = _text(client, "/inv/admin/items")
    assert "Showing all 2 active items." in text
    assert "Not shown: 1 inactive item. Show inactive items" in text
    text = _text(client, "/inv/admin/items?show=inactive")
    assert "Showing the 1 inactive item." in text and "Not shown: 2 active items." in text


def test_items_with_nothing_left_out_say_so_simply(client, inv):
    login(client, "test:invadmin")
    text = _text(client, "/inv/admin/items")
    assert "Showing all 3 active items." in text and "Not shown" not in text


def test_movements_page_past_the_newest(client, inv, monkeypatch):
    monkeypatch.setattr(admin_movements, "PAGE_SIZE", 2)
    _assets(inv, 5)
    login(client, "test:invadmin")
    text = _text(client, "/inv/admin/movements")
    assert "Showing 1 to 2 of 5 movements, newest first." in text
    assert "Page 1 of 3" in text and "Next" in text
    text = _text(client, "/inv/admin/movements?page=3")
    assert "Showing 5 to 5 of 5 movements" in text and "Next" not in text
    assert "Page 3 of 3" in _text(client, "/inv/admin/movements?page=99")


def test_movement_filters_carry_to_the_next_page(client, inv, monkeypatch):
    monkeypatch.setattr(admin_movements, "PAGE_SIZE", 2)
    _assets(inv, 5)
    login(client, "test:invadmin")
    html = client.get(f"/inv/admin/movements?item={inv.laptop.id}&action=ADD").get_data(as_text=True)
    link = unescape(re.search(r'href="([^"]+)"[^>]*>Next', html)[1])
    assert f"item={inv.laptop.id}" in link and "action=ADD" in link and "page=2" in link
    assert "Showing 3 to 4 of 5 movements" in _text(client, link)


def test_resolved_flags_page_past_the_newest(client, inv, monkeypatch):
    monkeypatch.setattr(admin_flags, "RESOLVED_LIMIT", 2)
    unit = _assets(inv, 1)[0]
    for i in range(3):
        db.session.add(InvFlag(unit_id=unit.id, reason="OTHER", station_code="LOOKUP",
                               resolved_at=datetime.utcnow(), resolution_note=f"fix {i}",
                               resolved_by_user_id="test:invadmin"))
    db.session.commit()
    login(client, "test:operator")
    assert "Showing 1 to 2 of 3 resolved flags, newest first." in _text(client, "/inv/admin/flags")
    assert "Showing 3 to 3 of 3 resolved flags" in _text(client, "/inv/admin/flags?page=2")


def test_where_names_the_retired(client, inv):
    spot = make_container(inv, "P001", kind="LOCATION", name="Warehouse")
    units = _assets(inv, 3)
    move_unit(units[0], spot, ACTOR)
    units[1].condition = "RETIRED"
    db.session.commit()
    login(client, "test:operator")
    assert "Not shown: 1 retired asset." in _text(client, "/inv/admin/where")
    db.session.query(InvUnit).filter_by(condition="RETIRED").update({"condition": "IN_SERVICE"})
    db.session.commit()
    assert "Not shown" not in _text(client, "/inv/admin/where")


def test_supplies_name_what_has_no_stock(client, inv):
    login(client, "test:operator")
    text = _text(client, "/inv/admin/supplies")
    assert "Not shown: 1 counted item with none recorded in stock." in text


def test_print_queue_says_finished_labels_are_left_out(client, inv, monkeypatch):
    from app.models import InvPrintJob
    from tests.inventory.test_admin_printers import _printer
    monkeypatch.setattr(admin_printers, "QUEUE_LIMIT", 2)
    printer = _printer("A")
    for i in range(3):
        db.session.add(InvPrintJob(printer_id=printer.id, status="QUEUED", source="SCAN",
                                   job_type="UNIT", code=f"A00{i}", fields={}))
    db.session.commit()
    login(client, "test:operator")
    text = _text(client, "/inv/admin/print-queue")
    assert "Showing 1 to 2 of 3 labels that are waiting or failed, newest first." in text
    assert "Not shown: labels already printed" in text
