"""
Department landing page - shows all work types for a department, and its LensRentals gear list.
"""
from __future__ import annotations

from dataclasses import dataclass

from flask import abort, request

from app import db
from app.inventory import lensrentals as lr
from app.inventory.csv_export import csv_response
from app.models import (
    EventCycle,
    Department,
    DepartmentMembership,
    DivisionMembership,
    WorkType,
    WorkTypeConfig,
    WorkPortfolio,
    WorkItem,
    REQUEST_KIND_PRIMARY,
)
from app.routes import get_user_ctx, render_page
from app.routes.work.helpers import (
    get_active_work_types,
    compute_line_status_summary,
    compute_work_item_totals,
    is_budget_admin,
    is_department_enabled_for_event,
)
from app.routes.admin.helpers import can_manage_department_members, can_edit_department_info
# queries.py is pure (no Flask, no request context), so importing it here at
# module level is safe; an admin helper module-level import is not, since
# that breaks the h proxy.
from app.routes.spaces.queries import spaces_for_department
from . import work_bp


@dataclass(frozen=True)
class DepartmentPage:
    """A department at one event, and what the signed-in user may open there."""
    event_cycle: EventCycle
    department: Department
    dept_membership: DepartmentMembership | None
    div_membership: DivisionMembership | None
    access: list[tuple[WorkType, bool, bool]]   # work type, can view, can edit


def _department_page(event: str, dept: str) -> DepartmentPage:
    """Find the department and check access, for the home page and the gear list.

    Aborts 404 for an unknown or disabled department, and 403 for a user with no
    work type access in it. Loosening this opens both.
    """
    user_ctx = get_user_ctx()

    # Look up event cycle
    event_cycle = EventCycle.query.filter_by(code=event.upper()).first()
    if not event_cycle:
        abort(404, f"Event cycle not found: {event}")

    # Look up department
    department = Department.query.filter_by(code=dept.upper()).first()
    if not department:
        abort(404, f"Department not found: {dept}")

    # Check if department is enabled for this event (super admins bypass this)
    if not user_ctx.is_super_admin:
        if not is_department_enabled_for_event(department.id, event_cycle.id):
            abort(404, f"Department not found: {dept}")

    # Get user's memberships
    dept_membership = DepartmentMembership.query.filter_by(
        user_id=user_ctx.user_id,
        department_id=department.id,
        event_cycle_id=event_cycle.id,
    ).first()

    div_membership = None
    if department.division_id:
        div_membership = DivisionMembership.query.filter_by(
            user_id=user_ctx.user_id,
            division_id=department.division_id,
            event_cycle_id=event_cycle.id,
        ).first()

    # Keep only the work types this user has access to
    access = []

    for wt in get_active_work_types():
        # Check access via department membership
        has_access = False
        can_view = False
        can_edit = False

        # Check if super admin or work type admin
        is_admin = is_budget_admin(user_ctx, wt.id)
        if is_admin:
            has_access = True
            can_view = True
            can_edit = True

        # Check department membership work type access
        if dept_membership and not has_access:
            can_view = dept_membership.can_view_work_type(wt.id)
            can_edit = dept_membership.can_edit_work_type(wt.id)
            has_access = can_view or can_edit

        # Check division membership work type access
        if div_membership and not has_access:
            can_view = div_membership.can_view_work_type(wt.id)
            can_edit = div_membership.can_edit_work_type(wt.id)
            has_access = can_view or can_edit

        if has_access:
            access.append((wt, can_view, can_edit))

    if not access and not user_ctx.is_super_admin:
        abort(403, "You do not have access to any work types for this department.")

    return DepartmentPage(event_cycle, department, dept_membership, div_membership, access)


@work_bp.get("/<event>/<dept>/")
def department_home(event: str, dept: str):
    """
    Department landing page - shows cards/tabs for each work type.

    URL: /<event>/<dept>/
    """
    user_ctx = get_user_ctx()
    page = _department_page(event, dept)
    event_cycle, department = page.event_cycle, page.department

    work_type_cards = []

    for wt, can_view, can_edit in page.access:
        # Get portfolio and status for this work type
        portfolio = WorkPortfolio.query.filter_by(
            work_type_id=wt.id,
            event_cycle_id=event_cycle.id,
            department_id=department.id,
            is_archived=False,
        ).first()

        primary_item = None
        status_summary = None
        totals = None

        if portfolio:
            primary_item = WorkItem.query.filter_by(
                portfolio_id=portfolio.id,
                request_kind=REQUEST_KIND_PRIMARY,
                is_archived=False,
            ).first()

            if primary_item:
                status_summary = compute_line_status_summary(primary_item)
                totals = compute_work_item_totals(primary_item)

        # Build the card data
        config = wt.config
        card = {
            "work_type": wt,
            "config": config,
            "url_slug": config.url_slug if config else "budget",
            "name": config.item_plural if config else wt.name,
            "singular_name": config.item_singular if config else "Request",
            "can_view": can_view,
            "can_edit": can_edit,
            "portfolio": portfolio,
            "primary_item": primary_item,
            "status_summary": status_summary,
            "totals": totals,
        }
        work_type_cards.append(card)

    # Check if user can manage department members (Div Head, DH, or Admin)
    can_manage_members = can_manage_department_members(
        user_ctx, department.id, event_cycle.id
    )

    # Check if user can edit department info (same permission)
    can_edit_info = can_edit_department_info(
        user_ctx, department.id, event_cycle.id
    )

    spaces = spaces_for_department(department.id, event_cycle.id)

    return render_page(
        "budget/department_home.html",
        event_cycle=event_cycle,
        department=department,
        dept_membership=page.dept_membership,
        div_membership=page.div_membership,
        work_type_cards=work_type_cards,
        can_manage_members=can_manage_members,
        can_edit_info=can_edit_info,
        spaces=spaces,
        lensrentals=lr.summary_lines(event_cycle.id, department.id).get(department.id, []),
    )


@work_bp.get("/<event>/<dept>/lensrentals")
def department_lensrentals(event: str, dept: str):
    """The department's LensRentals boxes and what is in them, to check against. Read-only."""
    page = _department_page(event, dept)
    orders = lr.department_orders(page.event_cycle.id, page.department.id)
    counts = lr.box_counts(order.id for order in orders)
    return render_page(
        "work/lensrentals.html",
        event_cycle=page.event_cycle,
        department=page.department,
        orders=[{"order": order, "count_text": lr.count_words(*counts[order.id]),
                 "boxes": [(box, lr.pieces(box)) for box in order.boxes]} for order in orders],
    )


@work_bp.get("/<event>/<dept>/lensrentals.csv")
def department_lensrentals_csv(event: str, dept: str):
    """One row per piece, for all of the department's orders or the one in `?order=`."""
    page = _department_page(event, dept)
    orders = lr.department_orders(page.event_cycle.id, page.department.id)
    number = request.args.get("order")
    if number is not None:
        orders = [order for order in orders if order.order_number == number]
        if not orders:
            abort(404)
    return csv_response(f"{page.event_cycle.code}-{page.department.code}-lensrentals.csv",
                        lr.GEAR_HEADER, lr.gear_rows(orders))
