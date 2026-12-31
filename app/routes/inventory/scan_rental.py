"""JSON endpoints that receive rented assets at the Receive station.

Undo and reprint are the station's own routes in scan_api.py.
"""
from flask import jsonify

from app import db
from app.inventory.cards import default_event
from app.inventory.checks import NO_EVENT
from app.inventory.ledger import InventoryError
from app.inventory.receipts import run_once
from app.inventory.receive import container_for_code
from app.inventory.rentals import (
    NO_RENTAL, check_code, open_lines, receive_rental, received_counts,
)
from app.models import InvRentalLine

from . import inventory_bp
from .scan_api import _json_body, _optional_text, api
from .scan_auth import scan_actor


@inventory_bp.post("/scan/api/rental/lines")
@api
def scan_rental_lines():
    """List the current event's open rental lines with their counts. Reads only."""
    event = default_event()
    if event is None:
        raise InventoryError(NO_EVENT)
    lines = open_lines(event.id)
    counts = received_counts(line.id for line in lines)
    return jsonify(ok=True, lines=[{
        "id": line.id, "vendor": line.order.vendor_name, "reference": line.order.reference,
        "item": line.item.item_name, "model": line.model, "received": counts[line.id],
        "expected": line.expected_count, "scan_mode": line.scan_mode} for line in lines])


@inventory_bp.post("/scan/api/rental/check")
@api
def scan_rental_check():
    """Check a vendor tag before the serial step. Reads only."""
    data = _json_body()
    line_id = data.get("line_id")
    line = db.session.get(InvRentalLine, line_id) if type(line_id) is int else None
    if line is None:
        raise InventoryError(NO_RENTAL)
    check_code(line, _optional_text(data, "step"), _optional_text(data, "code"))
    return jsonify(ok=True)


@inventory_bp.post("/scan/api/rental/receive")
@api
def scan_rental_receive():
    """Receive one rented asset. A label prints only when `print_label` is true."""
    data = _json_body()

    def receive() -> dict:
        actor = scan_actor()
        code = _optional_text(data, "container_code")
        return receive_rental(
            data.get("line_id"), actor, tag=_optional_text(data, "tag"),
            serial=_optional_text(data, "serial"),
            container=container_for_code(code) if code else None,
            print_label=data.get("print_label") is True,
            client_request_id=data.get("client_request_id"))

    return jsonify(run_once(data.get("client_request_id"), receive))
