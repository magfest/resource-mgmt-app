"""
Models package for MAGFest RMS.

All models and constants are re-exported here for backwards compatibility.
Existing imports like `from app.models import User, WorkItem` continue to work.

Module organization:
- constants.py: Status codes, role codes, visibility modes, etc.
- org.py: EventCycle, Division, Department, User, Memberships
- workflow.py: WorkType, ApprovalGroup, WorkItem, WorkLine, Reviews, Comments, Audit
- budget.py: SpendType, ExpenseAccount, BudgetLineDetail
- contract.py: ContractType, ContractLineDetail
- supply.py: SupplyCategory, SupplyItem, SupplyOrderLineDetail
- techops.py: TechOpsServiceType, TechOpsLineDetail, TechOpsRequestDetail
- telemetry.py: ActivityEvent, NotificationLog, SecurityAuditLog, ConfigAuditEvent
- email_outbox.py: EmailOutbox, EmailSuppression, EmailMessageBody
- inventory.py: FestOps inventory containers, units, stock, movements
"""

# Re-export all constants
from .constants import (
    # Comment visibility
    COMMENT_VISIBILITY_PUBLIC,
    COMMENT_VISIBILITY_ADMIN,
    # Work item statuses
    WORK_ITEM_STATUS_DRAFT,
    WORK_ITEM_STATUS_AWAITING_DISPATCH,
    WORK_ITEM_STATUS_SUBMITTED,
    WORK_ITEM_STATUS_UNDER_REVIEW,
    WORK_ITEM_STATUS_FINALIZED,
    WORK_ITEM_STATUS_UNAPPROVED,
    WORK_ITEM_STATUS_NEEDS_INFO,
    WORK_ITEM_STATUS_PAUSED,
    # Work line statuses
    WORK_LINE_STATUS_PENDING,
    WORK_LINE_STATUS_NEEDS_INFO,
    WORK_LINE_STATUS_NEEDS_ADJUSTMENT,
    WORK_LINE_STATUS_APPROVED,
    WORK_LINE_STATUS_APPROVED_NEEDS_REVIEW,
    WORK_LINE_STATUS_REJECTED,
    # Review stages
    REVIEW_STAGE_APPROVAL_GROUP,
    REVIEW_STAGE_ADMIN_FINAL,
    # Review decision statuses
    REVIEW_STATUS_PENDING,
    REVIEW_STATUS_NEEDS_INFO,
    REVIEW_STATUS_NEEDS_ADJUSTMENT,
    REVIEW_STATUS_APPROVED,
    REVIEW_STATUS_APPROVED_NEEDS_REVIEW,
    REVIEW_STATUS_REJECTED,
    # Role codes
    ROLE_SUPER_ADMIN,
    ROLE_WORKTYPE_ADMIN,
    ROLE_WORKTYPE_VIEWER,
    ROLE_APPROVER,
    ROLE_SPACE_ADMIN,
    ROLE_INVENTORY_ADMIN,
    ROLE_INVENTORY_OPERATOR,
    # Spend type modes
    SPEND_TYPE_MODE_SINGLE_LOCKED,
    SPEND_TYPE_MODE_ALLOW_LIST,
    # Visibility modes
    VISIBILITY_MODE_ALL,
    VISIBILITY_MODE_RESTRICTED,
    # UI groups
    UI_GROUP_KNOWN_COSTS,
    UI_GROUP_HOTEL_SERVICES,
    UI_GROUP_BADGES,
    # Prompt modes
    PROMPT_MODE_NONE,
    PROMPT_MODE_SUGGEST,
    PROMPT_MODE_REQUIRE_EXPLICIT_NA,
    # Request kinds
    REQUEST_KIND_PRIMARY,
    REQUEST_KIND_SUPPLEMENTARY,
    # Notification statuses
    NOTIF_STATUS_QUEUED,
    NOTIF_STATUS_SENT,
    NOTIF_STATUS_FAILED,
    NOTIF_STATUS_SUPPRESSED,
    NOTIF_STATUS_CANCELLED,
    NOTIF_STATUS_RENDER_BLOCKED,
    # Outbox statuses
    OUTBOX_STATUS_QUEUED,
    OUTBOX_STATUS_SENDING,
    OUTBOX_STATUS_RENDER_BLOCKED,
    OUTBOX_STATUS_SENT,
    OUTBOX_STATUS_FAILED,
    OUTBOX_STATUS_CANCELLED,
    OUTBOX_STATUS_SUPPRESSED,
    OUTBOX_TERMINAL_STATUSES,
    OUTBOX_CLAIMABLE_STATUSES,
    # Config audit actions
    CONFIG_AUDIT_CREATE,
    CONFIG_AUDIT_UPDATE,
    CONFIG_AUDIT_ARCHIVE,
    CONFIG_AUDIT_RESTORE,
    # Line audit event types
    AUDIT_EVENT_STATUS_CHANGE,
    AUDIT_EVENT_REVIEW_DECISION,
    AUDIT_EVENT_REQUESTER_RESPONSE,
    AUDIT_EVENT_ADMIN_FINAL,
    AUDIT_EVENT_AMOUNT_OVERRIDE,
    AUDIT_EVENT_LINE_CREATED,
    AUDIT_EVENT_FIELD_CHANGE,
    AUDIT_EVENT_LINE_DELETED,
    AUDIT_EVENT_LINE_REMOVED,
    AUDIT_EVENT_ORDER_CLOSED,
    AUDIT_EVENT_ORDER_REOPENED,
    # Work item audit event types
    AUDIT_EVENT_FINALIZE,
    AUDIT_EVENT_UNFINALIZE,
    AUDIT_EVENT_BOARD_RELEASE,
    AUDIT_EVENT_SUBMIT,
    AUDIT_EVENT_RECALL_TO_DRAFT,
    AUDIT_EVENT_DISPATCH,
    AUDIT_EVENT_NEEDS_INFO_REQUESTED,
    AUDIT_EVENT_NEEDS_INFO_RESPONDED,
    AUDIT_EVENT_CHECKOUT,
    AUDIT_EVENT_CHECKIN,
    AUDIT_EVENT_VIEW,
    AUDIT_EVENT_EXTENSION_GRANTED,
    AUDIT_EVENT_EXTENSION_REVOKED,
    # Review actions
    REVIEW_ACTION_APPROVE,
    REVIEW_ACTION_APPROVE_NEEDS_REVIEW,
    REVIEW_ACTION_REJECT,
    REVIEW_ACTION_NEEDS_INFO,
    REVIEW_ACTION_NEEDS_ADJUSTMENT,
    REVIEW_ACTION_RESET,
    REVIEW_ACTION_RESPOND,
    REVIEW_ACTION_REOPEN,
    # Routing strategies
    ROUTING_STRATEGY_EXPENSE_ACCOUNT,
    ROUTING_STRATEGY_CONTRACT_TYPE,
    ROUTING_STRATEGY_CATEGORY,
    ROUTING_STRATEGY_DIRECT,
)

