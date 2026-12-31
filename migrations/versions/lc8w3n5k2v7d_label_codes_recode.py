"""Recode pre-registry labels (C-0050, U-00001, I-0101) to 4-character label codes.

Each old label keeps scanning through an inv_label_aliases row until it is
replaced. Owned assets known only by a MAGFest tag get an A code beside the tag.
Downgrade puts every old label back; codes made after the upgrade stay, and the
schema downgrade then drops supply_items.label_code, which loses every Q code.

Revision ID: lc8w3n5k2v7d
Revises: lc4q7r2m9x1t
"""
import re
import secrets
from collections import defaultdict
from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision = "lc8w3n5k2v7d"
down_revision = "lc4q7r2m9x1t"
branch_labels = None
depends_on = None

# Copied from app/inventory/labels.py; a migration never imports app code.
ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
CODE_LENGTH = 4
_DRAWS = 200
_OLD = re.compile(r"^([CUI])-(\d{1,9})$", re.ASCII)
_OLD_WIDTHS = {"C": 4, "U": 5, "I": 4}


def _old(value):
    """Return an old label padded as the scanner looks it up, or None."""
    match = _OLD.match((value or "").strip().upper())
    if not match:
        return None
    letter = match.group(1)
    return f"{letter}-{int(match.group(2)):0{_OLD_WIDTHS[letter]}d}"


def _rows(conn, sql, **params):
    return conn.execute(sa.text(sql), params).fetchall()


def _taken(conn):
    """Every value a new code must not equal, since the resolver would read it as that too."""
    taken = {r[0] for r in _rows(conn, "SELECT code FROM inv_label_codes")}
    taken |= {r[0] for r in _rows(conn, "SELECT normalized_value FROM inv_unit_identifiers "
                                        "WHERE retired_at IS NULL")}
    taken |= {r[0] for r in _rows(conn, "SELECT label_code FROM inv_containers")}
    for barcode, label_code in _rows(conn, "SELECT barcode, label_code FROM supply_items"):
        taken |= {barcode, label_code}
    return taken


def _issue(conn, taken, now, letter, entity_type, entity_id):
    for _ in range(_DRAWS):
        code = letter + "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH - 1))
        if code not in taken:
            break
    else:
        raise RuntimeError(f"No free {letter} codes are left after {_DRAWS} draws.")
    taken.add(code)
    conn.execute(sa.text(
        "INSERT INTO inv_label_codes (code, prefix, status, entity_type, entity_id, issued_at, "
        "assigned_at) VALUES (:code, :letter, 'ACTIVE', :entity_type, :entity_id, :now, :now)"),
        {"code": code, "letter": letter, "entity_type": entity_type, "entity_id": entity_id,
         "now": now})
    return code


def _alias(conn, now, old_code, old_kind, entity_type, entity_id, new_code):
    # No guard: a second thing claiming the same old label fails the migration loudly.
    conn.execute(sa.text(
        "INSERT INTO inv_label_aliases (old_code, old_kind, entity_type, entity_id, new_code, "
        "created_at) VALUES (:old_code, :old_kind, :entity_type, :entity_id, :new_code, :now)"),
        {"old_code": old_code, "old_kind": old_kind, "entity_type": entity_type,
         "entity_id": entity_id, "new_code": new_code, "now": now})


def _add_label(conn, now, unit_id, code):
    conn.execute(sa.text(
        "INSERT INTO inv_unit_identifiers (unit_id, kind, value, normalized_value, created_at) "
        "VALUES (:unit_id, 'FESTOPS_LABEL', :code, :code, :now)"),
        {"unit_id": unit_id, "code": code, "now": now})


_LIVE_OWNED = "u.ownership = 'OWNED' AND u.condition != 'RETIRED'"


def recode(conn):
    """Give every old label a new code and an alias. A second run finds nothing to do."""
    now = datetime.utcnow()
    taken = _taken(conn)

    for container_id, label_code, is_fixed in _rows(conn, (
            "SELECT c.id, c.label_code, k.is_fixed FROM inv_containers c "
            "JOIN inv_container_kinds k ON k.id = c.kind_id ORDER BY c.id")):
        old_code = _old(label_code)
        if old_code is None:
            continue
        code = _issue(conn, taken, now, "P" if is_fixed else "C", "CONTAINER", container_id)
        _alias(conn, now, old_code, "LABEL", "CONTAINER", container_id, code)
        conn.execute(sa.text("UPDATE inv_containers SET label_code = :code WHERE id = :id"),
                     {"code": code, "id": container_id})

    old_labels = defaultdict(list)
    for ident_id, unit_id, value in _rows(conn, (
            "SELECT i.id, i.unit_id, i.normalized_value FROM inv_unit_identifiers i "
            "JOIN inv_units u ON u.id = i.unit_id "
            f"WHERE i.kind = 'FESTOPS_LABEL' AND i.retired_at IS NULL AND {_LIVE_OWNED} "
            "ORDER BY i.unit_id, i.id")):
        old_code = _old(value)
        if old_code is not None and old_code.startswith("U-"):
            old_labels[unit_id].append((ident_id, old_code))
    # A unit holding two old labels gets one A code; both labels lead to it.
    for unit_id, held in old_labels.items():
        code = _issue(conn, taken, now, "A", "UNIT", unit_id)
        for ident_id, old_code in held:
            _alias(conn, now, old_code, "LABEL", "UNIT", unit_id, code)
            conn.execute(sa.text(
                "UPDATE inv_unit_identifiers SET retired_at = :now WHERE id = :id"),
                {"now": now, "id": ident_id})
        _add_label(conn, now, unit_id, code)

    tags = defaultdict(list)
    for unit_id, tag in _rows(conn, (
            "SELECT u.id, t.normalized_value FROM inv_units u "
            "JOIN inv_unit_identifiers t ON t.unit_id = u.id "
            "AND t.kind = 'MAGFEST_TAG' AND t.retired_at IS NULL "
            f"WHERE {_LIVE_OWNED} AND NOT EXISTS (SELECT 1 FROM inv_unit_identifiers f "
            "WHERE f.unit_id = u.id AND f.kind = 'FESTOPS_LABEL' AND f.retired_at IS NULL) "
            "ORDER BY u.id, t.id")):
        tags[unit_id].append(tag)
    for unit_id, unit_tags in tags.items():
        code = _issue(conn, taken, now, "A", "UNIT", unit_id)
        _add_label(conn, now, unit_id, code)
        for tag in unit_tags:
            # A tag shaped like an old label was linked as a tag by mistake. It gets no
            # TAG alias, which would collide with that label's own LABEL alias.
            if _old(tag) is None:
                _alias(conn, now, tag, "TAG", "UNIT", unit_id, code)

    for item_id, barcode, label_code in _rows(conn, (
            "SELECT id, barcode, label_code FROM supply_items ORDER BY id")):
        old_code = _old(barcode)
        if old_code is None or not old_code.startswith("I-") or label_code:
            continue
        code = _issue(conn, taken, now, "Q", "ITEM", item_id)
        _alias(conn, now, old_code, "LABEL", "ITEM", item_id, code)
        conn.execute(sa.text(
            "UPDATE supply_items SET label_code = :code, barcode = NULL WHERE id = :id"),
            {"code": code, "id": item_id})

    _fail_stale_jobs(conn, now)


