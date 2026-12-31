# Request Workflow

This document answers two questions: which states a request moves through, and
who may hold the editing lock on it. It is the authoritative copy of both. Other
documents link here instead of restating the rules.

## Stages by work type

Stages are per work type. `WorkTypeConfig.uses_dispatch` and `has_admin_final`
decide which phases a request passes through. Both columns default to False
(`app/models/workflow.py:108-109`), so a new work type opts into a stage.

Seeded values as of August 2026 (`app/seeds/bootstrap.py:170-266`):

| Work type | uses_dispatch | has_admin_final | uses_board_release | Route package |
|-----------|---------------|-----------------|--------------------|---------------|
| BUDGET | Yes | Yes | Yes | `app/routes/work/work_items/` |
| SUPPLY | No | Yes | No | `app/routes/work/supply/` |
| TECHOPS | No | No | No | `app/routes/work/techops/` |
| CONTRACT | Yes | Yes | No | None |
| AV | No | No | No | None |

CONTRACT carries the dispatch flag but has no route package and no template
tree. No CONTRACT request can reach dispatch, so BUDGET is the only work type
with a UI for that stage. SUPPLY has no dispatch stage and does use admin
final.

```
┌─────────────────────────────────────────────────────────────────────────┐
│ REQUESTER PHASE                                                         │
│                                                                         │
│   DRAFT ──[Submit]──▶ AWAITING_DISPATCH   (work types with dispatch)    │
│   DRAFT ──[Submit]──▶ SUBMITTED           (work types without dispatch; │
│                                           reviews created at submit)    │
└─────────────────────────────────────────────────────────────────────────┘
                                    │
┌─────────────────────────────────────────────────────────────────────────┐
│ DISPATCH PHASE (uses_dispatch only; BUDGET is the only one with a UI)   │
│                                                                         │
│   Admin assigns approval groups per line ──▶ item becomes SUBMITTED     │
└─────────────────────────────────────────────────────────────────────────┘
                                    │
┌─────────────────────────────────────────────────────────────────────────┐
│ APPROVER PHASE (item stays SUBMITTED; statuses below are LINE-level)    │
│                                                                         │
│   PENDING ──▶ APPROVED | REJECTED | NEEDS_INFO | NEEDS_ADJUSTMENT       │
│               kickbacks ──▶ requester responds ──▶ back to PENDING      │
└─────────────────────────────────────────────────────────────────────────┘
                                    │
┌─────────────────────────────────────────────────────────────────────────┐
│ FINALIZATION                                                            │
│                                                                         │
│   has_admin_final (BUDGET, SUPPLY): admin sets authoritative amounts,   │
│     then [Finalize] ──▶ FINALIZED (PENDING lines auto-approved)         │
│   otherwise (TECHOPS, AV): auto-finalize when the last line is decided  │
└─────────────────────────────────────────────────────────────────────────┘
```

## Work item transitions

New work items start as DRAFT. Every later change to `work_item.status` is
listed below, except the dev seeding routes at `app/routes/dev.py:465` and
`:522`, which are not reachable in production.

