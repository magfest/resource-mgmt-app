"""
Line review routes - individual line review with decision actions.
"""
from decimal import Decimal, InvalidOperation

from flask import render_template, redirect, url_for, request, abort, flash, jsonify
from sqlalchemy.orm import joinedload, selectinload

from app import db
from app.models import (
    TechOpsLineDetail,
    WorkItem,
    WorkLine,
    WorkLineComment,
    REVIEW_ACTION_APPROVE,
    REVIEW_ACTION_APPROVE_NEEDS_REVIEW,
    REVIEW_ACTION_REJECT,
    REVIEW_ACTION_NEEDS_INFO,
    REVIEW_ACTION_NEEDS_ADJUSTMENT,
    REVIEW_ACTION_RESPOND,
    REVIEW_ACTION_REOPEN,
    REVIEW_STATUS_NEEDS_INFO,
    WORK_ITEM_STATUS_FINALIZED,
    REVIEW_STATUS_NEEDS_ADJUSTMENT,
    COMMENT_VISIBILITY_PUBLIC,
    COMMENT_VISIBILITY_ADMIN,
)
from app.line_details import (
    get_line_amount_cents,
    get_line_detail,
    get_line_routing_approval_group,
)
from app.routes import get_user_ctx
from app.routes.work.helpers import (
    is_worktype_viewer,
    get_portfolio_context,
    require_work_item_view,
    build_work_item_perms,
    format_currency,
    friendly_status,
    get_comment_visibility,
    is_checked_out,
    is_worktype_admin,
)
from app.routes.work.helpers.checkout import is_work_type_staffer, user_holds_checkout
from app.routes.work.helpers.review_state import (
    get_line_review_state, uses_review_sessions, AWAITING_ADMIN, AWAITING_REVIEWER_GROUP, AWAITING_REQUESTER,
)
from . import approvals_bp
from .helpers import (
    can_decide_line,
    can_reopen_line,
    SUPPLY_UNDO_FINALIZED_MESSAGE,
    is_reviewer_for_line,
    can_respond_to_work_item,
    can_view_work_item_lines,
    get_review_for_line,
    get_or_create_review,
    apply_review_decision,
    audit_line_field_changes,
    removed_line_refusal,
)
from app.routes.admin_final.helpers import (
    get_admin_final_review,
    get_approval_group_review,
)


# ============================================================
# Helper Functions
# ============================================================

def get_work_item_and_line(event: str, dept: str, public_id: str, line_num: int, work_type_slug: str = "budget"):
    """
    Get work item and line, validating they exist and belong together.

    Polymorphic across worktypes — every line detail relationship is
    eager-loaded so callers can use get_line_detail() without N+1, and
    the worktype guard lives in the per-action handler (e.g. line_adjust
    is BUDGET-only, line_review is polymorphic).

    Returns tuple of (work_item, line, ctx).
    """
    ctx = get_portfolio_context(event, dept, work_type_slug)

    work_item = WorkItem.query.filter_by(
        public_id=public_id,
        portfolio_id=ctx.portfolio.id,
        is_archived=False,
    ).options(
        joinedload(WorkItem.portfolio),
    ).first()

    if not work_item:
        abort(404, f"Work item not found: {public_id}")

    line = WorkLine.query.filter_by(
        work_item_id=work_item.id,
        line_number=line_num,
    ).options(
        joinedload(WorkLine.budget_detail),
        joinedload(WorkLine.contract_detail),
        joinedload(WorkLine.supply_detail),
        joinedload(WorkLine.techops_detail).joinedload(TechOpsLineDetail.space),
        joinedload(WorkLine.techops_detail).joinedload(TechOpsLineDetail.parent_line),
        selectinload(WorkLine.comments),
        selectinload(WorkLine.audit_events),
    ).first()

    if not line:
        abort(404, f"Line not found: {line_num}")

    return work_item, line, ctx


def _can_comment_on_line(line: WorkLine, work_item: WorkItem, user_ctx) -> bool:
    """Return whether the user may post a standalone comment on this line.

    The routed group's reviewers, plus admins of the line's work type, who can
    already open every line of it. An admin of another work type cannot.
    """
    return is_reviewer_for_line(line, user_ctx) or is_worktype_admin(
        user_ctx, work_item.portfolio.work_type_id,
    )


# ============================================================
# Line Review View
# ============================================================

