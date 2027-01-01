"""Assets list: filters, what it leaves out, and setting one owner for many assets."""
import csv
import io
import re
from html import unescape

import pytest

from app import db
from app.inventory.ledger import Actor, add_unit
from app.inventory.tree import contained_ids
from app.inventory.unit_fields import set_unit_value
from app.models import ConfigAuditEvent, Department, InvUnit, SupplyItem
from tests.inventory.helpers import login, make_container, seed_gear_kind
from tests.inventory.test_admin_units import _check, _selects, _since

ACTOR = Actor(user_id="test:invadmin")
LIST = "/inv/admin/units"
OWNER = "/inv/admin/units/owner"


def _asset(item, name, place=None, **columns):
    unit = add_unit(item, place, ACTOR, [], name=name)
    for column, value in columns.items():
        setattr(unit, column, value)
    return unit


@pytest.fixture
def stock(inv):
    """A pallet holding a tote, a shelf, two items and every kind of owner."""
    arcade = Department(code="ARCADE", name="Arcade", is_active=True)
    db.session.add(arcade)
    kind = seed_gear_kind("TV", "TV", [("HDMI", "HDMI", "BOOL", None)])
    inv.arcade = arcade
    inv.tv = SupplyItem(category_id=inv.laptop.category_id, item_name="Invented TV", unit="each",
                        is_serialized=True, gear_kind_id=kind.id)
    db.session.add(inv.tv)
    db.session.flush()
    inv.hdmi = kind.fields[0]
    inv.pallet = make_container(inv, "C2A1", kind="PALLET", name="TV pallet")
    inv.tote = make_container(inv, "C2A2", kind="BIN", name="Cables", parent=inv.pallet)
    inv.shelf = make_container(inv, "C2A3", kind="BIN", name="Shelf")
    _asset(inv.tv, "TV 1", inv.pallet, owner_department_id=arcade.id, model="M-250")
    set_unit_value(_asset(inv.tv, "TV 2", inv.tote), inv.hdmi, "yes")
    _asset(inv.laptop, "Laptop 1", inv.tote)
    _asset(inv.laptop, "Laptop 2", inv.shelf, owner_department_id=arcade.id)
    _asset(inv.laptop, "Laptop 3")
    _asset(inv.laptop, "Rental 1", inv.tote, ownership="RENTED", vendor_name="Vendor A")
    _asset(inv.laptop, "Old 1", inv.shelf, condition="RETIRED")
    db.session.commit()
    return inv


def _get(client, **args):
    return client.get(LIST, query_string=args).get_data(as_text=True)


def _names(client, **args):
    return re.findall(r'class="asset-name" href="[^"]*">([^<]*)</a>', _get(client, **args))


def _text(html):
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())


def test_contained_ids_go_all_the_way_down_and_survive_a_loop(stock):
    assert contained_ids(stock.pallet) == {stock.pallet.id, stock.tote.id}
    stock.pallet.parent_id = stock.tote.id
    db.session.flush()
    assert contained_ids(stock.pallet) == {stock.pallet.id, stock.tote.id}


def test_filter_by_item_place_and_owner(client, stock):
    login(client, "test:operator")
    assert _names(client, item=stock.tv.id) == ["TV 1", "TV 2"]
    assert _names(client, place=stock.pallet.id) == ["Laptop 1", "Rental 1", "TV 1", "TV 2"]
    assert _names(client, place=stock.tote.id) == ["Laptop 1", "Rental 1", "TV 2"]
    assert _names(client, place="none") == ["Laptop 3"]
    assert _names(client, owner=stock.arcade.id) == ["Laptop 2", "TV 1"]
    assert _names(client, owner="festops") == ["Laptop 1", "Laptop 3", "TV 2"]
    assert _names(client, owner="rented") == ["Rental 1"]
    assert _names(client, item=stock.tv.id, place=stock.pallet.id, owner="festops", q="tv",
                  kind="TV", **{f"f_{stock.hdmi.id}": "yes"}) == ["TV 2"]