| State | Trigger | Next state | Who can do it |
|-------|---------|------------|---------------|
| DRAFT | Submit on a work type with `uses_dispatch` | AWAITING_DISPATCH | Portfolio editor (`lifecycle.py:64`) |
| DRAFT | Submit on a work type without `uses_dispatch`; reviews are created inline | SUBMITTED | Portfolio editor (`lifecycle.py:83`) |
| AWAITING_DISPATCH | Recall to draft | DRAFT | Portfolio editor or work-type admin (`lifecycle.py:113`) |
| AWAITING_DISPATCH | Dispatch after approval groups are assigned per line | SUBMITTED | Budget admin or super admin (`dispatch/dashboard.py:281`) |
| SUBMITTED | Finalize on a work type with `has_admin_final` | FINALIZED | Budget admin (`admin_final/helpers.py:538`) |
| SUBMITTED | Last approval-group review decided, `has_admin_final` false | FINALIZED | Whichever approver decides the last line (`lifecycle.py:254`) |
| SUBMITTED | Finalize a supply order, setting approved quantities per line | FINALIZED | SUPPLY work-type admin or super admin (`work/supply/admin.py:702`) |
| SUBMITTED | Close a supply order, reason required | FINALIZED, displayed Closed | SUPPLY work-type admin or super admin (`work/supply/order_lifecycle.py:99`) |
| FINALIZED | Reopen a finalized or closed supply order, reason required | SUBMITTED | SUPPLY work-type admin or super admin (`work/supply/order_lifecycle.py:231`) |
| SUBMITTED | Pull back a TechOps request before any line is decided and before the event's TechOps deadline | DRAFT | Portfolio editor who is not a TechOps admin (`lifecycle.py:184`) |
| SUBMITTED or FINALIZED | Send back a TechOps request, reason required | DRAFT | TECHOPS work-type admin or super admin (`lifecycle.py:184`) |
| FINALIZED | Unfinalize with a written reason | SUBMITTED | Budget admin (`admin_final/helpers.py:773`) |
| FINALIZED | A decided line is reopened, `has_admin_final` false | SUBMITTED | Whoever reopens the line (`approvals/helpers.py:890`) |
| SUBMITTED (supplementary) | Its PRIMARY is unfinalized | PAUSED | Budget admin, as a side effect (`admin_final/helpers.py:815`) |
| PAUSED (supplementary) | Its PRIMARY is re-finalized and the supplementary still routes | SUBMITTED | Budget admin, as a side effect (`admin_final/helpers.py:628`) |

Pull back and send back delete the request's reviews, so resubmitting starts
review over. `techops_return_options()` (`work/techops/send_back.py`) decides who
may do either.

Unfinalize also clears `board_released_at` and withdraws any unsent release
email, so a re-finalize notifies the department again with the new numbers
(`admin_final/helpers.py:777-786`).

## Statuses declared but never written

Three work item statuses exist in `app/models/constants.py` and are assigned
nowhere in `app/`.

| Constant | Declared at | Reality |
|----------|-------------|---------|
| `UNDER_REVIEW` | `constants.py:21` | Display-only. Compared against in reports and derived by `compute_line_status_summary()`. The database never holds it. |
| `UNAPPROVED` | `constants.py:23` | Read by nothing and written by nothing. Its trailing comment "reopened after finalize" describes intent that was never built; unfinalize sets SUBMITTED. |
| `NEEDS_INFO` at item level | `constants.py:29` | Never assigned to `work_item.status` by current code. Rows stamped by the removed action may still hold it, so the reads stay. Line-level NEEDS_INFO is a different column and is used. |

The item-level and line-level NEEDS_INFO distinction matters. No current code
path writes item-level NEEDS_INFO. A request-level "Request Information" action
once did. No template posted to its response route, so those work items could
never be checked out again, and the action was removed (`constants.py:24-28`).

The item-level reads were kept on purpose, for rows stamped before that removal:
`admin_final/helpers.py:937` and `:1058`, and `computations.py:302` and `:358`.
They are compatibility handling, not dead branches. Do not delete them.

## Derived display statuses

`compute_line_status_summary()` (`app/routes/work/helpers/computations.py`)
returns a display string that templates branch on. It is not the stored status.

