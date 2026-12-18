from enum import Enum

from app.models.core import Membership


class Permission(str, Enum):
    """Canonical workspace-scoped permissions matching PRD §5 Role Matrix."""

    WORKSPACE_MANAGE_SETTINGS = "workspace:manage_settings"
    WORKSPACE_MANAGE_MEMBERSHIPS = "workspace:manage_memberships"
    WORKSPACE_READ = "workspace:read"
    BILLING_WRITE_DRAFT = "billing:write_draft"
    BILLING_ISSUE_VOID = "billing:issue_void"
    BILLING_REFUND = "billing:refund"
    RECONCILIATION_WRITE = "reconciliation:write"
    PERIOD_CLOSE = "period:close"
    PERIOD_REOPEN = "period:reopen"
    REPORTS_EXPORT = "reports:export"
    SNAPSHOT_READ = "reports:snapshot_read"
    PORTAL_MANAGE = "portal:manage"


_ROLE_PERMISSIONS: dict[str, set[Permission]] = {
    "owner": {p for p in Permission},
    "accountant": {
        Permission.WORKSPACE_READ,
        Permission.BILLING_WRITE_DRAFT,
        Permission.BILLING_ISSUE_VOID,
        Permission.BILLING_REFUND,
        Permission.RECONCILIATION_WRITE,
        Permission.PERIOD_CLOSE,
        Permission.REPORTS_EXPORT,
        Permission.SNAPSHOT_READ,
        Permission.PORTAL_MANAGE,
    },
    "staff": {
        Permission.WORKSPACE_READ,
        Permission.BILLING_WRITE_DRAFT,
    },
    "auditor": {
        Permission.WORKSPACE_READ,
        Permission.SNAPSHOT_READ,
    },
}


def has_permission(membership: Membership, permission: Permission) -> bool:
    """Evaluate role and explicit grant flags for an active workspace membership."""
    if membership.status != "active":
        return False
    if permission in _ROLE_PERMISSIONS.get(membership.role, set()):
        return True
    if membership.role == "staff":
        if permission == Permission.BILLING_ISSUE_VOID and membership.can_issue_invoice:
            return True
        if permission == Permission.BILLING_REFUND and membership.can_refund:
            return True
    if membership.role == "auditor":
        if permission == Permission.REPORTS_EXPORT and membership.can_export:
            return True
    return False
