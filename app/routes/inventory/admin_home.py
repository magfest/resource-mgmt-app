"""Inventory landing page: search, what needs attention, then links to every page by job."""
from flask import request

from app.inventory.last_check import check_totals, parse_since, since_start
from app.inventory.printing import local_day, queue_summary
from app.routes import get_user_ctx

from . import inventory_bp
from .admin_flags import open_flag_count
from .helpers import render_inventory_page, require_inventory_operator
from .page_nav import admin_only_labels, home_groups


def _count(n: int, one: str, many: str) -> str:
    return f"1 {one}" if n == 1 else f"{n} {many}"


def _joined(words: list[str]) -> str:
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"


def _attention(totals: dict, flags: int, queue: dict, since: str, since_word: str) -> tuple:
    """Return (links for what needs someone, a sentence naming what is clear)."""
    def assets(show, **more):
        return {"endpoint": "inventory.units", "args": {"show": show, **more}}

    checks = (
        (totals["broken"], _count(totals["broken"], "asset is broken", "assets are broken"),
         "broken assets", assets("broken", since=since)),
        (totals["not_checked"],
         _count(totals["not_checked"], "asset has", "assets have")
         + f" not been checked since {since_word}", "unchecked assets",
         assets("not_checked", since=since)),
        (totals["no_number"],
         _count(totals["no_number"], "asset has no number", "assets have no number"),
         "assets without a number", assets("no_number", since=since)),
        (totals["found"],
         _count(totals["found"], "lost asset was", "lost assets were") + " found again",
         "found assets to look at", assets("found")),
        (flags, _count(flags, "flag is open", "flags are open"), "open flags",
         {"endpoint": "inventory.flags", "args": {}}),
    )
    todo = [{"text": text, **link} for n, text, _, link in checks if n]
    clear = [word for n, _, word, _ in checks if not n]
    waiting = _count(queue["waiting"], "label", "labels") + " waiting"
    if not queue["station_online"]:
        todo.append({"text": f"A print station is offline, {waiting}",
                     "endpoint": "inventory.print_queue", "args": {}})
    elif queue["waiting"]:
        todo.append({"text": f"{waiting} to print", "endpoint": "inventory.print_queue",
                     "args": {}})
    else:
        clear.append("labels waiting")
    return todo, f"No {_joined(clear)}." if clear else ""


@inventory_bp.get("/")
@require_inventory_operator
def home():
    day, fell_back = parse_since(request.args.get("since"))
    start = since_start(day)
    totals, since, since_word = check_totals(start), day.isoformat(), local_day(start)
    todo, clear = _attention(totals, open_flag_count(), queue_summary(), since, since_word)
    user_ctx = get_user_ctx()
    return render_inventory_page(
        "inventory/home.html", totals=totals, since=since, since_word=since_word,
        fell_back=fell_back, todo=todo, clear=clear, groups=home_groups(user_ctx),
        admin_only=admin_only_labels(user_ctx))