@approvals_bp.get("/<event>/<dept>/<work_type_slug>/item/<public_id>/line/<int:line_num>/review")
@approvals_bp.get("/<event>/<dept>/budget/item/<public_id>/line/<int:line_num>/review")
def line_review(event: str, dept: str, public_id: str, line_num: int, work_type_slug: str = "budget"):
    """
    View and review a specific budget line.
    """
    user_ctx = get_user_ctx()
    work_item, line, ctx = get_work_item_and_line(event, dept, public_id, line_num, work_type_slug)

    # Admin flag scoped to the LINE's work type — lets work-type admins
    # (not just super admins) view any line of their own work type and use
    # the Admin Final Review tab, matching the old /admin-review page's
    # require_budget_admin access without broadening to other work types.
    is_admin = is_worktype_admin(user_ctx, work_item.portfolio.work_type_id)

    # Check view permission
    perms = require_work_item_view(work_item, ctx)

    # Check if user can access this specific line (approval group filtering)
    # Polymorphic: get_line_routing_approval_group dispatches by detail type,
    # so this works for BUDGET / TECHOPS / future worktypes alike.
    if not is_admin:
        routed_group = get_line_routing_approval_group(line)
        routed_group_id = routed_group.id if routed_group else None
        is_in_routed_group = routed_group_id and routed_group_id in user_ctx.approval_group_ids
        # The read predicate, not can_respond_to_work_item. This is a view
        # guard, and view-only is the default shape of a membership grant, so
        # gating it on edit locked out most of the requesting department.
        is_requester = can_view_work_item_lines(work_item, ctx, user_ctx)

        is_viewer = (
            is_worktype_viewer(user_ctx, work_item.portfolio.work_type_id)
            or is_work_type_staffer(user_ctx, work_item.portfolio.work_type)
        )

        if not is_in_routed_group and not is_requester and not is_viewer:
            abort(403, "You do not have permission to view this line.")

    # Get or create review record
    review = get_review_for_line(line)

    # Check if user can review this line
    can_review = is_reviewer_for_line(line, user_ctx)
    has_checkout = work_item.checked_out_by_user_id == user_ctx.user_id

    # Admin Final review tab is BUDGET-only — non-BUDGET worktypes have
    # has_admin_final=False, so don't bother loading those review rows.
    admin_review = None
    ag_review = None
    if work_type_slug == "budget":
        admin_review = get_admin_final_review(line)
        ag_review = get_approval_group_review(line)

    # One rule for the form and the route; see can_decide_line.
    state = get_line_review_state(line)
    can_decide = can_decide_line(line, user_ctx)

    # Admin final decisions require the checkout lock, same as AG decisions
    # (Task 3). Computed off the review-state read-model so it's correct
    # regardless of which line.status summary is currently stored.
    #
    # Admins may bypass approval-group review entirely for lines that don't
    # need it (e.g. low-cost office supplies) — so the admin can act both
    # when it's genuinely their turn (AWAITING_ADMIN) and while the AG
    # hasn't decided yet (AWAITING_REVIEWER_GROUP, the bypass case). They
    # cannot act while a kickback is pending on the requester (REQUESTER)
    # or after a terminal admin decision has already been recorded (DONE).
    can_admin_decide = (
        is_admin
        and user_holds_checkout(work_item, user_ctx)
        and state.awaiting in (AWAITING_ADMIN, AWAITING_REVIEWER_GROUP)
    )

    # Check if user can respond to kicked-back line. Keyed off the
    # review-state read-model (not the AG `review` var) so this is true
    # when the ADMIN_FINAL stage — not just APPROVAL_GROUP — bounced the
    # line back to the requester.
    can_respond = (
        state.awaiting == AWAITING_REQUESTER
        and can_respond_to_work_item(work_item, ctx, user_ctx)
    )

    # Keyed off the grant, not off whether any button happens to be showing.
    # An editor looking at a line that is not awaiting them also sees no
    # buttons; telling them they have view-only access would be false.
    is_view_only_member = (
        not is_admin
        and not can_review
        and not can_respond_to_work_item(work_item, ctx, user_ctx)
        and can_view_work_item_lines(work_item, ctx, user_ctx)
    )

    # Polymorphic line detail + total. For non-monetary worktypes
    # (TECHOPS) get_line_amount_cents returns 0, which the templates
    # that don't render an amount column simply ignore.
    detail = get_line_detail(line)
    line_total = get_line_amount_cents(line)

    # TechOps-only: the line's space, matching what the requester saw, and
    # whether the item's own department still holds it. Local import: a
    # module-level import of app.routes.work.techops from this module
    # risks a circular chain through work.techops.admin's own import of
    # app.routes.approvals.helpers.
    space_facts = {}
    phone_line_not_chosen = None
    if work_type_slug == "techops":
        from app.routes.work.techops.preview import PHONE_LINE_NOT_CHOSEN
        from app.routes.work.techops.spaces import review_space_facts
        space_facts = review_space_facts(work_item, ctx.department.id, ctx.event_cycle)
        phone_line_not_chosen = PHONE_LINE_NOT_CHOSEN

    # Supply-only: the admin "Change this line" card. Local import, same
    # circular-import reason as the TechOps block above.
    supply_line_edit = False
    if work_type_slug == "supply" and is_admin:
        from app.routes.work.supply.admin_lines import can_admin_edit_line
        supply_line_edit = can_admin_edit_line(work_item, line)
    from app.routes.work.supply.admin import _return_to_value
    return_to = _return_to_value(request.args.get("return_to"))

    # Get comments for this line (filter admin-only for non-admins)
    comments = line.comments
    # Reviewers of this line are a trusted group and may see ADMIN notes.
    # Requesters (and other non-reviewers) still cannot.
    can_see_admin_notes = is_admin or can_review
    if not can_see_admin_notes:
        comments = [c for c in comments if c.visibility != COMMENT_VISIBILITY_ADMIN]

    # Get audit events for this line
    audit_events = line.audit_events

    # Pick the per-worktype template. Each work_type/ directory owns its
    # own line_review.html (BUDGET has the multi-stage admin-final UI,
    # TECHOPS has a simpler service-shaped form, etc.).
    template_name = f"{work_type_slug}/line_review.html"

    return render_template(
        template_name,
        ctx=ctx,
        perms=perms,
        user_ctx=user_ctx,
        is_admin=is_admin,
        is_view_only_member=is_view_only_member,
        work_item=work_item,
        line=line,
        detail=detail,
        review=review,
        line_total=line_total,
        comments=comments,
        audit_events=audit_events,
        can_review=can_review,
        can_comment=_can_comment_on_line(line, work_item, user_ctx),
        has_checkout=has_checkout,
        uses_sessions=uses_review_sessions(work_item),
        can_decide=can_decide,
        can_reopen=can_reopen_line(line, user_ctx),
        can_admin_decide=can_admin_decide,
        can_respond=can_respond,
        state=state,
        is_checked_out=is_checked_out(work_item),
        format_currency=format_currency,
        friendly_status=friendly_status,
        # Admin extras (None for non-BUDGET worktypes)
        admin_review=admin_review,
        ag_review=ag_review,
        space_facts=space_facts,
        phone_line_not_chosen=phone_line_not_chosen,
        supply_line_edit=supply_line_edit,
        return_to=return_to,
    )