| Display string | Condition | Label (`formatting.py:71-90`) | Constant exists? |
|----------------|-----------|-------------------------------|------------------|
| DRAFT | Stored status is DRAFT | Draft | Yes |
| AWAITING_DISPATCH | Stored status is AWAITING_DISPATCH | Pending Review | Yes |
| CLOSED | FINALIZED supply order with `SupplyOrderDetail.closed_at` set | Closed | No |
| PENDING_BOARD_APPROVAL | FINALIZED, `uses_board_release`, `board_released_at` is null | Pending FY Budget Approval | No |
| FINALIZED | FINALIZED and released, or a work type without board release; not a closed supply order | Finalized | Yes |
| NEEDS_RESPONSE | At least one NEEDS_INFO line and one NEEDS_ADJUSTMENT line | Response Needed | No |
| NEEDS_INFO | At least one NEEDS_INFO line | Info Requested | Line-level only |
| NEEDS_ADJUSTMENT | At least one NEEDS_ADJUSTMENT line | Changes Requested | Line-level only |
| UNDER_REVIEW | SUBMITTED with at least one PENDING line | Under Review | Yes, unwritten |
| SUBMITTED | SUBMITTED with no PENDING lines | Under Review | Yes |
| PAUSED | Fallback: any other stored status passes through unchanged (`computations.py:247-248`) | Paused | Yes |

`CLOSED`, `PENDING_BOARD_APPROVAL` and `NEEDS_RESPONSE` appear in no constants
file. Templates compare against them as bare string literals: `home.html:164`,
`:170` and `:180`, `components/_work_item_card.html:11`, `:16` and `:42`,
`budget/division_home.html:67`, `budget/department_home.html:54` and `:58`, and
`macros/status_pill.html:42` and `:44`. Rewriting those literals into a constant import
raises `ImportError` at best and silently drops the branch at worst, because the
name does not exist. Leave them as literals.

## Line statuses and review statuses

`WorkLine.status` and `WorkLineReview.status` are separate columns written by
different code paths. Do not assume they agree; finalization is the step that
forces them into line (`admin_final/helpers.py:497-532`).

| Status | Meaning | Next step |
|--------|---------|-----------|
| PENDING | Awaiting a reviewer decision | Approver reviews |
| NEEDS_INFO | Reviewer asked a question | Requester responds |
| NEEDS_ADJUSTMENT | Reviewer asked for a change | Requester adjusts the line |
| APPROVED | Approved at the current stage | Moves to the next stage |
| APPROVED_NEEDS_REVIEW | Recommended with comments. Terminal for the approval group, awaits an admin decision | Admin decides; finalize resolves it to APPROVED at the recommended amount |
| REJECTED | Denied. Finalize books it at zero | Requester may revise |

`NEEDS_ADJUSTMENT` is line level only.

On a work type without `has_admin_final`, a decided line can be reopened. The
note is required and posts as a public `[REOPENED]` comment.

| State | Trigger | Next state | Who can do it |
| --- | --- | --- | --- |
| APPROVED or REJECTED | Reopen with a note | PENDING | Routed group member, that work type's admin, or super admin (`can_reopen_line`, `approvals/helpers.py`) |
| NEEDS_INFO | Reopen | Refused | Nobody; the requester owes a response |

## Review stages

Lines carry `current_review_stage`, either APPROVAL_GROUP or ADMIN_FINAL.

Routing to an approval group uses the work type's strategy
(`app/routing/registry.py`). BUDGET routes by expense account, TECHOPS and
SUPPLY by category, CONTRACT would route by contract type, AV by the config's
default group. See [Work types](work-types.md) for the strategy per type.

Approval group actions, all at `app/routes/approvals/reviews.py`: approve
(`:307`), approve with comments (`:314`), reject (`:321`), request information
(`:328`), and request adjustment (`:335`). A kickback sets
`needs_requester_action` on the line; the requester's response returns it to
PENDING for re-review.

`can_decide_line` (`approvals/helpers.py`) is the one rule the decision
buttons and routes read. On a work type without `has_admin_final`, an admin of
that work type counts as a reviewer of every line, including lines routed to
groups they are not in (`is_reviewer_for_line`, same file).

Admin final review is where the authoritative amounts are set. An admin can
override an approval group recommendation, and finalize auto-approves any
remaining PENDING line at the requested amount.

## Board release

