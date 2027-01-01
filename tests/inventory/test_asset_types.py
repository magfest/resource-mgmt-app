"""Asset types page: building a type, and what turning things off leaves behind."""
import json
import re
from html import unescape

import pytest

from app import db
from app.inventory.asset_types import (
    add_choice, add_field, add_type, listed_fields, move, save_choice, save_field, save_type,
)
from app.inventory.ledger import Actor, InventoryError, add_unit
from app.inventory.unit_fields import parse_value, set_model_default, set_unit_value, unit_field_rows
from app.models import ConfigAuditEvent, InvField, InvFieldChoice, InvGearKind, InvUnit, SupplyItem
from tests.inventory.helpers import login, seed_gear_kind

ACTOR = Actor(user_id="test:invadmin")
TYPES = "/inv/admin/asset-types"
LAST = "Every asset already has a Model and a Manufacturer."


@pytest.fixture
def kind(inv):
    made = add_type("Media player")
    inv.laptop.gear_kind_id = made.id
    db.session.commit()
    return made


@pytest.fixture
def admin(client):
    login(client, "test:invadmin")
    return client


def _text(html):
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())


def _post(client, url, **data):
    return _text(client.post(url, data=data, follow_redirects=True).get_data(as_text=True))


def _unit(inv, name="Player 1"):
    unit = add_unit(inv.laptop, None, ACTOR, [], name=name)
    db.session.commit()
    return unit


def _shown(unit):
    db.session.expire_all()
    return {field.name: text for field, text in unit_field_rows(unit)}


def test_build_a_type_and_use_it(admin, inv):
    resp = admin.post(TYPES, data={"name": " Media   player "})
    made = db.session.query(InvGearKind).filter_by(name="Media player").one()
    assert made.code == "MEDIA_PLAYER" and resp.headers["Location"].endswith(f"{TYPES}/{made.id}")
    _post(admin, f"{TYPES}/{made.id}/fields", name="Connection", field_type="CHOICE",
          options="USB\n\n Network \n")
    _post(admin, f"{TYPES}/{made.id}/fields", name="Power", field_type="NUMBER", unit_label="W")
    _post(admin, f"{TYPES}/{made.id}/fields", name="Cable", field_type="TEXT", unit_label="W")
    connection, power, cable = listed_fields(made)
    assert [c.label for c in connection.choices] == ["USB", "Network"] and cable.unit_label is None
    admin.post(f"/inv/admin/items/{inv.laptop.id}/gear-kind", data={"gear_kind_id": made.id})
    unit = _unit(inv)
    page = _post(admin, f"/inv/admin/units/{unit.id}/details",
                 **{f"field_{connection.id}": "Network", f"field_{power.id}": "1,500 w"})
    assert "Connection Network" in page and "Power 1500 W" in page


def test_numbers_go_up_to_999999(kind):
    power = add_field(kind, "Power", "NUMBER", "W")
    assert parse_value(power, "999999")["number_value"] == 999999
    assert parse_value(power, "12 in")["number_value"] == 12
    with pytest.raises(InventoryError, match="at most 999,999"):
        parse_value(power, "1000000")
    with pytest.raises(InventoryError, match="must be a number"):
        parse_value(power, "1,50")


@pytest.mark.parametrize("bad,why", [
    ("  ", "1 to 64 characters"), ("x" * 65, "1 to 64 characters"),
    ("!!!", "at least one letter or number"), ("PLAYER", "already")])
def test_type_and_field_names_are_checked(kind, bad, why):
    other = add_type("Player")
    add_field(kind, "Player", "TEXT", None)
    second = add_field(kind, "Second", "TEXT", None)
    for call in (lambda: add_type(bad), lambda: save_type(kind, bad, True),
                 lambda: add_field(kind, bad, "TEXT", None),
                 lambda: save_field(second, bad, None, True)):
        with pytest.raises(InventoryError, match=why):
            call()
    save_type(other, "player", True)
    assert other.name == "player"


