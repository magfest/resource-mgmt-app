"""Print new label batches and reprint existing codes as ZPL.

Printing goes through the queue in app.inventory.printing; a print station
delivers each job. The .zpl download remains for a station that is down: send
the file with Zebra Setup Utilities. Heroku cannot reach the warehouse LAN, so
the server never talks to a printer.
"""
from collections import Counter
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
    picked_printer, printer_choices, request_label, unit_number,
)
from app.inventory.zpl import WIDE_SIZE, LabelSpec, can_print_code, render_batch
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


# The .zpl layout, as (dpi, width, height), when no printer is picked; every label fits it.
DEFAULT_LAYOUT = (300, *WIDE_SIZE)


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


def _layout_of(printer) -> tuple:
    return printer.dpi, float(printer.width_in), float(printer.height_in)


def _batch_page(found: list[_Found], unknown=(), unprintable=(), overflow=(),
                back_url: str | None = None, next_url: str | None = None,
                next_label: str = "Next item", back_label: str = "Back to the item"):
    """Render the batch screen, where a person picks the printer.

    The page holds one .zpl per printer layout, so the download matches the pick.
    """
    specs = [f.spec() for f in found]
    choices = printer_choices(f.job_type for f in found)
    layouts = {_layout_of(p) for p in choices.printers}
    if choices.default_id is None:
        layouts.add(DEFAULT_LAYOUT)
    return render_inventory_page("inventory/label_batch.html", specs=specs,
                                 printer_choices=choices,
                                 copies=Counter(s.code for s in specs),
                                 zpl={"-".join(f"{n:g}" for n in layout):
                                      render_batch(specs, *layout)
                                      for layout in sorted(layouts)},
                                 unknown=unknown, unprintable=unprintable, overflow=overflow,
                                 max_batch=MAX_BATCH, send_token=secrets.token_hex(8),
                                 back_url=back_url, back_label=back_label,
                                 next_url=next_url, next_label=next_label)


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
    return _batch_page([_Found(c, _JOB_TYPE_BY_PREFIX[prefix], fields) for c in codes])


@inventory_bp.post("/admin/labels/reprint")
@require_inventory_operator
def reprint_labels():
    return _batch_page(*_sort_codes(request.form.get("codes"), find_label))


def send_labels(found: list[_Found], printer=None) -> None:
    """Queue one job per label as one batch. A repeated send_token returns the first send's jobs.

    Raises:
        InventoryError: No printer is given and a job type has no route; nothing is queued once the caller rolls back.
    """
    token = _send_token()
    batch_id = secrets.token_hex(8)
    actor = admin_actor()
    for n, hit in enumerate(found):
        request_label(hit.job_type, hit.code, hit.fields, actor, INV_JOB_SOURCE_BATCH,
                      printed_date=local_today() if hit.unit else None,
                      unit=hit.unit, container=hit.container, batch_id=batch_id,
                      client_request_id=f"{token}-{n}", printer=printer)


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
        send_labels(found, picked_printer(request.form.get("printer_id"),
                                          {f.job_type for f in found}))
    except InventoryError as exc:
        db.session.rollback()
        flash(str(exc), "error")
        # Show the batch again; its cards already name the codes that were skipped.
        return _batch_page(found, unknown, unprintable, overflow)
    db.session.commit()
    flash_skipped()
    flash(f"Sent {len(found)} label{'' if len(found) == 1 else 's'} to the print queue.",
          "success")
    return redirect(url_for("inventory.print_queue"))
