"""Label code registry tables: prefix rows, one active code per entity, item codes."""
import pytest
from sqlalchemy.exc import IntegrityError

from app import db
from app.models import InvLabelCode, InvLabelPrefix, SupplyItem
from app.seeds.bootstrap import seed_label_prefixes


def _code(code, status="ACTIVE", entity_id=7):
    return InvLabelCode(code=code, prefix=code[0], status=status,
                        entity_type="CONTAINER", entity_id=entity_id)


def test_seed_label_prefixes_inserts_six_letters_once(app, inv):
    seed_label_prefixes()
    seed_label_prefixes()
    db.session.commit()
    assert sorted(p.letter for p in InvLabelPrefix.query.all()) == ["A", "C", "E", "P", "Q", "R"]
    assert all(p.is_active for p in InvLabelPrefix.query.all())


def test_one_active_code_per_entity(app, inv):
    db.session.add_all([_code("C01J"), _code("C02K")])
    with pytest.raises(IntegrityError):
        db.session.flush()


def test_retired_codes_do_not_count_against_the_active_limit(app, inv):
    db.session.add_all([_code("C01J", status="RETIRED"), _code("C02K")])
    db.session.flush()
    assert InvLabelCode.query.count() == 2


def test_item_label_code_is_unique(app, inv):
    db.session.add_all([SupplyItem(category_id=inv.category.id, item_name="Tape", unit="roll",
                                   label_code="Q035"),
                        SupplyItem(category_id=inv.category.id, item_name="Rope", unit="coil",
                                   label_code="Q035")])
    with pytest.raises(IntegrityError):
        db.session.flush()