def test_option_names_and_measures_are_checked(kind):
    field = add_field(kind, "Connection", "CHOICE", None, ["USB"])
    add_choice(field, "x" * 32)
    for bad, why in (("", "1 to 32"), ("x" * 33, "1 to 32"), ("usb", "already")):
        with pytest.raises(InventoryError, match=why):
            add_choice(field, bad)
    save_choice(field.choices[0], "USB", False)
    with pytest.raises(InventoryError, match="Turn it back on"):
        add_choice(field, "USB")
    with pytest.raises(InventoryError, match="already"):
        add_field(kind, "Ports", "CHOICE", None, ["A", "a"])
    with pytest.raises(InventoryError, match="16 characters"):
        add_field(kind, "Power", "NUMBER", "w" * 17)
    for bad in ("BOOL", "", "JUNK"):
        with pytest.raises(InventoryError, match="Pick what goes in it"):
            add_field(kind, "Extra", bad, None)


@pytest.mark.parametrize("name", ["Model", " manufacturer ", "BRAND"])
def test_reserved_field_names(kind, name):
    field = add_field(kind, "Maker", "TEXT", None)
    for call in (lambda: add_field(kind, name, "TEXT", None),
                 lambda: save_field(field, name, None, True)):
        with pytest.raises(InventoryError, match=LAST):
            call()


@pytest.mark.parametrize("name", ["Owner", "purchase  date", "Purchase Cost", "name", "Condition",
                                  "Item", "codes", "Notes", "Old notes", "Serial number"])
def test_names_rms_already_uses_are_refused(kind, name):
    with pytest.raises(InventoryError, match="Pick another name"):
        add_field(kind, name, "TEXT", None)


def test_a_reused_name_gets_its_own_code(kind, inv):
    first = add_field(kind, "Color", "TEXT", None)
    unit = _unit(inv)
    set_unit_value(unit, first, "Red")
    save_field(first, "Color", None, False)
    second = add_field(kind, "Color", "TEXT", None)
    assert (first.code, second.code) == ("COLOR", "COLOR_2")
    db.session.expire_all()
    assert [(f.id, text) for f, text in unit_field_rows(unit)] == [(first.id, "Red"), (second.id, "")]
    with pytest.raises(InventoryError, match="already"):
        save_field(first, "Color", None, True)
    long = [add_type("Y" * 40 + end) for end in ("a", "b")]
    assert [k.code for k in long] == ["Y" * 32, "Y" * 30 + "_2"]


def test_a_turned_off_type_stays_on_its_items_only(admin, inv, kind):
    other = SupplyItem(category_id=inv.laptop.category_id, item_name="Invented TV", unit="each",
                       is_serialized=True)
    db.session.add(other)
    save_type(kind, kind.name, False)
    db.session.commit()
    option = f'<option value="{kind.id}"'
    mine = admin.get(f"/inv/admin/items/{inv.laptop.id}?tab=inventory").get_data(as_text=True)
    assert f"{option} selected>Media player (turned off)</option>" in mine
    url = f"/inv/admin/items/{other.id}"
    assert "Media player" not in admin.get(f"{url}?tab=inventory").get_data(as_text=True)
    assert "Pick an asset type from the list." in _post(admin, f"{url}/gear-kind",
                                                        gear_kind_id=kind.id)
    assert "Saved the asset type" in _post(
        admin, f"/inv/admin/items/{inv.laptop.id}/gear-kind", gear_kind_id=kind.id)


def test_turned_off_fields_and_options_stay_readable(admin, inv, kind):
    field = add_field(kind, "Connection", "CHOICE", None, ["USB", "Network"])
    color = add_field(kind, "Color", "TEXT", None)
    unit, blank = _unit(inv), _unit(inv, "Player 2")
    set_unit_value(unit, field, "USB")
    set_unit_value(unit, color, "Red")
    set_model_default(inv.laptop, field, "USB")
    save_choice(field.choices[0], "USB", False)
    save_field(color, "Color", None, False)
    db.session.commit()
    assert _shown(unit) == {"Connection": "USB", "Color": "Red"}
    url = f"/inv/admin/units/{unit.id}"
    page = admin.get(f"{url}?tab=edit").get_data(as_text=True)
    assert '<option value="USB" selected>USB (turned off)</option>' in page
    assert "Details saved." in _post(admin, f"{url}/details", model="M-1",
                                     **{f"field_{field.id}": "USB"})
    assert _shown(unit)["Connection"] == "USB"
    refused = _post(admin, f"/inv/admin/units/{blank.id}/details", **{f"field_{field.id}": "USB"})
    assert "Connection must be one of Network." in refused
    assert "USB (turned off)" in admin.get(
        f"/inv/admin/items/{inv.laptop.id}?tab=inventory").get_data(as_text=True)
    assert _shown(_unit(inv, "Player 3"))["Connection"] == ""


