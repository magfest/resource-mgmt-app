"""The laptop units page: search, the unit page, corrections and label printing."""
import pytest

from app import db
from app.inventory.devices import enroll_device
from app.inventory.flags import raise_flag
from app.inventory.ledger import Actor, add_unit, retire_identifier
from app.inventory.resolver import KIND_UNIT, resolve
from app.models import InvPrinter, InvPrintJob, InvPrintRoute, InvUnit, InvUnitIdentifier, InvUnitNote
from app.models.constants import INV_JOB_OWNED_UNIT, INV_STATION_PRINT
from tests.inventory.helpers import login

ACTOR = Actor(user_id="test:invadmin")


@pytest.fixture
def unit(inv):
    unit = add_unit(inv.laptop, None, ACTOR, [
        ("FESTOPS_LABEL", "A001"), ("SERIAL", "SN-ABC123"), ("MAC", "aa:bb:cc:dd:ee:ff")])
    db.session.commit()
    return unit


@pytest.fixture
def printer(inv):
    device, _ = enroll_device("Print PC", "test:invadmin", station_code=INV_STATION_PRINT)
    p = InvPrinter(name="Perm", dpi=203, width_in=2, height_in=1,
                   device_id=device.id, device_name="Perm")
    db.session.add(p)
    db.session.flush()
    db.session.add(InvPrintRoute(job_type=INV_JOB_OWNED_UNIT, printer_id=p.id))
    db.session.commit()


def _search(client, q):
    return client.get("/inv/admin/units", query_string={"q": q}).get_data(as_text=True)


def test_search_by_tag_serial_fragment_and_mac(client, unit):
    login(client, "test:operator")
    for q in ("A001", "abc12", "AA-BB-CC-DD-EE-FF", "aabbccddeeff"):
        page = _search(client, q)
        assert f"/inv/admin/units/{unit.id}" in page, q
        assert "Laptop" in page


def test_empty_search_lists_everything_and_unknown_finds_nothing(client, unit):
    login(client, "test:operator")
    assert f"/inv/admin/units/{unit.id}" in _search(client, "")
    assert f"/inv/admin/units/{unit.id}" not in _search(client, "zzzz")


def test_retired_identifier_no_longer_resolves(client, unit):
    ident = next(i for i in unit.identifiers if i.kind == "SERIAL")
    retire_identifier(ident)
    db.session.commit()
    assert resolve("SN-ABC123").kind != KIND_UNIT
    login(client, "test:operator")
    assert f"/inv/admin/units/{unit.id}" not in _search(client, "SN-ABC123")


def test_row_shows_open_flag_count_and_unit_page_lists_flags(client, unit):
    raise_flag(ACTOR, "COUNT", "DAMAGED", unit=unit, note="Dented")
    db.session.commit()
    login(client, "test:operator")
    assert "1 open" in _search(client, "A001")
    page = client.get(f"/inv/admin/units/{unit.id}").get_data(as_text=True)
    assert "Dented" in page and "SN-ABC123" in page


def test_admin_corrects_serial_and_item_then_prints_new_text(client, inv, unit, printer):
    login(client, "test:invadmin")
    old = next(i for i in unit.identifiers if i.kind == "SERIAL")
    base = f"/inv/admin/units/{unit.id}"
    client.post(f"{base}/identifiers/{old.id}/retire")
    client.post(f"{base}/identifiers", data={"kind": "SERIAL", "value": "SN-NEW999"})
    client.post(f"{base}/item", data={"item_id": str(inv.wap.id)})
    resp = client.post(f"{base}/print", data={"mode": "CURRENT_DETAILS"})
    assert resp.status_code == 302
    jobs = db.session.query(InvPrintJob).all()
    assert len(jobs) == 1
    rows = dict(map(tuple, jobs[0].fields["rows"]))
    assert rows["Serial"] == "SN-NEW999"
    assert jobs[0].fields["title"] == "Wireless Access Point"
    assert jobs[0].unit_id == unit.id


def test_condition_needs_confirm_wording_and_retires_identifiers(client, unit):
    login(client, "test:invadmin")
    client.post(f"/inv/admin/units/{unit.id}/condition", data={"condition": "REPAIR"})
    assert db.session.get(InvUnit, unit.id).condition == "REPAIR"
    client.post(f"/inv/admin/units/{unit.id}/condition", data={"condition": "RETIRED"})
    db.session.expire_all()
    assert db.session.get(InvUnit, unit.id).condition == "RETIRED"
    assert all(i.retired_at for i in db.session.get(InvUnit, unit.id).identifiers)
    client.post(f"/inv/admin/units/{unit.id}/condition", data={"condition": "BOGUS"})
    assert db.session.get(InvUnit, unit.id).condition == "RETIRED"


def test_condition_form_does_not_carry_the_app_wide_confirm(client, unit):
    login(client, "test:invadmin")
    page = client.get(f"/inv/admin/units/{unit.id}?tab=edit").get_data(as_text=True)
    action = page.index('/condition"')
    tag = page[page.rindex("<form", 0, action):page.index(">", action)]
    assert "data-confirm=" not in tag
    assert 'data-retire-confirm="Retire this asset? Every number on it stops finding it."' in tag


def test_operator_prints_but_cannot_correct(client, inv, unit, printer):
    login(client, "test:operator")
    base = f"/inv/admin/units/{unit.id}"
    ident = unit.identifiers[0]
    assert client.get(base).status_code == 200
    assert client.post(f"{base}/print", data={"mode": "CURRENT_DETAILS"}).status_code == 302
    assert db.session.query(InvPrintJob).count() == 1
    assert client.post(f"{base}/identifiers",
                       data={"kind": "SERIAL", "value": "X1"}).status_code == 403
    assert client.post(f"{base}/identifiers/{ident.id}/retire").status_code == 403
    assert client.post(f"{base}/condition", data={"condition": "LOST"}).status_code == 403
    assert client.post(f"{base}/item", data={"item_id": str(inv.wap.id)}).status_code == 403
    db.session.expire_all()
    assert db.session.get(InvUnit, unit.id).condition == "IN_SERVICE"
    assert db.session.get(InvUnit, unit.id).item_id == inv.laptop.id


def test_nobody_gets_403(client, unit):
    login(client, "test:nobody")
    assert client.get("/inv/admin/units").status_code == 403
    assert client.get(f"/inv/admin/units/{unit.id}").status_code == 403


def test_label_shaped_serial_is_refused_and_saves_nothing(client, unit):
    login(client, "test:invadmin")
    before = db.session.query(InvUnitIdentifier).count()
    resp = client.post(f"/inv/admin/units/{unit.id}/identifiers",
                       data={"kind": "SERIAL", "value": "U-00099"}, follow_redirects=True)
    assert "not a serial" in resp.get_data(as_text=True)
    assert db.session.query(InvUnitIdentifier).count() == before


def _add_serial(client, unit, value):
    before = db.session.query(InvUnitIdentifier).count()
    resp = client.post(f"/inv/admin/units/{unit.id}/identifiers",
                       data={"kind": "SERIAL", "value": value}, follow_redirects=True)
    assert db.session.query(InvUnitIdentifier).count() == before
    return resp.get_data(as_text=True)


def test_a_serial_another_unit_holds_is_refused_naming_that_unit(client, inv, unit):
    add_unit(inv.laptop, None, ACTOR, [("FESTOPS_LABEL", "A002"), ("SERIAL", "SN-OTHER")])
    db.session.commit()
    login(client, "test:invadmin")
    page = _add_serial(client, unit, "sn-other")
    assert "sn-other belongs to A002. Nothing was changed." in page


def test_a_model_barcode_is_refused_as_a_serial(client, inv, unit):
    inv.laptop.barcode = "012345678905"
    db.session.commit()
    login(client, "test:invadmin")
    assert "That is the item barcode. Scan the serial number (S/N)." in _add_serial(
        client, unit, "012345678905")


def test_a_serial_over_the_length_limit_is_refused(client, unit):
    login(client, "test:invadmin")
    assert "That serial is longer than 64 characters." in _add_serial(client, unit, "S" * 65)