# ============================================================
# Review Decision Actions
# ============================================================

@approvals_bp.post("/<event>/<dept>/<work_type_slug>/item/<public_id>/line/<int:line_num>/approve")
@approvals_bp.post("/<event>/<dept>/budget/item/<public_id>/line/<int:line_num>/approve")
def line_approve(event: str, dept: str, public_id: str, line_num: int, work_type_slug: str = "budget"):
    """Approve a line."""
    return _handle_review_action(event, dept, public_id, line_num, work_type_slug, REVIEW_ACTION_APPROVE)


@approvals_bp.post("/<event>/<dept>/<work_type_slug>/item/<public_id>/line/<int:line_num>/approve-needs-review")
@approvals_bp.post("/<event>/<dept>/budget/item/<public_id>/line/<int:line_num>/approve-needs-review")
def line_approve_needs_review(event: str, dept: str, public_id: str, line_num: int, work_type_slug: str = "budget"):
    """Approve a line but flag it for admin final review."""
    return _handle_review_action(event, dept, public_id, line_num, work_type_slug, REVIEW_ACTION_APPROVE_NEEDS_REVIEW)


@approvals_bp.post("/<event>/<dept>/<work_type_slug>/item/<public_id>/line/<int:line_num>/reject")
@approvals_bp.post("/<event>/<dept>/budget/item/<public_id>/line/<int:line_num>/reject")
def line_reject(event: str, dept: str, public_id: str, line_num: int, work_type_slug: str = "budget"):
    """Reject a line."""
    return _handle_review_action(event, dept, public_id, line_num, work_type_slug, REVIEW_ACTION_REJECT)