FINALIZED does not mean the department was told. A finished budget waits for the
board to approve the event topline. Release state is derived, not stored.

| Field | Meaning |
|-------|---------|
| `EventCycle.board_approved_at` (`app/models/org.py:55`) | The gate. Set once, on the first release run (`admin_final/helpers.py:1480`). |
| `WorkItem.board_released_at` (`app/models/workflow.py:315`) | Stamped per item at release (`admin_final/helpers.py:1485`), and at finalize when the board already approved (`:555`). |

Release queues the department email inside the same transaction as the stamp and
the audit row, so neither can exist without the other. Delivery is not recorded
on the work item; see [Email outbox](email-outbox.md). The release runs from
`/admin/final-review/board-release/` and refuses outright if the email template
is missing or inactive.

Board release is scoped to `WorkTypeConfig.uses_board_release`, which as of
August 2026 is BUDGET only. Without that scope every finalized TechOps and
Supply item would display as held forever.

## Checkout and locking

Checkout is a row-level lock on a work item that prevents two reviewers from
deciding the same lines at once. It is not an edit lock for requesters; drafts
are not checkoutable at all.

Rules from `app/routes/work/helpers/checkout.py`:

- Only a SUBMITTED item can be checked out (`:138`). No other status qualifies.
- A work type without review sessions has no checkout at all; as of November
  2026 that is TechOps and Supply. `uses_review_sessions()`
  (`review_state.py`) decides: it returns False for any work type without
  `has_admin_final`, and otherwise reads `WorkTypeConfig.uses_review_sessions`.
  `can_checkout()` refuses and decisions skip the lock (`decision_lock_satisfied`,
  `approvals/helpers.py`). Row locks on the request and the review take its
  place (`apply_review_decision`, `approvals/helpers.py`). A missing config
  keeps the lock.
- Eligible holders (`:144-152`): a SUPER_ADMIN, anyone with `approval_group_ids`,
  or the WORKTYPE_ADMIN for that item's work type. Work-type admins were added
  because admin-final decisions require the lock.
- `can_checkout()` returns `tuple[bool, str]`, not a bare bool. Callers
  that treat the return value as truthy always see True.
- Admin-final decisions refuse without the lock: "You must check out this item
  before making an admin decision" (`admin_final/reviews.py:174`).

### Timeouts

Defaults in minutes (`checkout.py:59-63`), overridable through the
`CHECKOUT_TIMEOUTS` config key (`:68`):

| Role | Timeout |
|------|---------|
| APPROVER | 30 |
| SUPER_ADMIN | 120 |
| Anything else | 30 |

### Expiry

An abandoned lock stops blocking on its own. `is_checked_out()` returns False
once `checked_out_expires_at` has passed (`checkout.py`), so `can_checkout()`
falls through and the next eligible reviewer's checkout overwrites the stale row
(`checkout.py:163-183`). Nobody needs to intervene. Review is never blocked
waiting for an admin to clear a lock.

The columns keep their old values until something overwrites or clears them, so a
row can name a holder whose lock no longer blocks anything. `get_checkout_info()`
reports that state as `is_expired` (`checkout.py`).

### Release before expiry

Two actions clear a lock ahead of its expiry. Neither fires as a side effect of a
review decision.

| Path | Who | Where |
|------|-----|-------|
| End the review session | The current holder, always allowed | `/checkin` route, `work_items/actions.py:215` |
| Force release | SUPER_ADMIN anywhere, or the WORKTYPE_ADMIN for that item's work type | `checkout.py:203-213` |

A TechOps admin cannot force-release a Budget item. Force release is work-type
scoped, not global.

`checkin_work_item()` has exactly one call site, `work_items/actions.py:246`,
inside the explicit `/checkin` route. Nothing releases a lock as a side effect of
a review decision, and a NEEDS_INFO request does not release it. Documentation
predating August 2026 claimed a NEEDS_INFO auto-release; that was wrong.

