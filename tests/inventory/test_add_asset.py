"""Add one asset by hand, from Assets."""
import os
import re
import shutil
import subprocess

import pytest

from app import db
from app.inventory.asset_types import add_field, save_choice
from app.inventory.unit_fields import set_model_default, unit_field_rows
from app.models import Department, InvContainer, InvLabelCode, InvPrintJob, InvUnit
from tests.inventory.helpers import login, route_printer, seed_gear_kind

URL = "/inv/admin/units/new"
STATIC = os.path.join(os.path.dirname(__file__), "..", "..", "app", "static", "inventory")


@pytest.fixture
def tv(inv):
    kind = seed_gear_kind("TV", "TV", [("SIZE", "Size", "NUMBER", "in"),
                                       ("PLUG", "Plug", "TEXT", None)])
    inv.laptop.gear_kind_id = kind.id
    db.session.commit()
    return kind


@pytest.fixture
def admin(client, inv):
    login(client, "test:invadmin")
    return client


def _post(client, item, token="aaaa1111", **form):
    form = {"item_id": item.id, "shown_item": item.id, "page_token": token, **form}
    return client.post(URL, data=form, follow_redirects=True)


def _page(response):
    return response.get_data(as_text=True)


def _value(page, name):
    return re.search(rf'<input[^>]*name="{name}" value="([^"]*)"', page).group(1)


def _numbers(unit):
    return {i.kind: i.value for i in unit.identifiers}


def test_add_with_only_an_item(admin, inv):
    response = _post(admin, inv.laptop)
    unit = db.session.query(InvUnit).one()
    assert response.request.path == f"/inv/admin/units/{unit.id}"
    assert set(_numbers(unit)) == {"FESTOPS_LABEL"}
    assert unit.owner_department_id is None and unit.current_container_id is None
    assert unit.created_by_user_id == "test:invadmin"
    assert db.session.query(InvPrintJob).count() == 0


def test_add_with_everything(admin, inv, tv):
    owner = Department(code="ARCADE", name="Arcade", is_active=True)
    place = InvContainer(kind_id=inv.kinds["PALLET"].id, name="Invented pallet", label_code="C001")
    db.session.add_all([owner, place])
    db.session.commit()
    size, plug = tv.fields
    page = _page(_post(
        admin, inv.laptop, owner_department_id=owner.id, name="Lobby 1", tag="FEST00001",
        serial="S000001", mac="00:00:5e:00:53:01", model="M-1", manufacturer="Maker A",
        purchase_date="3/2024", purchase_cost="10", place_id=place.id,
        **{f"field_{size.id}": "50", f"field_{plug.id}": "Long"}))
    unit = db.session.query(InvUnit).one()
    assert (unit.name, unit.model, unit.manufacturer, unit.purchase_date, unit.purchase_cost_cents) \
        == ("Lobby 1", "M-1", "Maker A", "2024-03", 1000)
    assert unit.owner_department_id == owner.id and unit.current_container_id == place.id
    assert set(_numbers(unit)) == {"FESTOPS_LABEL", "MAGFEST_TAG", "SERIAL", "MAC"}
    assert [text for _, text in unit_field_rows(unit)] == ["50 in", "Long"]
    for shown in ("Lobby 1", "FEST00001", "S000001", "Arcade", "$10.00", "50 in", "added it"):
        assert shown in page


def test_save_and_add_another(admin, inv, tv):
    place = InvContainer(kind_id=inv.kinds["PALLET"].id, name="Invented pallet", label_code="C001")
    db.session.add(place)
    db.session.commit()
    size = tv.fields[0]
    response = _post(admin, inv.laptop, another="1", name="Lobby 1", serial="S000001", model="M-1",
                     manufacturer="Maker A", purchase_date="3/2024", purchase_cost="10",
                     place_id=place.id, **{f"field_{size.id}": "50"})
    page = _page(response)
    assert response.request.path == URL
    assert "Added" in page
    assert [_value(page, n) for n in ("model", "manufacturer", "purchase_date", "purchase_cost")] \
        == ["M-1", "Maker A", "3/2024", "$10.00"]
    assert [_value(page, n) for n in ("name", "tag", "serial", "mac", f"field_{size.id}")] == [""] * 5
    assert f'<option value="{inv.laptop.id}" selected>' in page
    assert f'<option value="{place.id}" selected>' in page
    assert _value(page, "page_token") != "aaaa1111"