@approvals_bp.post("/<event>/<dept>/<work_type_slug>/item/<public_id>/line/<int:line_num>/needs-info")
@approvals_bp.post("/<event>/<dept>/budget/item/<public_id>/line/<int:line_num>/needs-info")
def line_needs_info(event: str, dept: str, public_id: str, line_num: int, work_type_slug: str = "budget"):
    """Request more information for a line."""
    return _handle_review_action(event, dept, public_id, line_num, work_type_slug, REVIEW_ACTION_NEEDS_INFO)


@approvals_bp.post("/<event>/<dept>/<work_type_slug>/item/<public_id>/line/<int:line_num>/needs-adjustment")
@approvals_bp.post("/<event>/<dept>/budget/item/<public_id>/line/<int:line_num>/needs-adjustment")
def line_needs_adjustment(event: str, dept: str, public_id: str, line_num: int, work_type_slug: str = "budget"):
    """Request adjustment for a line."""
    return _handle_review_action(event, dept, public_id, line_num, work_type_slug, REVIEW_ACTION_NEEDS_ADJUSTMENT)


@approvals_bp.post("/<event>/<dept>/<work_type_slug>/item/<public_id>/line/<int:line_num>/reopen")
def line_reopen(event: str, dept: str, public_id: str, line_num: int, work_type_slug: str):
    """Send a decided line back to PENDING on a group-final work type, or on a SUBMITTED Supply order."""
    user_ctx = get_user_ctx()
    work_item, line, ctx = get_work_item_and_line(event, dept, public_id, line_num, work_type_slug)
    # Only the literal value is honored; the form never supplies a URL.
    return_to = request.form.get("return_to")
    if return_to == "quick_review":
        back = redirect(url_for(
            "work.quick_review", event=event, dept=dept, public_id=public_id,
            work_type_slug=work_type_slug,
        ))
    elif return_to == "review_by_item" and line.supply_detail is not None:
        back = redirect(url_for(
            "work.supply_review_by_item", event=event,
            item=line.supply_detail.item_id,
        ))
    else:
        back = redirect(url_for(
            "approvals.line_review", event=event, dept=dept, public_id=public_id,
            line_num=line_num, work_type_slug=work_type_slug,
        ))

    removal = removed_line_refusal(line)
    if removal is not None:
        flash(removal, "error")
        return back

    if line.supply_detail is not None and work_item.status == WORK_ITEM_STATUS_FINALIZED:
        flash(SUPPLY_UNDO_FINALIZED_MESSAGE, "error")
        return back

    if not can_reopen_line(line, user_ctx):
        flash("You cannot reopen this line.", "error")
        return back

    note = (request.form.get("note") or "").strip()
    success, error = apply_review_decision(
        review=get_review_for_line(line), line=line, work_item=work_item,
        action=REVIEW_ACTION_REOPEN, note=note, amount_cents=None,
        user_ctx=user_ctx, ctx=ctx,
    )
    if not success:
        flash(error, "error")
        return back

    # Decision rationale is public; a reopen is a decision. A Supply undo needs
    # no note, so the comment names who undid it instead.
    if not note:
        name = (user_ctx.user.display_name if user_ctx.user else None) or user_ctx.user_id
        note = f"Decision undone by {name}."
    db.session.add(WorkLineComment(
        work_line_id=line.id, visibility=COMMENT_VISIBILITY_PUBLIC,
        body=f"[REOPENED] {note}", created_by_user_id=user_ctx.user_id,
    ))
    db.session.commit()
    flash(f"Line {line_num} reopened.", "success")
    return back


