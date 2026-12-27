"""Give a count-only Supply item the next I- barcode."""
from app import db
from app.inventory.labels import PREFIX_ITEM, allocate
from app.models import SupplyItem
from app.models.constants import CONFIG_AUDIT_UPDATE


def give_item_number(item: SupplyItem, user_ctx) -> None:
    """Give the item the next I- number unless it already has a barcode. Does not commit.

    The row lock makes two admins pressing at once share one number. The barcode is
    never replaced; a shelf label must keep scanning.
    """
    # Imported here: app.routes.admin.helpers is circular at module level.
    from app.routes.admin.helpers import log_config_change

    db.session.query(SupplyItem).filter_by(id=item.id).with_for_update().populate_existing().one()
    if item.barcode:
        return
    item.barcode = allocate(PREFIX_ITEM, 1)[0]
    item.updated_by_user_id = user_ctx.user_id
    log_config_change("supply_item", item.id, CONFIG_AUDIT_UPDATE,
                      {"barcode": {"old": None, "new": item.barcode}}, user_id=user_ctx.user_id)