# Label jobs that print a unit's, container's or item's code; kickoff labels and cards are left out.
_LABEL_JOBS = "('OWNED_UNIT', 'RENTED_UNIT', 'CONTAINER', 'ITEM', 'PICK_TOTE')"
_CODE_CHANGED = "The label code changed. Reprint it to print the new code."


def _fail_stale_jobs(conn, now):
    """Fail queued label jobs whose code changed, so none prints an old code.

    A claimed job is left alone, since a printer may be printing it. Reprint takes the
    current code, so a failed job goes out again with one tap on the print queue.
    """
    for job_id, code, unit_id, container_id in _rows(conn, (
            "SELECT id, code, unit_id, container_id FROM inv_print_jobs "
            f"WHERE status = 'QUEUED' AND job_type IN {_LABEL_JOBS}")):
        if unit_id is not None:
            found = _rows(conn, (
                "SELECT value FROM inv_unit_identifiers WHERE unit_id = :unit_id "
                "AND kind = 'FESTOPS_LABEL' AND retired_at IS NULL ORDER BY id"), unit_id=unit_id)
            current = found[0][0] if found else None
        elif container_id is not None:
            current = _rows(conn, "SELECT label_code FROM inv_containers WHERE id = :id",
                            id=container_id)[0][0]
        elif _old(code) is None:
            continue
        else:
            found = _rows(conn, "SELECT new_code FROM inv_label_aliases WHERE old_code = :old",
                          old=_old(code))
            current = found[0][0] if found else None
        if current != code:
            conn.execute(sa.text(
                "UPDATE inv_print_jobs SET status = 'FAILED', error = :error, finished_at = :now "
                "WHERE id = :id"), {"error": _CODE_CHANGED, "now": now, "id": job_id})


def _retire_a_code(conn, now, unit_id):
    """Retire the unit's live new-shape labels; an old label already put back stays live."""
    for ident_id, value in _rows(conn, (
            "SELECT id, normalized_value FROM inv_unit_identifiers WHERE unit_id = :unit_id "
            "AND kind = 'FESTOPS_LABEL' AND retired_at IS NULL"), unit_id=unit_id):
        if _old(value) is None:
            conn.execute(sa.text(
                "UPDATE inv_unit_identifiers SET retired_at = :now WHERE id = :id"),
                {"now": now, "id": ident_id})


def restore(conn):
    """Put every old label back and empty the registry.

    Only aliases of the old shape are restored. A 4-character alias, written when a
    container changed between movable and fixed after the upgrade, is dropped with it.
    """
    now = datetime.utcnow()
    for old_code, old_kind, entity_type, entity_id in _rows(conn, (
            "SELECT old_code, old_kind, entity_type, entity_id FROM inv_label_aliases "
            "ORDER BY old_code")):
        if old_kind == "TAG":
            _retire_a_code(conn, now, entity_id)
        elif _old(old_code) is None:
            continue
        elif entity_type == "CONTAINER":
            conn.execute(sa.text("UPDATE inv_containers SET label_code = :old WHERE id = :id"),
                         {"old": old_code, "id": entity_id})
        elif entity_type == "ITEM":
            conn.execute(sa.text(
                "UPDATE supply_items SET barcode = :old, label_code = NULL WHERE id = :id"),
                {"old": old_code, "id": entity_id})
        elif entity_type == "UNIT":
            _retire_a_code(conn, now, entity_id)
            retired = [r for r in _rows(conn, (
                "SELECT id, normalized_value FROM inv_unit_identifiers WHERE unit_id = :unit_id "
                "AND kind = 'FESTOPS_LABEL' AND retired_at IS NOT NULL "
                "ORDER BY retired_at DESC, id DESC"), unit_id=entity_id)
                if _old(r[1]) == old_code]
            if retired:
                conn.execute(sa.text(
                    "UPDATE inv_unit_identifiers SET retired_at = NULL WHERE id = :id"),
                    {"id": retired[0][0]})
    conn.execute(sa.text("DELETE FROM inv_label_aliases"))
    conn.execute(sa.text("DELETE FROM inv_label_codes"))


def upgrade():
    recode(op.get_bind())


def downgrade():
    restore(op.get_bind())
