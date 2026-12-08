"""Project permission evaluation (Jira Cloud company-managed permission schemes).

Off unless ``JIRA_ENFORCE_PROJECT_PERMISSIONS=true`` (which requires
``AUTH_MODE=strict``). When it is on, the authenticated request installs an
:class:`AccessContext` in a context variable; services consult it so that
reads fail closed without every call site remembering to filter:

* ``issue_service.get_issue`` returns ``None`` (so callers answer 404) for an
  issue the user cannot browse;
* searches and counts add a ``project_id IN (...)`` clause to the SQL;
* project lookups and lists hide unbrowsable projects;
* mutations call :func:`require` with the permission they need.

Without a context, enforcement off and legacy auth modes allow everything,
as before; with enforcement *on* a missing context denies (fail closed), so
a route that forgets its auth dependency can never widen access. Global
administrators are granted every
project permission (an emulator simplification; Jira Cloud would need a
scheme grant). ``GET /mypermissions`` uses the same evaluator.

Supported holder types: ``user`` (parameter/value = accountId). Other holder
types are rejected when a grant is created and never grant anything.
"""

from __future__ import annotations

import contextvars
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from jira_emulator.config import get_settings
from jira_emulator.models.permission_scheme import PermissionGrant, PermissionScheme, ProjectPermissionScheme
from jira_emulator.models.project import Project
from jira_emulator.models.user import User

BROWSE_PROJECTS = "BROWSE_PROJECTS"
CREATE_ISSUES = "CREATE_ISSUES"
EDIT_ISSUES = "EDIT_ISSUES"
DELETE_ISSUES = "DELETE_ISSUES"
TRANSITION_ISSUES = "TRANSITION_ISSUES"
ASSIGN_ISSUES = "ASSIGN_ISSUES"
LINK_ISSUES = "LINK_ISSUES"
ADD_COMMENTS = "ADD_COMMENTS"
CREATE_ATTACHMENTS = "CREATE_ATTACHMENTS"
DELETE_ALL_ATTACHMENTS = "DELETE_ALL_ATTACHMENTS"
DELETE_OWN_ATTACHMENTS = "DELETE_OWN_ATTACHMENTS"
MANAGE_WATCHERS = "MANAGE_WATCHERS"
ADMINISTER_PROJECTS = "ADMINISTER_PROJECTS"

# Jira Cloud's built-in project permissions: key -> (name, description).
PROJECT_PERMISSIONS: dict[str, tuple[str, str]] = {
    "ADMINISTER_PROJECTS": ("Administer Projects", "Ability to administer a project in Jira."),
    "EDIT_WORKFLOW": ("Edit Workflows", "Ability to edit a workflow."),
    "EDIT_ISSUE_LAYOUT": ("Edit Issue Layout", "Ability to edit an issue layout."),
    "BROWSE_PROJECTS": ("Browse Projects", "Ability to browse projects and the issues within them."),
    "MANAGE_SPRINTS_PERMISSION": ("Manage sprints", "Ability to manage sprints."),
    "SERVICEDESK_AGENT": ("Service Desk Agent", "Ability to act as a service desk agent."),
    "VIEW_DEV_TOOLS": ("View Development Tools", "Ability to view development tools."),
    "VIEW_READONLY_WORKFLOW": ("View Read-Only Workflow", "Ability to view a read-only workflow."),
    "ASSIGNABLE_USER": ("Assignable User", "Users with this permission may be assigned to issues."),
    "ASSIGN_ISSUES": ("Assign Issues", "Ability to assign issues to other people."),
    "CLOSE_ISSUES": ("Close Issues", "Ability to close issues."),
    "CREATE_ISSUES": ("Create Issues", "Ability to create issues."),
    "DELETE_ISSUES": ("Delete Issues", "Ability to delete issues."),
    "EDIT_ISSUES": ("Edit Issues", "Ability to edit issues."),
    "LINK_ISSUES": ("Link Issues", "Ability to link issues together and create linked issues."),
    "MODIFY_REPORTER": ("Modify Reporter", "Ability to modify the reporter when creating or editing an issue."),
    "MOVE_ISSUES": ("Move Issues", "Ability to move issues between projects or between workflows."),
    "RESOLVE_ISSUES": ("Resolve Issues", "Ability to resolve and reopen issues."),
    "SCHEDULE_ISSUES": ("Schedule Issues", "Ability to view or edit an issue's due date."),
    "SET_ISSUE_SECURITY": ("Set Issue Security", "Ability to set the level of security on an issue."),
    "TRANSITION_ISSUES": ("Transition Issues", "Ability to transition issues."),
    "MANAGE_WATCHERS": ("Manage Watchers", "Ability to manage the watchers of an issue."),
    "VIEW_VOTERS_AND_WATCHERS": ("View Voters and Watchers", "Ability to view the voters and watchers of an issue."),
    "ADD_COMMENTS": ("Add Comments", "Ability to comment on issues."),
    "DELETE_ALL_COMMENTS": ("Delete All Comments", "Ability to delete all comments made on issues."),
    "DELETE_OWN_COMMENTS": ("Delete Own Comments", "Ability to delete own comments made on issues."),
    "EDIT_ALL_COMMENTS": ("Edit All Comments", "Ability to edit all comments made on issues."),
    "EDIT_OWN_COMMENTS": ("Edit Own Comments", "Ability to edit own comments made on issues."),
    "CREATE_ATTACHMENTS": ("Create Attachments", "Users with this permission may create attachments."),
    "DELETE_ALL_ATTACHMENTS": ("Delete All Attachments", "Users with this permission may delete all attachments."),
    "DELETE_OWN_ATTACHMENTS": ("Delete Own Attachments", "Users with this permission may delete own attachments."),
    "DELETE_ALL_WORKLOGS": ("Delete All Worklogs", "Ability to delete all worklogs made on issues."),
    "DELETE_OWN_WORKLOGS": ("Delete Own Worklogs", "Ability to delete own worklogs made on issues."),
    "EDIT_ALL_WORKLOGS": ("Edit All Worklogs", "Ability to edit all worklogs made on issues."),
    "EDIT_OWN_WORKLOGS": ("Edit Own Worklogs", "Ability to edit own worklogs made on issues."),
    "WORK_ON_ISSUES": ("Work On Issues", "Ability to log work done against an issue."),
}

