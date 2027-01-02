"""JSON endpoints that receive LensRentals boxes at the Receive station."""
from flask import jsonify

from app.inventory.lensrentals import receive_box, undo_box
from app.inventory.receipts import run_once

from . import inventory_bp
from .scan_api import _json_body, _optional_text, api
from .scan_auth import scan_actor


@inventory_bp.post("/scan/api/lensrentals/receive")
@api
def scan_lr_receive():
    """Receive the box whose shipping label was scanned."""
    data = _json_body()

    def receive() -> dict:
        return receive_box(_optional_text(data, "code"), scan_actor())

    return jsonify(run_once(data.get("client_request_id"), receive))


@inventory_bp.post("/scan/api/lensrentals/undo")
@api
def scan_lr_undo():
    """Undo the box this scanner received last."""
    data = _json_body()

    def undo() -> dict:
        return undo_box(data.get("box_id"), scan_actor())

    return jsonify(run_once(data.get("client_request_id"), undo))