def test_a_sign_in_card_is_refused_as_a_serial(client, unit):
    login(client, "test:invadmin")
    assert "That is a sign-in card." in _add_serial(client, unit, "OP-ABCDEFGHJKMN")


@pytest.mark.parametrize("kind", ["MAGFEST_TAG", "FESTOPS_LABEL", "VENDOR_TAG"])
def test_a_sign_in_card_is_refused_as_a_tag_and_stores_nothing(client, unit, kind):
    login(client, "test:invadmin")
    before = {(i.kind, i.value, i.retired_at) for i in db.session.query(InvUnitIdentifier)}
    resp = client.post(f"/inv/admin/units/{unit.id}/identifiers",
                       data={"kind": kind, "value": "op-abcdefghjkmn"}, follow_redirects=True)
    assert "That is a sign-in card." in resp.get_data(as_text=True)
    after = {(i.kind, i.value, i.retired_at) for i in db.session.query(InvUnitIdentifier)}
    assert after == before


def test_the_units_own_number_is_refused_as_a_serial(client, unit):
    login(client, "test:invadmin")
    assert "A001 is an asset number, not a serial number. Scan the SERIAL." in _add_serial(
        client, unit, "A001")


def test_a_new_tag_sits_beside_the_a_number(client, unit):
    login(client, "test:invadmin")
    client.post(f"/inv/admin/units/{unit.id}/identifiers",
                data={"kind": "MAGFEST_TAG", "value": "TECH412"}, follow_redirects=True)
    assert resolve("TECH412").unit.id == unit.id
    assert resolve("A001").unit.id == unit.id
    active = {i.kind for i in db.session.query(InvUnitIdentifier)
              .filter_by(unit_id=unit.id, retired_at=None)}
    assert active == {"FESTOPS_LABEL", "MAGFEST_TAG", "SERIAL", "MAC"}


def _audit(unit):
    import json
    from app.models import ConfigAuditEvent
    return [(e.action, e.created_by_user_id, json.loads(e.changes_json))
            for e in db.session.query(ConfigAuditEvent)
            .filter_by(entity_type="inv_unit", entity_id=str(unit.id)).order_by(ConfigAuditEvent.id)]


def test_each_correction_records_who_and_what_changed(client, inv, unit):
    login(client, "test:invadmin")
    base = f"/inv/admin/units/{unit.id}"
    client.post(f"{base}/identifiers", data={"kind": "MAGFEST_TAG", "value": "TECH412"})
    client.post(f"{base}/item", data={"item_id": str(inv.wap.id)})
    client.post(f"{base}/condition", data={"condition": "REPAIR"})
    events = _audit(unit)
    assert [(a, who) for a, who, _ in events] == [
        ("ADD_CODE", "test:invadmin"), ("ITEM", "test:invadmin"), ("CONDITION", "test:invadmin")]
    codes = events[0][2]["codes"]
    assert "Label A001" in codes["old"] and "Label A001" in codes["new"]
    assert "Asset tag TECH412" in codes["new"] and "Asset tag TECH412" not in codes["old"]
    assert events[1][2] == {"item": {"old": "Laptop", "new": "Wireless Access Point"}}
    assert events[2][2] == {"condition": {"old": "IN_SERVICE", "new": "REPAIR"}}
    page = client.get(base).get_data(as_text=True)
    history = page[page.index('id="history"'):]
    assert "changed the condition from In service to In repair" in history


def test_retiring_a_unit_records_the_codes_it_retired(client, unit):
    login(client, "test:invadmin")
    client.post(f"/inv/admin/units/{unit.id}/condition", data={"condition": "RETIRED"})
    (action, _, changes), = _audit(unit)
    assert action == "CONDITION" and changes["codes"]["new"] == []
    assert len(changes["codes"]["old"]) == 3


def test_refused_or_unchanged_corrections_record_nothing(client, unit, printer):
    login(client, "test:invadmin")
    base = f"/inv/admin/units/{unit.id}"
    client.post(f"{base}/identifiers", data={"kind": "SERIAL", "value": "U-00099"})
    client.post(f"{base}/condition", data={"condition": "IN_SERVICE"})
    client.post(f"{base}/print", data={"mode": "CURRENT_DETAILS"})
    assert _audit(unit) == []


def _tv_kind(inv):
    from tests.inventory.helpers import seed_gear_kind
    kind = seed_gear_kind("TV", "TV", [
        ("SIZE", "Size", "NUMBER", "in"),
        ("RESOLUTION", "Resolution", "CHOICE", ["720p", "1080p", "4k"]),
        ("HDMI", "HDMI", "BOOL", None)])
    inv.laptop.gear_kind_id = kind.id
    db.session.commit()
    return kind


def _details(unit, kind, **extra):
    size, res, hdmi = kind.fields
    data = {"name": "MAG-TV-107",
            f"field_{size.id}": "50", f"field_{res.id}": "4k", f"field_{hdmi.id}": ""}
    data.update(extra)
    return data


def test_admin_saves_name_and_fields_in_one_form(client, inv, unit):
    kind = _tv_kind(inv)
    login(client, "test:invadmin")
    resp = client.post(f"/inv/admin/units/{unit.id}/details", data=_details(unit, kind))
    assert resp.status_code == 302
    page = client.get(f"/inv/admin/units/{unit.id}").get_data(as_text=True)
    for text in ("MAG-TV-107", "50 in", "4k"):
        assert text in page, text
    assert "changed the name from none to MAG-TV-107" in page[page.index('id="history"'):]
    from app.models import ConfigAuditEvent
    rows = db.session.query(ConfigAuditEvent).filter_by(
        entity_type="inv_unit", entity_id=str(unit.id), action="FIELDS").all()
    assert len(rows) == 1


def test_one_bad_field_saves_nothing_and_says_which(client, inv, unit):
    kind = _tv_kind(inv)
    login(client, "test:invadmin")
    data = _details(unit, kind, **{f"field_{kind.fields[0].id}": "big"})
    resp = client.post(f"/inv/admin/units/{unit.id}/details", data=data, follow_redirects=True)
    assert "Size must be a number." in resp.get_data(as_text=True)
    db.session.expire_all()
    assert db.session.get(InvUnit, unit.id).name is None


def test_operator_sees_fields_but_cannot_save(client, inv, unit):
    kind = _tv_kind(inv)
    login(client, "test:invadmin")
    client.post(f"/inv/admin/units/{unit.id}/details", data=_details(unit, kind))
    login(client, "test:operator")
    page = client.get(f"/inv/admin/units/{unit.id}").get_data(as_text=True)
    assert "Resolution" in page
    resp = client.post(f"/inv/admin/units/{unit.id}/details", data=_details(unit, kind))
    assert resp.status_code == 403


def test_unit_without_gear_kind_points_to_items_page(client, unit):
    login(client, "test:invadmin")
    page = client.get(f"/inv/admin/units/{unit.id}?tab=edit").get_data(as_text=True)
    assert "Set this item's asset type on the Items page to add fields." in page


def test_units_search_shows_name_before_number(client, unit):
    unit.name = "MAG-TV-107"
    unit.name_key = "mag-tv-107"
    db.session.commit()
    login(client, "test:operator")
    assert "MAG-TV-107" in _search(client, "A001")


def _tvs(inv):
    """Three TVs: 50in 4k HDMI, 50in 1080p no HDMI, 70in 4k with no HDMI value."""
    from app.inventory.unit_fields import set_unit_value
    kind = _tv_kind(inv)
    size, res, hdmi = kind.fields
    units = []
    for i, (s, r, h) in enumerate([("50", "4k", "yes"), ("50", "1080p", "no"),
                                   ("70", "4k", None)]):
        u = add_unit(inv.laptop, None, ACTOR, [("FESTOPS_LABEL", f"TV-{i}")])
        set_unit_value(u, size, s)
        set_unit_value(u, res, r)
        if h:
            set_unit_value(u, hdmi, h)
        units.append(u)
    db.session.commit()
    return kind, units


def _ids_in(page, units):
    return [u.id for u in units if f"/inv/admin/units/{u.id}\"" in page]


