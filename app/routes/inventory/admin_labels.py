"""Print new label batches and reprint existing codes as ZPL.

Printing goes through the queue in app.inventory.printing; a print station
delivers each job. The .zpl download remains for a station that is down: send
the file with Zebra Setup Utilities. Heroku cannot reach the warehouse LAN, so
the server never talks to a printer.
"""
from dataclasses import dataclass
import secrets

from flask import flash, redirect, request, url_for

from app import db
from app.inventory.codes import barcode_forms, normalize_code
from app.inventory.labels import (
    CONTAINER_PREFIXES, MAX_BATCH, PREFIX_ASSET, PREFIX_CONTAINER, PREFIX_EXPENDABLE,
    PREFIX_ITEM, PREFIX_PLACE, PREFIX_RENTAL, PREFIXES, label_code, lookup, mint,
)
from app.inventory.printing import (
    fields_for_container, fields_for_item, fields_for_unit, label_spec, local_today,
    request_label, unit_number,
)
from app.inventory.zpl import (
    SMALL_SIZE, SUPPORTED_DPI, WIDE_ONLY_KINDS, WIDE_SIZE, LabelSpec, can_print_code,
    render_batch,
)
from app.models import InvContainer, InvLabelPrefix, InvUnitIdentifier, SupplyItem
from app.inventory.ledger import InventoryError
from app.models.constants import (
    INV_CODE_UNASSIGNED, INV_IDENT_FESTOPS_LABEL, INV_IDENT_MAGFEST_TAG, INV_JOB_CONTAINER, INV_JOB_ITEM,
    INV_JOB_OWNED_UNIT, INV_JOB_RENTED_UNIT, INV_JOB_SOURCE_BATCH, INV_OWNERSHIP_RENTED,
)

from . import inventory_bp
from .helpers import (
    admin_actor, render_inventory_page, require_inventory_admin, require_inventory_operator,
)

# send_token and "-<n>" must fit InvPrintJob.client_request_id, a String(64).
_TOKEN_MAX = 40


def _send_token() -> str:
    """Return the form's send token, or a fresh one when it is missing or malformed."""
    token = (request.form.get("send_token") or "").strip()
    if token and len(token) <= _TOKEN_MAX and token.isalnum() and token.isascii():
        return token
    return secrets.token_hex(8)


def _dpi() -> int:
    dpi = request.form.get("dpi", type=int)
    return dpi if dpi in SUPPORTED_DPI else 300


# Roll stock the .zpl download can be laid out for, keyed by form value. 2x1 holds
# item and blank labels only.
DOWNLOAD_SIZES = {"4x2": WIDE_SIZE, "2x1": SMALL_SIZE}


def _size() -> str:
    size = request.form.get("size")
    return size if size in DOWNLOAD_SIZES else "4x2"


@dataclass
class _Found:
    """One code resolved to what a label needs, with the record behind it if any."""
    code: str
    job_type: str
    fields: dict
    unit: object = None
    container: object = None

    def spec(self) -> LabelSpec:
        return label_spec(self.job_type, self.code, self.fields)


def find_label(code: str) -> _Found | None:
    """Return the label for an existing code, or None when nothing holds it."""
    labelled = label_code(code)
    if labelled is not None and labelled[0] in CONTAINER_PREFIXES:
        c = db.session.query(InvContainer).filter_by(label_code=labelled).first()
        return _Found(labelled, INV_JOB_CONTAINER, fields_for_container(c), container=c) if c else None
    if labelled is not None and labelled[0] == PREFIX_ITEM:
        item = db.session.query(SupplyItem).filter_by(label_code=labelled).first()
        return _Found(labelled, INV_JOB_ITEM, fields_for_item(item)) if item else None
    code = labelled or code
    ident = db.session.query(InvUnitIdentifier).filter(
        InvUnitIdentifier.kind.in_((INV_IDENT_FESTOPS_LABEL, INV_IDENT_MAGFEST_TAG)),
        InvUnitIdentifier.normalized_value == code,
        InvUnitIdentifier.retired_at.is_(None)).first()
    if ident is None:
        # A maker barcode finds its item; the label printed is the item's Q code.
        item = None
        for form in barcode_forms(code):
            item = db.session.query(SupplyItem).filter_by(barcode=form).first()
            if item is not None:
                break
        if item is None or not item.label_code:
            return None
        return _Found(item.label_code, INV_JOB_ITEM, fields_for_item(item))
    unit = ident.unit
    job_type = (INV_JOB_RENTED_UNIT if unit.ownership == INV_OWNERSHIP_RENTED
                else INV_JOB_OWNED_UNIT)
    return _Found(unit_number(unit) or code, job_type, fields_for_unit(unit), unit=unit)


def blank_fields(prefix: str) -> dict:
    """Return a code's fields before any record holds it: its prefix name, such as Containers."""
    return {"blank": db.session.get(InvLabelPrefix, prefix).name}

# Unbound codes print on the stock their route already feeds; no route of their own.
_JOB_TYPE_BY_PREFIX = {PREFIX_CONTAINER: INV_JOB_CONTAINER, PREFIX_PLACE: INV_JOB_CONTAINER,
                       PREFIX_ITEM: INV_JOB_ITEM, PREFIX_ASSET: INV_JOB_OWNED_UNIT,
                       PREFIX_EXPENDABLE: INV_JOB_OWNED_UNIT, PREFIX_RENTAL: INV_JOB_RENTED_UNIT}


def _find_or_reserved(code: str) -> _Found | None:
    """Like find_label, but a printed code with no record yet gets a blank label."""
    found = find_label(code)
    if found is not None:
        return found
    row = lookup(label_code(code))
    if row is None or row.status != INV_CODE_UNASSIGNED:
        return None
    return _Found(row.code, _JOB_TYPE_BY_PREFIX[row.prefix], blank_fields(row.prefix))


