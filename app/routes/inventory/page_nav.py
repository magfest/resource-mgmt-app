"""The inventory pages as one list; the bar on every page and the home page both read it.

A page is linked only for people who can open it. `who` names the same check the
page's own guard uses; the guard is what protects the page.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.inventory.allocation_rights import can_read_allocations
from app.inventory.item_rights import is_supply_admin, item_rights
from app.models import ROLE_INVENTORY_ADMIN, ROLE_INVENTORY_OPERATOR

ADMIN, OPERATOR, ITEMS, ALLOCATION, PICKING = "admin", "operator", "items", "allocation", "picking"

FIND, BRING, ORDERS, SET_UP = "Find things", "Bring things in", "Get orders out", "Set up"
HOME_GROUPS = (FIND, BRING, ORDERS, SET_UP)


@dataclass(frozen=True)
class Page:
    """One linked page. `covers` are the pages opened from it, such as one asset.

    `under` is the page home lists this one beneath, for pages people rarely open.
    """
    endpoint: str
    label: str
    line: str
    who: str
    group: str
    covers: tuple[str, ...] = ()
    under: str | None = None


@dataclass(frozen=True)
class Area:
    label: str
    pages: tuple[Page, ...]


AREAS = (
    Area("Assets", (
        Page("inventory.units", "Assets", "Every tracked piece: TVs, PCs, printers",
             OPERATOR, FIND, covers=("inventory.unit_page", "inventory.units_owner",
                                      "inventory.asset_new", "inventory.asset_create")),
        Page("inventory.supplies", "Supplies on hand", "Counted stock, such as pens and tape",
             OPERATOR, FIND),
        Page("inventory.flags", "Flags", "Problems someone reported at a scanner",
             OPERATOR, FIND),
        Page("inventory.movements", "Movements", "What moved, when, and who moved it",
             ADMIN, FIND),
    )),
    Area("Locations", (
        Page("inventory.where", "Where things are", "Look inside a pallet, cage or tote",
             OPERATOR, FIND),
        Page("inventory.containers", "Locations and containers", "Shelves, pallets and totes",
             ADMIN, SET_UP),
        Page("inventory.kinds", "Kinds", "The kinds of location and container", ADMIN, SET_UP,
             under="inventory.containers"),
    )),
    Area("Incoming", (
        Page("inventory.rentals", "Rentals", "Radios, laptops and other things we rent",
             OPERATOR, BRING, covers=("inventory.rental_order", "inventory.rental_line")),
        Page("inventory.lensrentals", "LensRentals boxes", "Box lists by department",
             OPERATOR, BRING, covers=("inventory.lr_order", "inventory.lr_preview",
                                      "inventory.lr_save")),
        Page("inventory.legacy_import_page", "Import old tech lists",
             "Spreadsheets from the old system", ADMIN, BRING,
             covers=("inventory.legacy_import_post",)),
        # Last: the scanner has no bar, so an area link must never land on it.
        Page("inventory.scan_home", "Open the scanner", "Receive, count and move with barcodes",
             OPERATOR, BRING),
    )),
    Area("Orders", (
        Page("inventory.allocation", "Allocation", "Reserve an asset for a department",
             ALLOCATION, ORDERS),
        Page("inventory.picking", "Picking", "Pack each department's order", PICKING, ORDERS,
             covers=("inventory.picking_pick",)),
        Page("inventory.deployment_report", "Deployment report", "What is planned for each room",
             ALLOCATION, ORDERS),
    )),
    Area("Set up", (
        Page("inventory.items", "Items", "What you track, and how each thing is counted",
             ITEMS, SET_UP, covers=("inventory.item_page",)),
        Page("inventory.asset_types", "Asset types", "The details each kind of asset asks for",
             ADMIN, SET_UP, covers=("inventory.asset_type", "inventory.create_asset_field")),
        Page("inventory.checklists", "Checklists", "The questions asked when an asset is checked",
             ADMIN, SET_UP, under="inventory.items"),
        Page("inventory.labels", "Labels", "Print new labels or replace worn ones",
             OPERATOR, SET_UP, covers=("inventory.new_labels", "inventory.reprint_labels")),
        Page("inventory.print_queue", "Print queue", "Labels waiting to print", OPERATOR, SET_UP,
             under="inventory.labels"),
        Page("inventory.relabel", "Relabel", "Things still wearing an old label",
             OPERATOR, SET_UP, under="inventory.labels"),
        Page("inventory.printers", "Printers", "Which printer makes which label", ADMIN, SET_UP,
             under="inventory.labels"),
        Page("inventory.devices", "Scanners and print stations", "Add a scanner or laptop",
             ADMIN, SET_UP),
        Page("inventory.operators", "Operators", "Who may use the scanners", ADMIN, SET_UP,
             under="inventory.devices"),
        Page("inventory.my_sign_in", "My scanner sign-in", "Your own card and PIN",
             OPERATOR, SET_UP, under="inventory.devices"),
    )),
)


def _rights(user_ctx) -> set[str]:
    """The `who` values this person holds."""
    admin = user_ctx.is_super_admin or ROLE_INVENTORY_ADMIN in user_ctx.roles
    operator = admin or ROLE_INVENTORY_OPERATOR in user_ctx.roles
    held = {ADMIN: admin, OPERATOR: operator, ITEMS: item_rights(user_ctx).can_view,
            ALLOCATION: can_read_allocations(user_ctx),
            PICKING: operator or is_supply_admin(user_ctx)}
    return {who for who, allowed in held.items() if allowed}


def nav_for(user_ctx, endpoint: str | None) -> dict:
    """The bar: the areas this person can open, and the pages of the one they are in."""
    rights = _rights(user_ctx)
    areas, here = [], []
    for area in AREAS:
        pages = [p for p in area.pages if p.who in rights]
        if not pages:
            continue
        current = any(endpoint == p.endpoint or endpoint in p.covers for p in pages)
        areas.append({"label": area.label, "endpoint": pages[0].endpoint, "current": current})
        if current:
            here = [{"label": p.label, "endpoint": p.endpoint,
                     "current": endpoint == p.endpoint or endpoint in p.covers} for p in pages]
    return {"home": OPERATOR in rights, "at_home": endpoint == "inventory.home",
            "areas": areas, "pages": here}


def home_groups(user_ctx) -> list[dict]:
    """Home's links by job. A page whose parent this person cannot open is listed by itself."""
    rights = _rights(user_ctx)
    pages = [p for area in AREAS for p in area.pages if p.who in rights]
    open_to = {p.endpoint for p in pages}
    groups = []
    for name in HOME_GROUPS:
        entries = [{"page": p, "also": [s for s in pages if s.under == p.endpoint]}
                   for p in pages
                   if p.group == name and (p.under is None or p.under not in open_to)]
        if entries:
            groups.append({"name": name, "entries": entries})
    return groups


def admin_only_labels(user_ctx) -> list[str]:
    """Names of the pages only an inventory admin opens; empty for an admin."""
    if ADMIN in _rights(user_ctx):
        return []
    return [p.label for area in AREAS for p in area.pages if p.who == ADMIN]