def _handle_review_action(event: str, dept: str, public_id: str, line_num: int, work_type_slug: str, action: str):
    """
    Common handler for all review actions.
    Returns JSON if ajax=1 in form data, otherwise redirects.
    """
    user_ctx = get_user_ctx()
    work_item, line, ctx = get_work_item_and_line(event, dept, public_id, line_num, work_type_slug)

    # Check if this is an AJAX request
    is_ajax = request.form.get("ajax") == "1"

    # A removed line may have no routed group, so refuse before looking for one.
    # apply_review_decision repeats this check under the request lock.
    removal = removed_line_refusal(line)
    if removal is not None:
        if is_ajax:
            return jsonify({"success": False, "error": removal, "removed": True,
                            "current_status": line.status})
        flash(removal, "error")
        return redirect(url_for(
            "approvals.line_review", event=event, dept=dept, public_id=public_id,
            line_num=line_num, work_type_slug=work_type_slug,
        ))

    # Get or create review
    review, _created = get_or_create_review(line, user_ctx)

    # Get form data
    note = (request.form.get("note") or "").strip()

    # Parse amount if provided (for approvals)
    amount_cents = None
    amount_str = (request.form.get("recommended_amount") or "").strip()
    if amount_str:
        try:
            # Parse as dollars, convert to cents
            amount_dollars = Decimal(amount_str.replace(",", "").replace("$", ""))
            amount_cents = int(amount_dollars * 100)
        except (ValueError, InvalidOperation):
            pass  # Ignore invalid amounts

    # Only Supply carries a reviewer quantity; Budget and TechOps ignore the field.
    quantity = None
    quantity_error = None
    if work_type_slug == "supply" and action == REVIEW_ACTION_APPROVE:
        from app.routes.work.supply.form_utils import parse_approved_quantity
        quantity, quantity_error = parse_approved_quantity(request.form)

    # Apply the decision
    if quantity_error:
        success, error = False, quantity_error
    else:
        success, error = apply_review_decision(
            review=review,
            line=line,
            work_item=work_item,
            action=action,
            note=note,
            amount_cents=amount_cents,
            user_ctx=user_ctx,
            ctx=ctx,
            quantity=quantity,
        )

    if not success:
        # Discard the review get_or_create_review may have flushed above; a
        # refused decision on a returned draft must not leave one behind.
        current_status = review.status
        db.session.rollback()
        if is_ajax:
            # current_status lets quick review redraw a row someone else decided.
            # The review was re-read under its lock; the line may predate that.
            return jsonify({
                "success": False, "error": error, "current_status": current_status,
                "removed": removed_line_refusal(line) is not None,
            })
        flash(error, "error")
    else:
        action_labels = {
            REVIEW_ACTION_APPROVE: "approved",
            REVIEW_ACTION_APPROVE_NEEDS_REVIEW: "recommended (with comments)",
            REVIEW_ACTION_REJECT: "rejected",
            REVIEW_ACTION_NEEDS_INFO: "marked as needing information",
            REVIEW_ACTION_NEEDS_ADJUSTMENT: "marked as needing adjustment",
        }

        # Add comment with the note if provided
        if note:
            prefix_map = {
                REVIEW_ACTION_APPROVE: "[APPROVED]",
                REVIEW_ACTION_APPROVE_NEEDS_REVIEW: "[RECOMMENDED WITH COMMENTS]",
                REVIEW_ACTION_REJECT: "[REJECTED]",
                REVIEW_ACTION_NEEDS_INFO: "[INFO REQUESTED]",
                REVIEW_ACTION_NEEDS_ADJUSTMENT: "[ADJUSTMENT REQUESTED]",
            }
            # Decision rationale is always public (transparency). Non-public notes go
            # through the standalone comment form (line_comment), which keeps its
            # admin-only option.
            visibility = COMMENT_VISIBILITY_PUBLIC
            comment = WorkLineComment(
                work_line_id=line.id,
                visibility=visibility,
                body=f"{prefix_map.get(action, '[REVIEW]')} {note}",
                created_by_user_id=user_ctx.user_id,
            )
            db.session.add(comment)

        # Queue the kickback notification before the commit. It only INSERTs
        # into email_outbox, so the decision and its email land together.
        kicked_back = action in (REVIEW_ACTION_NEEDS_INFO, REVIEW_ACTION_NEEDS_ADJUSTMENT)
        if kicked_back:
            from app.services.notifications import notify_needs_attention
            notify_needs_attention(work_item)

        db.session.commit()

        # Slack after the commit; it is a webhook call, not a local INSERT.
        if kicked_back:
            from app.services.notifications import announce_work_item_event
            announce_work_item_event(work_item, 'needs_attention')

        if is_ajax:
            return jsonify({
                "success": True,
                "line_num": line_num,
                "new_status": line.status,
                # Quick Review draws Undo from this; the server rule stays the one source.
                "can_undo": can_reopen_line(line, user_ctx),
                "message": f"Line {line_num} {action_labels.get(action, 'updated')}."
            })

        flash(f"Line {line_num} {action_labels.get(action, 'updated')}.", "success")

    return redirect(url_for(
        "approvals.line_review",
        event=event,
        dept=dept,
        public_id=public_id,
        line_num=line_num,
        work_type_slug=work_type_slug,
    ))