def test_search_finds_a_unit_by_part_of_its_name(client, unit):
    unit.name = "PNTR-007"
    unit.name_key = "pntr-007"
    db.session.commit()
    login(client, "test:operator")
    for q in ("pntr-007", "NTR-00", "  Pntr "):
        assert f"/inv/admin/units/{unit.id}" in _search(client, q), q


def test_kind_and_choice_filter_lists_matching_units(client, inv):
    kind, units = _tvs(inv)
    res = kind.fields[1]
    four_k = next(c for c in res.choices if c.label == "4k")
    login(client, "test:operator")
    page = client.get("/inv/admin/units", query_string={
        "kind": "TV", f"f_{res.id}": four_k.id}).get_data(as_text=True)
    assert _ids_in(page, units) == [units[0].id, units[2].id]


def test_kind_alone_lists_the_kinds_units(client, inv):
    kind, units = _tvs(inv)
    login(client, "test:operator")
    page = client.get("/inv/admin/units", query_string={"kind": "TV"}).get_data(as_text=True)
    assert _ids_in(page, units) == [u.id for u in units]


def test_bool_filters_split_yes_from_no_and_ignore_unset(client, inv):
    kind, units = _tvs(inv)
    hdmi = kind.fields[2]
    login(client, "test:operator")
    for answer, expected in (("yes", [units[0]]), ("no", [units[1]])):
        page = client.get("/inv/admin/units", query_string={
            "kind": "TV", f"f_{hdmi.id}": answer}).get_data(as_text=True)
        assert _ids_in(page, units) == [u.id for u in expected], answer


def test_filters_combine_and_bad_ones_are_ignored(client, inv):
    kind, units = _tvs(inv)
    res, hdmi = kind.fields[1], kind.fields[2]
    four_k = next(c for c in res.choices if c.label == "4k")
    login(client, "test:operator")
    page = client.get("/inv/admin/units", query_string={
        "kind": "TV", f"f_{res.id}": four_k.id, f"f_{hdmi.id}": "yes",
        "f_99999": "yes", f"f_{kind.fields[0].id}": "50"}).get_data(as_text=True)
    assert _ids_in(page, units) == [units[0].id]
    page = client.get("/inv/admin/units", query_string={
        "kind": "TV", f"f_{hdmi.id}": "maybe", f"f_{res.id}": 99999}).get_data(as_text=True)
    assert _ids_in(page, units) == [u.id for u in units]
    assert client.get("/inv/admin/units", query_string={"kind": "NOPE"}).status_code == 200


def test_filter_selects_appear_once_a_kind_is_chosen(client, inv):
    kind, _ = _tvs(inv)
    login(client, "test:operator")
    page = client.get("/inv/admin/units", query_string={"kind": "TV"}).get_data(as_text=True)
    assert f'name="f_{kind.fields[1].id}"' in page
    assert f'name="f_{kind.fields[2].id}"' in page
    assert f'name="f_{kind.fields[0].id}"' not in page


def _many_tvs(inv, count, prefix="TVN"):
    kind = _tv_kind(inv)
    units = []
    for i in range(count):
        u = add_unit(inv.laptop, None, ACTOR, [("FESTOPS_LABEL", f"{prefix}-{i:03d}")])
        u.name = f"Stage TV {i:03d}"
        u.name_key = u.name.casefold()
        units.append(u)
    db.session.commit()
    return kind, units


def test_q_with_kind_finds_a_match_past_the_first_fifty_name_hits(client, inv):
    from app.inventory.unit_fields import set_unit_value
    kind, units = _many_tvs(inv, 60)
    res = kind.fields[1]
    set_unit_value(units[59], res, "4k")
    db.session.commit()
    four_k = next(c for c in res.choices if c.label == "4k")
    login(client, "test:operator")
    page = client.get("/inv/admin/units", query_string={
        "q": "stage tv", "kind": "TV", f"f_{res.id}": four_k.id}).get_data(as_text=True)
    assert _ids_in(page, units) == [units[59].id]
    page = client.get("/inv/admin/units", query_string={
        "q": "stage tv", "kind": "TV"}).get_data(as_text=True)
    assert "Page 1 of 2" in page


def test_no_cut_notice_when_everything_fits(client, inv):
    _many_tvs(inv, 3)
    login(client, "test:operator")
    page = client.get("/inv/admin/units", query_string={"kind": "TV"}).get_data(as_text=True)
    assert "Page 1 of" not in page


def test_unicode_digit_filter_is_ignored(client, inv):
    kind, units = _tvs(inv)
    res = kind.fields[1]
    login(client, "test:operator")
    for junk in ("²", "9" * 40):
        resp = client.get("/inv/admin/units", query_string={"kind": "TV", f"f_{res.id}": junk})
        assert resp.status_code == 200
        assert _ids_in(resp.get_data(as_text=True), units) == [u.id for u in units]


def test_retired_units_are_hidden_until_searched_for_and_the_page_says_so(client, inv):
    from app.inventory.ledger import set_condition
    kind, units = _tvs(inv)
    set_condition(units[0], "RETIRED")
    db.session.commit()
    login(client, "test:operator")
    page = client.get("/inv/admin/units", query_string={"kind": "TV"}).get_data(as_text=True)
    assert "Retired assets are hidden." in page
    assert units[0].id not in _ids_in(page, units)
    assert "Retired assets are hidden." not in _search(client, "TV-1")


def test_un_retiring_into_a_held_name_is_refused(client, inv, unit):
    from app.inventory.names import set_unit_name
    set_unit_name(unit, "MAG-PNTR-007")
    db.session.commit()
    login(client, "test:invadmin")
    base = f"/inv/admin/units/{unit.id}"
    client.post(f"{base}/condition", data={"condition": "RETIRED"})
    other = add_unit(inv.laptop, None, ACTOR, [], name="MAG-PNTR-007")
    db.session.commit()
    resp = client.post(f"{base}/condition", data={"condition": "IN_SERVICE"},
                       follow_redirects=True)
    assert resp.status_code == 200
    assert ("MAG-PNTR-007 is already the name of another asset. Rename one first."
            in resp.get_data(as_text=True))
    db.session.expire_all()
    assert db.session.get(InvUnit, unit.id).condition == "RETIRED"
    assert db.session.get(InvUnit, other.id).condition == "IN_SERVICE"


def test_operator_adds_a_note(client, unit):
    login(client, "test:operator")
    resp = client.post(f"/inv/admin/units/{unit.id}/notes",
                       data={"note_type": "PICKER", "body": "Invented note"})
    assert resp.status_code == 302
    note = db.session.query(InvUnitNote).one()
    assert note.note_type == "PICKER" and note.created_by_user_id == "test:operator"
    assert note.body == "Invented note"


def test_forged_note_type_is_refused(client, unit):
    login(client, "test:operator")
    client.post(f"/inv/admin/units/{unit.id}/notes", data={"note_type": "SECRET", "body": "x"})
    assert db.session.query(InvUnitNote).count() == 0


def test_nobody_cannot_add_a_note(client, unit):
    login(client, "test:nobody")
    resp = client.post(f"/inv/admin/units/{unit.id}/notes",
                       data={"note_type": "ADMIN", "body": "x"})
    assert resp.status_code == 403
    assert db.session.query(InvUnitNote).count() == 0


def test_operator_still_cannot_edit_details(client, unit):
    login(client, "test:operator")
    assert client.post(f"/inv/admin/units/{unit.id}/details", data={"name": "X"}).status_code == 403


def test_save_details_leaves_notes_alone(client, unit):
    unit.notes = "Invented earlier"
    db.session.commit()
    login(client, "test:invadmin")
    client.post(f"/inv/admin/units/{unit.id}/details", data={"name": "X"})
    db.session.expire_all()
    assert db.session.get(InvUnit, unit.id).notes == "Invented earlier"
    rows = _audit(unit)
    assert rows and all("notes" not in changes for _, _, changes in rows)


def test_clear_old_notes_route_is_gone(client, unit):
    login(client, "test:invadmin")
    resp = client.post(f"/inv/admin/units/{unit.id}/imported-notes/clear")
    assert resp.status_code in (404, 405)