@pytest.mark.parametrize("name", ["item", "place", "owner", "show", "kind"])
def test_an_unknown_answer_is_dropped(client, stock, name):
    login(client, "test:operator")
    for junk in ("99999", "²", "9" * 40, "nope"):
        page = _get(client, **{name: junk})
        assert page.count('class="asset-name"') == 6 and 'class="inv-chip"' not in page


def test_a_location_choice_starts_with_its_own_name(client, stock):
    login(client, "test:operator")
    page = _get(client)
    assert ">C2A2 Cables, in TV pallet</option>" in page and ">C2A1 TV pallet</option>" in page


def test_an_inactive_department_stays_a_choice_while_it_owns_something(client, stock):
    stock.arcade.is_active = False
    db.session.commit()
    login(client, "test:operator")
    assert _names(client, owner=stock.arcade.id) == ["Laptop 2", "TV 1"]


def test_status_filter(client, stock):
    def make(name, condition):
        return _asset(stock.laptop, name, condition=condition)
    make("Fix 1", "REPAIR"), make("Lost 1", "LOST"), make("Found 1", "FOUND")
    db.session.commit()
    tv1 = db.session.query(InvUnit).filter_by(name="TV 1").one()
    tv2 = db.session.query(InvUnit).filter_by(name="TV 2").one()
    _check(tv1, 2, "FAILED_CHECK")
    _check(tv2, 2)
    login(client, "test:operator")
    assert "Old 1" not in _names(client)
    assert _names(client, show="in_service") == [
        "Laptop 1", "Laptop 2", "Laptop 3", "Rental 1", "TV 1", "TV 2"]
    assert _names(client, show="repair") == ["Fix 1"]
    assert _names(client, show="lost") == ["Lost 1"]
    assert _names(client, show="found") == ["Found 1"]
    assert _names(client, show="retired") == ["Old 1"]
    assert _names(client, show="broken") == ["TV 1"]
    assert _names(client, show="checked", since=_since(10)) == ["TV 1", "TV 2"]
    assert _names(client, show="not_checked", since=_since(10)) == [
        "Fix 1", "Laptop 1", "Laptop 2", "Laptop 3"]
    assert 'value="repair" selected' in _get(client, show="repair")


def test_says_what_is_not_shown(client, stock):
    login(client, "test:operator")
    text = _text(_get(client))
    assert "Showing all 6 assets." in text and "Not shown: 1 retired asset ( show retired )." in text
    assert "do not match" not in text
    html = _get(client, item=stock.laptop.id)
    assert "Showing all 4 assets." in _text(html)
    assert "Not shown: 1 retired asset ( show retired ) and 2 assets that do not match your filters." in _text(html)
    assert f'href="{LIST}?item={stock.laptop.id}&amp;show=retired"' in html
    text = _text(_get(client, q="Old 1"))
    assert "No assets." in text and "Not shown: 1 retired asset (" in text
    text = _text(_get(client, show="retired"))
    assert "Showing the 1 asset." in text and "retired asset (" not in text
    assert "6 assets that do not match your filters." in text


def test_active_filters_can_be_removed_one_at_a_time(client, stock):
    login(client, "test:operator")
    page = _get(client, item=stock.tv.id, owner="festops", kind="TV",
                **{f"f_{stock.hdmi.id}": "yes"})
    chips = {_text(text): unescape(href) for href, text in re.findall(
        r'class="inv-chip" href="([^"]*)">(.*?)</a>', page, re.S)}
    hdmi = f"f_{stock.hdmi.id}=yes"
    assert chips == {
        "Remove Item: Invented TV": f"{LIST}?owner=festops&kind=TV&{hdmi}",
        "Remove Owner: FestOps": f"{LIST}?item={stock.tv.id}&kind=TV&{hdmi}",
        "Remove Asset type: TV": f"{LIST}?item={stock.tv.id}&owner=festops",
        "Remove HDMI: Yes": f"{LIST}?item={stock.tv.id}&owner=festops&kind=TV"}
    assert f'href="{LIST}">Clear all filters</a>' in page
    assert "Clear all filters" not in _get(client, owner="festops")


