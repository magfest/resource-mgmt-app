"""Owner, model, manufacturer and purchase details on an asset."""
import csv
import io
import re
from html import unescape

import pytest

from app import db
from app.inventory.asset_details import (
    owner_choices, owner_name, parse_cost, parse_purchase_date, show_cost, show_purchase_date,
)
from app.inventory.ledger import Actor, InventoryError, add_unit
from app.inventory.printing import fields_for_unit
from app.inventory.unit_fields import details_line
from app.models import Department, EventCycle, InvRentalLine, InvRentalOrder, InvUnit
from tests.inventory.helpers import login, seed_gear_kind

ACTOR = Actor(user_id="test:invadmin")


@pytest.mark.parametrize("raw,stored,shown", [
    ("2024", "2024", "2024"), ("2024-03", "2024-03", "Mar 2024"),
    ("3/2024", "2024-03", "Mar 2024"), ("2024-03-15", "2024-03-15", "Mar 15, 2024"),
    ("3/15/2024", "2024-03-15", "Mar 15, 2024"), ("  ", None, "")])
def test_purchase_dates(raw, stored, shown):
    assert parse_purchase_date(raw) == stored
    assert show_purchase_date(stored) == shown


@pytest.mark.parametrize("raw", ["24", "2024-13", "2024-02-30", "1899", "2100", "soon", "²024"])
def test_bad_purchase_dates_are_refused(raw):
    with pytest.raises(InventoryError, match="such as 2024, 3/2024 or 3/15/2024"):
        parse_purchase_date(raw)


@pytest.mark.parametrize("raw,cents", [("1,249.99", 124999), ("$80", 8000), ("0", 0), ("", None)])
def test_costs(raw, cents):
    assert parse_cost(raw) == cents


@pytest.mark.parametrize("raw", ["-1", "1.999", "NaN", "abc", "10000001", "1e3", "Infinity"])
def test_bad_costs_are_refused(raw):
    with pytest.raises(InventoryError):
        parse_cost(raw)


def test_cost_is_shown_as_money():
    assert show_cost(124999) == "$1,249.99" and show_cost(0) == "$0.00" and show_cost(None) == ""


@pytest.fixture
def depts(inv):
    made = {name: Department(code=name.upper().replace(" ", "_"), name=name, is_active=True)
            for name in ("Arcade", "FestOps", "Consoles")}
    db.session.add_all(made.values())
    db.session.commit()
    return made


@pytest.fixture
def unit(inv):
    made = add_unit(inv.laptop, None, ACTOR, [("FESTOPS_LABEL", "A001")], name="Invented 1")
    db.session.commit()
    return made


@pytest.fixture
def rental(inv):
    event = EventCycle(code="TST27", name="Test 2027", is_active=True)
    db.session.add(event)
    db.session.flush()
    order = InvRentalOrder(event_cycle_id=event.id, vendor_name="Vendor A", vendor_key="vendor a")
    db.session.add(order)
    db.session.flush()
    line = InvRentalLine(order_id=order.id, item_id=inv.laptop.id, model="Rented model",
                         expected_count=2, scan_mode="TAG")
    db.session.add(line)
    db.session.flush()
    made = add_unit(inv.laptop, None, ACTOR, [], name="Rented 1", rental_line=line)
    db.session.commit()
    return made


def _url(unit, tab=None):
    return f"/inv/admin/units/{unit.id}" + (f"?tab={tab}" if tab else "")


def _text(client, path):
    html = client.get(path).get_data(as_text=True)
    html = re.sub(r"<(script|style).*?</\1>", " ", html, flags=re.S)
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())


def _save(client, unit, **form):
    return client.post(_url(unit) + "/details", data={"name": unit.name or "", **form},
                       follow_redirects=True).get_data(as_text=True)


def _csv(client, **args):
    data = client.get("/inv/admin/units", query_string={"format": "csv", **args}).get_data(as_text=True)
    return list(csv.DictReader(io.StringIO(data)))


def test_owner_choices_leave_out_festops_and_inactive(depts):
    depts["Consoles"].is_active = False
    db.session.commit()
    assert [d.name for d in owner_choices()] == ["Arcade"]


