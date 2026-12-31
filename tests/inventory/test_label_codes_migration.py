"""Data steps of migration lc8w3n5k2v7d: recode old labels, and put them back on downgrade."""
import importlib.util
from datetime import datetime
from pathlib import Path

import pytest

from app import db
from app.models import (
    InvContainer, InvLabelAlias, InvLabelCode, InvUnit, InvUnitIdentifier, SupplyItem,
)

_PATH = (Path(__file__).resolve().parents[2]
         / "migrations/versions/lc8w3n5k2v7d_label_codes_recode.py")


def _module():
    spec = importlib.util.spec_from_file_location("lc8w3n5k2v7d", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run(step):
    getattr(_module(), step)(db.session.connection())
    db.session.commit()
    db.session.expire_all()


def _ident(unit, kind, value, retired=False):
    db.session.add(InvUnitIdentifier(unit_id=unit.id, kind=kind, value=value,
                                     normalized_value=value.upper(),
                                     retired_at=datetime.utcnow() if retired else None))


def _unit(inv, *idents, ownership="OWNED", condition="IN_SERVICE"):
    unit = InvUnit(item_id=inv.laptop.id, ownership=ownership, condition=condition)
    db.session.add(unit)
    db.session.flush()
    for kind, value in idents:
        _ident(unit, kind, value)
    return unit


def _active(unit_id, kind):
    return [i.value for i in InvUnitIdentifier.query.filter_by(
        unit_id=unit_id, kind=kind, retired_at=None)]


@pytest.fixture
def old(inv):
    """One of each old label, plus things the recode must leave alone."""
    tote = InvContainer(label_code="C-0050", kind_id=inv.kinds["BIN"].id)
    place = InvContainer(label_code="C-51", kind_id=inv.kinds["LOCATION"].id)
    db.session.add_all([tote, place])
    labelled = _unit(inv, ("FESTOPS_LABEL", "U-00001"), ("SERIAL", "SN-1"))
    tagged = _unit(inv, ("MAGFEST_TAG", "FEST00001"))
    both = _unit(inv, ("FESTOPS_LABEL", "U-00002"), ("MAGFEST_TAG", "FEST00002"))
    bare = _unit(inv, ("SERIAL", "SN-2"))
    rented = _unit(inv, ("MAGFEST_TAG", "FEST00003"), ownership="RENTED")
    gone = _unit(inv, ("FESTOPS_LABEL", "U-00003"), condition="RETIRED")
    inv.pens.barcode = "I-101"
    maker = SupplyItem(category_id=inv.category.id, item_name="Tape", unit="each",
                       barcode="012345678905")
    db.session.add(maker)
    db.session.commit()
    return {"tote": tote.id, "place": place.id, "labelled": labelled.id, "tagged": tagged.id,
            "both": both.id, "bare": bare.id, "rented": rented.id, "gone": gone.id,
            "pens": inv.pens.id, "maker": maker.id}


def _snapshot():
    return (sorted((c.id, c.label_code) for c in InvContainer.query),
            sorted((i.unit_id, i.kind, i.value, i.retired_at is None)
                   for i in InvUnitIdentifier.query),
            sorted((s.id, s.barcode, s.label_code) for s in SupplyItem.query),
            sorted((r.code, r.status, r.entity_type, r.entity_id) for r in InvLabelCode.query),
            sorted((a.old_code, a.old_kind, a.new_code) for a in InvLabelAlias.query))


def _alias(old_code):
    return db.session.get(InvLabelAlias, old_code)


def test_recode_gives_each_kind_its_prefix(old):
    _run("recode")
    tote = db.session.get(InvContainer, old["tote"]).label_code
    place = db.session.get(InvContainer, old["place"]).label_code
    a_code = _active(old["labelled"], "FESTOPS_LABEL")
    pens = db.session.get(SupplyItem, old["pens"])
    assert tote[0] == "C" and place[0] == "P" and len(tote) == len(place) == 4
    assert len(a_code) == 1 and a_code[0][0] == "A"
    assert pens.label_code[0] == "Q" and pens.barcode is None
    expected = {"C-0050": ("CONTAINER", old["tote"], tote),
                "C-0051": ("CONTAINER", old["place"], place),
                "U-00001": ("UNIT", old["labelled"], a_code[0]),
                "I-0101": ("ITEM", old["pens"], pens.label_code)}
    for old_code, (entity_type, entity_id, new_code) in expected.items():
        row = _alias(old_code)
        assert (row.old_kind, row.entity_type, row.entity_id, row.new_code) == (
            "LABEL", entity_type, entity_id, new_code)
        code = db.session.get(InvLabelCode, new_code)
        assert (code.status, code.entity_type, code.entity_id) == (
            "ACTIVE", entity_type, entity_id)
    retired = InvUnitIdentifier.query.filter_by(unit_id=old["labelled"], value="U-00001").one()
    assert retired.retired_at is not None
    assert _active(old["labelled"], "SERIAL") == ["SN-1"]


def test_recode_keeps_the_magfest_tag_and_adds_an_a_code(old):
    _run("recode")
    a_code = _active(old["tagged"], "FESTOPS_LABEL")
    assert len(a_code) == 1 and a_code[0][0] == "A"
    assert _active(old["tagged"], "MAGFEST_TAG") == ["FEST00001"]
    row = _alias("FEST00001")
    assert (row.old_kind, row.entity_type, row.entity_id, row.new_code) == (
        "TAG", "UNIT", old["tagged"], a_code[0])
    # A unit with both keeps its tag and gets one A code, from its old label.
    both = _active(old["both"], "FESTOPS_LABEL")
    assert len(both) == 1 and _alias("U-00002").new_code == both[0]
    assert _active(old["both"], "MAGFEST_TAG") == ["FEST00002"]
    assert _alias("FEST00002") is None


def test_recode_leaves_unnumbered_assets_alone(old):
    _run("recode")
    for key in ("bare", "rented"):
        assert _active(old[key], "FESTOPS_LABEL") == []
    assert _active(old["gone"], "FESTOPS_LABEL") == ["U-00003"]
    assert db.session.get(SupplyItem, old["maker"]).barcode == "012345678905"
    assert db.session.get(SupplyItem, old["maker"]).label_code is None
    assert InvLabelCode.query.count() == 6


def test_recode_twice_changes_nothing(old):
    _run("recode")
    first = _snapshot()
    _run("recode")
    assert _snapshot() == first


def test_restore_puts_every_old_code_back(old):
    before = _snapshot()[:3]
    _run("recode")
    _run("restore")
    containers, idents, items = _snapshot()[:3]
    assert containers == sorted([(old["tote"], "C-0050"), (old["place"], "C-0051")])
    assert sorted(x for x in items if x[0] == old["pens"]) == [(old["pens"], "I-0101", None)]
    live = {(u, k, v) for u, k, v, is_live in idents if is_live}
    assert live == {(u, k, v) for u, k, v, is_live in before[1] if is_live}
    assert InvLabelAlias.query.count() == 0 and InvLabelCode.query.count() == 0


def test_restore_leaves_codes_made_after_the_upgrade(old, inv):
    _run("recode")
    late = InvContainer(label_code="C9ZZ", kind_id=inv.kinds["BIN"].id)
    db.session.add(late)
    db.session.flush()
    db.session.add(InvLabelCode(code="C9ZZ", prefix="C", status="ACTIVE",
                                entity_type="CONTAINER", entity_id=late.id))
    db.session.commit()
    _run("restore")
    assert db.session.get(InvContainer, late.id).label_code == "C9ZZ"


def test_recode_never_draws_a_code_equal_to_a_serial(inv, monkeypatch):
    unit = _unit(inv, ("SERIAL", "A111"))
    db.session.add(InvContainer(label_code="C-0050", kind_id=inv.kinds["BIN"].id))
    db.session.add(InvLabelCode(code="C222", prefix="C", status="RETIRED"))
    db.session.commit()
    mod = _module()
    tagged = _unit(inv, ("MAGFEST_TAG", "FEST00009"))
    db.session.commit()
    symbols = iter("222333" + "111444")
    monkeypatch.setattr(mod.secrets, "choice", lambda _alphabet: next(symbols))
    mod.recode(db.session.connection())
    db.session.commit()
    db.session.expire_all()
    assert InvContainer.query.filter_by(kind_id=inv.kinds["BIN"].id).one().label_code == "C333"
    assert _active(tagged.id, "FESTOPS_LABEL") == ["A444"]
    assert _active(unit.id, "SERIAL") == ["A111"]


def test_a_tag_shaped_like_an_old_label_gets_no_tag_alias(old, inv):
    # A U- label linked by mistake as a MAGFest tag; the label's own unit keeps the old code.
    mislinked = _unit(inv, ("MAGFEST_TAG", "U-00001"))
    db.session.commit()
    _run("recode")
    a_code = _active(mislinked.id, "FESTOPS_LABEL")
    assert len(a_code) == 1 and a_code[0][0] == "A"
    assert _alias("U-00001").entity_id == old["labelled"]
    assert InvLabelAlias.query.filter_by(entity_id=mislinked.id).count() == 0


def test_a_unit_with_two_old_labels_gets_one_a_code(inv):
    unit = _unit(inv, ("FESTOPS_LABEL", "U-00004"), ("FESTOPS_LABEL", "U-00005"))
    db.session.commit()
    _run("recode")
    a_code = _active(unit.id, "FESTOPS_LABEL")
    assert len(a_code) == 1 and a_code[0][0] == "A"
    assert _alias("U-00004").new_code == _alias("U-00005").new_code == a_code[0]
    _run("restore")
    assert sorted(_active(unit.id, "FESTOPS_LABEL")) == ["U-00004", "U-00005"]


def test_queued_label_jobs_whose_code_changed_wait_for_a_reprint(old):
    from app.models import InvPrinter, InvPrintJob
    printer = InvPrinter(name="Zebra", dpi=203, width_in=4, height_in=2, device_name="Zebra")
    db.session.add(printer)
    db.session.flush()

    def job(job_type, code, status="QUEUED", **kw):
        row = InvPrintJob(printer_id=printer.id, job_type=job_type, code=code, fields={},
                          source="BATCH", status=status, **kw)
        db.session.add(row)
        db.session.flush()
        return row.id

    jobs = {
        "unit": job("OWNED_UNIT", "U-00001", unit_id=old["labelled"]),
        "tag_as_code": job("OWNED_UNIT", "FEST00001", unit_id=old["tagged"]),
        "container": job("CONTAINER", "C-0050", container_id=old["tote"]),
        "tote": job("PICK_TOTE", "C-0050"),
        "item": job("ITEM", "I-0101"),
        "old_blank": job("CONTAINER", "C-0999"),
        "new_blank": job("CONTAINER", "C7K2"),
        "kickoff": job("PICK_ORDER", "SMF27-RIG-SUP-1"),
        "claimed": job("OWNED_UNIT", "U-00001", status="CLAIMED", unit_id=old["labelled"]),
        "sent": job("CONTAINER", "C-0050", status="SENT", container_id=old["tote"]),
    }
    db.session.commit()
    _run("recode")
    status = {key: db.session.get(InvPrintJob, job_id) for key, job_id in jobs.items()}
    failed = {key for key, row in status.items() if row.status == "FAILED"}
    assert failed == {"unit", "tag_as_code", "container", "tote", "item", "old_blank"}
    assert status["unit"].error == "The label code changed. Reprint it to print the new code."
    assert status["claimed"].status == "CLAIMED" and status["sent"].status == "SENT"
    assert status["new_blank"].status == status["kickoff"].status == "QUEUED"