def test_a_refusal_keeps_what_was_typed(admin, inv, tv):
    _post(admin, inv.laptop, serial="S000001")
    held = db.session.query(InvUnit).one()
    size = tv.fields[0]
    page = _page(_post(admin, inv.laptop, token="bbbb2222", serial="S000001", name="Lobby 2",
                       model="M-1", **{f"field_{size.id}": "50"}))
    assert "Already received" in page and f'href="/inv/admin/units/{held.id}"' in page
    assert [_value(page, n) for n in ("serial", "name", "model", f"field_{size.id}")] \
        == ["S000001", "Lobby 2", "M-1", "50"]
    assert db.session.query(InvUnit).count() == 1


@pytest.mark.parametrize("bad", [
    {"mac": "nope"}, {"size": "big"}, {"purchase_date": "soon"}, {"name": "x" * 65},
    {"purchase_cost": "lots"}, {"place_id": "999"}, {"owner_department_id": "999"}])
def test_one_bad_value_makes_nothing(admin, inv, tv, bad):
    form = {(f"field_{tv.fields[0].id}" if k == "size" else k): v for k, v in bad.items()}
    page = _page(_post(admin, inv.laptop, serial="S000001", **form))
    assert 'role="alert"' in page
    assert _value(page, "serial") == "S000001"
    assert db.session.query(InvUnit).count() == 0
    assert db.session.query(InvLabelCode).count() == 0


def test_a_double_tap_makes_one(admin, inv):
    first = _post(admin, inv.laptop)
    second = _post(admin, inv.laptop)
    assert db.session.query(InvUnit).count() == 1
    assert first.request.path == second.request.path
    assert "already saved" in _page(second)


def test_print_is_off_unless_ticked(admin, inv):
    page = _page(_post(admin, inv.laptop, print_label="1", model="M-1"))
    assert 'role="alert"' in page and db.session.query(InvUnit).count() == 0
    assert re.search(r'name="print_label"[^>]* checked', page)
    route_printer("OWNED_UNIT")
    db.session.commit()
    _post(admin, inv.laptop, print_label="1", model="M-1")
    job = db.session.query(InvPrintJob).one()
    assert "M-1" in str(job.fields)


def test_choosing_an_item_shows_its_fields(admin, inv, tv):
    page = _page(admin.post(URL, data={"item_id": inv.laptop.id, "shown_item": "",
                                       "choose_item": "1", "name": "Lobby 1", "model": "M-1",
                                       "page_token": "aaaa1111"}))
    assert "From the TV type" in page and f'name="field_{tv.fields[0].id}"' in page
    assert _value(page, "name") == "Lobby 1" and _value(page, "model") == "M-1"
    assert db.session.query(InvUnit).count() == 0


def test_an_item_changed_without_its_fields_shown_is_not_saved_yet(admin, inv, tv):
    page = _page(admin.post(URL, data={"item_id": inv.laptop.id, "shown_item": inv.wap.id,
                                       "page_token": "aaaa1111"}))
    assert "From the TV type" in page and 'role="alert"' in page
    assert db.session.query(InvUnit).count() == 0


def test_item_defaults_are_filled_in_and_can_be_cleared(admin, inv, tv):
    size = tv.fields[0]
    set_model_default(inv.laptop, size, "50")
    inv.wap.gear_kind_id = tv.id
    set_model_default(inv.wap, size, "65")
    db.session.commit()
    name = f"field_{size.id}"
    assert _value(_page(admin.get(f"{URL}?item_id={inv.laptop.id}")), name) == "50"

    def switch(typed):
        return _value(_page(admin.post(URL, data={
            "item_id": inv.wap.id, "shown_item": inv.laptop.id, "choose_item": "1",
            "page_token": "aaaa1111", name: typed})), name)
    assert switch("50") == "65"
    assert switch("43") == "43"
    _post(admin, inv.laptop, **{name: ""})
    assert unit_field_rows(db.session.query(InvUnit).one())[0][1] == ""


def test_an_item_that_needs_a_tag_says_so(admin, inv):
    inv.laptop.needs_asset_tag = True
    db.session.commit()
    assert "This item needs an asset tag" in _page(admin.get(f"{URL}?item_id={inv.laptop.id}"))
    _post(admin, inv.laptop)
    assert db.session.query(InvUnit).count() == 1


def test_operator_adds_without_cost(client, inv):
    login(client, "test:operator")
    page = _page(client.get(f"{URL}?item_id={inv.laptop.id}"))
    assert "cost" not in page.split('id="asset-new"', 1)[1].split("</form>", 1)[0].lower()
    _post(client, inv.laptop, purchase_cost="10")
    unit = db.session.query(InvUnit).one()
    assert unit.purchase_cost_cents is None
    unit.purchase_cost_cents = 1000
    db.session.commit()
    assert "$10.00" not in _page(client.get(f"{URL}?like={unit.id}"))


