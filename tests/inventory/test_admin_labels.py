import re

from app import db
from app.inventory.labels import old_code, shape
from app.inventory.ledger import Actor, add_unit
from app.models import InvLabelCode
from tests.inventory.helpers import login, make_container


def test_new_batch_allocates_codes_and_returns_zpl(client, inv):
    login(client, "test:invadmin")
    html = client.post("/inv/admin/labels/new", data={
        "prefix": "A", "count": "2"}).get_data(as_text=True)
    codes = [row.code for row in InvLabelCode.query.all()]
    assert len(codes) == 2 and all(c in html and c[0] == "A" for c in codes)
    assert "^PW1200" in html and "^LL600" in html
    assert html.count("^GFA") == 2 and "^FDAssets^FS" in html


def test_reprint_uses_existing_codes_and_refuses_unknown(client, inv):
    make_container(inv, "C001", name="Main Warehouse", kind="LOCATION")
    db.session.commit()
    login(client, "test:invadmin")
    html = client.post("/inv/admin/labels/reprint", data={
        "codes": "c001\nC0Z7"}).get_data(as_text=True)
    assert "Main Warehouse" in html and "^PW1200" in html and "^LL600" in html
    assert "Not printed" in html and "C0Z7" in html
    assert "^FDC0Z7" not in html


def test_label_pages_cannot_reach_browser_print(client, inv):
    login(client, "test:invadmin")
    labels_csp = client.get("/inv/admin/labels").headers["Content-Security-Policy"]
    response = client.post("/inv/admin/labels/new", data={"prefix": "A", "count": "1"})
    assert "localhost:9100" not in labels_csp
    assert "localhost:9100" not in response.headers["Content-Security-Policy"]
    assert "Send to print queue" in response.get_data(as_text=True)
    assert "send-zpl" not in response.get_data(as_text=True)


def test_a_batch_of_only_unknown_codes_prints_nothing(client, inv):
    login(client, "test:invadmin")
    html = client.post("/inv/admin/labels/reprint",
                       data={"codes": "C0Z7"}).get_data(as_text=True)
    assert "Nothing to print." in html and "download-zpl" not in html


def test_unicode_digits_are_not_a_label_code():
    assert old_code("I-\u0661\u0662") is None
    assert shape("Q\u0661\u0662\u0663") is None


def test_reprint_finds_a_unit_label(client, inv):
    add_unit(inv.laptop, None, Actor(user_id="test:invadmin"),
             [("FESTOPS_LABEL", "A001")])
    db.session.commit()
    login(client, "test:invadmin")
    html = client.post("/inv/admin/labels/reprint",
                       data={"codes": "a001"}).get_data(as_text=True)
    assert "A001" in html and inv.laptop.item_name in html


def test_a_bad_count_is_refused_and_reserves_nothing(client, inv):
    login(client, "test:invadmin")
    response = client.post("/inv/admin/labels/new",
                           data={"prefix": "A", "count": "0"})
    assert response.status_code == 302
    assert InvLabelCode.query.count() == 0


def test_reprint_finds_a_unit_by_its_magfest_tag(client, inv):
    add_unit(inv.laptop, None, Actor(user_id="test:invadmin"),
             [("MAGFEST_TAG", "FEST00001"), ("SERIAL", "SN-1")])
    db.session.commit()
    login(client, "test:invadmin")
    html = client.post("/inv/admin/labels/reprint", data={"codes": "fest00001"}).get_data(as_text=True)
    assert "^FDFEST00001^FS" in html and "^FDSN-1^FS" in html
    assert "Return to MAGFest FestOps" in html and "^FDAsset tag^FS" in html
    assert "Printed" not in html


def test_reprint_finds_a_unit_by_its_u_label(client, inv):
    add_unit(inv.laptop, None, Actor(user_id="test:invadmin"),
             [("FESTOPS_LABEL", "A001"), ("SERIAL", "SN-1")])
    db.session.commit()
    login(client, "test:invadmin")
    html = client.post("/inv/admin/labels/reprint", data={"codes": "a001"}).get_data(as_text=True)
    assert "^FDA001^FS" in html and "^FDSN-1^FS" in html


def test_reprint_of_a_named_unit_prints_its_name_over_the_item(client, inv):
    add_unit(inv.laptop, None, Actor(user_id="test:invadmin"),
             [("FESTOPS_LABEL", "A001"), ("SERIAL", "SN-1")], name="Loaner 3")
    db.session.commit()
    login(client, "test:invadmin")
    html = client.post("/inv/admin/labels/reprint", data={"codes": "a001"}).get_data(as_text=True)
    assert "^FDLoaner 3^FS" in html and "^FDSN-1^FS" in html
    assert "^FDLaptop^FS" not in html


def test_a_tag_no_barcode_can_hold_does_not_stop_the_batch(client, inv):
    actor = Actor(user_id="test:invadmin")
    for tag in ("A" * 21, "BAD>TAG", "GOOD1"):
        add_unit(inv.laptop, None, actor, [("MAGFEST_TAG", tag)])
    db.session.commit()
    login(client, "test:invadmin")
    response = client.post("/inv/admin/labels/reprint", data={
        "codes": f"{'A' * 21}\nBAD>TAG\nGOOD1"})
    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "^FDGOOD1^FS" in html
    assert "a QR code cannot hold these numbers" in html
    assert "A" * 21 in html and f"^FD{'A' * 21}" not in html