@pytest.fixture
def bare(inv):
    unit = add_unit(inv.laptop, None, ACTOR, [("SERIAL", "SN-BARE01")], name="MAG-LAMP-003")
    db.session.commit()
    return unit


def _numbers(unit):
    return [i.value for i in db.session.query(InvUnitIdentifier).filter_by(
        unit_id=unit.id, retired_at=None, kind="FESTOPS_LABEL")]


GIVE = "Give this asset an A number and print"


def test_admin_gives_an_unnumbered_unit_a_u_number_and_prints(client, bare, printer):
    login(client, "test:invadmin")
    base = f"/inv/admin/units/{bare.id}"
    assert GIVE in client.get(f"{base}?tab=edit").get_data(as_text=True)
    resp = client.post(f"{base}/give-number", follow_redirects=True)
    (code,) = _numbers(bare)
    assert code[0] == "A" and len(code) == 4
    assert f"{code} added and sent to the printer." in resp.get_data(as_text=True)
    (job,) = db.session.query(InvPrintJob).all()
    assert job.unit_id == bare.id and job.code == code
    (action, who, changes), = _audit(bare)
    assert action == "ADD_CODE" and who == "test:invadmin"
    assert f"Label {code}" in changes["codes"]["new"]
    assert GIVE not in client.get(f"{base}?tab=edit").get_data(as_text=True)


def test_give_number_is_refused_when_the_unit_has_one(client, unit, printer):
    login(client, "test:invadmin")
    base = f"/inv/admin/units/{unit.id}"
    assert GIVE not in client.get(f"{base}?tab=edit").get_data(as_text=True)
    resp = client.post(f"{base}/give-number", follow_redirects=True)
    assert "already has a number" in resp.get_data(as_text=True)
    assert _numbers(unit) == ["A001"]
    assert db.session.query(InvPrintJob).count() == 0 and _audit(unit) == []


def test_give_number_is_hidden_and_refused_for_a_retired_unit(client, bare, printer):
    from app.inventory.ledger import set_condition
    set_condition(bare, "RETIRED")
    db.session.commit()
    login(client, "test:invadmin")
    base = f"/inv/admin/units/{bare.id}"
    assert GIVE not in client.get(f"{base}?tab=edit").get_data(as_text=True)
    resp = client.post(f"{base}/give-number", follow_redirects=True)
    assert "A retired asset cannot be given a number." in resp.get_data(as_text=True)
    assert _numbers(bare) == [] and db.session.query(InvPrintJob).count() == 0


def test_give_number_without_a_printer_still_adds_the_number(client, bare):
    login(client, "test:invadmin")
    resp = client.post(f"/inv/admin/units/{bare.id}/give-number", follow_redirects=True)
    (code,) = _numbers(bare)
    page = resp.get_data(as_text=True)
    assert f"{code} added, but the label could not be sent." in page
    assert "No printer is set for asset labels." in page
    assert db.session.query(InvPrintJob).count() == 0
    assert [a for a, _, _ in _audit(bare)] == ["ADD_CODE"]


def test_operator_sees_no_give_number_button(client, bare, printer):
    login(client, "test:operator")
    base = f"/inv/admin/units/{bare.id}"
    assert GIVE not in client.get(f"{base}?tab=edit").get_data(as_text=True)
    assert client.post(f"{base}/give-number").status_code == 403
    assert _numbers(bare) == []


def _selects(fn):
    """Count SELECT statements run by fn."""
    from sqlalchemy import event
    seen = [0]

    def count(conn, cursor, statement, *args):
        if statement.lstrip().upper().startswith("SELECT"):
            seen[0] += 1

    event.listen(db.engine, "before_cursor_execute", count)
    try:
        fn()
    finally:
        event.remove(db.engine, "before_cursor_execute", count)
    return seen[0]


def _placed_tvs(inv, start, count):
    from tests.inventory.helpers import make_container
    for i in range(start, start + count):
        bin_ = make_container(inv, f"C-{9000 + i}", kind="BIN")
        add_unit(inv.laptop, bin_, ACTOR, [("FESTOPS_LABEL", f"PL-{i:03d}")],
                 name=f"Placed TV {i:03d}")
    db.session.commit()


def test_kind_and_search_lists_load_related_rows_up_front(client, inv):
    _tv_kind(inv)
    login(client, "test:operator")
    _placed_tvs(inv, 0, 3)
    for args in ({"kind": "TV"}, {"q": "placed tv"}):
        few = _selects(lambda: client.get("/inv/admin/units", query_string=args))
        _placed_tvs(inv, len(db.session.query(InvUnit).all()), 4)
        more = _selects(lambda: client.get("/inv/admin/units", query_string=args))
        assert more == few, args


def test_kind_list_puts_unnamed_units_last(client, inv):
    _tv_kind(inv)
    plain = add_unit(inv.laptop, None, ACTOR, [("FESTOPS_LABEL", "PL-900")])
    named = add_unit(inv.laptop, None, ACTOR, [("FESTOPS_LABEL", "PL-901")], name="Zed TV")
    first = add_unit(inv.laptop, None, ACTOR, [("FESTOPS_LABEL", "PL-902")], name="Alpha TV")
    db.session.commit()
    login(client, "test:operator")
    page = client.get("/inv/admin/units", query_string={"kind": "TV"}).get_data(as_text=True)
    order = sorted((page.index(f"/inv/admin/units/{u.id}\""), u.id) for u in (plain, named, first))
    assert [uid for _, uid in order] == [first.id, named.id, plain.id]


@pytest.fixture
def nameless_number(inv):
    unit = add_unit(inv.laptop, None, ACTOR, [], name="Lobby Laptop")
    db.session.commit()
    return unit


def test_unit_without_a_number_says_so_and_never_shows_its_database_id(client, nameless_number):
    login(client, "test:operator")
    page = _search(client, "Lobby")
    assert "Lobby Laptop" in page
    assert '<span class="muted">No number yet</span>' in page
    assert f"unit {nameless_number.id}" not in page


def test_unit_page_shows_the_internal_id_as_a_muted_line(client, nameless_number):
    login(client, "test:operator")
    page = client.get(f"/inv/admin/units/{nameless_number.id}?tab=edit").get_data(as_text=True)
    assert (f'<div class="muted">Internal database ID: {nameless_number.id}. '
            "For troubleshooting only; it is never printed or scanned.</div>") in page
    assert f"unit {nameless_number.id}" not in page


def test_flag_on_a_unit_with_no_number_reads_in_words(client, nameless_number):
    raise_flag(ACTOR, "COUNT", "DAMAGED", unit=nameless_number)
    db.session.commit()
    login(client, "test:operator")
    page = client.get("/inv/admin/flags").get_data(as_text=True)
    assert "Lobby Laptop (Laptop)" in page
    assert f"unit {nameless_number.id}" not in page


def test_second_give_number_is_refused_when_the_first_won_the_race(
        client, unit, printer, monkeypatch):
    from app.models import InvLabelCode
    monkeypatch.setattr("app.routes.inventory.admin_units._can_give_number", lambda u: True)
    login(client, "test:invadmin")
    before = InvLabelCode.query.count()
    resp = client.post(f"/inv/admin/units/{unit.id}/give-number", follow_redirects=True)
    assert "This asset already has a number." in resp.get_data(as_text=True)
    assert _numbers(unit) == ["A001"]
    assert db.session.query(InvPrintJob).count() == 0
    assert InvLabelCode.query.count() == before


def _list(client, **args):
    return client.get("/inv/admin/units", query_string=args)


def _week_units(inv, count=3, names=None):
    from app.models import EventCycle
    event = EventCycle(code="SMF2027", name="SMF 2027", is_active=True, is_default=True)
    db.session.add(event)
    units = [add_unit(inv.laptop, None, ACTOR, [("FESTOPS_LABEL", f"WK-{i:03d}")],
                      name=(names[i] if names else f"Week unit {i:03d}")) for i in range(count)]
    db.session.commit()
    return event, units


def test_units_page_lists_without_a_search(client, inv):
    _week_units(inv)
    login(client, "test:operator")
    assert _list(client).data.count(b'class="unit-row"') == 3