def test_filters_carry_into_paging_and_the_csv(client, stock):
    for i in range(51):
        _asset(stock.tv, f"Wall {i}", stock.tote)
    db.session.commit()
    login(client, "test:operator")
    args = {"item": stock.tv.id, "place": stock.pallet.id, "owner": "festops"}
    page = unescape(_get(client, **args))
    query = f"item={stock.tv.id}&place={stock.pallet.id}&owner=festops"
    assert f'{query}&page=2">Next</a>' in page and "Showing 1 to 50 of 52 assets" in page
    assert f'{query}&format=csv"' in page
    rows = list(csv.DictReader(io.StringIO(_get(client, format="csv", **args))))
    assert len(rows) == 52 and {r["Owner"] for r in rows} == {"FestOps"}


def test_list_shows_owner_and_model(client, stock):
    login(client, "test:operator")
    rows = {re.search(r'asset-name" href="[^"]*">([^<]*)<', row)[1]: _text("<tr " + row)
            for row in _get(client).split('<tr class="unit-row"')[1:]}
    assert "Invented TV M-250 Arcade" in rows["TV 1"]
    assert "Model not recorded FestOps" in rows["Laptop 1"]
    assert "Vendor A Rented" in rows["Rental 1"]


def test_list_query_count_is_fixed(client, stock):
    login(client, "test:operator")
    few = _selects(lambda: _get(client, place=stock.pallet.id))
    for i in range(40):
        owner = Department(code=f"D{i}", name=f"Dept {i}", is_active=True)
        db.session.add(owner)
        db.session.flush()
        box = make_container(stock, f"C3{i:02d}", kind="BIN", parent=stock.tote)
        _asset(stock.laptop, f"Many {i}", box, owner_department_id=owner.id)
    db.session.commit()
    assert _selects(lambda: _get(client, place=stock.pallet.id)) == few


def _confirm(client, **args):
    return client.get(OWNER, query_string=args, follow_redirects=True).get_data(as_text=True)


def _save(client, page, follow=True):
    form = re.search(r'<form method="post" action="([^"]*/owner\?[^"]*)".*?</form>', page, re.S)
    seen = re.search(r'name="seen" value="([^"]*)"', form[0])[1]
    return client.post(unescape(form[1]), data={"seen": seen},
                       follow_redirects=follow).get_data(as_text=True)


def _owners():
    db.session.expire_all()
    return {u.name: u.owner_department_id for u in db.session.query(InvUnit)}


def _owner_changes():
    return [r for r in db.session.query(ConfigAuditEvent).filter_by(entity_type="inv_unit")
            if '"owner"' in r.changes_json]


def test_set_owner_for_what_was_found(client, stock):
    login(client, "test:invadmin")
    arcade = stock.arcade.id
    page = _confirm(client, place=stock.pallet.id, new_owner=arcade)
    text = _text(page)
    assert "Set the owner of 2 assets to Arcade?" in text
    assert "1 rented asset is skipped." in text and "1 asset already belongs to Arcade." in text
    assert "Laptop 1" in text and "TV 2" in text and "Laptop 3" not in text
    done = _text(_save(client, page))
    assert "Set the owner of 2 assets to Arcade. 1 rented asset was skipped." in done
    owners = _owners()
    assert owners["Laptop 1"] == owners["TV 2"] == owners["TV 1"] == arcade
    assert owners["Rental 1"] is None and owners["Laptop 3"] is None
    changes = _owner_changes()
    assert len(changes) == 2 and {c.created_by_user_id for c in changes} == {"test:invadmin"}
    unit = db.session.query(InvUnit).filter_by(name="TV 2").one()
    assert "changed the owner from FestOps to Arcade" in client.get(
        f"{LIST}/{unit.id}").get_data(as_text=True)


def test_set_owner_back_to_festops(client, stock):
    login(client, "test:invadmin")
    _save(client, _confirm(client, item=stock.tv.id, new_owner="festops"))
    assert _owners()["TV 1"] is None