# ============================================================
# Requester Response Route
# ============================================================

@approvals_bp.post("/<event>/<dept>/<work_type_slug>/item/<public_id>/line/<int:line_num>/respond")
@approvals_bp.post("/<event>/<dept>/budget/item/<public_id>/line/<int:line_num>/respond")
def line_respond(event: str, dept: str, public_id: str, line_num: int, work_type_slug: str = "budget"):
    """
    Requester responds to NEEDS_INFO or NEEDS_ADJUSTMENT.
    """
    user_ctx = get_user_ctx()
    work_item, line, ctx = get_work_item_and_line(event, dept, public_id, line_num, work_type_slug)

    removal = removed_line_refusal(line)
    if removal is not None:
        flash(removal, "error")
        return redirect(url_for(
            "approvals.line_review", event=event, dept=dept, public_id=public_id,
            line_num=line_num, work_type_slug=work_type_slug,
        ))

    # Route to whichever review stage actually kicked the line back —
    # not always the APPROVAL_GROUP review (an ADMIN_FINAL kickback must
    # reopen the ADMIN_FINAL review, not the AG one).
    state = get_line_review_state(line)
    review = state.kickback_review
    if review is None or state.awaiting != AWAITING_REQUESTER:
        flash("This line is not awaiting your response.", "error")
        return redirect(url_for(
            "approvals.line_review",
            event=event,
            dept=dept,
            public_id=public_id,
            line_num=line_num,
            work_type_slug=work_type_slug,
        ))

    # Get response text
    response_text = (request.form.get("response") or "").strip()
    if not response_text:
        flash("A response is required.", "error")
        return redirect(url_for(
            "approvals.line_review",
            event=event,
            dept=dept,
            public_id=public_id,
            line_num=line_num,
            work_type_slug=work_type_slug,
        ))

    # Capture the reviewer who asked for info BEFORE applying the response.
    # apply_review_decision overwrites review.decided_by_user_id with the
    # acting user (the responder), so reading it afterward would target the
    # requester instead of the reviewer we mean to notify.
    reviewer_user_id = review.decided_by_user_id

    # Apply the response
    success, error = apply_review_decision(
        review=review,
        line=line,
        work_item=work_item,
        action=REVIEW_ACTION_RESPOND,
        note=response_text,
        amount_cents=None,
        user_ctx=user_ctx,
        ctx=ctx,
    )

    if not success:
        flash(error, "error")
    else:
        flash("Response submitted. The line is back in review.", "success")

        # Add comment with the response
        visibility = get_comment_visibility(
            request.form, user_ctx.is_super_admin or is_reviewer_for_line(line, user_ctx)
        )
        comment = WorkLineComment(
            work_line_id=line.id,
            visibility=visibility,
            body=f"[RESPONSE] {response_text}",
            created_by_user_id=user_ctx.user_id,
        )
        db.session.add(comment)

        # Queue the reviewer notification before the commit. It only INSERTs
        # into email_outbox, so the response and its email land together.
        if reviewer_user_id:
            from app.services.notifications import notify_response_received
            notify_response_received(work_item, reviewer_user_id)

        db.session.commit()

        # Slack after the commit; it is a webhook call, not a local INSERT.
        if reviewer_user_id:
            from app.services.notifications import announce_work_item_event
            announce_work_item_event(work_item, 'response_received')

    return redirect(url_for(
        "approvals.line_review",
        event=event,
        dept=dept,
        public_id=public_id,
        line_num=line_num,
        work_type_slug=work_type_slug,
    ))


