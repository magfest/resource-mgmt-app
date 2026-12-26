"""JSON endpoints for the Pick station, which fills department orders into totes.

The page sends the open order's code and the active tote's code with every
request; the server holds the rest. Answers carry `ok` and `message`; a refusal
is HTTP 200 with `ok: false`.
"""
from flask import g, jsonify

from app.inventory.ledger import InventoryError
from app.inventory.pick_scan import pick_counted, pick_finish, pick_resume, pick_scan
from app.models.constants import INV_STATION_PICK

from . import inventory_bp
from .scan_api import _json_body, _optional_text, api, run_once
from .scan_auth import scan_actor

NOT_A_PICK_STATION = "This scanner is not set up for picking."


def _pick_device() -> None:
    """Refuse a device on another station. A signed-in operator may pick."""
    principal = g.scan_principal
    if principal.is_device and principal.device.station_code != INV_STATION_PICK:
        raise InventoryError(NOT_A_PICK_STATION)


@inventory_bp.post("/scan/api/pick/scan")
@api
def scan_pick_scan():
    """Open an order, add or switch totes, or pick an item or asset into the active tote."""
    _pick_device()
    data = _json_body()

    def scan() -> dict:
        actor = scan_actor()
        return pick_scan(_optional_text(data, "code"), _optional_text(data, "pick_code"),
                         _optional_text(data, "tote_code"), actor)

    return jsonify(run_once(data.get("client_request_id"), scan))


@inventory_bp.post("/scan/api/pick/count")
@api
def scan_pick_count():
    """Record how many of a counted line went into the active tote."""
    _pick_device()
    data = _json_body()

    def count() -> dict:
        actor = scan_actor()
        return pick_counted(_optional_text(data, "pick_code"), _optional_text(data, "tote_code"),
                            data.get("work_line_id"), data.get("quantity"), actor)

    return jsonify(run_once(data.get("client_request_id"), count))


@inventory_bp.post("/scan/api/pick/finish")
@api
def scan_pick_finish():
    """Record Finish picking and print the tote labels the order needs."""
    _pick_device()
    data = _json_body()

    def finish() -> dict:
        return pick_finish(_optional_text(data, "pick_code"), scan_actor(),
                           confirm_empty=data.get("confirm_empty") is True)

    return jsonify(run_once(data.get("client_request_id"), finish))


@inventory_bp.post("/scan/api/pick/resume")
@api
def scan_pick_resume():
    """Give this scanner's open order back to the person who was picking it."""
    _pick_device()
    data = _json_body()
    return jsonify(run_once(data.get("client_request_id"), lambda: pick_resume(scan_actor())))