### Admin lock dashboard

`/admin/locks` (`app/routes/admin/locks.py:44`) lists active and expired locks for
a SUPER_ADMIN. It offers two manual actions: release one named lock
(`locks.py:87`), and clear every expired lock at once (`locks.py:111`).

Both are buttons a person clicks. `release_expired_checkouts()`
(`checkout.py`) has one caller, the `/release-expired` POST route at
`locks.py:113`. It appears in no CLI command, no `Procfile` entry, and no
`app.json` scheduler config. Nothing runs it on a timer. It nulls columns that
`is_checked_out()` already ignores, so it is housekeeping, not the mechanism that
frees a lock.

### Lock columns and audit trail

Three nullable columns on `work_item` hold the whole lock
(`app/models/workflow.py:296-298`):

| Column | Holds |
|--------|-------|
| `checked_out_by_user_id` | Who took the lock |
| `checked_out_at` | When they took it |
| `checked_out_expires_at` | The moment it stops blocking |

Both ends write an item-level audit event, `CHECKOUT` and `CHECKIN`
(`constants.py:341-342`). Checkout records the expiry it granted
(`work_items/actions.py:200`). Checkin records the previous holder and whether the
release was forced (`work_items/actions.py:250`).

### Checkout in the permissions dict

`build_work_item_perms()` exposes four lock fields on `WorkItemPerms`
(`checkout.py`). Templates and routes read these rather than calling
`can_checkout()` directly.

| Field | True when |
|-------|-----------|
| `can_checkout` | The user is a reviewer for this item, the item is SUBMITTED, and no unexpired lock exists |
| `can_checkin` | The user holds the lock, or is a work-type admin and a lock exists |
| `is_checked_out` | An unexpired lock exists |
| `is_checked_out_by_current_user` | That unexpired lock belongs to the current user |

`is_worktype_admin` returns True for a SUPER_ADMIN as well
(`work/helpers/context.py`), so `can_checkin` covers both admin cases.
See [Permissions](permissions.md) for the rest of the dict.

## Supply review, finalize and close

Supply reviews without a checkout lock: any member of a line's routed group
may decide it, and `WorkTypeConfig.uses_review_sessions` is False for SUPPLY.
A reviewer sets an approved quantity per line, a Supply admin finalizes the
order in one pass, and an admin may edit, remove, close or reopen it. A closed
order is not a new status. It is `FINALIZED` with `SupplyOrderDetail.closed_at`
set, and the derived display status `CLOSED` (label "Closed") is computed in
`compute_line_status_summary()`. Raw `work_item.status` reads `FINALIZED` for a
closed order, so any Supply code that cares must check `closed_at`
(`supply/line_state.py: is_order_closed`).

Order transitions as of November 2026:

| State | Trigger | Next state | Who can do it |
| --- | --- | --- | --- |
| DRAFT | Submit | SUBMITTED | Department editor |
| SUBMITTED | Finalize | FINALIZED | Supply admin |
| SUBMITTED | Close, reason required | FINALIZED, displayed Closed | Supply admin |
| FINALIZED | Reopen, reason required | SUBMITTED; line decisions stay as the prefill | Supply admin |
| Closed | Reopen, reason required | SUBMITTED; every live line returns to PENDING | Supply admin |

Line transitions:

| State | Trigger | Next state | Who can do it |
| --- | --- | --- | --- |
| PENDING | Approve with a quantity of 1 or more | APPROVED, `quantity_reviewed` set | Reviewer in the routed group |
| PENDING | Reject, note required | REJECTED, `quantity_reviewed` 0 | Reviewer in the routed group |
| PENDING | Request information or adjustment | NEEDS_INFO or NEEDS_ADJUSTMENT | Reviewer in the routed group |
| APPROVED or REJECTED, order SUBMITTED | Undo, no note needed; without one, the public `[REOPENED]` comment names who undid it | PENDING, `quantity_reviewed` cleared | Reviewer in the routed group, or a Supply admin |
| Any live line, order SUBMITTED | Remove, reason required | REJECTED, `quantity_approved` 0, shown "Removed by Supply admin" | Supply admin |
| Any live line | Finalize | APPROVED or REJECTED by the final quantity | Supply admin |