# Re-export organization models
from .org import (
    EventCycle,
    Division,
    Department,
    User,
    DivisionMembership,
    DivisionMembershipWorkTypeAccess,
    DepartmentMembership,
    DepartmentMembershipWorkTypeAccess,
    EventCycleDivision,
    EventCycleDepartment,
)

# Re-export workflow models
from .workflow import (
    ApprovalGroup,
    WorkType,
    WorkTypeConfig,
    WorkPortfolio,
    UserRole,
    WorkItem,
    WorkLine,
    WorkLineAuditEvent,
    WorkItemAuditEvent,
    WorkLineComment,
    WorkItemComment,
    WorkLineReview,
)

# Re-export budget models
from .budget import (
    SpendType,
    FrequencyOption,
    ConfidenceLevel,
    PriorityLevel,
    ExpenseAccount,
    ExpenseAccountSpendType,
    ExpenseAccountDepartment,
    ExpenseAccountEventOverride,
    BudgetLineDetail,
)

# Re-export contract models
from .contract import (
    ContractType,
    ContractLineDetail,
)

# Re-export supply models
from .supply import (
    SupplyCategory,
    SupplyItem,
    SupplyOrderLineDetail,
    SupplyOrderDetail,
    SupplyOrderSpace,
)

# Re-export techops models
from .techops import (
    TechOpsServiceType,
    TechOpsLineDetail,
    TechOpsRequestDetail,
    TechOpsRequestSpace,
)