def test_moved_columns_cannot_come_back(admin, inv):
    made = seed_gear_kind("TV", "TV", [("MODEL", "Model", "TEXT", None),
                                       ("BRAND", "Brand", "TEXT", None),
                                       ("SIZE", "Size", "NUMBER", "in")])
    model = made.fields[0]
    model.is_active = False
    db.session.commit()
    assert [f.code for f in listed_fields(made)] == ["SIZE"]
    for path in ("", "/move", "/options"):
        assert admin.post(f"{TYPES}/fields/{model.id}{path}", data={"name": "X"}).status_code == 404
    assert "Brand" not in _text(admin.get(f"{TYPES}/{made.id}").get_data(as_text=True))


def test_kind_of_field_is_fixed(admin, kind):
    field = add_field(kind, "Power", "NUMBER", "W")
    db.session.commit()
    _post(admin, f"{TYPES}/fields/{field.id}", name="Watts", unit_label="kW", is_active="1",
          field_type="TEXT")
    db.session.expire_all()
    assert (field.name, field.unit_label, field.field_type) == ("Watts", "kW", "NUMBER")


def test_order_moves_past_turned_off_rows(kind):
    fields = [add_field(kind, name, "TEXT", None) for name in ("A", "B", "C")]
    for field in fields:
        field.position = 5
    save_field(fields[1], "B", None, False)
    move(fields[2], listed_fields(kind), -1)
    assert [f.name for f in listed_fields(kind)] == ["C", "A", "B"]
    move(fields[2], listed_fields(kind), -1)
    move(fields[0], listed_fields(kind), 1)
    assert [f.name for f in listed_fields(kind)] == ["C", "A", "B"]
    move(fields[2], listed_fields(kind), 1)
    assert [f.name for f in listed_fields(kind)] == ["A", "C", "B"]


def test_options_move_through_the_page(admin, kind):
    field = add_field(kind, "Connection", "CHOICE", None, ["USB", "Network"])
    db.session.commit()
    admin.post(f"{TYPES}/options/{field.choices[1].id}/move", data={"step": "up"})
    db.session.expire_all()
    assert [c.label for c in field.choices] == ["Network", "USB"]
    _post(admin, f"{TYPES}/options/{field.choices[0].id}", label="Ethernet", is_active="1")
    _post(admin, f"{TYPES}/fields/{field.id}/options", label="HDMI")
    db.session.expire_all()
    assert [c.label for c in field.choices] == ["Ethernet", "USB", "HDMI"]


def test_pages_say_what_is_used_and_what_is_off(admin, inv, kind):
    power = add_field(kind, "Power", "NUMBER", "W")
    color = add_field(kind, "Color", "TEXT", None)
    save_field(color, "Color", None, False)
    for name in ("Player 1", "Player 2"):
        set_unit_value(_unit(inv, name), power, "5")
    add_type("Spare")
    db.session.commit()
    listing = admin.get(TYPES).get_data(as_text=True)
    rows = {re.search(r">([^<]+)</a>", r)[1]: _text("<tr" + r)
            for r in listing.split('<tr class="type-row"')[1:]}
    assert "1 item" in rows["Media player"] and "Power" in rows["Media player"]
    assert "Color" not in rows["Media player"] and "0 items" in rows["Spare"]
    page = _text(admin.get(f"{TYPES}/{kind.id}").get_data(as_text=True))
    assert "2 assets have this" in page and "Turned off" in page
    assert "Not listed: model, manufacturer" in page


def test_only_admins(client, kind):
    field = add_field(kind, "Connection", "CHOICE", None, ["USB"])
    db.session.commit()
    login(client, "test:operator")
    option = field.choices[0].id
    for path in ("", f"/{kind.id}"):
        assert client.get(TYPES + path).status_code == 403
    for path in ("", f"/{kind.id}", f"/{kind.id}/fields", f"/fields/{field.id}",
                 f"/fields/{field.id}/move", f"/fields/{field.id}/options",
                 f"/options/{option}", f"/options/{option}/move"):
        assert client.post(TYPES + path, data={"name": "X", "label": "X"}).status_code == 403