# Global permissions are listed by GET /permissions but can never be granted
# through a project permission scheme.
GLOBAL_PERMISSIONS: dict[str, tuple[str, str]] = {
    "ADMINISTER": ("Administer Jira", "Create and administer projects, issue types, fields, workflows and schemes."),
    "SYSTEM_ADMIN": ("Jira System Administrators", "Ability to perform all administration functions."),
    "USER_PICKER": ("Browse Users and Groups", "Ability to select a user or group from a popup window."),
    "CREATE_SHARED_OBJECTS": ("Create Shared Objects", "Ability to share dashboards and filters."),
    "BULK_CHANGE": ("Make bulk changes", "Ability to modify a collection of issues at once."),
}

SUPPORTED_HOLDER_TYPES = {"user"}
DEFAULT_SCHEME_NAME = "Default Permission Scheme"


class PermissionDenied(Exception):
    """403 in Jira's error format."""

    def __init__(self, message: str = "You do not have permission to perform this operation."):
        super().__init__(message)
        self.message = message


@dataclass
class AccessContext:
    user_id: int
    unrestricted: bool
    _by_project: dict[int, frozenset[str]] = field(default_factory=dict)
    _browsable: frozenset[int] | None = None

    async def permissions(self, db: AsyncSession, project_id: int) -> frozenset[str]:
        if self.unrestricted:
            return frozenset(PROJECT_PERMISSIONS)
        if project_id not in self._by_project:
            self._by_project[project_id] = await _granted(db, self.user_id, project_id)
        return self._by_project[project_id]

    async def has(self, db: AsyncSession, project_id: int, permission: str) -> bool:
        return permission in await self.permissions(db, project_id)

    async def browsable_project_ids(self, db: AsyncSession) -> frozenset[int] | None:
        """``None`` means unrestricted."""
        if self.unrestricted:
            return None
        if self._browsable is None:
            self._browsable = await _projects_with(db, self.user_id, BROWSE_PROJECTS)
        return self._browsable


_context: contextvars.ContextVar[AccessContext | None] = contextvars.ContextVar("jira_access_context", default=None)


def enforcement_enabled() -> bool:
    return bool(get_settings().JIRA_ENFORCE_PROJECT_PERMISSIONS)


async def install_context(db: AsyncSession, user: User) -> AccessContext | None:
    """Called after authentication. Strict mode always installs a context
    (``unrestricted`` marks the global admin role); enforcement off simply
    means the context is not consulted for project access."""
    if get_settings().AUTH_MODE != "strict":
        _context.set(None)
        return None
    from jira_emulator.services.auth_service import is_admin

    ctx = AccessContext(user_id=user.id, unrestricted=await is_admin(db, user))
    _context.set(ctx)
    return ctx


def clear_context() -> None:
    """Reset the context explicitly (anonymous routes), never inheriting one."""
    _context.set(None)


def current_context() -> AccessContext | None:
    return _context.get()


