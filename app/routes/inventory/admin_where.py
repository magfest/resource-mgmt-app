"""Where things are: the container tree with its units and supplies, searchable on one page."""
from app import db
from app.inventory.where import build_where
from app.models import InvUnit
from app.models.constants import INV_CONDITION_RETIRED

from . import inventory_bp
from .helpers import render_inventory_page, require_inventory_operator


@inventory_bp.get("/admin/where")
@require_inventory_operator
def where():
    retired = (db.session.query(InvUnit)
               .filter(InvUnit.condition == INV_CONDITION_RETIRED).count())
    return render_inventory_page("inventory/where.html", tree=build_where(), retired=retired)