# Re-export space models
from .spaces import (
    Venue, Space, SpaceEventOverride, SpaceAssignment, compose_aliased_name,
    compose_combined_name,
)
from .constants import (
    SPACE_KIND_ROOM,
    SPACE_KIND_SLICE,
    SPACE_KIND_FREEFORM,
    SPACE_KINDS,
)

# Re-export inventory models
from .inventory import (
    InvContainerKind, InvContainer, InvUnit, InvUnitIdentifier, InvUnitNote, InvStock,
    InvCredential, InvDevice, InvEnrollCode, InvShift, InvCount, InvCountLine, InvMovement,
    InvCheckItem, InvCheck, InvCheckAnswer, InvPrepStatus, InvFlag, InvStationItem,
    InvScanRequest, InvLabelSequence, InvLabelPrefix, InvLabelCode, InvLabelAlias,
    InvPrinter, InvPrintRoute, InvPrintJob, InvItemTotal,
    InvGearKind, InvField, InvFieldChoice, InvUnitValue, InvModelDefault, InvTagLink,
    InvAllocation, InvAllocationEvent, InvPick, InvPickTote, InvPickEntry, InvPickEvent,
    InvRentalOrder, InvRentalLine, InvLrOrder, InvLrBox,
)

# Re-export telemetry models
from .telemetry import (
    ActivityEvent,
    NotificationLog,
    ConfigAuditEvent,
    SecurityAuditLog,
    EmailTemplate,
    EmailTemplateEventOverride,
    SiteContent,
)

# Re-export email outbox models
from .email_outbox import (
    EmailOutbox,
    EmailSuppression,
    EmailMessageBody,
)

