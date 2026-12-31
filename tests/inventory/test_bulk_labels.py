"""Copies of an item's Q label, and adding many assets with a label each."""
import pytest

from app import db
from app.inventory.receive import MAX_BULK_ASSETS
from app.models import InvLabelCode, InvPrintJob, InvUnit, InvUnitIdentifier
from app.models.constants import INV_JOB_ITEM, INV_JOB_OWNED_UNIT
from tests.inventory.helpers import login, route_printer


@pytest.fixture
def admin(client, inv):
    login(client, "test:invadmin")
    return client


def _label(client, item, **form):
    return client.post(f"/inv/admin/items/{item.id}/label", data=form, follow_redirects=True
                       ).get_data(as_text=True)


def _add(client, item, count, token="tok1"):
    return client.post(f"/inv/admin/items/{item.id}/assets", follow_redirects=True,
                       data={"count": count, "page_token": token}).get_data(as_text=True)


def _asset_printer():
    printer = route_printer(INV_JOB_OWNED_UNIT, name="Asset printer")
    printer.width_in, printer.height_in = 4, 2
    db.session.commit()
    return printer


def test_copies_show_one_line_and_queue_one_job_each(admin, inv):
    route_printer(INV_JOB_ITEM)
    inv.pens.label_code = "Q001"
    db.session.commit()
    html = _label(admin, inv.pens, copies="3")
    assert "3 labels" in html and html.count("<code>Q001</code>") == 1 and "<strong>x 3</strong>" in html
    codes = html.split('name="codes" value="')[1].split('"')[0]
    admin.post("/inv/admin/labels/queue", data={"codes": codes, "send_token": "abc"})
    jobs = InvPrintJob.query.all()
    assert [job.code for job in jobs] == ["Q001"] * 3
    assert len({job.batch_id for job in jobs}) == 1


def test_a_label_with_no_copies_field_prints_one(admin, inv):
    inv.pens.label_code = "Q001"
    db.session.commit()
    html = _label(admin, inv.pens)
    assert "<h1>1 label</h1>" in html and "<strong>x" not in html


@pytest.mark.parametrize("copies", ["0", "-1", "501", "many", ""])
def test_a_bad_number_of_copies_is_refused_and_gives_no_code(admin, inv, copies):
    inv.pens.label_code = None
    db.session.commit()
    assert "Print 1 to 500 labels at a time." in _label(admin, inv.pens, copies=copies)
    assert inv.pens.label_code is None


def test_adding_assets_makes_each_one_with_its_own_label(admin, inv):
    _asset_printer()
    html = _add(admin, inv.laptop, "4")
    assert "Added 4 assets" in html
    units = InvUnit.query.filter_by(item_id=inv.laptop.id).all()
    jobs = InvPrintJob.query.all()
    assert len(units) == 4 and {job.unit_id for job in jobs} == {unit.id for unit in units}
    assert len({job.code for job in jobs}) == 4 and len({job.batch_id for job in jobs}) == 1
    assert {(job.source, job.fields["title"]) for job in jobs} == {
        ("BATCH", inv.laptop.item_name)}
    assert {row.status for row in InvLabelCode.query.all()} == {"ACTIVE"}
    assert {i.normalized_value for i in InvUnitIdentifier.query.all()} == {j.code for j in jobs}


def test_assets_print_on_the_picked_2x1_printer(admin, inv):
    _asset_printer()
    small = route_printer(INV_JOB_ITEM, name="Small")
    db.session.commit()
    page = admin.get(f"/inv/admin/items/{inv.laptop.id}?tab=assets").get_data(as_text=True)
    assert "selected>Asset printer (4 x 2 in)" in page and ">Small (2 x 1 in)" in page
    admin.post(f"/inv/admin/items/{inv.laptop.id}/assets",
               data={"count": "2", "page_token": "t", "printer_id": str(small.id)})
    assert [job.printer_id for job in InvPrintJob.query.all()] == [small.id] * 2


def test_a_repeated_add_makes_nothing_new_and_says_so(admin, inv):
    _asset_printer()
    _add(admin, inv.laptop, "2")
    html = _add(admin, inv.laptop, "2")
    assert "already added" in html and InvUnit.query.count() == 2
    _add(admin, inv.laptop, "2", token="tok2")
    assert InvUnit.query.count() == 4 and InvPrintJob.query.count() == 4


def test_adding_with_no_printer_makes_nothing(admin, inv):
    assert "No printer is set" in _add(admin, inv.laptop, "2")
    assert InvUnit.query.count() == 0 and InvLabelCode.query.count() == 0


@pytest.mark.parametrize("count", ["0", str(MAX_BULK_ASSETS + 1), "many", ""])
def test_a_bad_number_of_assets_is_refused(admin, inv, count):
    _asset_printer()
    assert f"Add 1 to {MAX_BULK_ASSETS} assets at a time." in _add(admin, inv.laptop, count)
    assert InvUnit.query.count() == 0


def test_an_item_that_needs_asset_tags_is_not_added_in_bulk(admin, inv):
    _asset_printer()
    inv.laptop.needs_asset_tag = True
    db.session.commit()
    page = admin.get(f"/inv/admin/items/{inv.laptop.id}?tab=assets").get_data(as_text=True)
    assert "Add and print" not in page
    assert "needs an asset tag" in _add(admin, inv.laptop, "2")
    assert InvUnit.query.count() == 0


def test_a_counted_item_gets_no_assets(admin, inv):
    _asset_printer()
    assert "is counted stock" in _add(admin, inv.pens, "2")
    assert InvUnit.query.count() == 0


def test_only_an_inventory_admin_adds_assets(client, inv):
    _asset_printer()
    url = f"/inv/admin/items/{inv.laptop.id}"
    login(client, "test:invadmin")
    assert "Add and print" in client.get(f"{url}?tab=assets").get_data(as_text=True)
    login(client, "test:operator")
    assert "Add and print" not in client.get(f"{url}?tab=assets").get_data(as_text=True)
    client.post(f"{url}/assets", data={"count": "2", "page_token": "tok1"})
    assert InvUnit.query.count() == 0
