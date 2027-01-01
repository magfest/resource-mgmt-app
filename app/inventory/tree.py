"""Walks of the container tree.

Depth is a handful of levels (location, truck, pallet, bin), so a Python walk
up parent links is cheaper to read than a recursive CTE and fast enough.
"""
from __future__ import annotations

from app import db
from app.models import InvContainer


def ancestors(container: InvContainer) -> list[InvContainer]:
    """Return the container's parents, nearest first."""
    out, seen = [], {container.id}
    node = container.parent
    while node is not None and node.id not in seen:
        out.append(node)
        seen.add(node.id)
        node = node.parent
    return out


def display_name(container: InvContainer) -> str:
    if container.name:
        return f"{container.label_code} {container.name}"
    return f"{container.label_code} ({container.kind.name})"


def path_text(container: InvContainer) -> str:
    """Return the location path from the top, such as `P4KD Warehouse > C7K2 (Pallet)`."""
    chain = list(reversed(ancestors(container))) + [container]
    return " > ".join(display_name(c) for c in chain)


def contained_ids(container: InvContainer) -> set[int]:
    """Return the ids of the container and everything inside it, at any depth."""
    children: dict[int | None, list[int]] = {}
    for child, parent in db.session.query(InvContainer.id, InvContainer.parent_id):
        children.setdefault(parent, []).append(child)
    found, waiting = set(), [container.id]
    while waiting:
        node = waiting.pop()
        if node not in found:
            found.add(node)
            waiting += children.get(node, [])
    return found


def would_cycle(container: InvContainer, new_parent: InvContainer | None) -> bool:
    if new_parent is None:
        return False
    if new_parent.id == container.id:
        return True
    return any(a.id == container.id for a in ancestors(new_parent))


def place_name(container: InvContainer) -> str:
    return container.name or container.label_code


def top_of(container: InvContainer) -> InvContainer:
    """Return the outermost container above this one, or the container itself."""
    chain = ancestors(container)
    return chain[-1] if chain else container


def unplaced_text(root: InvContainer) -> str:
    return f"In the {place_name(root)}, exact location not assigned"
