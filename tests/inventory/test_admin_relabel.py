"""The relabel page: things still wearing an old label, and printing their new ones."""
from datetime import datetime

import pytest

from app import db
from app.inventory.ledger import Actor, add_unit, create_container, recode_container
from app.inventory.printing import unit_number
from app.inventory.unit_station import give_unit_number
from app.models import InvLabelAlias, InvLabelCode, InvPrintJob
from app.models.constants import (
    INV_JOB_CONTAINER, INV_JOB_ITEM, INV_JOB_OWNED_UNIT,
)
from tests.inventory.helpers import login, print_codes, route_printer

ACTOR = Actor(user_id="test:invadmin")
PAGE = "/inv/admin/labels/relabel"
QUEUE = "/inv/admin/labels/relabel/queue"


def _alias(old_code, entity_type, entity_id, new_code, old_kind="LABEL", relabeled=False):
    db.session.add(InvLabelAlias(old_code=old_code, old_kind=old_kind, entity_type=entity_type,
                                 entity_id=entity_id, new_code=new_code,
                                 relabeled_at=datetime.utcnow() if relabeled else None))


def _container(inv, code, kind, name=None, parent=None):
    print_codes(code)
    return create_container(code, inv.kinds[kind], ACTOR, parent=parent, name=name)


@pytest.fixture
def old(inv):
    zone = _container(inv, "P02K", "LOCATION", name="Zone B")
    tote = _container(inv, "C01J", "BIN", name="Tote 1", parent=zone)
    done = _container(inv, "C01K", "BIN")
    unit = add_unit(inv.laptop, tote, ACTOR, [], name="TV-X-030")
    give_unit_number(unit)
    tagged = add_unit(inv.laptop, None, ACTOR, [("MAGFEST_TAG", "FEST00009")], name="TV-X-031")
    give_unit_number(tagged)
    inv.pens.label_code = "Q01A"
    db.session.add(InvLabelCode(code="Q01A", prefix="Q", status="ACTIVE", entity_type="ITEM",
                                entity_id=inv.pens.id))
    db.session.flush()
    _alias("C-0042", "CONTAINER", tote.id, "C01J")
    _alias("C-0043", "CONTAINER", zone.id, "P02K")
    _alias("C-0044", "CONTAINER", done.id, "C01K", relabeled=True)
    _alias("U-00007", "UNIT", unit.id, unit_number(unit))
    _alias("FEST00009", "UNIT", tagged.id, unit_number(tagged), old_kind="TAG")
    _alias("I-0101", "ITEM", inv.pens.id, "Q01A")
    db.session.commit()
    return {"tote": tote, "zone": zone, "unit": unit, "tagged": tagged}


def _routes():
    for job in (INV_JOB_CONTAINER, INV_JOB_OWNED_UNIT, INV_JOB_ITEM):
        route_printer(job, name=job)
    db.session.commit()


def test_page_lists_old_labels_by_group_and_hides_replaced_ones(client, old):
    login(client, "test:operator")
    page = client.get(PAGE).get_data(as_text=True)
    for text in ("Containers", "Places", "Assets", "Items", "C-0042", "C01J", "Tote 1",
                 "C-0043", "P02K", "Zone B", "U-00007", unit_number(old["unit"]), "TV-X-030",
                 "Tag FEST00009", "I-0101", "Q01A", "Blue Pen"):
        assert text in page, text
    assert "C-0044" not in page and "C01K" not in page
    page = page.split("<h1", 1)[1]
    assert page.index("Places") < page.index("C-0043") < page.index("Assets")


def test_page_names_where_a_thing_is(client, old):
    login(client, "test:operator")
    page = client.get(PAGE).get_data(as_text=True)
    assert "P02K Zone B" in page, "the tote sits in the zone"


def test_queue_all_sends_one_job_per_row_with_the_new_code(client, old):
    _routes()
    login(client, "test:invadmin")
    response = client.post(QUEUE, data={"all": "1", "send_token": "relabel1"})
    assert response.status_code == 302 and response.location.endswith("/inv/admin/print-queue")
    codes = sorted(j.code for j in InvPrintJob.query)
    assert codes == sorted(["C01J", "P02K", unit_number(old["unit"]),
                            unit_number(old["tagged"]), "Q01A"])


def test_queue_checked_rows_sends_only_those(client, old):
    _routes()
    login(client, "test:invadmin")
    client.post(QUEUE, data={"code": ["C01J", "Q01A"], "send_token": "relabel2"})
    assert sorted(j.code for j in InvPrintJob.query) == ["C01J", "Q01A"]


def test_queue_ignores_a_code_not_on_the_list(client, old):
    _routes()
    login(client, "test:invadmin")
    client.post(QUEUE, data={"code": ["C01K"], "send_token": "relabel3"})
    assert InvPrintJob.query.count() == 0


def test_a_recoded_container_is_one_row(client, old, inv):
    _routes()
    new = recode_container(old["tote"], inv.kinds["LOCATION"], ACTOR)
    db.session.commit()
    login(client, "test:invadmin")
    page = client.get(PAGE).get_data(as_text=True)
    assert page.count(f"<code>{new}</code>") == 1
    client.post(QUEUE, data={"all": "1", "send_token": "relabel4"})
    assert [j.code for j in InvPrintJob.query].count(new) == 1


def test_an_operator_who_is_not_an_admin_gets_403_on_queue(client, old):
    login(client, "test:operator")
    assert client.post(QUEUE, data={"all": "1"}).status_code == 403
    assert InvPrintJob.query.count() == 0