# Define __all__ for explicit exports
__all__ = [
    # Constants - Comment visibility
    "COMMENT_VISIBILITY_PUBLIC",
    "COMMENT_VISIBILITY_ADMIN",
    # Constants - Work item statuses
    "WORK_ITEM_STATUS_DRAFT",
    "WORK_ITEM_STATUS_AWAITING_DISPATCH",
    "WORK_ITEM_STATUS_SUBMITTED",
    "WORK_ITEM_STATUS_UNDER_REVIEW",
    "WORK_ITEM_STATUS_FINALIZED",
    "WORK_ITEM_STATUS_UNAPPROVED",
    "WORK_ITEM_STATUS_NEEDS_INFO",
    "WORK_ITEM_STATUS_PAUSED",
    # Constants - Work line statuses
    "WORK_LINE_STATUS_PENDING",
    "WORK_LINE_STATUS_NEEDS_INFO",
    "WORK_LINE_STATUS_NEEDS_ADJUSTMENT",
    "WORK_LINE_STATUS_APPROVED",
    "WORK_LINE_STATUS_APPROVED_NEEDS_REVIEW",
    "WORK_LINE_STATUS_REJECTED",
    # Constants - Review stages
    "REVIEW_STAGE_APPROVAL_GROUP",
    "REVIEW_STAGE_ADMIN_FINAL",
    # Constants - Review decision statuses
    "REVIEW_STATUS_PENDING",
    "REVIEW_STATUS_NEEDS_INFO",
    "REVIEW_STATUS_NEEDS_ADJUSTMENT",
    "REVIEW_STATUS_APPROVED",
    "REVIEW_STATUS_APPROVED_NEEDS_REVIEW",
    "REVIEW_STATUS_REJECTED",
    # Constants - Role codes
    "ROLE_SUPER_ADMIN",
    "ROLE_WORKTYPE_ADMIN",
    "ROLE_WORKTYPE_VIEWER",
    "ROLE_APPROVER",
    "ROLE_SPACE_ADMIN",
    "ROLE_INVENTORY_ADMIN",
    "ROLE_INVENTORY_OPERATOR",
    # Constants - Spend type modes
    "SPEND_TYPE_MODE_SINGLE_LOCKED",
    "SPEND_TYPE_MODE_ALLOW_LIST",
    # Constants - Visibility modes
    "VISIBILITY_MODE_ALL",
    "VISIBILITY_MODE_RESTRICTED",
    # Constants - UI groups
    "UI_GROUP_KNOWN_COSTS",
    "UI_GROUP_HOTEL_SERVICES",
    "UI_GROUP_BADGES",
    # Constants - Prompt modes
    "PROMPT_MODE_NONE",
    "PROMPT_MODE_SUGGEST",
    "PROMPT_MODE_REQUIRE_EXPLICIT_NA",
    # Constants - Request kinds
    "REQUEST_KIND_PRIMARY",
    "REQUEST_KIND_SUPPLEMENTARY",
    # Constants - Notification statuses
    "NOTIF_STATUS_QUEUED",
    "NOTIF_STATUS_SENT",
    "NOTIF_STATUS_FAILED",
    "NOTIF_STATUS_SUPPRESSED",
    "NOTIF_STATUS_CANCELLED",
    "NOTIF_STATUS_RENDER_BLOCKED",
    # Constants - Outbox statuses
    "OUTBOX_STATUS_QUEUED",
    "OUTBOX_STATUS_SENDING",
    "OUTBOX_STATUS_RENDER_BLOCKED",
    "OUTBOX_STATUS_SENT",
    "OUTBOX_STATUS_FAILED",
    "OUTBOX_STATUS_CANCELLED",
    "OUTBOX_STATUS_SUPPRESSED",
    "OUTBOX_TERMINAL_STATUSES",
    "OUTBOX_CLAIMABLE_STATUSES",
    # Constants - Config audit actions
    "CONFIG_AUDIT_CREATE",
    "CONFIG_AUDIT_UPDATE",
    "CONFIG_AUDIT_ARCHIVE",
    "CONFIG_AUDIT_RESTORE",
    # Constants - Line audit event types
    "AUDIT_EVENT_STATUS_CHANGE",
    "AUDIT_EVENT_REVIEW_DECISION",
    "AUDIT_EVENT_REQUESTER_RESPONSE",
    "AUDIT_EVENT_ADMIN_FINAL",
    "AUDIT_EVENT_AMOUNT_OVERRIDE",
    "AUDIT_EVENT_LINE_CREATED",
    "AUDIT_EVENT_FIELD_CHANGE",
    "AUDIT_EVENT_LINE_DELETED",
    "AUDIT_EVENT_LINE_REMOVED",
    "AUDIT_EVENT_ORDER_CLOSED",
    "AUDIT_EVENT_ORDER_REOPENED",
    # Constants - Work item audit event types
    "AUDIT_EVENT_FINALIZE",
    "AUDIT_EVENT_UNFINALIZE",
    "AUDIT_EVENT_BOARD_RELEASE",
    "AUDIT_EVENT_SUBMIT",
    "AUDIT_EVENT_RECALL_TO_DRAFT",
    "AUDIT_EVENT_DISPATCH",
    "AUDIT_EVENT_NEEDS_INFO_REQUESTED",
    "AUDIT_EVENT_NEEDS_INFO_RESPONDED",
    "AUDIT_EVENT_CHECKOUT",
    "AUDIT_EVENT_CHECKIN",
    "AUDIT_EVENT_VIEW",
    "AUDIT_EVENT_EXTENSION_GRANTED",
    "AUDIT_EVENT_EXTENSION_REVOKED",
    # Constants - Review actions
    "REVIEW_ACTION_APPROVE",
    "REVIEW_ACTION_APPROVE_NEEDS_REVIEW",
    "REVIEW_ACTION_REJECT",
    "REVIEW_ACTION_NEEDS_INFO",
    "REVIEW_ACTION_NEEDS_ADJUSTMENT",
    "REVIEW_ACTION_RESET",
    "REVIEW_ACTION_RESPOND",
    "REVIEW_ACTION_REOPEN",
    # Constants - Routing strategies
    "ROUTING_STRATEGY_EXPENSE_ACCOUNT",
    "ROUTING_STRATEGY_CONTRACT_TYPE",
    "ROUTING_STRATEGY_CATEGORY",
    "ROUTING_STRATEGY_DIRECT",
    # Organization models
    "EventCycle",
    "Division",
    "Department",
    "User",
    "DivisionMembership",
    "DivisionMembershipWorkTypeAccess",
    "DepartmentMembership",
    "DepartmentMembershipWorkTypeAccess",
    "EventCycleDivision",
    "EventCycleDepartment",
    # Workflow models
    "ApprovalGroup",
    "WorkType",
    "WorkTypeConfig",
    "WorkPortfolio",
    "UserRole",
    "WorkItem",
    "WorkLine",
    "WorkLineAuditEvent",
    "WorkItemAuditEvent",
    "WorkLineComment",
    "WorkItemComment",
    "WorkLineReview",
    # Budget models
    "SpendType",
    "FrequencyOption",
    "ConfidenceLevel",
    "PriorityLevel",
    "ExpenseAccount",
    "ExpenseAccountSpendType",
    "ExpenseAccountDepartment",
    "ExpenseAccountEventOverride",
    "BudgetLineDetail",
    # Contract models
    "ContractType",
    "ContractLineDetail",
    # Supply models
    "SupplyCategory",
    "SupplyItem",
    "SupplyOrderLineDetail",
    "SupplyOrderDetail",
    "SupplyOrderSpace",
    # TechOps models
    "TechOpsServiceType",
    "TechOpsLineDetail",
    "TechOpsRequestDetail",
    "TechOpsRequestSpace",
    # Space models
    "Venue",
    "Space",
    "SpaceEventOverride",
    "SpaceAssignment",
    "compose_aliased_name",
    "compose_combined_name",
    "SPACE_KIND_ROOM",
    "SPACE_KIND_SLICE",
    "SPACE_KIND_FREEFORM",
    "SPACE_KINDS",
    # Inventory models
    "InvContainerKind",
    "InvContainer",
    "InvCredential",
    "InvUnit",
    "InvUnitIdentifier",
    "InvUnitNote",
    "InvRentalOrder",
    "InvRentalLine",
    "InvLrOrder",
    "InvLrBox",
    "InvStock",
    "InvDevice",
    "InvEnrollCode",
    "InvShift",
    "InvCount",
    "InvCountLine",
    "InvMovement",
    "InvCheckItem",
    "InvCheck",
    "InvCheckAnswer",
    "InvPrepStatus",
    "InvFlag",
    "InvStationItem",
    "InvScanRequest",
    "InvLabelSequence",
    "InvLabelPrefix",
    "InvLabelCode",
    "InvLabelAlias",
    "InvPrinter",
    "InvPrintRoute",
    "InvPrintJob",
    "InvItemTotal",
    "InvGearKind",
    "InvField",
    "InvFieldChoice",
    "InvUnitValue",
    "InvModelDefault",
    "InvTagLink",
    # Telemetry models
    "ActivityEvent",
    "NotificationLog",
    "ConfigAuditEvent",
    "SecurityAuditLog",
    "EmailTemplate",
    "EmailTemplateEventOverride",
    "SiteContent",
    # Email outbox models
    "EmailOutbox",
    "EmailSuppression",
    "EmailMessageBody",
]