def test_counted_and_inactive_items_are_refused(admin, inv):
    inv.wap.is_active = False
    db.session.commit()
    page = _page(admin.get(f"{URL}?item_id={inv.pens.id}"))
    assert "Blue Pen" not in page and "Wireless Access Point" not in page
    for item in (inv.pens, inv.wap):
        assert 'role="alert"' in _page(_post(admin, item))
    assert 'role="alert"' in _page(admin.post(URL, data={"page_token": "aaaa1111"}))
    assert db.session.query(InvUnit).count() == 0


def test_the_list_and_the_item_page_link_here(admin, inv):
    assert f'href="{URL}"' in _page(admin.get("/inv/admin/units"))
    page = _page(admin.get(f"/inv/admin/items/{inv.laptop.id}?tab=assets"))
    assert f'href="{URL}?item_id={inv.laptop.id}"' in page


def test_outsiders_cannot_add(client, inv):
    login(client, "test:nobody")
    assert client.get(URL).status_code == 403
    assert client.post(URL).status_code == 403


SCRIPT = r"""
const assert = require('assert');
function box(name, type, scan) {
  return {name, type, dataset: scan ? {scan: ''} : {}, hidden: false, on: {},
          focus() { focused = name; }, addEventListener(e, f) { this.on[e] = f; },
          click() { clicked.push(this.type); }};
}
let focused = null;
const clicked = [];
const els = [box('csrf_token', 'hidden'), box('item_id', 'select-one'), box('choose_item', 'submit'),
             box('tag', 'text', true), box('serial', 'text', true), box('mac', 'text', true),
             box('place_id', 'select-one')];
const form = {elements: els, on: {}, addEventListener(e, f) { this.on[e] = f; }};
els.forEach((el) => { els[el.name] = el; });
globalThis.document = {getElementById: () => form};
require(process.env.ASSET_NEW_JS);
assert.strictEqual(els.choose_item.hidden, true);
assert.strictEqual(els.choose_item.type, 'button');
function enter(target, key) {
  let stopped = false;
  form.on.keydown({key: key || 'Enter', target, preventDefault() { stopped = true; }});
  return stopped;
}
for (const [from, to] of [['tag', 'serial'], ['serial', 'mac'], ['mac', 'place_id']]) {
  assert.strictEqual(enter(els[from]), true);
  assert.strictEqual(focused, to);
}
assert.strictEqual(enter(els.item_id), false);
assert.strictEqual(enter(els.tag, 'a'), false);
els.item_id.on.change();
assert.deepStrictEqual(clicked, ['submit']);
assert.strictEqual(els.choose_item.type, 'button');
console.log('asset ok');
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_enter_in_a_number_box_moves_on(tmp_path):
    """Runs the page script on a stub DOM under node; it does not drive a browser."""
    path = tmp_path / "asset_new_check.js"
    path.write_text(SCRIPT)
    result = subprocess.run(
        ["node", str(path)], capture_output=True, text=True,
        env={**os.environ, "ASSET_NEW_JS": os.path.abspath(os.path.join(STATIC, "asset_new.js"))})
    assert result.returncode == 0, result.stderr
    assert "asset ok" in result.stdout


def test_someone_who_cannot_add_sees_no_link(client, inv, supply_admin):
    login(client, "test:supplyadmin")
    page = client.get(f"/inv/admin/items/{inv.laptop.id}?tab=assets")
    assert page.status_code == 200 and URL not in _page(page)


def test_a_turned_off_default_starts_blank(admin, inv):
    kind = seed_gear_kind("TV", "TV", [("SIZE", "Size", "NUMBER", "in")])
    color = add_field(kind, "Color", "CHOICE", None, ["Red", "Blue"])
    inv.laptop.gear_kind_id = kind.id
    set_model_default(inv.laptop, color, "Red")
    save_choice(color.choices[0], "Red", False)
    db.session.commit()
    page = _page(admin.get(f"{URL}?item_id={inv.laptop.id}"))
    assert f'name="field_{color.id}"' in page and "turned off)" not in page


def test_two_people_saving_one_name_get_a_message(admin, inv, monkeypatch):
    from app.inventory import names
    _post(admin, inv.laptop, name="Lobby 1")
    monkeypatch.setattr(names, "_holder", lambda unit, key: None)
    page = _page(_post(admin, inv.laptop, token="bbbb2222", name="lobby 1"))
    assert "lobby 1 is already the name of another asset." in page
    assert db.session.query(InvUnit).count() == 1