async def visible_project_ids(db: AsyncSession) -> frozenset[int] | None:
    """Project ids the current user may browse, or ``None`` when unrestricted.

    Enforcement off keeps the legacy behaviour (everything visible). With
    enforcement on and no context installed the answer is *nothing*: the
    evaluator fails closed, so a route that forgets its auth dependency can
    never widen access."""
    if not enforcement_enabled():
        return None
    ctx = _context.get()
    if ctx is None:
        return frozenset()
    return await ctx.browsable_project_ids(db)


async def user_has(db: AsyncSession, user_id: int | None, project_id: int | None, permission: str) -> bool:
    """Evaluate another user's permission (no request context), e.g. a webhook owner.

    Always true when enforcement is off. Without a project, only
    administrators qualify.
    """
    if not enforcement_enabled():
        return True
    if user_id is None:
        return False
    user = await db.get(User, user_id)
    if user is None or not user.active:
        return False
    from jira_emulator.services.auth_service import is_admin

    if await is_admin(db, user):
        return True
    if project_id is None:
        return False
    return permission in await _granted(db, user_id, project_id)


async def can(db: AsyncSession, project_id: int, permission: str) -> bool:
    if not enforcement_enabled():
        return True
    ctx = _context.get()
    if ctx is None:
        # Fail closed: enforcement is on but no context was installed.
        return False
    return await ctx.has(db, project_id, permission)


async def can_browse(db: AsyncSession, project_id: int) -> bool:
    return await can(db, project_id, BROWSE_PROJECTS)


async def require(db: AsyncSession, project_id: int, permission: str, message: str | None = None) -> None:
    if not await can(db, project_id, permission):
        raise PermissionDenied(message or _default_message(permission))


def _default_message(permission: str) -> str:
    return {
        CREATE_ISSUES: "You do not have permission to create issues in this project.",
        EDIT_ISSUES: "You do not have permission to edit issues in this project.",
        DELETE_ISSUES: "You do not have permission to delete issues in this project.",
        TRANSITION_ISSUES: "You do not have permission to transition this issue.",
        ASSIGN_ISSUES: "You do not have permission to assign issues in this project.",
        LINK_ISSUES: "You do not have permission to link issues in this project.",
        ADD_COMMENTS: "You do not have permission to comment on this issue.",
        CREATE_ATTACHMENTS: "You do not have permission to create attachments for this issue.",
        ADMINISTER_PROJECTS: "You do not have permission to administer this project.",
    }.get(permission, "You do not have permission to perform this operation.")


# ---------------------------------------------------------------------------
# Scheme resolution
# ---------------------------------------------------------------------------


async def default_scheme(db: AsyncSession) -> PermissionScheme:
    scheme = (
        await db.execute(select(PermissionScheme).where(PermissionScheme.is_default.is_(True)))
    ).scalar_one_or_none()
    if scheme is None:
        scheme = PermissionScheme(
            name=DEFAULT_SCHEME_NAME,
            description="Used by projects without an assigned scheme. It starts with no grants: "
            "only administrators can use those projects until grants are added.",
            is_default=True,
        )
        db.add(scheme)
        await db.flush()
    return scheme


async def scheme_for_project(db: AsyncSession, project_id: int) -> PermissionScheme:
    scheme = (
        await db.execute(
            select(PermissionScheme)
            .join(ProjectPermissionScheme, ProjectPermissionScheme.scheme_id == PermissionScheme.id)
            .where(ProjectPermissionScheme.project_id == project_id)
        )
    ).scalar_one_or_none()
    return scheme or await default_scheme(db)


async def _default_scheme_id(db: AsyncSession) -> int | None:
    return (
        await db.execute(select(PermissionScheme.id).where(PermissionScheme.is_default.is_(True)))
    ).scalar_one_or_none()


def _user_grant(user_id: int):
    return (PermissionGrant.holder_type == "user") & (PermissionGrant.holder_parameter == str(user_id))


async def _granted(db: AsyncSession, user_id: int, project_id: int) -> frozenset[str]:
    scheme_id = (
        await db.execute(
            select(ProjectPermissionScheme.scheme_id).where(ProjectPermissionScheme.project_id == project_id)
        )
    ).scalar_one_or_none()
    if scheme_id is None:
        scheme_id = await _default_scheme_id(db)
        if scheme_id is None:
            return frozenset()
    rows = await db.execute(
        select(PermissionGrant.permission).where(PermissionGrant.scheme_id == scheme_id, _user_grant(user_id))
    )
    return frozenset(rows.scalars().all())


async def _projects_with(db: AsyncSession, user_id: int, permission: str) -> frozenset[int]:
    """All project ids where the user holds ``permission``, in two queries."""
    granting = set(
        (
            await db.execute(
                select(PermissionGrant.scheme_id).where(PermissionGrant.permission == permission, _user_grant(user_id))
            )
        )
        .scalars()
        .all()
    )
    if not granting:
        return frozenset()
    rows = (
        await db.execute(
            select(Project.id, ProjectPermissionScheme.scheme_id).outerjoin(
                ProjectPermissionScheme, ProjectPermissionScheme.project_id == Project.id
            )
        )
    ).all()
    default_id = await _default_scheme_id(db)
    return frozenset(pid for pid, sid in rows if (sid if sid is not None else default_id) in granting)