def test_retired_units_show_only_when_searched_for(client, inv):
    _, units = _week_units(inv)
    units[0].condition = "RETIRED"
    db.session.commit()
    login(client, "test:operator")
    assert _list(client).data.count(b'class="unit-row"') == 2
    assert _list(client, q="WK-000").data.count(b'class="unit-row"') == 1


def _check(unit, days_ago, status="CHECKED", event=None):
    """Record a check under an event that is not the default."""
    from datetime import datetime, timedelta
    from app.models import EventCycle, InvPrepStatus
    event = event or db.session.query(EventCycle).filter_by(code="OLD2026").first()
    if event is None:
        event = EventCycle(code="OLD2026", name="Old 2026", is_active=True, is_default=False)
        db.session.add(event)
        db.session.flush()
    db.session.add(InvPrepStatus(unit_id=unit.id, event_cycle_id=event.id, status=status,
                                 created_at=datetime.utcnow() - timedelta(days=days_ago)))
    db.session.commit()


def _since(days):
    from datetime import timedelta
    from app.inventory.printing import local_today
    return (local_today() - timedelta(days=days)).isoformat()


def test_show_filters_narrow_the_list(client, inv):
    _, units = _week_units(inv, 4)
    nameless = add_unit(inv.laptop, None, ACTOR, [], name="No tag")
    _check(units[0], 2)
    _check(units[1], 2, "FAILED_CHECK")
    db.session.commit()
    login(client, "test:operator")

    def ids(show):
        page = _list(client, show=show, since=_since(10)).get_data(as_text=True)
        return {u.id for u in units + [nameless] if f"/inv/admin/units/{u.id}\"" in page}

    assert ids("checked") == {units[0].id, units[1].id}
    assert ids("not_checked") == {units[2].id, units[3].id, nameless.id}
    assert ids("broken") == {units[1].id}
    assert ids("no_number") == {nameless.id}


def test_units_filter_checked_since(client, inv):
    _, units = _week_units(inv, 2)
    _check(units[0], 20)
    _check(units[1], 2)
    login(client, "test:operator")
    page = _list(client, show="checked", since=_since(10)).get_data(as_text=True)
    assert f"/inv/admin/units/{units[1].id}\"" in page
    assert f"/inv/admin/units/{units[0].id}\"" not in page


def test_show_filters_leave_out_rented_units_and_the_plain_list_keeps_them(client, inv):
    _, (owned,) = _week_units(inv, 1)
    rented = add_unit(inv.laptop, None, ACTOR, [], name="Rented laptop")
    rented.ownership = "RENTED"
    seen_rental = add_unit(inv.laptop, None, ACTOR, [("SERIAL", "SN-RENT-2")], name="Rental two")
    seen_rental.ownership = "RENTED"
    db.session.commit()
    _check(seen_rental, 1)
    login(client, "test:operator")

    def ids(**args):
        page = _list(client, since=_since(10), **args).get_data(as_text=True)
        return {u.id for u in (owned, rented, seen_rental) if f"/inv/admin/units/{u.id}\"" in page}

    assert ids(show="no_number") == set()
    assert ids(show="not_checked") == {owned.id}
    assert ids(show="checked") == set()
    assert ids() == {owned.id, rented.id, seen_rental.id}


def test_units_list_has_the_new_columns(client, inv):
    import re
    _week_units(inv, 1)
    login(client, "test:operator")
    page = _list(client).get_data(as_text=True)
    heads = re.findall(r"<th>(.*?)</th>", page)
    assert heads == ["Name", "Number", "Item", "Last checked",
                     "Last seen", "Condition", "Where", "Flags"]
    assert "Number and name" not in page and "This week" not in page


def test_units_list_cells_for_a_checked_named_unit(client, inv):
    from tests.inventory.helpers import make_container
    from app.inventory.printing import local_day
    from datetime import datetime, timedelta
    _, (u,) = _week_units(inv, 1, names=["Front desk"])
    box = make_container(inv, "C6TS", kind="BIN", name="Back shelf")
    u.current_container_id = box.id
    db.session.commit()
    _check(u, 3)
    login(client, "test:operator")
    page = _list(client).get_data(as_text=True)
    stamp = local_day(datetime.utcnow() - timedelta(days=3))
    assert f'<a href="/inv/admin/units/{u.id}">Front desk</a>' in page
    assert "WK-000" in page
    assert f"Works · {stamp}" in page
    assert "Back shelf" in page


def test_units_list_never_checked_and_not_placed(client, inv):
    _week_units(inv, 1)
    login(client, "test:operator")
    row = _list(client).get_data(as_text=True).split('class="unit-row"')[1].split("</tr>")[0]
    assert "Never" in row and "Not placed yet" in row


def test_units_list_links_a_nameless_numberless_unit(client, inv):
    u = add_unit(inv.laptop, None, ACTOR, [("SERIAL", "SN-BARE-1")])
    retire_identifier(u.identifiers[0])
    db.session.commit()
    login(client, "test:operator")
    page = _list(client).get_data(as_text=True)
    assert (f'<a href="/inv/admin/units/{u.id}"><span class="muted">No number yet</span></a>'
            in page)


def test_units_list_summary_line(client, inv):
    _, units = _week_units(inv, 2)
    _check(units[0], 2)
    _check(units[1], 2, "FAILED_CHECK")
    login(client, "test:operator")
    from app.inventory.last_check import since_start
    from app.inventory.printing import local_day
    from datetime import date
    since = _since(10)
    page = _list(client, since=since).get_data(as_text=True)
    day = local_day(since_start(date.fromisoformat(since)))
    assert f"2 assets, 2 of 2 checked since {day}, 1 broken" in page


def test_units_list_says_so_when_the_date_cannot_be_used(client, inv):
    _week_units(inv, 1)
    login(client, "test:operator")
    sentence = "That date could not be used, so this shows the last 30 days."
    assert sentence in _list(client, since="nope").get_data(as_text=True)
    assert sentence not in _list(client, since=_since(10)).get_data(as_text=True)
    assert sentence not in _list(client).get_data(as_text=True)


def test_units_list_query_count_is_fixed(client, inv):
    login(client, "test:operator")
    _week_units(inv, 3)
    few = _selects(lambda: _list(client))
    for i in range(3, 30):
        add_unit(inv.laptop, None, ACTOR, [("FESTOPS_LABEL", f"QN-{i:03d}")], name=f"Many {i}")
    db.session.commit()
    assert _selects(lambda: _list(client)) == few


def test_page_shows_where_and_counts(client, inv):
    from tests.inventory.helpers import make_container
    _, units = _week_units(inv, 2)
    bin_ = make_container(inv, "C6TS", kind="BIN", name="Back shelf")
    units[0].current_container_id = bin_.id
    db.session.commit()
    _check(units[0], 2)
    login(client, "test:operator")
    page = _list(client, since=_since(10)).get_data(as_text=True)
    assert "2 assets, 1 of 2 checked since" in page and ", 0 broken" in page
    assert "C6TS Back shelf" in page
    assert ">More filters<" in page


def test_list_pages_fifty_at_a_time(client, inv):
    _week_units(inv, 55)
    login(client, "test:operator")
    assert _list(client).data.count(b'class="unit-row"') == 50
    assert _list(client, page=2).data.count(b'class="unit-row"') == 5


def test_csv_holds_every_matching_row(client, inv):
    _week_units(inv, 55)
    login(client, "test:operator")
    resp = _list(client, format="csv")
    assert resp.mimetype == "text/csv"
    assert len(resp.get_data(as_text=True).strip().splitlines()) == 56


def test_units_csv_headers(client, inv):
    _week_units(inv, 1)
    login(client, "test:operator")
    first = _list(client, format="csv").get_data(as_text=True).splitlines()[0]
    assert first == ("Name,Number,Item,Model number,Last checked,"
                     "Last checked at,Last seen,Condition,Where,Open flags")


def test_csv_neutralises_formulas(client, inv):
    _week_units(inv, 1, names=["=SUM(A1)"])
    login(client, "test:operator")
    assert "'=SUM(A1)" in _list(client, format="csv").get_data(as_text=True)