def test_owner_shows_and_changes(client, unit, depts):
    login(client, "test:invadmin")
    assert "Who owns it FestOps" in _text(client, _url(unit))
    _save(client, unit, owner_department_id=depts["Arcade"].id)
    text = _text(client, _url(unit))
    assert "Who owns it Arcade" in text
    assert "changed the owner from FestOps to Arcade" in text
    _save(client, unit, owner_department_id="")
    assert "Who owns it FestOps" in _text(client, _url(unit))


def test_an_unknown_owner_is_refused(client, unit, depts):
    login(client, "test:invadmin")
    for bad in ("99999", "x", str(depts["FestOps"].id)):
        assert "Pick an owner from the list." in _save(client, unit, owner_department_id=bad)
    assert owner_name(db.session.get(InvUnit, unit.id)) == "FestOps"


def test_a_rental_shows_its_vendor_and_takes_no_owner(client, rental, depts):
    login(client, "test:invadmin")
    assert "Who owns it Vendor A Rented" in _text(client, _url(rental))
    assert 'name="owner_department_id"' not in client.get(_url(rental, "edit")).get_data(as_text=True)
    assert "A rented asset belongs to its vendor." in _save(
        client, rental, owner_department_id=depts["Arcade"].id)
    db.session.expire_all()
    assert rental.owner_department_id is None and owner_name(rental) is None


def test_an_inactive_owner_stays_picked(client, unit, depts):
    login(client, "test:invadmin")
    arcade = depts["Arcade"]
    _save(client, unit, owner_department_id=arcade.id)
    db.session.get(Department, arcade.id).is_active = False
    db.session.commit()
    page = client.get(_url(unit, "edit")).get_data(as_text=True)
    assert f'<option value="{arcade.id}" selected>Arcade</option>' in page
    _save(client, unit, owner_department_id=arcade.id, model="M-250")
    db.session.expire_all()
    assert owner_name(unit) == "Arcade" and unit.model == "M-250"


def test_operators_never_see_cost(client, unit):
    login(client, "test:invadmin")
    _save(client, unit, purchase_cost="1,249.99")
    _save(client, unit, purchase_cost="1,300")
    text = _text(client, _url(unit))
    assert "$1,300.00" in text and "$1,249.99" in text
    assert _csv(client)[0]["Purchase cost"] == "1300.00"
    login(client, "test:operator")
    for page in (client.get(_url(unit)), client.get(_url(unit, "edit")),
                 client.get("/inv/admin/units?format=csv")):
        body = page.get_data(as_text=True)
        for hidden in ("1,249.99", "1,300", "124999", "1300.00", "cost"):
            assert hidden not in body.casefold(), hidden


def test_one_bad_detail_saves_nothing(client, unit):
    login(client, "test:invadmin")
    page = _save(client, unit, model="M-250", purchase_date="soon")
    assert "such as 2024, 3/2024 or 3/15/2024" in page
    db.session.expire_all()
    assert unit.model is None


def test_details_absent_from_the_form_are_left_alone(client, unit):
    login(client, "test:invadmin")
    _save(client, unit, model="M-250", manufacturer="Vendor A", purchase_date="3/2024",
          purchase_cost="80")
    _save(client, unit, manufacturer="Vendor B")
    db.session.expire_all()
    assert (unit.model, unit.manufacturer, unit.purchase_date, unit.purchase_cost_cents) == (
        "M-250", "Vendor B", "2024-03", 8000)


def test_model_is_on_label_card_search_and_csv(client, unit):
    from app.inventory.cards import _unit_card
    login(client, "test:invadmin")
    _save(client, unit, model="M-250", manufacturer="Vendor A", purchase_date="3/2024")
    db.session.expire_all()
    assert ["Model", "M-250"] in fields_for_unit(unit)["rows"]
    assert _unit_card(unit)["fields"][:2] == [["Manufacturer", "Vendor A"], ["Model", "M-250"]]
    for q in ("m-25", "vendor a"):
        assert [r["Name"] for r in _csv(client, q=q)] == ["Invented 1"]
    row = _csv(client)[0]
    assert (row["Owner"], row["Model number"], row["Manufacturer"], row["Purchase date"]) == (
        "FestOps", "M-250", "Vendor A", "2024-03")


def test_rental_line_model_is_the_fallback(client, rental):
    login(client, "test:invadmin")
    assert _text(client, _url(rental)).count("Model Rented model") == 1
    assert _csv(client, q="rented mod")[0]["Model number"] == "Rented model"
    _save(client, rental, model="Own model")
    text = _text(client, _url(rental))
    assert "Model Own model" in text and "Model Rented model" not in text