def test_set_owner_asks_again_when_the_list_changed(client, stock):
    login(client, "test:invadmin")
    args = {"place": stock.tote.id, "new_owner": stock.arcade.id}
    page = _confirm(client, **args)
    _asset(stock.laptop, "Late 1", stock.tote)
    db.session.commit()
    again = _save(client, page)
    assert "The list changed, so nothing was saved." in again
    assert "Set the owner of 3 assets to Arcade?" in _text(again)
    assert _owner_changes() == []
    # Swapped, so the count is the same.
    by_name = {u.name: u for u in db.session.query(InvUnit)}
    by_name["Late 1"].current_container_id = None
    by_name["Laptop 3"].current_container_id = stock.tote.id
    db.session.commit()
    assert "The list changed" in _save(client, again)
    assert _owner_changes() == [] and _owners()["Laptop 3"] is None


def test_set_owner_asks_again_when_someone_else_set_one(client, stock):
    login(client, "test:invadmin")
    other = Department(code="CONSOLES", name="Consoles", is_active=True)
    db.session.add(other)
    db.session.commit()
    page = _confirm(client, place=stock.tote.id, new_owner=stock.arcade.id)
    db.session.query(InvUnit).filter_by(name="TV 2").one().owner_department_id = other.id
    db.session.commit()
    assert "The list changed" in _save(client, page)
    assert _owners()["TV 2"] == other.id and _owner_changes() == []


def test_set_owner_when_nothing_would_change(client, stock):
    login(client, "test:invadmin")
    page = _confirm(client, owner="rented", new_owner=stock.arcade.id)
    assert "Nothing to change." in page and 'name="seen"' not in page


def test_set_owner_needs_a_filter_and_a_real_owner(client, stock):
    login(client, "test:invadmin")
    assert "Pick a filter first" in _confirm(client, new_owner=stock.arcade.id)
    assert "Pick a filter first" in _confirm(client, since=_since(5), new_owner=stock.arcade.id)
    for bad in ("", "99999", "²", "rented"):
        assert "Pick an owner from the list." in _confirm(client, item=stock.tv.id, new_owner=bad)
    resp = client.post(OWNER, query_string={"new_owner": stock.arcade.id}, data={"seen": "x"})
    assert resp.status_code == 302 and _owner_changes() == []


def test_set_owner_needs_an_admin(client, stock):
    login(client, "test:operator")
    args = {"item": stock.tv.id, "new_owner": stock.arcade.id}
    assert client.get(OWNER, query_string=args).status_code == 403
    assert client.post(OWNER, query_string=args).status_code == 403
    assert 'name="new_owner"' not in _get(client, item=stock.tv.id)
    login(client, "test:invadmin")
    assert 'name="new_owner"' in _get(client, item=stock.tv.id)
    assert 'name="new_owner"' not in _get(client)


def test_a_retired_asset_is_found_by_its_old_numbers(client, inv):
    from app.inventory.ledger import add_unit, retire_identifier, set_condition
    login(client, "test:operator")
    gone = add_unit(inv.laptop, None, Actor(user_id="test:invadmin"),
                    [("MAGFEST_TAG", "FEST00001"), ("SERIAL", "S000001")], name="Gone 1")
    kept = add_unit(inv.laptop, None, Actor(user_id="test:invadmin"),
                    [("SERIAL", "S000002")], name="Kept 1")
    set_condition(gone, "RETIRED")
    retire_identifier(kept.identifiers[0])
    db.session.commit()
    for number in ("FEST00001", "S000001"):
        assert "1 retired asset" in _text(_get(client, q=number))
        assert _names(client, q=number, show="retired") == ["Gone 1"]
    assert _names(client, q="S000002") == []


def test_csv_says_when_a_rental_has_no_vendor(client, inv):
    login(client, "test:operator")
    db.session.add(InvUnit(item_id=inv.laptop.id, name="Rented 1", name_key="rented 1",
                           ownership="RENTED"))
    db.session.commit()
    page = client.get("/inv/admin/units?format=csv").get_data(as_text=True)
    assert "Rented, vendor not recorded" in page and "None" not in page