Admin line edits are allowed only on a SUBMITTED order that is not closed.
Where the edit happens decides whether the review group sees it:

| Edit | From the finalize screen | From the order page |
| --- | --- | --- |
| Add a line | Lands approved at the admin's quantity; no group review | Lands PENDING, routed by category to its group |
| Change requested quantity, reason required | The group's decision stays | The line and its group review reset to PENDING; `quantity_reviewed` and any kickback flag clear |
| Remove a line, reason required | Immediate | Immediate |

Decisions behind this behavior:

| Decision | Reason |
| --- | --- |
| A second decider on a decided line is refused. For reviewers and admins the message names who decided, what, and the quantity; anyone else reads "This line was already decided." | Without a lock, two reviewers can post at once. Row locks on the order and the review settle the race (`apply_review_decision`) |
| Removed lines stay on the order, struck through | A line that vanishes leaves the department unable to tell a problem from a decision. Removal sets `removed_at`; the status is `REJECTED` |
| Removal closes any open group review as REJECTED, including kickbacks | A kicked-back removed line would otherwise block finalize with no one able to answer it |
| A changed requested quantity keeps the department's value in `department_quantity` | Pages and email show "100 → 150" and "Changed by Supply admin". The order page adds the latest reason, who changed it and when, read from the line's FIELD_CHANGE audit row |
| Admin-added lines show "Added by Supply admin"; the department sees the optional note, who added it and when, on the order page | `requester_notes` holds only the department's words, so the note is stored as a public line comment |
| A line with NULL `quantity_reviewed` counts at the requested quantity in the finalize prefill and the demand report | Orders decided before the column existed could only be approved as requested. A NULL on a rejected line counts as 0 |
| The order page labels each live line "Approved {n} of {m}". Under review, n is the group's `quantity_reviewed`. Once finalized, n is `quantity_approved`, and 0 reads "Not approved". A closed order shows no label | The department reads the number that will be filled. Removed lines show their removal instead |
| Close sets every live line to REJECTED at 0 and emails the reason | The department placed the order in error; nothing will be filled |
| Reopen cancels this order's unsent finalized and closed emails | Otherwise the department is told "finalized" about an order back in review |
| Finalize needs a note only when it flips a group decision | Approving a rejected line or zeroing an approved one |
| A kicked-back line blocks finalize | The requester must answer first |

Finalize prefills each line in this order. A decided admin-final review wins:
its `quantity_approved`, or 0 when rejected, with its note. This keeps an
admin's cuts when a reopened order is finalized again. Otherwise the group's
decision applies: `quantity_reviewed` when approved, 0 when rejected. A line
still pending prefills its requested quantity. A quantity change on the
finalize screen moves a decided admin approval to the new quantity. Finalize
refuses a quantity above 100,000. A closed order's screen shows each line's
closed quantity, read-only.
"Finalize and open next" opens the oldest-submitted ready order in the same
event. Admins edit lines on the same screen. Typed finalize quantities are
cleared by a line edit, so the page asks for confirmation before submitting an
edit when a quantity or note box has been changed.

## Supplementary requests

After the primary budget finalizes, a requester can add supplementary requests in
the same portfolio. They share the portfolio's public ID sequence and follow the
same approval flow. A reason is optional and shows beside the date in list views.

Supplementary requests pause when their PRIMARY is unfinalized, and resume when
it finalizes again. Resuming requires every line to still have a budget detail, a
routed approval group, and an approval-group review (`admin_final/helpers.py:611-628`).

## Notifications