@approvals_bp.post("/<event>/<dept>/<work_type_slug>/item/<public_id>/line/<int:line_num>/adjust")
@approvals_bp.post("/<event>/<dept>/budget/item/<public_id>/line/<int:line_num>/adjust")
def line_adjust(event: str, dept: str, public_id: str, line_num: int, work_type_slug: str = "budget"):
    """
    Requester adjusts line details and responds to NEEDS_ADJUSTMENT.

    BUDGET-only — the form fields it edits (quantity, unit_price,
    description) are budget_detail-shaped. Other worktypes that need a
    similar requester-edits-line flow get their own per-worktype
    handler; for now they should use NEEDS_INFO + line_respond instead.
    """
    from decimal import Decimal, InvalidOperation

    user_ctx = get_user_ctx()
    work_item, line, ctx = get_work_item_and_line(event, dept, public_id, line_num, work_type_slug)

    removal = removed_line_refusal(line)
    if removal is not None:
        flash(removal, "error")
        return redirect(url_for(
            "approvals.line_review", event=event, dept=dept, public_id=public_id,
            line_num=line_num, work_type_slug=work_type_slug,
        ))

    # Hard guard: this handler manipulates budget_detail directly. The
    # TechOps line_review template hides the NEEDS_ADJUSTMENT button so
    # this path shouldn't be reachable, but if a reviewer somehow
    # triggers it anyway, fail clearly rather than corrupting the line.
    if not line.budget_detail:
        flash(
            "Adjustment is not supported for this work type. "
            "Use 'Need Info' for a text-only response instead.",
            "error",
        )
        return redirect(url_for(
            "approvals.line_review",
            event=event,
            dept=dept,
            public_id=public_id,
            line_num=line_num,
            work_type_slug=work_type_slug,
        ))

    # Route to whichever review stage actually kicked the line back —
    # not always the APPROVAL_GROUP review.
    state = get_line_review_state(line)
    review = state.kickback_review
    if review is None or state.awaiting != AWAITING_REQUESTER:
        flash("This line is not awaiting your response.", "error")
        return redirect(url_for(
            "approvals.line_review",
            event=event,
            dept=dept,
            public_id=public_id,
            line_num=line_num,
            work_type_slug=work_type_slug,
        ))

    # Validate user can respond
    if not can_respond_to_work_item(work_item, ctx, user_ctx):
        flash("You do not have permission to adjust this line.", "error")
        return redirect(url_for(
            "approvals.line_review",
            event=event,
            dept=dept,
            public_id=public_id,
            line_num=line_num,
            work_type_slug=work_type_slug,
        ))

    # Get form data
    response_text = (request.form.get("response") or "").strip()
    if not response_text:
        flash("Please describe what you changed.", "error")
        return redirect(url_for(
            "approvals.line_review",
            event=event,
            dept=dept,
            public_id=public_id,
            line_num=line_num,
            work_type_slug=work_type_slug,
        ))

    # Parse and validate line detail changes
    detail = line.budget_detail
    if not detail:
        flash("Line has no budget details.", "error")
        return redirect(url_for(
            "approvals.line_review",
            event=event,
            dept=dept,
            public_id=public_id,
            line_num=line_num,
            work_type_slug=work_type_slug,
        ))

    # Track what changed for the comment
    changes = []
    # Track structured changes for audit events
    audit_changes = []

    # Capture old values before mutations
    old_qty = detail.quantity
    old_price_cents = detail.unit_price_cents
    old_description = detail.description or ""

    # Quantity
    qty_str = (request.form.get("quantity") or "").strip()
    if qty_str:
        try:
            new_qty = Decimal(qty_str)
            if new_qty <= 0:
                flash("Quantity must be a positive number.", "error")
                return redirect(url_for(
                    "approvals.line_review",
                    event=event,
                    dept=dept,
                    public_id=public_id,
                    line_num=line_num,
                    work_type_slug=work_type_slug,
                ))
            if new_qty != detail.quantity:
                changes.append(f"Quantity: {detail.quantity} → {new_qty}")
                audit_changes.append(("quantity", str(old_qty), str(new_qty)))
                detail.quantity = new_qty
        except InvalidOperation:
            flash("Invalid quantity value.", "error")
            return redirect(url_for(
                "approvals.line_review",
                event=event,
                dept=dept,
                public_id=public_id,
                line_num=line_num,
                work_type_slug=work_type_slug,
            ))

    # Unit price
    price_str = (request.form.get("unit_price") or "").strip()
    if price_str:
        try:
            new_price_dollars = Decimal(price_str)
            new_price_cents = int(new_price_dollars * 100)
            if new_price_cents != detail.unit_price_cents:
                old_price = detail.unit_price_cents / 100
                changes.append(f"Unit price: ${old_price:.2f} → ${new_price_dollars:.2f}")
                audit_changes.append(("unit_price", f"${old_price_cents / 100:,.2f}", f"${new_price_cents / 100:,.2f}"))
                detail.unit_price_cents = new_price_cents
        except (ValueError, TypeError, InvalidOperation):
            flash("Invalid unit price value.", "error")
            return redirect(url_for(
                "approvals.line_review",
                event=event,
                dept=dept,
                public_id=public_id,
                line_num=line_num,
                work_type_slug=work_type_slug,
            ))

    # Description
    new_description = (request.form.get("description") or "").strip()
    if new_description != (detail.description or ""):
        if detail.description:
            changes.append("Description updated")
        else:
            changes.append("Description added")
        audit_changes.append(("description", old_description, new_description))
        detail.description = new_description or None

    # Capture the reviewer who requested the adjustment BEFORE applying the
    # response. apply_review_decision overwrites review.decided_by_user_id
    # with the acting user (the responder), so reading it afterward would
    # target the requester instead of the reviewer we mean to notify.
    reviewer_user_id = review.decided_by_user_id

    # Apply the status transition (back to PENDING)
    success, error = apply_review_decision(
        review=review,
        line=line,
        work_item=work_item,
        action=REVIEW_ACTION_RESPOND,
        note=response_text,
        amount_cents=None,
        user_ctx=user_ctx,
        ctx=ctx,
    )

    if not success:
        flash(error, "error")
    else:
        # Create structured audit events for field changes
        if audit_changes:
            audit_line_field_changes(line, audit_changes, user_ctx)

        flash("Adjustment submitted. The line is back in review.", "success")

        # Build comment body with changes
        changes_text = ", ".join(changes) if changes else "No field changes"
        comment_body = f"[ADJUSTMENT] {changes_text}\n\n{response_text}"

        visibility = get_comment_visibility(
            request.form, user_ctx.is_super_admin or is_reviewer_for_line(line, user_ctx)
        )
        comment = WorkLineComment(
            work_line_id=line.id,
            visibility=visibility,
            body=comment_body,
            created_by_user_id=user_ctx.user_id,
        )
        db.session.add(comment)

        # Queue the reviewer notification before the commit. It only INSERTs
        # into email_outbox, so the response and its email land together.
        if reviewer_user_id:
            from app.services.notifications import notify_response_received
            notify_response_received(work_item, reviewer_user_id)

        db.session.commit()

        # Slack after the commit; it is a webhook call, not a local INSERT.
        if reviewer_user_id:
            from app.services.notifications import announce_work_item_event
            announce_work_item_event(work_item, 'response_received')

    return redirect(url_for(
        "approvals.line_review",
        event=event,
        dept=dept,
        public_id=public_id,
        line_num=line_num,
        work_type_slug=work_type_slug,
    ))