def test_csv_last_checked_is_warehouse_local_time(client, inv):
    from datetime import datetime
    from app.models import EventCycle, InvPrepStatus
    _, units = _week_units(inv, 1)
    event = EventCycle(code="OLD2026", name="Old 2026", is_active=True, is_default=False)
    db.session.add(event)
    db.session.flush()
    db.session.add(InvPrepStatus(unit_id=units[0].id, event_cycle_id=event.id, status="CHECKED",
                                 created_at=datetime(2026, 12, 8, 2, 30)))
    db.session.commit()
    login(client, "test:operator")
    row = _list(client, format="csv").get_data(as_text=True).splitlines()[1]
    assert ",Works,2026-12-07 21:30," in row


def test_local_iso_converts_utc():
    from datetime import datetime
    from app.inventory.printing import local_iso
    assert local_iso(datetime(2026, 12, 8, 2, 30)) == "2026-12-07 21:30"


def test_csv_filename_uses_local_date(client, inv, monkeypatch):
    from datetime import date
    _week_units(inv, 1)
    monkeypatch.setattr("app.routes.inventory.admin_units.local_today",
                        lambda: date(2026, 12, 4))
    login(client, "test:operator")
    assert 'filename="assets-2026-12-04.csv"' in _list(client, format="csv").headers[
        "Content-Disposition"]


def test_csv_says_never_for_an_unchecked_unit(client, inv):
    _week_units(inv, 1)
    login(client, "test:operator")
    row = _list(client, format="csv").get_data(as_text=True).splitlines()[1].split(",")
    assert row[4] == "Never" and row[5] == ""


def test_csv_honours_the_show_filter(client, inv):
    _, units = _week_units(inv, 3)
    _check(units[1], 1, "FAILED_CHECK")
    login(client, "test:operator")
    lines = _list(client, format="csv", show="broken").get_data(as_text=True).splitlines()
    assert len(lines) == 2 and "WK-001" in lines[1]


def test_pager_next_link_keeps_the_filters(client, inv):
    import re
    from html import unescape
    _tv_kind(inv)
    for i in range(55):
        add_unit(inv.laptop, None, ACTOR, [("FESTOPS_LABEL", f"PG-{i:03d}")], name=f"Pager {i:03d}")
    db.session.commit()
    login(client, "test:operator")
    page = _list(client, q="pager", kind="TV", show="not_checked").get_data(as_text=True)
    href = unescape(re.search(r'<a href="([^"]*)">Next</a>', page).group(1))
    assert "q=pager" in href and "kind=TV" in href and "show=not_checked" in href
    assert "page=2" in href


def test_csv_does_not_query_per_unit(client, inv):
    from app.models import EventCycle, InvContainerKind, InvPrepStatus
    from tests.inventory.helpers import make_container
    login(client, "test:operator")
    event = EventCycle(code="SMF2027", name="SMF 2027", is_active=True, is_default=True)
    db.session.add(event)
    db.session.flush()

    def add_placed(count, start):
        # Each unit gets its own container and container kind, so a lazy load of
        # container.kind cannot be satisfied from the session's identity map.
        for i in range(start, start + count):
            kind = InvContainerKind(code=f"K{i}", name=f"Kind {i}", sort_order=i, is_active=True)
            db.session.add(kind)
            db.session.flush()
            inv.kinds[f"K{i}"] = kind
            box = make_container(inv, f"C1{i:02d}", kind=f"K{i}")
            unit = add_unit(inv.laptop, box, ACTOR, [("FESTOPS_LABEL", f"QC-{i:03d}")])
            db.session.flush()
            db.session.add(InvPrepStatus(unit_id=unit.id, event_cycle_id=event.id,
                                         status="CHECKED"))
        db.session.commit()

    add_placed(2, 0)
    few = _selects(lambda: _list(client, format="csv"))
    add_placed(4, 2)
    assert _selects(lambda: _list(client, format="csv")) == few


def _page(client, unit):
    return client.get(f"/inv/admin/units/{unit.id}").get_data(as_text=True)


def _prep(event, unit, status, when=None):
    from app.models import InvPrepStatus
    db.session.add(InvPrepStatus(unit_id=unit.id, event_cycle_id=event.id, status=status,
                                 **({"created_at": when} if when else {})))
    db.session.commit()


def test_unit_page_status_says_works_with_local_time(client, inv):
    from datetime import datetime
    event, (u,) = _week_units(inv, 1)
    _prep(event, u, "CHECKED", datetime(2026, 12, 8, 15, 14))
    login(client, "test:operator")
    page = _page(client, u)
    assert '<span class="works">Works</span> &middot; checked Dec 8 at 10:14 AM' in page
    assert page.index("Last checked") < page.index('id="where"')


def test_unit_page_status_says_broken(client, inv):
    event, (u,) = _week_units(inv, 1)
    _prep(event, u, "FAILED_CHECK")
    login(client, "test:operator")
    assert '<span class="broken">Broken</span> &middot; checked' in _page(client, u)


def test_unit_page_status_not_checked_has_no_time(client, inv):
    _, (u,) = _week_units(inv, 1)
    login(client, "test:operator")
    assert "Never" in _page(client, u)


def test_unit_page_without_a_default_event_still_says_where(client, unit):
    login(client, "test:operator")
    page = _page(client, unit)
    assert "Not placed yet" in page
    assert "In service" in page


def test_unit_page_without_a_default_event_shows_the_container(client, inv):
    from tests.inventory.helpers import make_container
    box = make_container(inv, "C8SB", name="Shelf three")
    u = add_unit(inv.laptop, box, ACTOR, [("FESTOPS_LABEL", "PL-003")])
    db.session.commit()
    login(client, "test:operator")
    assert "Shelf three" in _page(client, u)


def test_units_csv_says_where_for_a_placed_unit_with_no_check(client, inv):
    from tests.inventory.helpers import make_container
    box = make_container(inv, "C8SC", name="Shelf four")
    add_unit(inv.laptop, box, ACTOR, [("FESTOPS_LABEL", "PL-004")])
    db.session.commit()
    login(client, "test:operator")
    assert "Shelf four" in _list(client, format="csv").get_data(as_text=True)


def test_unit_page_shows_where_for_a_placed_unit(client, inv):
    from tests.inventory.helpers import make_container
    event, _ = _week_units(inv, 0)
    box = make_container(inv, "C8S9", name="Shelf nine")
    u = add_unit(inv.laptop, box, ACTOR, [("FESTOPS_LABEL", "PL-001")])
    db.session.commit()
    _prep(event, u, "CHECKED")
    login(client, "test:operator")
    assert "Shelf nine" in _page(client, u)


def test_unit_page_counts_open_flags(client, unit):
    login(client, "test:operator")
    page = _page(client, unit)
    assert "open flag" not in page and 'id="flags"' not in page
    raise_flag(ACTOR, "LOOKUP", "DAMAGED", unit=unit)
    db.session.commit()
    page = _page(client, unit)
    href = f"/inv/admin/units/{unit.id}#flags"
    assert f'<a href="{href}" data-show-tab="about">1 open flag</a>' in page and 'id="flags"' in page
    assert "1 open flags" not in page


def test_page_opens_on_about(client, unit):
    login(client, "test:invadmin")
    page = _page(client, unit)
    assert "Last checked" in page and 'id="where"' in page
    assert "Assigned to: not tracked yet" in page
    assert "Checked out to: not tracked yet" in page
    assert "Allocated to: nothing" in page


def test_asset_page_shows_its_allocation(client, alloc):
    from tests.inventory.helpers import make_allocation, make_asset, supply_line
    asset = make_asset(alloc.tv, "A001")
    make_allocation(asset, supply_line(alloc, alloc.alpha, 1, notes="one 4K"))
    db.session.commit()
    login(client, "test:invadmin")
    page = _page(client, asset)
    assert "Allocated to: Alpha Team for TST27 \u00b7 one 4K" in page
    assert "Allocated to: nothing" not in page


def test_edit_tab_for_admin(client, unit):
    login(client, "test:invadmin")
    page = client.get(f"/inv/admin/units/{unit.id}?tab=edit").get_data(as_text=True)
    assert 'name="condition"' in page and "Internal database ID" in page


