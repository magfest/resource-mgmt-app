"""Give a count-only Supply item its Q label code."""
from app import db
from app.inventory.labels import PREFIX_ITEM, issue
from app.models import SupplyItem
from app.models.constants import CONFIG_AUDIT_UPDATE, INV_CODE_ENTITY_ITEM


def give_item_number(item: SupplyItem, user_ctx) -> None:
    """Give the item a Q code unless it has one. Does not commit.

    A maker barcode does not count: the Q code sits beside it, and picking needs the
    Q code. The row lock makes two admins pressing at once share one code.
    """
    # Imported here: app.routes.admin.helpers is circular at module level.
    from app.routes.admin.helpers import log_config_change

    db.session.query(SupplyItem).filter_by(id=item.id).with_for_update().populate_existing().one()
    if item.label_code:
        return
    item.label_code = issue(PREFIX_ITEM, INV_CODE_ENTITY_ITEM, item.id)
    item.updated_by_user_id = user_ctx.user_id
    log_config_change("supply_item", item.id, CONFIG_AUDIT_UPDATE,
                      {"label_code": {"old": None, "new": item.label_code}},
                      user_id=user_ctx.user_id)