def test_details_line_starts_with_maker_and_model(inv, unit):
    from app.inventory.unit_fields import set_unit_value
    kind = seed_gear_kind("TV", "TV", [("SIZE", "Size", "NUMBER", "in"),
                                       ("HDMI", "HDMI", "TEXT", None)])
    inv.laptop.gear_kind_id = kind.id
    unit.manufacturer, unit.model = "Lenovo", "M70q"
    db.session.flush()
    set_unit_value(unit, kind.fields[0], "50")
    set_unit_value(unit, kind.fields[1], "two")
    assert details_line(unit) == "Lenovo, M70q, 50 in"


def test_page_names_what_is_not_recorded(client, inv, unit):
    kind = seed_gear_kind("TV", "TV", [("SIZE", "Size", "NUMBER", "in")])
    inv.laptop.gear_kind_id = kind.id
    db.session.commit()
    blank = r'<dt>([^<]*)</dt><dd><span class="muted">Not recorded</span></dd>'
    login(client, "test:operator")
    page = client.get(_url(unit)).get_data(as_text=True)
    assert re.findall(blank, page) == [
        "Manufacturer", "Model", "Purchase date", "Size", "Asset tag", "Serial number",
        "MAC address"]
    assert "An inventory admin can add what is not recorded." in page
    assert "Purchase cost" not in page
    login(client, "test:invadmin")
    page = client.get(_url(unit)).get_data(as_text=True)
    assert "Purchase cost" in re.findall(blank, page) and "Edit details" in page


def test_history_says_how_much_it_shows(client, unit):
    from app.inventory.audit import ACTION_CONDITION, record_unit_change
    login(client, "test:operator")
    assert "Showing all 1." in _text(client, _url(unit))
    for _ in range(12):
        record_unit_change(unit.id, ACTION_CONDITION,
                           {"condition": {"old": "REPAIR", "new": "LOST"}}, "test:invadmin")
    db.session.commit()
    assert "Showing the newest 10 of 13." in _text(client, _url(unit))


def test_names_sort_as_people_count(client, inv):
    for name in ("TV 10", "TV 2", "tv 1", "Cable 9"):
        add_unit(inv.laptop, None, ACTOR, [], name=name)
    db.session.commit()
    login(client, "test:operator")
    assert [r["Name"] for r in _csv(client)] == ["Cable 9", "tv 1", "TV 2", "TV 10"]


def test_sort_key_survives_any_name():
    from app.models.inventory import name_sort_key
    assert name_sort_key(None) is None
    assert len(name_sort_key("1a" * 32)) <= InvUnit.name_sort.type.length
    assert name_sort_key("tv 007") == name_sort_key("tv 7")


@pytest.mark.parametrize("raw,stored", [("2024", "2024"), ("2024-03", "2024-03"),
                                        ("2024-03-05", "2024-03-05")])
def test_saving_the_edit_form_as_shown_changes_nothing(client, unit, raw, stored):
    login(client, "test:invadmin")
    _save(client, unit, purchase_date=raw, purchase_cost="1,249.99", model="M-250")
    page = client.get(_url(unit, "edit")).get_data(as_text=True)
    form = page.split('/details"', 1)[1].split("</form>", 1)[0]
    shown = {name: unescape(value) for name, value in re.findall(
        r'<input type="text"[^>]*name="(\w+)" value="([^"]*)"', form)}
    assert shown["purchase_date"] and shown["purchase_cost"]
    assert "Details saved." in _save(client, unit, **{k: v for k, v in shown.items() if k != "name"})
    db.session.expire_all()
    assert (unit.purchase_date, unit.purchase_cost_cents, unit.model) == (stored, 124999, "M-250")


def test_the_edit_form_says_which_details_come_from_the_type(client, unit, inv):
    kind = seed_gear_kind("LAPTOP", "Laptop", [("OS", "System", "TEXT", None),
                                               ("RAM", "Memory", "TEXT", None)])
    inv.laptop.gear_kind_id = kind.id
    db.session.commit()
    login(client, "test:invadmin")
    page = client.get(_url(unit, "edit")).get_data(as_text=True)
    lines = re.findall(r'<h3 class="inv-line">([^<]*)</h3>', page)
    assert lines == ["Every asset", "From the Laptop type"]
    assert page.index('name="model"') < page.index("From the Laptop type") < page.index(">System")