def test_unknown_tab_opens_about(client, unit):
    login(client, "test:invadmin")
    page = client.get(f"/inv/admin/units/{unit.id}?tab=bogus").get_data(as_text=True)
    start = page.index('class="tab-btn active"')
    assert 'data-tab="about"' in page[start:start + 200]


def test_edit_tab_for_operator_has_print_only(client, unit):
    login(client, "test:operator")
    page = client.get(f"/inv/admin/units/{unit.id}?tab=edit").get_data(as_text=True)
    assert "Internal database ID" in page
    assert 'name="condition"' not in page and "unit_set_details" not in page
    assert f"/units/{unit.id}/details" not in page
    assert f"/units/{unit.id}/print" in page and 'name="mode"' in page


def test_error_returns_to_edit(client, unit):
    login(client, "test:invadmin")
    resp = client.post(f"/inv/admin/units/{unit.id}/identifiers",
                       data={"kind": "SERIAL", "value": "U-00099"})
    assert resp.headers["Location"].endswith("tab=edit")
    resp = client.post(f"/inv/admin/units/{unit.id}/give-number")
    assert resp.headers["Location"].endswith("tab=edit")
    page = client.get(resp.headers["Location"]).get_data(as_text=True)
    assert "already has a number" in page and 'name="condition"' in page


def test_success_returns_to_about(client, unit):
    login(client, "test:invadmin")
    resp = client.post(f"/inv/admin/units/{unit.id}/condition", data={"condition": "REPAIR"})
    assert "tab=" not in resp.headers["Location"]


def test_note_success_returns_to_notes_tab(client, unit):
    login(client, "test:operator")
    resp = client.post(f"/inv/admin/units/{unit.id}/notes",
                       data={"note_type": "PICKER", "body": "Invented"})
    assert resp.headers["Location"].endswith("tab=notes")


def test_notes_tab_shows_every_note_unfolded(client, unit):
    login(client, "test:operator")
    for i in range(3):
        client.post(f"/inv/admin/units/{unit.id}/notes",
                    data={"note_type": "PICKER", "body": f"Invented {i}"})
    client.post(f"/inv/admin/units/{unit.id}/notes",
                data={"note_type": "PICKER", "body": "Invented 3"})
    page = _page(client, unit)
    assert "Show all notes" not in page
    assert all(f"Invented {i}" in page for i in range(4))
    assert '<span class="tab-count">4</span>' in page and "Picker" in page


def test_this_week_line_is_gone(client, inv):
    _, (u,) = _week_units(inv, 1)
    login(client, "test:operator")
    page = _page(client, u)
    assert "This week:" not in page and "Fix this unit" not in page


def test_every_form_still_posts_where_it_did(client, inv):
    bare_unit = add_unit(inv.laptop, None, ACTOR, [("SERIAL", "SN-FORMS1")], name="Forms unit")
    db.session.commit()
    login(client, "test:invadmin")
    page = client.get(f"/inv/admin/units/{bare_unit.id}?tab=edit").get_data(as_text=True)
    base = f"/inv/admin/units/{bare_unit.id}"
    serial = next(i for i in bare_unit.identifiers if i.value == "SN-FORMS1")
    for suffix in ("/details", "/notes", "/print", "/give-number",
                   "/identifiers", "/condition", "/item", f"/identifiers/{serial.id}/retire"):
        assert f'action="/inv{base[4:]}{suffix}"' in page, suffix


def test_unit_page_shows_note_and_history_times_in_the_at_form(client, unit):
    from datetime import datetime
    from app.inventory.notes import add_note
    from app.inventory.printing import local_stamp, local_when
    moment = datetime(2026, 11, 7, 22, 53)
    note = add_note(unit, "ADMIN", "Bracket bent", "test:invadmin")
    note.created_at = moment
    db.session.commit()
    login(client, "test:invadmin")
    page = _page(client, unit)
    assert f"{local_when(moment)} &middot;" in page or f"{local_when(moment)} \u00b7" in page
    assert f"{local_stamp(moment)} &middot;" not in page and f"{local_stamp(moment)} \u00b7" not in page


def test_about_tab_shows_migrated_notes_with_source_words_and_no_byline(client, unit):
    from app.inventory.notes import SOURCE_WORDS, add_note, import_note
    import_note(unit, "Old system said: spare charger in bin")
    earlier = add_note(unit, "ADMIN", "Typed before notes existed", None, "EARLIER")
    db.session.commit()
    login(client, "test:invadmin")
    page = _page(client, unit)
    assert "Old system said: spare charger in bin" in page
    assert "Typed before notes existed" in page
    assert SOURCE_WORDS["IMPORT"] in page and SOURCE_WORDS["EARLIER"] in page
    assert earlier.created_by_user_id is None
    assert "Unknown" not in page


def _named_unit(inv, name="MAG-TV-107", number="A6TS", container=None):
    u = add_unit(inv.laptop, container, ACTOR, [("FESTOPS_LABEL", number)], name=name)
    db.session.commit()
    return u


def test_unit_page_header_has_name_pill_and_number(client, inv):
    u = _named_unit(inv)
    login(client, "test:operator")
    page = _page(client, u)
    head = page[page.index("<h1"):page.index("</h1>")]
    assert "MAG-TV-107" in head and "pill-approved" in head and "In service" in head
    assert "A6TS" not in head and "A6TS" in page[page.index("</h1>"):page.index('class="request-tab-nav"')]


def _subline(page):
    head = page[page.index("</h1>"):page.index('class="request-tab-nav"')]
    start = head.index('<div class="muted"')
    return head[head.index(">", start) + 1:head.index("</div>", start)]


def test_header_line_skips_a_gear_type_named_like_its_item(client, inv):
    from tests.inventory.helpers import seed_gear_kind
    inv.laptop.gear_kind_id = seed_gear_kind("LAPTOP", "laptop", []).id
    db.session.commit()
    login(client, "test:operator")
    assert _subline(_page(client, _named_unit(inv))) == "Laptop"


def test_header_line_keeps_a_gear_type_with_its_own_name(client, inv):
    _tv_kind(inv)
    login(client, "test:operator")
    assert _subline(_page(client, _named_unit(inv))) == "Laptop · TV"


def test_unit_page_has_four_tabs_and_opens_on_about(client, unit):
    login(client, "test:invadmin")
    page = _page(client, unit)
    for tab in ("about", "notes", "history", "edit"):
        assert f'data-tab="{tab}"' in page
    assert 'class="tab-btn active"' in page
    assert page.index('class="tab-btn active"') < page.index('data-tab="about"') < page.index('data-tab="notes"')


def test_unit_page_opens_on_the_named_tab(client, unit):
    login(client, "test:invadmin")
    page = client.get(f"/inv/admin/units/{unit.id}?tab=edit").get_data(as_text=True)
    start = page.index('class="tab-btn active"')
    assert 'data-tab="edit"' in page[start:start + 200]


def test_open_flags_show_a_callout_and_none_shows_nothing(client, unit):
    login(client, "test:operator")
    assert 'class="callout' not in _page(client, unit)
    raise_flag(ACTOR, "LOOKUP", "DAMAGED", unit=unit)
    db.session.commit()
    page = _page(client, unit)
    box = page[page.index('<div class="callout callout-action'):]
    assert "1 open flag</a>" in box[:200] and "1 open flags" not in page


def test_last_checked_reads_a_check_under_another_event(client, inv):
    from datetime import datetime
    from app.inventory.printing import local_when
    from app.models import EventCycle
    other = EventCycle(code="MWEST2027", name="MAGWest", is_active=True, is_default=False)
    db.session.add(other)
    db.session.commit()
    u = _named_unit(inv)
    when = datetime(2026, 11, 7, 22, 53)
    _prep(other, u, "CHECKED", when)
    login(client, "test:operator")
    page = _page(client, u)
    assert "Last checked" in page and '<span class="works">Works</span>' in page
    assert f"checked {local_when(when)}" in page


def test_never_checked_unit_says_not_checked_yet(client, unit):
    login(client, "test:operator")
    assert "Never" in _page(client, unit)