def test_changes_are_logged(admin, kind):
    def last(count):
        rows = (db.session.query(ConfigAuditEvent)
                .filter(ConfigAuditEvent.entity_type.like("inv_asset_%"))
                .order_by(ConfigAuditEvent.id).all())
        assert len(rows) == count and rows[-1].created_by_user_id == "test:invadmin"
        return rows[-1].entity_type, rows[-1].action, json.loads(rows[-1].changes_json)

    _post(admin, f"{TYPES}/{kind.id}", name="Player", is_active="1")
    assert last(1) == ("inv_asset_type", "UPDATE", {"name": {"old": "Media player", "new": "Player"}})
    _post(admin, f"{TYPES}/{kind.id}", name="Player", is_active="1")
    _post(admin, f"{TYPES}/{kind.id}/fields", name="Connection", field_type="CHOICE", options="USB\nNet")
    entity, action, changes = last(2)
    assert (entity, action) == ("inv_asset_field", "CREATE")
    assert changes["name"] == {"old": None, "new": "Connection"}
    assert changes["options"] == {"old": None, "new": ["USB", "Net"]}
    field = db.session.query(InvField).one()
    _post(admin, f"{TYPES}/fields/{field.id}", name="Connection")
    assert last(3)[2] == {"is_active": {"old": True, "new": False}}
    option = db.session.query(InvFieldChoice).filter_by(label="Net").one()
    _post(admin, f"{TYPES}/options/{option.id}/move", step="up")
    assert last(4)[2] == {"order": {"old": ["USB", "Net"], "new": ["Net", "USB"]}}


def test_two_admins_adding_the_same_name_get_a_message(admin, inv, monkeypatch):
    from app.inventory import asset_types
    add_type("Media player")
    db.session.commit()
    monkeypatch.setattr(asset_types, "_free_code", lambda name, taken: "MEDIA_PLAYER")
    monkeypatch.setattr(asset_types, "_clash", lambda name, rows: None)
    assert "Someone else just changed this" in _post(admin, TYPES, name="Media player")


def test_an_item_with_no_type_points_to_the_types_page(admin, inv):
    page = admin.get(f"/inv/admin/items/{inv.laptop.id}?tab=inventory").get_data(as_text=True)
    assert f'href="{TYPES}"' in page


@pytest.mark.parametrize("name", ["Model #", "Brand?", "manufacturer:"])
def test_punctuation_does_not_hide_a_built_in_name(kind, name):
    with pytest.raises(InventoryError, match="already has a Model"):
        add_field(kind, name, "TEXT", None)


def test_history_tells_same_named_details_apart(admin, inv, kind):
    old = add_field(kind, "Size", "TEXT", None)
    unit = _unit(inv)
    set_unit_value(unit, old, "small")
    save_field(old, "Size", None, False)
    new = add_field(kind, "Size", "TEXT", None)
    move(new, listed_fields(kind), -1)
    db.session.commit()
    url = f"/inv/admin/units/{unit.id}"
    page = _post(admin, f"{url}/details", name="Player 1",
                 **{f"field_{old.id}": "small", f"field_{new.id}": "large"})
    assert "changed the size from none to large" in page
    page = _post(admin, f"{url}/details", name="Player 1",
                 **{f"field_{old.id}": "tiny", f"field_{new.id}": "huge"})
    assert "from large to huge" in page and "from small to tiny" in page


def test_a_refused_detail_keeps_what_was_typed(admin, kind):
    page = admin.post(f"{TYPES}/{kind.id}/fields", data={
        "name": "Mount", "field_type": "CHOICE", "options": "Wall\nFloor\nwall"},
        follow_redirects=True).get_data(as_text=True)
    assert "There is already one called Wall" in page
    assert re.search(r'href="/inv/admin/asset-types"[^>]*aria-current', page)
    form = page.split('id="add-field"', 1)[1].split("</form>", 1)[0]
    assert 'value="Mount"' in form and "Wall\nFloor\nwall" in form
    assert '<option value="CHOICE" selected>' in form
    assert db.session.query(InvField).filter_by(gear_kind_id=kind.id).count() == 0