def test_an_operator_can_reprint_and_send_but_not_reserve_new_labels(client, inv):
    make_container(inv, "C001", name="Main Warehouse", kind="LOCATION")
    db.session.commit()
    login(client, "test:operator")
    page = client.get("/inv/admin/labels")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "Reprint" in html and "Reserve and show" not in html
    batch = client.post("/inv/admin/labels/reprint", data={"codes": "C001"})
    assert batch.status_code == 200
    assert "Send to print queue" in batch.get_data(as_text=True)
    assert client.post("/inv/admin/labels/new", data={"prefix": "A", "count": "1"}).status_code == 403
    home = client.get("/inv/").get_data(as_text=True)
    assert "/inv/admin/labels" in home and "/inv/admin/print-queue" in home
    login(client, "test:invadmin")
    assert "Reserve and show" in client.get("/inv/admin/labels").get_data(as_text=True)


def test_the_labels_page_offers_six_prefixes_and_leaves_the_size_to_the_printer(client, inv):
    login(client, "test:invadmin")
    html = client.get("/inv/admin/labels").get_data(as_text=True)
    form = html[html.index('name="prefix"'):html.index("</select>", html.index('name="prefix"'))]
    assert re.findall(r'<option value="([A-Z])"', form) == ["C", "P", "A", "Q", "R", "E"]
    assert 'name="size"' not in html and 'name="dpi"' not in html


def _wide_and_small():
    from app.models import InvPrinter
    from tests.inventory.helpers import route_printer
    small, wide = route_printer("ITEM", "Small"), route_printer("OWNED_UNIT", "Wide")
    wide.width_in, wide.height_in = 4, 2
    db.session.add(InvPrinter(name="Off", dpi=300, width_in=4, height_in=2, is_active=False))
    db.session.flush()
    return small, wide


def _options(html):
    picker = html[html.index('name="printer_id"'):]
    return re.findall(r"<option[^>]*>([^<]*)</option>", picker[:picker.index("</select>")])


def test_the_picker_offers_printers_that_take_every_label_and_a_file_per_size(client, inv):
    inv.pens.label_code = "Q01A"
    make_container(inv, "C001", name="Cables")
    _wide_and_small()
    db.session.commit()
    login(client, "test:invadmin")
    html = client.post("/inv/admin/labels/reprint", data={"codes": "Q01A"}).get_data(as_text=True)
    assert _options(html) == ["Small (2 x 1 in)", "Wide (4 x 2 in)"]
    assert "selected>Small (2 x 1 in)" in html and "^PW600" in html and "^PW1200" in html
    mixed = client.post("/inv/admin/labels/reprint",
                        data={"codes": "Q01A\nC001"}).get_data(as_text=True)
    assert _options(mixed) == ["Each label&#39;s usual printer", "Wide (4 x 2 in)"]
    assert "^PW600" not in mixed


def test_the_picked_printer_takes_the_batch_and_a_wrong_one_queues_nothing(client, inv):
    from app.models import InvPrintJob
    inv.pens.label_code = "Q01A"
    make_container(inv, "C001")
    small, wide = _wide_and_small()
    db.session.commit()
    login(client, "test:operator")
    url = "/inv/admin/labels/queue"
    client.post(url, data={"codes": "Q01A", "printer_id": str(wide.id)})
    client.post(url, data={"codes": "Q01A"})
    assert [j.printer_id for j in InvPrintJob.query.order_by(InvPrintJob.id)] == [wide.id, small.id]
    for bad in (str(small.id), "999", "abc"):
        html = client.post(url, data={"codes": "C001", "printer_id": bad}).get_data(as_text=True)
        assert "cannot print these labels" in html
    assert InvPrintJob.query.count() == 2


def test_a_queue_reprint_keeps_the_label_size(client, inv):
    from app.models import InvPrintJob
    inv.pens.label_code = "Q01A"
    small, wide = _wide_and_small()
    db.session.commit()
    login(client, "test:operator")
    client.post("/inv/admin/labels/queue", data={"codes": "Q01A", "printer_id": str(wide.id)})
    job = InvPrintJob.query.one()
    job.status = "SENT"
    db.session.commit()
    client.post(f"/inv/admin/print-queue/{job.id}/reprint", data={"page_token": "one"})
    wide.is_active = False
    db.session.commit()
    client.post(f"/inv/admin/print-queue/{job.id}/reprint", data={"page_token": "two"})
    assert [j.printer_id for j in InvPrintJob.query.order_by(InvPrintJob.id)] == [
        wide.id, wide.id, small.id]


def test_an_asset_page_prints_on_the_picked_printer(client, inv):
    from app.models import InvPrintJob
    unit = add_unit(inv.laptop, None, Actor(user_id="test:invadmin"), [("FESTOPS_LABEL", "A001")])
    small, wide = _wide_and_small()
    db.session.commit()
    login(client, "test:operator")
    html = client.get(f"/inv/admin/units/{unit.id}").get_data(as_text=True)
    assert "selected>Wide (4 x 2 in)" in html
    client.post(f"/inv/admin/units/{unit.id}/print",
                data={"mode": "CURRENT_DETAILS", "printer_id": str(small.id)})
    assert InvPrintJob.query.one().printer_id == small.id


def test_a_batch_page_has_no_sheet_button(client, inv):
    from tests.inventory.helpers import route_printer
    from app.models import InvPrinter
    route_printer("PICK_TOTE", "Sheet")
    sheet = db.session.query(InvPrinter).one()
    sheet.width_in, sheet.height_in = 4, 6
    make_container(inv, "C001")
    db.session.commit()
    login(client, "test:invadmin")
    html = client.post("/inv/admin/labels/reprint", data={"codes": "C001"}).get_data(as_text=True)
    assert "4 per sheet" not in html and "Sheet" not in html