def _spec_for(code: str) -> LabelSpec | None:
    found = find_label(code)
    return found.spec() if found else None


def _sort_codes(raw: str, find) -> tuple[list[_Found], list[str], list[str], list[str]]:
    """Sort typed codes into labels, codes with no record, codes no QR code can hold, and overflow.

    Labels past MAX_BATCH are returned as overflow codes, not dropped.

    Tags have no fixed format, so one long tag must not stop the rest of a batch.
    """
    found, unknown, unprintable = [], [], []
    for line in (raw or "").splitlines():
        code = normalize_code(line)
        if not code:
            continue
        hit = find(code)
        if hit is None:
            unknown.append(code)
        elif can_print_code(hit.code):
            found.append(hit)
        else:
            unprintable.append(hit.code)
    return found[:MAX_BATCH], unknown, unprintable, [f.code for f in found[MAX_BATCH:]]


def _specs_from_codes(raw: str):
    found, unknown, unprintable, overflow = _sort_codes(raw, find_label)
    return [f.spec() for f in found], unknown, unprintable, overflow


def _batch_page(specs, dpi, unknown=(), unprintable=(), overflow=(),
                back_url: str | None = None, next_url: str | None = None,
                next_label: str = "Next item", printer_name: str | None = None):
    """Render the batch screen. `printer_name` names the routed printer on the queue button.

    On 2x1 stock, labels that need 4x2 are listed apart and left out of the batch.
    """
    size = _size()
    stock = DOWNLOAD_SIZES[size]
    wide_only = [s.code for s in specs if stock == SMALL_SIZE and s.kind in WIDE_ONLY_KINDS]
    specs = [s for s in specs if s.code not in wide_only]
    return render_inventory_page("inventory/label_batch.html", specs=specs, dpi=dpi,
                                 size=size, zpl=render_batch(specs, dpi, *stock),
                                 unknown=unknown, unprintable=unprintable, overflow=overflow,
                                 wide_only=wide_only,
                                 max_batch=MAX_BATCH, send_token=secrets.token_hex(8),
                                 back_url=back_url, next_url=next_url, next_label=next_label,
                                 printer_name=printer_name)


@inventory_bp.get("/admin/labels")
@require_inventory_operator
def labels():
    return render_inventory_page("inventory/labels.html", max_batch=MAX_BATCH,
                                 prefill=request.args.get("codes", ""))


@inventory_bp.post("/admin/labels/new")
@require_inventory_admin
def new_labels():
    prefix = request.form.get("prefix")
    count = request.form.get("count", type=int) or 0
    if prefix not in PREFIXES or not 1 <= count <= MAX_BATCH:
        flash(f"Choose what the label is for and 1 to {MAX_BATCH} labels.", "error")
        return redirect(url_for("inventory.labels"))
    try:
        codes = mint(prefix, count)
    except InventoryError as exc:
        db.session.rollback()
        flash(str(exc), "error")
        return redirect(url_for("inventory.labels"))
    db.session.commit()
    fields = blank_fields(prefix)
    return _batch_page([label_spec(_JOB_TYPE_BY_PREFIX[prefix], c, fields) for c in codes],
                       _dpi())


@inventory_bp.post("/admin/labels/reprint")
@require_inventory_operator
def reprint_labels():
    specs, unknown, unprintable, overflow = _specs_from_codes(request.form.get("codes"))
    return _batch_page(specs, _dpi(), unknown, unprintable, overflow)


def send_labels(found: list[_Found]) -> None:
    """Queue one job per label as one batch. A repeated send_token returns the first send's jobs.

    Raises:
        InventoryError: A job type has no route; nothing is queued once the caller rolls back.
    """
    token = _send_token()
    batch_id = secrets.token_hex(8)
    actor = admin_actor()
    for n, hit in enumerate(found):
        request_label(hit.job_type, hit.code, hit.fields, actor, INV_JOB_SOURCE_BATCH,
                      printed_date=local_today() if hit.unit else None,
                      unit=hit.unit, container=hit.container, batch_id=batch_id,
                      client_request_id=f"{token}-{n}")


@inventory_bp.post("/admin/labels/queue")
@require_inventory_operator
def queue_labels():
    """Queue one print job per code. A missing route queues nothing.

    A repeated send_token returns the jobs of the first send.
    """
    found, unknown, unprintable, overflow = _sort_codes(request.form.get("codes"),
                                                        _find_or_reserved)

    def flash_skipped():
        if unknown:
            flash(f"Not queued, these numbers were never issued or no record holds them: "
                  f"{', '.join(unknown)}", "warning")
        if unprintable:
            flash(f"Not queued, a QR code cannot hold these numbers: {', '.join(unprintable)}",
                  "warning")
        if overflow:
            flash(f"Not queued, over the limit of {MAX_BATCH}: {', '.join(overflow)}", "warning")

    if not found:
        flash_skipped()
        flash("Nothing to queue.", "error")
        return redirect(url_for("inventory.print_queue"))
    try:
        send_labels(found)
    except InventoryError as exc:
        db.session.rollback()
        flash(str(exc), "error")
        # Show the batch again; its cards already name the codes that were skipped.
        return _batch_page([f.spec() for f in found], _dpi(), unknown, unprintable, overflow)
    db.session.commit()
    flash_skipped()
    flash(f"Sent {len(found)} label{'' if len(found) == 1 else 's'} to the print queue.",
          "success")
    return redirect(url_for("inventory.print_queue"))