async def projects_with_all(db: AsyncSession, user: User, permissions: list[str]) -> list[Project]:
    """Projects where the user holds every listed permission (POST /permissions/project)."""
    projects = (await db.execute(select(Project).order_by(Project.key))).scalars().all()
    if not enforcement_enabled():
        return list(projects)
    ctx = _context.get()
    if ctx is None:
        return []
    result = []
    for project in projects:
        held = await ctx.permissions(db, project.id)
        # Never reveal a project the user cannot browse.
        if BROWSE_PROJECTS in held and all(p in held for p in permissions):
            result.append(project)
    return result


# ---------------------------------------------------------------------------
# Scheme administration (shared by the REST API and the admin web UI).
# Callers must already have checked for the global admin role.
# ---------------------------------------------------------------------------


async def validate_grant(db: AsyncSession, permission: object, holder_type: object, account_id: object) -> User:
    """Validate one grant; returns the holder user. Raises ValueError with a Jira-style message."""
    if not isinstance(permission, str) or not permission:
        raise ValueError("The permission is required.")
    if permission in GLOBAL_PERMISSIONS:
        raise ValueError(f"Global permission {permission} cannot be granted in a permission scheme.")
    if permission not in PROJECT_PERMISSIONS:
        raise ValueError(f"Permission {permission} does not exist.")
    if not isinstance(holder_type, str) or not holder_type:
        raise ValueError("The holder type is required.")
    if holder_type not in SUPPORTED_HOLDER_TYPES:
        raise ValueError(
            f"Holder type '{holder_type}' is not supported by the Jira emulator. Supported holder types: "
            + ", ".join(sorted(SUPPORTED_HOLDER_TYPES))
            + "."
        )
    if not isinstance(account_id, str) or not account_id.isdigit():
        raise ValueError("A user holder needs the user's accountId as parameter or value.")
    user = await db.get(User, int(account_id))
    if user is None:
        raise ValueError(f"The user with accountId {account_id} does not exist.")
    return user


async def add_grant(
    db: AsyncSession, scheme: PermissionScheme, permission: str, holder_type: str, account_id: str
) -> PermissionGrant:
    user = await validate_grant(db, permission, holder_type, account_id)
    canonical_id = str(user.id)
    if any(
        g.permission == permission and g.holder_type == holder_type and g.holder_parameter == canonical_id
        for g in scheme.grants
    ):
        raise ValueError("The same permission grant is present.")
    grant = PermissionGrant(permission=permission, holder_type=holder_type, holder_parameter=canonical_id)
    scheme.grants.append(grant)
    await db.flush()
    return grant


async def create_scheme(db: AsyncSession, name: object, description: object = None) -> PermissionScheme:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("The name of the permission scheme is required.")
    if (await db.execute(select(PermissionScheme.id).where(PermissionScheme.name == name.strip()))).first():
        raise ValueError(f"A permission scheme with the name '{name.strip()}' already exists.")
    scheme = PermissionScheme(
        name=name.strip(), description=(description or None) if isinstance(description, str) else None, grants=[]
    )
    db.add(scheme)
    await db.flush()
    return scheme


async def rename_scheme(db: AsyncSession, scheme: PermissionScheme, name: object, description: object) -> None:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("The name of the permission scheme is required.")
    clash = (
        await db.execute(
            select(PermissionScheme.id).where(PermissionScheme.name == name.strip(), PermissionScheme.id != scheme.id)
        )
    ).first()
    if clash:
        raise ValueError(f"A permission scheme with the name '{name.strip()}' already exists.")
    scheme.name = name.strip()
    scheme.description = (description or None) if isinstance(description, str) else None
    await db.flush()


async def delete_scheme(db: AsyncSession, scheme: PermissionScheme) -> None:
    """Projects using it fall back to the default scheme (association rows cascade)."""
    if scheme.is_default:
        raise ValueError("The default permission scheme cannot be deleted.")
    await db.delete(scheme)
    await db.flush()


async def assign_scheme(db: AsyncSession, project: Project, scheme: PermissionScheme) -> None:
    row = await db.get(ProjectPermissionScheme, project.id)
    if scheme.is_default:
        if row is not None:
            await db.delete(row)
    elif row is None:
        db.add(ProjectPermissionScheme(project_id=project.id, scheme_id=scheme.id))
    else:
        row.scheme_id = scheme.id
    await db.flush()
