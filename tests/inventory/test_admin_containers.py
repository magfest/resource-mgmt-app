from app import db
from app.models import InvContainer, InvMovement
from tests.inventory.helpers import login, make_container


def test_batch_create_allocates_codes_and_logs_each(client, inv):
    login(client, "test:invadmin")
    client.post("/inv/admin/containers", data={
        "kind_id": str(inv.kinds["PALLET"].id), "count": "3"})
    codes = [c.label_code for c in InvContainer.query.order_by(InvContainer.id)]
    assert len(set(codes)) == 3 and all(c[0] == "C" and len(c) == 4 for c in codes)
    assert InvMovement.query.filter(InvMovement.subject_container_id.isnot(None)).count() == 3


def test_moving_a_container_into_its_child_is_refused(client, inv):
    login(client, "test:invadmin")
    client.post("/inv/admin/containers", data={"kind_id": str(inv.kinds["PALLET"].id), "count": "1"})
    pallet = InvContainer.query.one()
    client.post("/inv/admin/containers", data={
        "kind_id": str(inv.kinds["BIN"].id), "count": "1", "parent_code": pallet.label_code})
    bin_ = InvContainer.query.filter(InvContainer.id != pallet.id).one()

    response = client.post(f"/inv/admin/containers/{pallet.id}", data={
        "kind_id": str(inv.kinds["PALLET"].id), "parent_code": bin_.label_code},
        follow_redirects=True)
    assert "inside itself" in response.get_data(as_text=True)
    assert db.session.get(InvContainer, pallet.id).parent_id is None


def test_operator_cannot_create_containers(client, inv):
    login(client, "test:operator")
    response = client.post("/inv/admin/containers", data={
        "kind_id": str(inv.kinds["BIN"].id), "count": "1"})
    assert response.status_code == 403


def test_inactive_kind_stays_selected_when_renaming(client, inv):
    pallet_container = make_container(inv, "C001", kind="PALLET")
    inv.kinds["PALLET"].is_active = False
    db.session.commit()
    login(client, "test:invadmin")

    page = client.get(f"/inv/admin/containers?edit={pallet_container.id}")
    assert "(inactive)" in page.get_data(as_text=True)

    client.post(f"/inv/admin/containers/{pallet_container.id}", data={
        "kind_id": str(inv.kinds["PALLET"].id), "name": "Front stage pallet"})
    saved = db.session.get(InvContainer, pallet_container.id)
    assert saved.kind_id == inv.kinds["PALLET"].id
    assert saved.name == "Front stage pallet"


def test_batch_create_reports_a_code_that_is_already_a_container(client, inv, monkeypatch):
    from app.inventory import ledger
    make_container(inv, "C001", kind="BIN")
    db.session.commit()
    # Skip the pre-check so the unique constraint decides, as it does in a race.
    monkeypatch.setattr(ledger, "_container_exists", lambda code: False)
    monkeypatch.setattr("app.routes.inventory.admin_containers.mint",
                        lambda prefix, count: ["C001"])
    login(client, "test:invadmin")
    response = client.post("/inv/admin/containers", data={
        "kind_id": str(inv.kinds["BIN"].id), "count": "1"}, follow_redirects=True)
    assert response.status_code == 200
    assert "C001 is already a container" in response.get_data(as_text=True)
    assert InvContainer.query.count() == 1


def test_containers_page_lists_locations_then_containers(client, inv):
    shelf = make_container(inv, "C8WD", kind="LOCATION", name="Shelf A")
    make_container(inv, "C8WE", kind="PALLET", parent=shelf)
    db.session.commit()
    login(client, "test:invadmin")
    page = client.get("/inv/admin/containers").get_data(as_text=True)
    assert "<h1>Locations and containers</h1>" in page
    locations, containers = page.split("<h2>Containers</h2>")
    assert "<h2>Locations</h2>" in locations and "C8WD" in locations and "C8WE" not in locations
    assert "C8WE" in containers


def test_batch_create_binds_each_code_to_its_container(client, inv):
    from app.inventory.labels import lookup
    login(client, "test:invadmin")
    client.post("/inv/admin/containers", data={"kind_id": str(inv.kinds["LOCATION"].id),
                                               "count": "2"})
    for place in InvContainer.query.all():
        row = lookup(place.label_code)
        assert place.label_code[0] == "P"
        assert (row.status, row.entity_type, row.entity_id) == ("ACTIVE", "CONTAINER", place.id)


def _created(client, inv, kind):
    client.post("/inv/admin/containers", data={"kind_id": str(inv.kinds[kind].id), "count": "1"})
    return InvContainer.query.order_by(InvContainer.id.desc()).first()


def test_kind_change_across_fixed_recodes_and_aliases(client, inv):
    from app.inventory.labels import alias, lookup
    from app.inventory.resolver import resolve
    login(client, "test:invadmin")
    bin_ = _created(client, inv, "BIN")
    old = bin_.label_code
    response = client.post(f"/inv/admin/containers/{bin_.id}", data={
        "kind_id": str(inv.kinds["LOCATION"].id), "name": ""}, follow_redirects=True)
    new = db.session.get(InvContainer, bin_.id).label_code
    assert new[0] == "P" and new != old
    assert f"Kind changed. {old} is now {new}; print its new label." in response.get_data(as_text=True)
    assert lookup(old).status == "RETIRED"
    assert (lookup(new).status, lookup(new).entity_id) == ("ACTIVE", bin_.id)
    row = alias(old)
    assert (row.old_kind, row.new_code, row.entity_type, row.entity_id) == (
        "LABEL", new, "CONTAINER", bin_.id)
    assert resolve(new).container.id == bin_.id


def test_kind_change_within_one_side_keeps_the_code(client, inv):
    login(client, "test:invadmin")
    bin_ = _created(client, inv, "BIN")
    old = bin_.label_code
    client.post(f"/inv/admin/containers/{bin_.id}", data={
        "kind_id": str(inv.kinds["PALLET"].id), "name": ""})
    changed = db.session.get(InvContainer, bin_.id)
    assert changed.label_code == old and changed.kind_id == inv.kinds["PALLET"].id


def test_a_recode_points_older_aliases_at_the_new_code(client, inv):
    from app.inventory.labels import alias
    from app.inventory.resolver import resolve
    from app.models import InvLabelAlias
    login(client, "test:invadmin")
    bin_ = _created(client, inv, "BIN")
    db.session.add(InvLabelAlias(old_code="C-0042", old_kind="LABEL", entity_type="CONTAINER",
                                 entity_id=bin_.id, new_code=bin_.label_code))
    db.session.commit()
    client.post(f"/inv/admin/containers/{bin_.id}", data={
        "kind_id": str(inv.kinds["LOCATION"].id), "name": ""})
    new = db.session.get(InvContainer, bin_.id).label_code
    assert new[0] == "P" and alias("C-0042").new_code == new
    assert resolve("C-0042").code == new
