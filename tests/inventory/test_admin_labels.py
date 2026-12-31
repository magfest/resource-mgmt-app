import re

from app import db
from app.inventory.labels import old_code, shape
from app.inventory.ledger import Actor, add_unit
from app.models import InvLabelCode
from tests.inventory.helpers import login, make_container


def test_new_batch_allocates_codes_and_returns_zpl(client, inv):
    login(client, "test:invadmin")
    html = client.post("/inv/admin/labels/new", data={
        "prefix": "A", "count": "2", "dpi": "300"}).get_data(as_text=True)
    codes = [row.code for row in InvLabelCode.query.all()]
    assert len(codes) == 2 and all(c in html and c[0] == "A" for c in codes)
    assert "^PW1200" in html and "^LL600" in html and "on 4 x 2 in" in html
    assert html.count("^GFA") == 2 and "^FDAssets^FS" in html


def test_reprint_uses_existing_codes_and_refuses_unknown(client, inv):
    make_container(inv, "C001", name="Main Warehouse", kind="LOCATION")
    db.session.commit()
    login(client, "test:invadmin")
    html = client.post("/inv/admin/labels/reprint", data={
        "codes": "c001\nC0Z7", "dpi": "203", "size": "4x2"}).get_data(as_text=True)
    assert "Main Warehouse" in html and "^PW812" in html and "^LL406" in html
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
        "codes": f"{'A' * 21}\nBAD>TAG\nGOOD1", "dpi": "300"})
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


def test_the_new_labels_form_offers_six_prefixes_and_2x1_stock(client, inv):
    login(client, "test:invadmin")
    html = client.get("/inv/admin/labels").get_data(as_text=True)
    form = html[html.index('name="prefix"'):html.index("</select>", html.index('name="prefix"'))]
    assert re.findall(r'<option value="([A-Z])"', form) == ["C", "P", "A", "Q", "R", "E"]
    assert 'value="2x1"' in html and 'value="2x3"' not in html


def test_a_2x1_batch_prints_items_and_lists_labels_that_need_4x2(client, inv):
    inv.pens.label_code = "Q01A"
    make_container(inv, "C001", name="Cables")
    db.session.commit()
    login(client, "test:invadmin")
    html = client.post("/inv/admin/labels/reprint", data={
        "codes": "Q01A\nC001", "dpi": "300", "size": "2x1"}).get_data(as_text=True)
    assert "^PW600" in html and "^LL300" in html and "^FDCOUNT BY: each^FS" in html
    assert "these need 4 x 2 stock:</strong> C001" in html and "^FDCables^FS" not in html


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
    assert "4 per sheet" not in html and 'name="printer_id"' not in html