# ============================================================
# Standalone Comment Route
# ============================================================

@approvals_bp.post("/<event>/<dept>/<work_type_slug>/item/<public_id>/line/<int:line_num>/comment")
@approvals_bp.post("/<event>/<dept>/budget/item/<public_id>/line/<int:line_num>/comment")
def line_comment(event: str, dept: str, public_id: str, line_num: int, work_type_slug: str = "budget"):
    """Add a standalone comment to a line."""
    user_ctx = get_user_ctx()
    work_item, line, ctx = get_work_item_and_line(event, dept, public_id, line_num, work_type_slug)

    if not _can_comment_on_line(line, work_item, user_ctx):
        flash("You do not have permission to comment on this line.", "error")
        return redirect(url_for("approvals.line_review", event=event, dept=dept,
                                public_id=public_id, line_num=line_num, work_type_slug=work_type_slug))

    comment_text = (request.form.get("comment") or "").strip()
    if not comment_text:
        flash("Comment text is required.", "error")
        return redirect(url_for("approvals.line_review", event=event, dept=dept,
                                public_id=public_id, line_num=line_num, work_type_slug=work_type_slug))

    # Everyone who passes the gate above may choose admin-only.
    visibility = get_comment_visibility(request.form, True)
    comment = WorkLineComment(
        work_line_id=line.id,
        visibility=visibility,
        body=f"[COMMENT] {comment_text}",
        created_by_user_id=user_ctx.user_id,
    )
    db.session.add(comment)
    db.session.commit()

    flash("Comment added.", "success")
    return redirect(url_for("approvals.line_review", event=event, dept=dept,
                            public_id=public_id, line_num=line_num, work_type_slug=work_type_slug))