Notifications are queued to the email outbox inside the caller's transaction and
drained by a scheduled job. See [Email outbox](email-outbox.md) for delivery,
retries, and suppression.

| Trigger | Audience | Function (`app/services/notifications.py`) |
|---------|----------|--------------------------------------------|
| Request submitted | Work-type admins when `uses_dispatch` is set, otherwise the routed approval groups | `notify_work_item_submitted` |
| Request submitted | Department members, division members, and the TechOps primary contact | `notify_submission_confirmation` |
| Lines dispatched, or a line rerouted by an admin | Members of each routed approval group | `notify_work_item_dispatched` |
| Line marked NEEDS_INFO or NEEDS_ADJUSTMENT | Department members | `notify_needs_attention` |
| Requester responded to a kickback | The reviewer who asked | `notify_response_received` |
| Board release, or finalize after board approval | Department members | `notify_work_item_finalized` |
| Supply finalize, with a changes list when the order differs from the request | Department members | `notify_supply_finalized` |
| Supply close, with the reason | Department members | `notify_supply_closed` |

Each row is resolved against a `{work_type}_{kind}` template. A work type with
no row of its own sends nothing; since `em3315c9a74b` there is no shared
fallback to reach. `notify_submission_confirmation` logs a warning when it
refuses; the others block at enqueue and log per recipient.

One unreachable recipient does not cost the others their email. Each recipient
row is enqueued inside a savepoint (`notifications.py:287`).

## Key routes

Paths are written as registered. The portfolio landing route has no trailing
slash; the admin dashboards do.

| Route | Purpose |
|-------|---------|
| `/<event>/<dept>/budget` | Portfolio landing (`portfolio_landing`, `work/portfolio.py`) |
| `/<event>/<dept>/budget/primary/new` | Create a primary request (`primary_new`, `work_items/create.py`) |
| `/<event>/<dept>/budget/item/<public_id>/submit` | Submit for review (`work_item_submit`, `work_items/actions.py`) |
| `/<event>/<dept>/budget/item/<public_id>/checkout` | Acquire the lock (`work_item_checkout`, `work_items/actions.py`) |
| `/<event>/<dept>/budget/item/<public_id>/checkin` | Release the lock (`work_item_checkin`, `work_items/actions.py`) |
| `/approvals/` | Approver dashboard (`dashboard_home`, `approvals/dashboard.py`) |
| `/approvals/<group_code>` | Approval group queue (`dashboard_group`, `approvals/dashboard.py`) |
| `/dispatch/item/<id>/dispatch` | Assign groups and dispatch (`dispatch_to_queue`, `dispatch/dashboard.py`) |
| `/admin/final-review/` | Admin final review dashboard (`dashboard`, `admin_final/dashboard.py`) |
| `/admin/final-review/finalize/<id>` | Finalize a request (`finalize`, `admin_final/dashboard.py`) |
| `/admin/final-review/board-release/` | GET shows the held budgets (`board_release_form`); POST records board approval and releases them (`board_release`). Both in `admin_final/dashboard.py` |

## Code locations

| Concern | File |
|---------|------|
| Submit, recall, auto-finalize | `app/routes/work/helpers/lifecycle.py` |
| Checkout and locking | `app/routes/work/helpers/checkout.py` |
| Approval group decisions | `app/routes/approvals/reviews.py` |
| Admin final, finalize, board release | `app/routes/admin_final/helpers.py` |
| Derived status computation | `app/routes/work/helpers/computations.py` |
| Status labels | `app/routes/work/helpers/formatting.py` |
| Notification enqueue | `app/services/notifications.py` |
| Supply finalize, queue, event filter | `app/routes/work/supply/admin.py` |
| Supply line edits | `app/routes/work/supply/admin_lines.py` |
| Supply close and reopen | `app/routes/work/supply/order_lifecycle.py` |
| Supply reviewer quantity, Undo, removed-line refusal | `app/routes/approvals/helpers.py` |