def test_add_note_lands_on_the_notes_tab(client, unit):
    login(client, "test:operator")
    resp = client.post(f"/inv/admin/units/{unit.id}/notes",
                       data={"note_type": "PICKER", "body": "Invented"})
    assert resp.headers["Location"].endswith("tab=notes")


def test_operator_edit_tab_holds_only_print_label(client, inv):
    bare = add_unit(inv.laptop, None, ACTOR, [("SERIAL", "SN-OPR1")], name="No number unit")
    db.session.commit()
    login(client, "test:invadmin")
    assert "/give-number" in _page(client, bare)
    login(client, "test:operator")
    page = _page(client, bare)
    assert '/print"' in page
    for action in ("/details\"", "/identifiers\"", "/condition\"", "/give-number",
                   "/item\"", "/retire"):
        assert action not in page


def test_edit_form_says_item(client, unit):
    login(client, "test:invadmin")
    page = _page(client, unit)
    assert "<label>Item" in page and "Change item" in page
    assert "Item type" not in page


def test_unit_page_query_count_does_not_grow_with_history(client, inv):
    from datetime import datetime
    from app.inventory.audit import ACTION_CONDITION, record_unit_change
    from app.inventory.flags import resolve_flag
    from app.inventory.ledger import move_unit
    from app.inventory.notes import add_note
    from app.models import EventCycle, InvCheck
    from tests.inventory.helpers import make_container
    event = EventCycle(code="SMF2027", name="SMF 2027", is_active=True, is_default=True)
    db.session.add(event)
    boxes = [make_container(inv, f"C2{i:02d}") for i in range(2)]

    def build(tag, n):
        u = add_unit(inv.laptop, boxes[0], ACTOR, [("FESTOPS_LABEL", tag)])
        for i in range(n):
            add_note(u, "PICKER", f"Invented {i}", "test:invadmin")
            move_unit(u, boxes[(i + 1) % 2], ACTOR)
            resolve_flag(raise_flag(ACTOR, "LOOKUP", "DAMAGED", unit=u), "test:invadmin", "Fixed")
            db.session.add(InvCheck(unit_id=u.id, event_cycle_id=event.id, station_code="UNIT",
                                    status="PASSED", finished_at=datetime(2026, 11, 7, 12, i)))
            record_unit_change(u.id, ACTION_CONDITION,
                               {"condition": {"old": "A", "new": "B"}}, "test:invadmin")
        raise_flag(ACTOR, "LOOKUP", "WRONG_DATA", unit=u)
        db.session.commit()
        return u.id

    small_id, big_id = build("A6XX", 2), build("A6XY", 20)
    login(client, "test:invadmin")

    def measured(unit_id):
        # Warm one-time lookups on this unit, then drop every loaded object so lazy loads count.
        _page(client, db.session.get(InvUnit, unit_id))
        db.session.expire_all()
        db.session.expunge_all()
        return _selects(lambda: _page(client, db.session.get(InvUnit, unit_id)))

    few = measured(small_id)
    assert measured(big_id) == few


def test_refused_note_returns_to_the_notes_tab(client, unit):
    login(client, "test:operator")
    resp = client.post(f"/inv/admin/units/{unit.id}/notes",
                       data={"note_type": "PICKER", "body": ""})
    assert resp.headers["Location"].endswith("tab=notes")


def test_units_table_scrolls_instead_of_breaking_words(client, inv):
    _week_units(inv, 1)
    login(client, "test:operator")
    page = _list(client).get_data(as_text=True)
    assert '<table class="units-table">' in page
    assert "table-layout: auto" in page and "width: max-content" in page


def test_retire_confirm_listener_runs_in_the_capture_phase(client, unit):
    login(client, "test:invadmin")
    page = client.get(f"/inv/admin/units/{unit.id}").get_data(as_text=True)
    script = page[page.index("data-retire-confirm'"):]
    script = script[:script.index("</script>")]
    assert "e.stopPropagation();" in script and script.rstrip().endswith("}, true);")


def test_open_flags_callout_opens_about_first(client, unit):
    raise_flag(ACTOR, "LOOKUP", "DAMAGED", unit=unit)
    db.session.commit()
    for who in ("test:operator", "test:invadmin"):
        login(client, who)
        page = _page(client, unit)
        assert f'#flags" data-show-tab="about">1 open flag</a>' in page
        assert '.tab-btn[data-tab="' in page


def test_csv_leaves_last_seen_empty_when_a_unit_was_never_seen(client, inv):
    from app.models import InvMovement
    _, (u,) = _week_units(inv, 1)
    InvMovement.query.filter_by(unit_id=u.id).delete()
    db.session.commit()
    login(client, "test:operator")
    row = _list(client, format="csv").get_data(as_text=True).splitlines()[1].split(",")
    assert row[6] == ""


def test_assets_list_and_page_use_the_new_words(client, unit):
    login(client, "test:invadmin")
    listing = client.get("/inv/admin/units").get_data(as_text=True)
    assert "<h1>Assets</h1>" in listing and "<th>Number</th>" in listing
    assert "<th>Item</th>" in listing
    page = client.get(f"/inv/admin/units/{unit.id}?tab=edit").get_data(as_text=True)
    assert "<h2>Numbers</h2>" in page and "Change item" in page and "Add a number" in page


def test_add_number_with_an_unknown_kind_says_number(client, unit):
    login(client, "test:invadmin")
    resp = client.post(f"/inv/admin/units/{unit.id}/identifiers",
                       data={"kind": "BOGUS", "value": "X1"}, follow_redirects=True)
    assert "Pick what kind of number this is." in resp.get_data(as_text=True)


def test_assets_list_filters_found(client, inv, unit):
    other = add_unit(inv.laptop, None, ACTOR, [("FESTOPS_LABEL", "A0R9")])
    unit.condition = "FOUND"
    db.session.commit()
    login(client, "test:invadmin")
    html = client.get("/inv/admin/units?show=found").get_data(as_text=True)
    assert "A001" in html and "A0R9" not in html
    assert other.condition == "IN_SERVICE"


def test_assets_page_marks_the_found_button_pressed(client, inv, unit):
    login(client, "test:invadmin")
    html = client.get("/inv/admin/units?show=found").get_data(as_text=True)
    assert 'value="found" class="btn btn-small" aria-pressed="true"' in html


def test_an_allocated_asset_cannot_change_item(client, alloc):
    from tests.inventory.helpers import make_allocation, make_asset, supply_line
    unit = make_asset(alloc.tv, "A001")
    make_allocation(unit, supply_line(alloc, alloc.alpha, 1))
    db.session.commit()
    login(client, "test:invadmin")
    resp = client.post(f"/inv/admin/units/{unit.id}/item", data={"item_id": str(alloc.printer.id)})
    assert db.session.get(InvUnit, unit.id).item_id == alloc.tv.id
    page = client.get(resp.headers["Location"]).get_data(as_text=True)
    assert "A001 is allocated. Release it before changing its item." in page


def test_a_rented_asset_on_a_line_keeps_its_item(client, inv):
    from app.inventory.rentals import add_line, create_order, receive_rental
    from app.models import EventCycle
    event = EventCycle(code="TST27", name="Test 2027", is_default=True, sort_order=1)
    db.session.add(event)
    db.session.flush()
    line = add_line(create_order(event.id, "Vendor A", None, None, "test:invadmin"),
                    inv.laptop, "Model X", 5, "TAG")
    unit_id = receive_rental(line.id, ACTOR, tag="0001234")["unit_id"]
    db.session.commit()
    login(client, "test:invadmin")
    refusal = "This asset is on a rental, so its item cannot change."
    url = f"/inv/admin/units/{unit_id}"
    page = client.get(url).get_data(as_text=True)
    assert refusal in page and f"{url}/item" not in page
    assert "beside the asset's R number" in page
    assert "Model X" in client.get("/inv/admin/units?format=csv").get_data(as_text=True)
    r = client.post(f"{url}/item", data={"item_id": inv.wap.id}, follow_redirects=True)
    assert refusal in r.get_data(as_text=True)
    assert db.session.get(InvUnit, unit_id).item_id == inv.laptop.id
