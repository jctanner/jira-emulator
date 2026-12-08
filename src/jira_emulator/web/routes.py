"""Web UI routes for the Jira Emulator."""

import json
import logging
import math
import os
import re
from datetime import datetime
from html import escape
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from jira_emulator import __version__
from jira_emulator.adf import adf_to_markdown, is_adf
from jira_emulator.config import get_settings
from jira_emulator.database import get_db
from jira_emulator.http_utils import disposition_filename
from jira_emulator.models.api_token import ApiToken
from jira_emulator.models.attachment import Attachment
from jira_emulator.models.comment import Comment
from jira_emulator.models.issue import Issue
from jira_emulator.models.issue_history import IssueHistory
from jira_emulator.models.issue_type import IssueType
from jira_emulator.models.priority import Priority
from jira_emulator.models.project import Project
from jira_emulator.models.status import Status
from jira_emulator.models.user import User
from jira_emulator.models.webhook import Webhook
from jira_emulator.services import (
    auth_service,
    history_service,
    issue_service,
    permission_service,
    project_service,
    search_service,
    user_service,
    webhook_service,
)
from jira_emulator.services.project_admin_service import create_project, delete_project
from jira_emulator.services.snapshot_service import (
    create_snapshot,
    delete_snapshot,
    is_snapshot_enabled,
    list_snapshots,
    restore_snapshot,
)
from jira_emulator.web.auth import safe_next, web_access, web_actor

logger = logging.getLogger(__name__)

templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "templates"))

router = APIRouter(dependencies=[Depends(web_access)])


async def _admin_template_context(request: Request, db: AsyncSession, **extra):
    """Build shared context for the admin page."""
    snapshots_enabled = is_snapshot_enabled()
    project_stmt = (
        select(
            Project.id,
            Project.key,
            Project.name,
            Project.description,
            Project.lead,
            Project.project_type_key,
            func.count(Issue.id).label("issue_count"),
        )
        .outerjoin(Issue, Issue.project_id == Project.id)
        .group_by(Project.id)
        .order_by(Project.key)
    )
    project_rows = (await db.execute(project_stmt)).all()

    active_token_count = (
        select(func.count(ApiToken.id))
        .where(ApiToken.user_id == User.id, ApiToken.active.is_(True))
        .correlate(User)
        .scalar_subquery()
    )
    user_stmt = select(
        User.username,
        User.display_name,
        User.email,
        User.active,
        User.password_hash,
        User.created_at,
        active_token_count.label("active_token_count"),
    ).order_by(func.lower(User.username), User.username)
    user_rows = (await db.execute(user_stmt)).all()
    webhook_rows = (
        (await db.execute(select(Webhook).where(Webhook.kind == "admin").order_by(Webhook.id))).scalars().all()
    )

    context = {
        "version": __version__,
        "snapshots_enabled": snapshots_enabled,
        "snapshots": list_snapshots() if snapshots_enabled else [],
        "projects": [
            {
                "id": row.id,
                "key": row.key,
                "name": row.name,
                "description": row.description,
                "lead": row.lead,
                "project_type_key": row.project_type_key,
                "issue_count": row.issue_count,
            }
            for row in project_rows
        ],
        "users": [
            {
                "username": row.username,
                "display_name": row.display_name,
                "email": row.email,
                "active": row.active,
                "has_password": row.password_hash is not None,
                "active_token_count": row.active_token_count,
                "created_at": row.created_at.strftime("%Y-%m-%d %H:%M UTC"),
            }
            for row in user_rows
        ],
        "project_message": request.query_params.get("project_message"),
        "project_error": request.query_params.get("project_error"),
        "user_message": request.query_params.get("user_message"),
        "user_error": request.query_params.get("user_error"),
        "webhook_message": request.query_params.get("webhook_message"),
        "webhook_error": request.query_params.get("webhook_error"),
        "webhooks": [
            {
                "id": row.id,
                "project_id": row.project_id,
                "name": row.name,
                "url": row.url,
                "events": json.loads(row.events),
                "enabled": row.enabled,
                "signed": row.secret is not None,
                "verify_ssl": row.verify_ssl,
            }
            for row in webhook_rows
        ],
    }
    context.update(extra)
    return context


# ---------------------------------------------------------------------------
# GET / — Home page
# ---------------------------------------------------------------------------
@router.get("/", response_class=HTMLResponse)
async def home(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    """Dashboard showing project list and summary statistics."""

    # Only browsable projects and their issues are counted (all of them unless enforced).
    visible = await permission_service.visible_project_ids(db)
    issue_count_stmt = select(func.count(Issue.id))
    project_count_stmt = select(func.count(Project.id))
    stmt = (
        select(Project.key, Project.name, func.count(Issue.id).label("issue_count"))
        .outerjoin(Issue, Issue.project_id == Project.id)
        .group_by(Project.id)
        .order_by(Project.key)
    )
    if visible is not None:
        ids = sorted(visible)
        issue_count_stmt = issue_count_stmt.where(Issue.project_id.in_(ids))
        project_count_stmt = project_count_stmt.where(Project.id.in_(ids))
        stmt = stmt.where(Project.id.in_(ids))

    # Total counts
    total_issues = (await db.execute(issue_count_stmt)).scalar_one()
    total_projects = (await db.execute(project_count_stmt)).scalar_one()
    total_users = (await db.execute(select(func.count(User.id)))).scalar_one()

    # Projects with per-project issue counts
    rows = (await db.execute(stmt)).all()
    projects = [{"key": r.key, "name": r.name, "issue_count": r.issue_count} for r in rows]

    return templates.TemplateResponse(
        request=request,
        name="home.html",
        context={
            "projects": projects,
            "total_issues": total_issues,
            "total_projects": total_projects,
            "total_users": total_users,
            "version": __version__,
        },
    )


# ---------------------------------------------------------------------------
# GET /project/{key} — Project detail
# ---------------------------------------------------------------------------
@router.get("/project/{key}", response_class=HTMLResponse)
async def project_detail(request: Request, key: str, db: AsyncSession = Depends(get_db, scope="function")):
    """Show a single project with status and type breakdowns."""

    result = await db.execute(select(Project).where(Project.key == key))
    project = result.scalar_one_or_none()
    if project is None or not await permission_service.can_browse(db, project.id):
        return HTMLResponse("<h1>Project not found</h1>", status_code=404)

    # Issue counts by status
    status_stmt = (
        select(Status.name, func.count(Issue.id).label("count"))
        .join(Issue, Issue.status_id == Status.id)
        .where(Issue.project_id == project.id)
        .group_by(Status.name)
        .order_by(Status.name)
    )
    status_rows = (await db.execute(status_stmt)).all()
    status_counts = [{"name": r.name, "count": r.count} for r in status_rows]

    # Issue counts by type
    type_stmt = (
        select(IssueType.name, func.count(Issue.id).label("count"))
        .join(Issue, Issue.issue_type_id == IssueType.id)
        .where(Issue.project_id == project.id)
        .group_by(IssueType.name)
        .order_by(IssueType.name)
    )
    type_rows = (await db.execute(type_stmt)).all()
    type_counts = [{"name": r.name, "count": r.count} for r in type_rows]

    total_issues = sum(sc["count"] for sc in status_counts)

    return templates.TemplateResponse(
        request=request,
        name="project.html",
        context={
            "project": project,
            "status_counts": status_counts,
            "type_counts": type_counts,
            "total_issues": total_issues,
            "version": __version__,
        },
    )


# ---------------------------------------------------------------------------
# GET /issues — Issue list with filtering
# ---------------------------------------------------------------------------
@router.get("/issues", response_class=HTMLResponse)
async def issue_list(
    request: Request,
    jql: str | None = None,
    project: str | None = None,
    status: str | None = None,
    q: str | None = None,
    page: int = 1,
    sort: str = "created",
    order: str = "DESC",
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Paginated, filterable issue list."""

    page_size = 25
    if page < 1:
        page = 1

    jql_error = None

    if jql:
        # Use raw JQL directly
        search_jql = jql
    else:
        # Build JQL from quick-filter parameters
        jql_parts: list[str] = []
        if project:
            jql_parts.append(f'project = "{project}"')
        if status:
            jql_parts.append(f'status = "{status}"')
        if q:
            jql_parts.append(f'summary ~ "{q}"')

        search_jql = " AND ".join(jql_parts) if jql_parts else "ORDER BY created DESC"

        if jql_parts:
            search_jql += f" ORDER BY {sort} {order}"

    start_at = (page - 1) * page_size

    try:
        search_result = await search_service.search_issues(
            db=db,
            jql=search_jql,
            start_at=start_at,
            max_results=page_size,
            current_user=None,
            base_url=str(request.base_url).rstrip("/"),
        )
        issues = search_result["issues"]
        total = search_result["total"]
    except (ValueError, Exception) as exc:
        logger.warning("JQL search failed: %s", exc)
        jql_error = str(exc)
        issues = []
        total = 0

    total_pages = max(1, math.ceil(total / page_size))

    # Dropdown data (only needed when not using raw JQL)
    all_projects = await project_service.list_projects(db)
    all_statuses = (await db.execute(select(Status).order_by(Status.name))).scalars().all()

    filters = {
        "jql": jql or "",
        "project": project or "",
        "status": status or "",
        "q": q or "",
        "sort": sort,
        "order": order,
    }

    return templates.TemplateResponse(
        request=request,
        name="issues.html",
        context={
            "issues": issues,
            "total": total,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
            "projects": all_projects,
            "statuses": all_statuses,
            "filters": filters,
            "jql_error": jql_error,
            "version": __version__,
        },
    )


# ---------------------------------------------------------------------------
# GET /issue/{key} — Issue detail
# ---------------------------------------------------------------------------
@router.get("/issue/{key}", response_class=HTMLResponse)
async def issue_detail(request: Request, key: str, db: AsyncSession = Depends(get_db, scope="function")):
    """Full issue detail view."""

    issue = await issue_service.get_issue(db, key)
    if issue is None:
        return HTMLResponse("<h1>Issue not found</h1>", status_code=404)

    base_url = str(request.base_url).rstrip("/")
    formatted = await issue_service.format_issue_response(issue, base_url, db)

    # Convert ADF-stored descriptions and comment bodies to markdown for
    # the web UI so that marked.js can render bold, links, headings, etc.
    raw_desc = issue.description
    if raw_desc and is_adf(raw_desc):
        formatted["fields"]["description"] = adf_to_markdown(raw_desc)

    for c in formatted["fields"].get("comment", {}).get("comments", []):
        body = c.get("body")
        if isinstance(body, str) and is_adf(body):
            c["body"] = adf_to_markdown(body)

    # Load metadata for the edit modal
    all_projects = await project_service.list_projects(db)
    all_types = (await db.execute(select(IssueType).order_by(IssueType.name))).scalars().all()
    all_priorities = (await db.execute(select(Priority).order_by(Priority.id))).scalars().all()
    all_statuses = (await db.execute(select(Status).order_by(Status.name))).scalars().all()
    all_users = (
        (await db.execute(select(User).where(User.active.is_(True)).order_by(User.display_name))).scalars().all()
    )

    import json as _json

    properties = [
        {"key": p.key, "value": _json.loads(p.value)}
        for p in (issue.properties if hasattr(issue, "properties") else [])
    ]

    return templates.TemplateResponse(
        request=request,
        name="issue_detail.html",
        context={
            "issue": formatted,
            "properties": properties,
            "projects": all_projects,
            "issue_types": all_types,
            "priorities": all_priorities,
            "statuses": all_statuses,
            "users": all_users,
            "version": __version__,
        },
    )


# ---------------------------------------------------------------------------
# GET /browse/{key} and GET /projects/{key} — Jira's own URLs
#
# Jira serves an issue at /browse/KEY-123 and a project at /browse/KEY or
# /projects/KEY, and every link Jira writes (the API's browse URLs, other
# tools' issue links, Org Pulse's "open in Jira") uses those. The emulator's
# pages are the same content at /issue/{key} and /project/{key}; these routes
# serve them at the addresses the links carry.
# ---------------------------------------------------------------------------
_ISSUE_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*-\d+$")


@router.get("/browse/{key}", response_class=HTMLResponse)
async def browse(request: Request, key: str, db: AsyncSession = Depends(get_db, scope="function")):
    """An issue for KEY-123, a project for KEY, as on Jira."""
    if _ISSUE_KEY_RE.match(key):
        return await issue_detail(request, key, db)
    return await project_detail(request, key, db)


@router.get("/projects/{key}", response_class=HTMLResponse)
async def project_detail_jira_url(request: Request, key: str, db: AsyncSession = Depends(get_db, scope="function")):
    """Jira Cloud's project URL."""
    return await project_detail(request, key, db)


# ---------------------------------------------------------------------------
# GET /admin/import — Import form
# ---------------------------------------------------------------------------
@router.get("/admin/import", response_class=HTMLResponse)
async def admin_import_form(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    """Render the JSON import upload form."""
    return templates.TemplateResponse(
        request=request,
        name="admin_import.html",
        context=await _admin_template_context(request, db),
    )


@router.post("/admin/users")
async def admin_user_create(
    db: AsyncSession = Depends(get_db, scope="function"),
    username: str = Form(...),
    display_name: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
):
    """Create a user from the admin UI."""
    try:
        user = await user_service.create_managed_user(db, username, display_name, email, password)
    except ValueError as exc:
        query = urlencode({"user_error": str(exc)})
    else:
        query = urlencode({"user_message": f"User {user.username} created."})
    return RedirectResponse(url=f"/admin/import?{query}", status_code=303)


@router.get("/admin/users/{username}", response_class=HTMLResponse)
async def admin_user_detail(request: Request, username: str, db: AsyncSession = Depends(get_db, scope="function")):
    """Render identity, credential metadata, and lifecycle controls for one user."""
    user = await user_service.get_user_by_username(db, username)
    if user is None:
        return HTMLResponse("<h1>User not found</h1>", status_code=404)

    tokens = (
        (
            await db.execute(
                select(ApiToken).where(ApiToken.user_id == user.id).order_by(ApiToken.created_at.desc(), ApiToken.id)
            )
        )
        .scalars()
        .all()
    )

    def format_datetime(value: datetime | None) -> str:
        return value.strftime("%Y-%m-%d %H:%M UTC") if value else "—"

    return templates.TemplateResponse(
        request=request,
        name="admin_user_detail.html",
        context={
            "version": __version__,
            "user": user,
            "tokens": [
                {
                    "id": token.id,
                    "name": token.name,
                    "prefix": token.token_prefix or "—",
                    "active": token.active,
                    "created_at": format_datetime(token.created_at),
                    "expires_at": format_datetime(token.expires_at),
                    "last_used_at": format_datetime(token.last_used_at),
                }
                for token in tokens
            ],
            "message": request.query_params.get("message"),
            "error": request.query_params.get("error"),
            "is_default_user": user.username == get_settings().DEFAULT_USER,
            "is_admin": await auth_service.is_admin(db, user),
        },
    )


def _user_detail_redirect(username: str, *, message: str | None = None, error: str | None = None):
    query = urlencode({key: value for key, value in {"message": message, "error": error}.items() if value})
    suffix = f"?{query}" if query else ""
    return RedirectResponse(url=f"/admin/users/{username}{suffix}", status_code=303)


@router.post("/admin/users/{username}/profile")
async def admin_user_update_profile(
    username: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    display_name: str = Form(...),
    email: str = Form(...),
):
    """Update a user's display name and email."""
    user = await user_service.get_user_by_username(db, username)
    if user is None:
        return _user_detail_redirect(username, error="User not found.")
    try:
        await user_service.update_managed_user(db, user, display_name, email)
    except ValueError as exc:
        return _user_detail_redirect(username, error=str(exc))
    return _user_detail_redirect(username, message="Profile updated.")


@router.post("/admin/users/{username}/status")
async def admin_user_update_status(
    username: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    active: bool = Form(...),
):
    """Activate or deactivate a user."""
    user = await user_service.get_user_by_username(db, username)
    if user is None:
        return _user_detail_redirect(username, error="User not found.")
    if not active and user.username == get_settings().DEFAULT_USER:
        return _user_detail_redirect(username, error="The configured default user cannot be deactivated.")
    if not active and user.active and await _is_last_admin(db, user):
        return _user_detail_redirect(username, error="The last active administrator cannot be deactivated.")
    await user_service.set_user_active(db, user, active)
    state = "activated" if active else "deactivated; active tokens were revoked"
    return _user_detail_redirect(username, message=f"User {state}.")


@router.post("/admin/users/{username}/password")
async def admin_user_reset_password(
    username: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    password: str = Form(...),
):
    """Set a new password without exposing the previous credential."""
    user = await user_service.get_user_by_username(db, username)
    if user is None:
        return _user_detail_redirect(username, error="User not found.")
    try:
        await user_service.reset_password(db, user, password)
    except ValueError as exc:
        return _user_detail_redirect(username, error=str(exc))
    from jira_emulator.auth.sessions import delete_user_sessions

    delete_user_sessions(user.id)
    return _user_detail_redirect(username, message="Password reset; the user's sessions were signed out.")


async def _is_last_admin(db: AsyncSession, user: User) -> bool:
    from jira_emulator.services.bootstrap_service import count_admins

    return await auth_service.is_admin(db, user) and await count_admins(db) <= 1


@router.post("/admin/users/{username}/role")
async def admin_user_set_role(
    username: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    admin: bool = Form(...),
):
    """Grant or remove the global administrator role."""
    from jira_emulator.models.role import ADMIN_ROLE
    from jira_emulator.services.bootstrap_service import grant_role, revoke_role

    user = await user_service.get_user_by_username(db, username)
    if user is None:
        return _user_detail_redirect(username, error="User not found.")
    if admin:
        if not user.active:
            return _user_detail_redirect(username, error="Activate the user before granting administrator.")
        await grant_role(db, user, ADMIN_ROLE)
        await db.commit()
        return _user_detail_redirect(username, message="Administrator role granted.")
    if await _is_last_admin(db, user):
        return _user_detail_redirect(username, error="The last active administrator cannot be removed.")
    await revoke_role(db, user, ADMIN_ROLE)
    await db.commit()
    return _user_detail_redirect(username, message="Administrator role removed.")


@router.post("/admin/users/{username}/tokens/{token_id}/revoke")
async def admin_user_revoke_token(username: str, token_id: int, db: AsyncSession = Depends(get_db, scope="function")):
    """Revoke one token owned by the selected user."""
    user = await user_service.get_user_by_username(db, username)
    if user is None:
        return _user_detail_redirect(username, error="User not found.")
    token = await user_service.revoke_user_token(db, user, token_id)
    if token is None:
        return _user_detail_redirect(username, error="Token not found.")
    return _user_detail_redirect(username, message=f"Token {token.name} revoked.")


# ---------------------------------------------------------------------------
# POST /admin/backup — Create a database snapshot
# ---------------------------------------------------------------------------
@router.post("/admin/backup")
async def admin_backup(request: Request, label: str = Form("")):
    """Create a database snapshot and redirect back to admin."""
    create_snapshot(label if label else None)
    return RedirectResponse(url="/admin/import", status_code=303)


# ---------------------------------------------------------------------------
# POST /admin/restore/{name} — Restore a database snapshot
# ---------------------------------------------------------------------------
@router.post("/admin/restore/{name}")
async def admin_restore(name: str, request: Request):
    """Restore a snapshot and redirect back to admin."""
    try:
        restore_snapshot(name)
    except ValueError as exc:
        return HTMLResponse(f"<h1>Error</h1><p>{escape(str(exc))}</p>", status_code=404)
    from jira_emulator.database import get_engine

    await get_engine().dispose()
    from jira_emulator.services.bootstrap_service import reinitialize_identity

    await reinitialize_identity(get_settings())
    return RedirectResponse(url="/admin/import", status_code=303)


# ---------------------------------------------------------------------------
# POST /admin/snapshot/{name}/delete — Delete a snapshot
# ---------------------------------------------------------------------------
@router.post("/admin/snapshot/{name}/delete")
async def admin_snapshot_delete(name: str, request: Request):
    """Delete a snapshot and redirect back to admin."""
    try:
        delete_snapshot(name)
    except ValueError:
        pass
    return RedirectResponse(url="/admin/import", status_code=303)


# ---------------------------------------------------------------------------
# POST /admin/reset — Reset database
# ---------------------------------------------------------------------------
@router.post("/admin/reset")
async def admin_reset(request: Request):
    """Reset the database to seed data only and redirect to home."""
    from jira_emulator.database import Base, get_engine, get_session_factory
    from jira_emulator.services.seed_service import load_seed_data

    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)

    factory = get_session_factory()
    async with factory() as session:
        await load_seed_data(session)
    from jira_emulator.services.bootstrap_service import reinitialize_identity

    await reinitialize_identity(get_settings())

    return RedirectResponse(url="/", status_code=303)


@router.post("/admin/projects")
async def admin_project_create(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    key: str = Form(...),
    name: str = Form(...),
    description: str = Form(""),
    lead: str = Form(""),
    project_type_key: str = Form("software"),
):
    """Create a project from the admin UI."""
    try:
        project = await create_project(
            db,
            key=key,
            name=name,
            description=description,
            lead=lead,
            project_type_key=project_type_key,
        )
    except ValueError as exc:
        query = urlencode({"project_error": str(exc)})
    else:
        query = urlencode({"project_message": f"Project {project.key} created."})
    return RedirectResponse(url=f"/admin/import?{query}", status_code=303)


@router.post("/admin/projects/{project_key}/delete")
async def admin_project_delete(
    request: Request,
    project_key: str,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Delete a project from the admin UI."""
    result = await delete_project(db, project_key)
    if result is None:
        query = urlencode({"project_error": f"Project {project_key} not found."})
    else:
        detail = f" Deleted {result.issues_deleted} issue{'s' if result.issues_deleted != 1 else ''}."
        query = urlencode({"project_message": f"Project {result.project.key} deleted.{detail}"})
    return RedirectResponse(url=f"/admin/import?{query}", status_code=303)


@router.post("/admin/webhooks")
async def admin_webhook_create(
    db: AsyncSession = Depends(get_db, scope="function"),
    project_id: int = Form(...),
    name: str = Form(...),
    url: str = Form(...),
    secret: str = Form(""),
    allow_insecure_ssl: bool = Form(False),
    enabled: bool = Form(False),
    events: list[str] = Form(...),
):
    project = await db.get(Project, project_id)
    if project is None:
        query = urlencode({"webhook_error": "Project not found."})
    else:
        try:
            await webhook_service.create_admin(
                db,
                {
                    "name": name,
                    "url": url,
                    "events": events,
                    "secret": secret,
                    "enabled": enabled,
                    "allowInsecureSsl": allow_insecure_ssl,
                    "filters": {"issue-related-events-section": f'project = "{project.key}"'},
                },
                project_id=project.id,
            )
            query = urlencode({"webhook_message": f"Webhook for {project.key} created."})
        except ValueError as exc:
            query = urlencode({"webhook_error": str(exc)})
    return RedirectResponse(url=f"/admin/import?{query}", status_code=303)


@router.post("/admin/webhooks/{webhook_id}/delete")
async def admin_webhook_delete(webhook_id: int, db: AsyncSession = Depends(get_db, scope="function")):
    row = await db.get(Webhook, webhook_id)
    if row is None or row.kind != "admin":
        query = urlencode({"webhook_error": "Webhook not found."})
    else:
        await db.delete(row)
        query = urlencode({"webhook_message": "Webhook deleted."})
    return RedirectResponse(url=f"/admin/import?{query}", status_code=303)


@router.post("/admin/import", response_class=HTMLResponse)
async def admin_import_upload(
    request: Request,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Accept a JSON or archive file upload and import issues."""
    import tempfile

    from jira_emulator.services.import_service import (
        _unwrap_export_envelope,
        import_archive,
        import_issues,
    )

    try:
        filename = file.filename or ""

        # Check if this is an archive file
        is_archive = (
            filename.endswith(".tar.gz")
            or filename.endswith(".tgz")
            or filename.endswith(".tar")
            or filename.endswith(".zip")
        )

        if is_archive:
            # Save uploaded archive to a temporary file and process it
            # Determine the suffix (handle multi-part extensions like .tar.gz)
            if filename.endswith(".tar.gz"):
                suffix = ".tar.gz"
            else:
                suffix = os.path.splitext(filename)[1]

            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as temp_file:
                content = await file.read()
                temp_file.write(content)
                temp_path = temp_file.name

            try:
                result = await import_archive(db, temp_path)
            finally:
                # Clean up temporary file
                if os.path.exists(temp_path):
                    os.remove(temp_path)
        else:
            # Process as JSON file
            content = await file.read()
            data = json.loads(content)

            export_data = _unwrap_export_envelope(data)
            if not export_data.issues and not isinstance(data, (list, dict)):
                raise ValueError(f"Expected a JSON array or object, got {type(data).__name__}")

            result = await import_issues(db, export_data)

        return templates.TemplateResponse(
            request=request,
            name="admin_import.html",
            context=await _admin_template_context(
                request,
                db,
                result={
                    "imported": result.imported,
                    "updated": result.updated,
                    "errors": result.errors,
                    "projects_created": result.projects_created,
                    "users_created": result.users_created,
                },
            ),
        )
    except json.JSONDecodeError as exc:
        return templates.TemplateResponse(
            request=request,
            name="admin_import.html",
            context=await _admin_template_context(
                request,
                db,
                result={
                    "imported": 0,
                    "updated": 0,
                    "errors": [f"Invalid JSON: {exc}"],
                    "projects_created": [],
                    "users_created": [],
                },
            ),
        )
    except Exception as exc:
        logger.exception("Import failed")
        return templates.TemplateResponse(
            request=request,
            name="admin_import.html",
            context=await _admin_template_context(
                request,
                db,
                result={
                    "imported": 0,
                    "updated": 0,
                    "errors": [str(exc)],
                    "projects_created": [],
                    "users_created": [],
                },
            ),
        )


# ---------------------------------------------------------------------------
# GET /api/web/create-metadata — JSON for the create-issue modal
# ---------------------------------------------------------------------------
@router.get("/api/web/create-metadata")
async def create_metadata(db: AsyncSession = Depends(get_db, scope="function")):
    """Return projects, issue types, priorities, and users for the create form."""
    projects = [
        p
        for p in await project_service.list_projects(db)
        if await permission_service.can(db, p.id, permission_service.CREATE_ISSUES)
    ]
    issue_types = (await db.execute(select(IssueType).order_by(IssueType.name))).scalars().all()
    priorities = (await db.execute(select(Priority).order_by(Priority.id))).scalars().all()
    users = (await db.execute(select(User).where(User.active.is_(True)).order_by(User.display_name))).scalars().all()
    return JSONResponse(
        {
            "projects": [{"key": p.key, "name": p.name} for p in projects],
            "issueTypes": [{"name": t.name} for t in issue_types],
            "priorities": [{"name": p.name} for p in priorities],
            "users": [{"name": u.username, "displayName": u.display_name} for u in users],
        }
    )


# ---------------------------------------------------------------------------
# POST /issue/create — Create issue from web form
# ---------------------------------------------------------------------------
@router.post("/issue/create")
async def create_issue_web(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    project: str = Form(...),
    issuetype: str = Form(...),
    summary: str = Form(...),
    description: str = Form(""),
    priority: str = Form(""),
    assignee: str = Form(""),
    labels: str = Form(""),
):
    """Create an issue from the web modal form and redirect to it."""
    # Build fields dict matching what issue_service.create_issue expects
    fields: dict = {
        "project": {"key": project},
        "issuetype": {"name": issuetype},
        "summary": summary,
    }
    if description:
        fields["description"] = description
    if priority:
        fields["priority"] = {"name": priority}
    if assignee:
        fields["assignee"] = {"name": assignee}
    if labels:
        fields["labels"] = [lbl.strip() for lbl in labels.split(",") if lbl.strip()]

    # Use the admin user as the reporter/current_user
    admin = await web_actor(request, db)

    try:
        issue = await issue_service.create_issue(db, fields, admin)
        await db.commit()
        return RedirectResponse(url=f"/issue/{issue.key}", status_code=303)
    except ValueError as exc:
        logger.warning("Create issue failed: %s", exc)
        return HTMLResponse(
            f"<h1>Error creating issue</h1><p>{escape(str(exc))}</p><p><a href='/issues'>Back to issues</a></p>",
            status_code=400,
        )


# ---------------------------------------------------------------------------
# POST /issue/{key}/edit — Update issue from web form
# ---------------------------------------------------------------------------
@router.post("/issue/{key}/edit")
async def edit_issue_web(
    key: str,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    summary: str = Form(...),
    description: str = Form(""),
    priority: str = Form(""),
    assignee: str = Form(""),
    status: str = Form(""),
    labels: str = Form(""),
):
    """Update an issue from the edit modal and redirect back to it."""
    fields: dict = {
        "summary": summary,
        "description": description,
        "labels": [lbl.strip() for lbl in labels.split(",") if lbl.strip()] if labels else [],
    }
    if priority:
        fields["priority"] = {"name": priority}
    else:
        fields["priority"] = None
    if assignee:
        fields["assignee"] = {"name": assignee}
    else:
        fields["assignee"] = None

    try:
        # Use the admin user as the author for web edits
        admin = await web_actor(request, db)

        await issue_service.update_issue(db, key, fields=fields, author_id=admin.id)

        # Handle status change directly (bypass workflow for web UI flexibility)
        if status:
            issue = await issue_service.get_issue(db, key)
            if issue and issue.status and issue.status.name != status:
                await permission_service.require(db, issue.project_id, permission_service.TRANSITION_ISSUES)
                old_status_name = issue.status.name
                old_status_id = str(issue.status_id)
                result = await db.execute(select(Status).where(Status.name == status))
                new_status = result.scalar_one_or_none()
                if new_status:
                    issue.status_id = new_status.id
                    issue.status = new_status
                    await history_service.record_change(
                        db,
                        issue.id,
                        admin.id,
                        "status",
                        old_status_name,
                        old_status_id,
                        new_status.name,
                        str(new_status.id),
                    )

        await db.commit()
        return RedirectResponse(url=f"/issue/{key}", status_code=303)
    except ValueError as exc:
        logger.warning("Edit issue failed: %s", exc)
        return HTMLResponse(
            f"<h1>Error updating issue</h1><p>{escape(str(exc))}</p>"
            f"<p><a href='/issue/{escape(key)}'>Back to issue</a></p>",
            status_code=400,
        )


# ---------------------------------------------------------------------------
# POST /issue/{key}/delete — Delete issue from web UI
# ---------------------------------------------------------------------------
@router.post("/issue/{key}/delete")
async def delete_issue_web(
    key: str,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Delete an issue and redirect to its project page."""
    from jira_emulator.services import issue_service

    issue = await issue_service.get_issue(db, key)
    project_key = issue.project.key if issue and issue.project else None

    deleted = await issue_service.delete_issue(db, key)
    if not deleted:
        return HTMLResponse(
            f"<h1>Issue not found</h1><p>{escape(key)} does not exist.</p><p><a href='/'>Home</a></p>",
            status_code=404,
        )
    await db.commit()

    redirect_url = f"/project/{project_key}" if project_key else "/"
    return RedirectResponse(url=redirect_url, status_code=303)


# ---------------------------------------------------------------------------
# POST /issue/{key}/rollback/{history_id} — Rollback to a history point
# ---------------------------------------------------------------------------
async def _apply_rollback_entries(db: AsyncSession, issue: Issue, newer_entries: list) -> None:
    """Undo each history entry newest-first (used by the rollback route)."""

    rolled_back_fields = set()
    for entry in newer_entries:
        field = entry.field
        if field in rolled_back_fields:
            continue
        rolled_back_fields.add(field)

        if field == "summary":
            issue.summary = entry.from_value or ""
        elif field == "description":
            issue.description = entry.from_value
        elif field == "status":
            if entry.from_value:
                result = await db.execute(select(Status).where(Status.name == entry.from_value))
                status = result.scalar_one_or_none()
                if status:
                    issue.status_id = status.id
        elif field == "priority":
            if entry.from_value:
                result = await db.execute(select(Priority).where(Priority.name == entry.from_value))
                priority = result.scalar_one_or_none()
                if priority:
                    issue.priority_id = priority.id
            else:
                issue.priority_id = None
        elif field == "assignee":
            if entry.from_value:
                username = entry.from_id or slugify_username(entry.from_value)
                user = await user_service.resolve_user_reference(db, entry.from_value, username)
                issue.assignee_id = user.id
            else:
                issue.assignee_id = None
        elif field == "reporter":
            if entry.from_value:
                username = entry.from_id or slugify_username(entry.from_value)
                user = await user_service.resolve_user_reference(db, entry.from_value, username)
                issue.reporter_id = user.id
            else:
                issue.reporter_id = None


@router.post("/issue/{key}/rollback/{history_id}")
async def rollback_issue_web(
    key: str,
    history_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Rollback an issue to a previous history point by reversing newer changes."""

    issue = await issue_service.get_issue(db, key)
    if not issue:
        return HTMLResponse(
            f"<h1>Issue not found</h1><p>{escape(key)} does not exist.</p><p><a href='/'>Home</a></p>",
            status_code=404,
        )
    await permission_service.require(db, issue.project_id, permission_service.EDIT_ISSUES)

    # Find the target history entry — it must belong to this issue, so a
    # foreign (e.g. hidden-issue) history id is indistinguishable from a
    # missing one.
    target_stmt = select(IssueHistory).where(IssueHistory.id == history_id, IssueHistory.issue_id == issue.id)
    target_entry = (await db.execute(target_stmt)).scalar_one_or_none()
    if not target_entry:
        return HTMLResponse(
            f"<h1>History entry not found</h1><p><a href='/issue/{escape(key)}'>Back to issue</a></p>",
            status_code=404,
        )

    # Get all history entries for this issue that are newer than the target
    newer_stmt = (
        select(IssueHistory)
        .where(
            IssueHistory.issue_id == issue.id,
            IssueHistory.id > history_id,
        )
        .order_by(IssueHistory.id.desc())
    )
    newer_entries = (await db.execute(newer_stmt)).scalars().all()

    if not newer_entries:
        return RedirectResponse(url=f"/issue/{key}", status_code=303)

    # Reverting a field needs the permission that changing it needs.
    touched = {entry.field for entry in newer_entries}
    for field, needed in (
        ("status", permission_service.TRANSITION_ISSUES),
        ("assignee", permission_service.ASSIGN_ISSUES),
        ("reporter", "MODIFY_REPORTER"),
    ):
        if field in touched:
            await permission_service.require(db, issue.project_id, needed)

    try:
        await _apply_rollback_entries(db, issue, newer_entries)
    except ValueError as exc:
        await db.rollback()
        return HTMLResponse(
            f"<h1>Cannot roll back</h1><p>{escape(str(exc))}</p>"
            f"<p><a href='/issue/{escape(key)}'>Back to issue</a></p>",
            status_code=400,
        )

    # Record a rollback history entry
    await history_service.record_change(
        db,
        issue.id,
        None,
        "Rollback",
        f"Rolled back to history entry #{history_id}",
        None,
        f"{len(newer_entries)} change(s) reversed",
        None,
    )

    issue.updated_at = datetime.utcnow()
    await db.flush()
    await db.commit()

    return RedirectResponse(url=f"/issue/{key}", status_code=303)


# ---------------------------------------------------------------------------
# POST /issue/{key}/comment — Add comment from web UI
# ---------------------------------------------------------------------------
@router.post("/issue/{key}/comment")
async def add_comment_web(
    key: str,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    body: str = Form(...),
    parentId: str | None = Form(default=None),
):
    """Add a comment to an issue from the web UI and redirect back."""
    from datetime import datetime

    issue = await issue_service.get_issue(db, key)
    if issue is None:
        return HTMLResponse("<h1>Issue not found</h1>", status_code=404)
    await permission_service.require(db, issue.project_id, permission_service.ADD_COMMENTS)

    admin = await web_actor(request, db)

    parent_id = None
    if parentId:
        parent_id = int(parentId)
        parent = (
            await db.execute(select(Comment.id).where(Comment.id == parent_id, Comment.issue_id == issue.id))
        ).scalar_one_or_none()
        if parent is None:
            return HTMLResponse("<h1>Parent comment not found on this issue</h1>", status_code=400)

    now = datetime.utcnow()
    comment = Comment(
        issue_id=issue.id,
        author_id=admin.id,
        parent_id=parent_id,
        body=body,
        created_at=now,
        updated_at=now,
    )
    db.add(comment)
    await db.flush()

    await history_service.record_change(
        db,
        issue.id,
        admin.id,
        "Comment",
        None,
        None,
        body,
        str(comment.id),
    )

    await db.commit()

    return RedirectResponse(url=f"/issue/{key}", status_code=303)


# ---------------------------------------------------------------------------
# POST /issue/{key}/attachment — Upload attachment from web UI
# ---------------------------------------------------------------------------
@router.post("/issue/{key}/attachment")
async def upload_attachment_web(
    key: str,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Upload file attachments from the web UI and redirect back to the issue."""
    import mimetypes as mt

    issue = await issue_service.get_issue(db, key)
    if issue is None:
        return HTMLResponse("<h1>Issue not found</h1>", status_code=404)
    await permission_service.require(db, issue.project_id, permission_service.CREATE_ATTACHMENTS)

    admin = await web_actor(request, db)

    settings = get_settings()
    attachment_dir = settings.ATTACHMENT_DIR
    os.makedirs(attachment_dir, exist_ok=True)

    form = await request.form()
    files = form.getlist("file")

    now = datetime.utcnow()
    for upload in files:
        content = await upload.read()
        # Never let a client filename escape the attachment directory.
        filename = os.path.basename(upload.filename or "unnamed") or "unnamed"
        mime = upload.content_type or mt.guess_type(filename)[0] or "application/octet-stream"
        size = len(content)

        attachment = Attachment(
            issue_id=issue.id,
            author_id=admin.id,
            filename=filename,
            size=size,
            mime_type=mime,
            file_path="",
            created_at=now,
        )
        db.add(attachment)
        await db.flush()

        disk_filename = f"{attachment.id}_{filename}"
        disk_path = os.path.join(attachment_dir, disk_filename)
        attachment.file_path = disk_filename

        with open(disk_path, "wb") as f:
            f.write(content)

        await history_service.record_change(
            db,
            issue.id,
            admin.id,
            "Attachment",
            None,
            None,
            filename,
            str(attachment.id),
        )

    await db.commit()
    return RedirectResponse(url=f"/issue/{key}", status_code=303)


# ---------------------------------------------------------------------------
# POST /issue/{key}/attachment/{attachment_id}/delete — Delete attachment from web UI
# ---------------------------------------------------------------------------
@router.post("/issue/{key}/attachment/{attachment_id}/delete")
async def delete_attachment_web(
    key: str,
    attachment_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Delete an attachment from the web UI and redirect back to the issue."""
    from sqlalchemy import select as sa_select

    issue = await issue_service.get_issue(db, key)
    if issue is None:
        return HTMLResponse("<h1>Issue not found</h1>", status_code=404)

    result = await db.execute(
        sa_select(Attachment).where(
            Attachment.id == attachment_id,
            Attachment.issue_id == issue.id,
        )
    )
    att = result.scalar_one_or_none()
    if att is None:
        return HTMLResponse("<h1>Attachment not found</h1>", status_code=404)

    admin = await web_actor(request, db)
    if not await permission_service.can(db, issue.project_id, permission_service.DELETE_ALL_ATTACHMENTS) and not (
        att.author_id == admin.id
        and await permission_service.can(db, issue.project_id, permission_service.DELETE_OWN_ATTACHMENTS)
    ):
        raise permission_service.PermissionDenied("You do not have permission to delete this attachment.")

    await history_service.record_change(
        db,
        issue.id,
        admin.id,
        "Attachment",
        att.filename,
        str(att.id),
        None,
        None,
    )

    settings = get_settings()
    disk_path = os.path.join(settings.ATTACHMENT_DIR, att.file_path)
    if os.path.exists(disk_path):
        os.remove(disk_path)

    await db.delete(att)
    await db.commit()

    return RedirectResponse(url=f"/issue/{key}", status_code=303)


# ---------------------------------------------------------------------------
# GET /attachment/{attachment_id}/view — View text attachment inline
# ---------------------------------------------------------------------------
@router.get("/attachment/{attachment_id}/view", response_class=HTMLResponse)
async def view_attachment_web(
    attachment_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Serve a text-based attachment inline for viewing in the browser."""
    from fastapi.responses import FileResponse

    result = await db.execute(select(Attachment).where(Attachment.id == attachment_id))
    att = result.scalar_one_or_none()
    if att is None or await issue_service.get_issue(db, str(att.issue_id)) is None:
        return HTMLResponse("<h1>Attachment not found</h1>", status_code=404)

    settings = get_settings()
    disk_path = os.path.join(settings.ATTACHMENT_DIR, att.file_path)
    if not os.path.exists(disk_path):
        return HTMLResponse("<h1>Attachment file missing from disk</h1>", status_code=404)

    if att.filename.endswith(".md"):
        with open(disk_path, errors="replace") as f:
            content = f.read()
        return templates.TemplateResponse(
            request=request,
            name="attachment_markdown.html",
            context={
                "filename": att.filename,
                "content": content,
                "version": __version__,
            },
        )

    return FileResponse(
        path=disk_path,
        media_type=att.mime_type,
        filename=att.filename,
        headers={
            "Content-Disposition": f'inline; filename="{disposition_filename(att.filename)}"',
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
        },
    )


# ---------------------------------------------------------------------------
# Browser sign-in (AUTH_MODE=strict). See web/auth.py.
# ---------------------------------------------------------------------------
@router.get("/login", response_class=HTMLResponse)
async def login_form(request: Request, next: str = "/"):
    if get_settings().AUTH_MODE != "strict":
        return RedirectResponse(url=safe_next(next), status_code=303)
    return templates.TemplateResponse(
        request, "login.html", {"version": __version__, "next": safe_next(next), "error": None, "username": ""}
    )


@router.post("/login")
async def login_submit(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    username: str = Form(""),
    password: str = Form(""),
    next: str = Form("/"),
):
    from jira_emulator.auth.sessions import SESSION_COOKIE, create_session, delete_session
    from jira_emulator.services.auth_service import authenticate_password, session_epoch

    settings = get_settings()
    if settings.AUTH_MODE != "strict":
        return RedirectResponse(url=safe_next(next), status_code=303)
    # Sign out any session the browser already holds, so the new sign-in is
    # the only live one (no session left behind from a previous user).
    delete_session(request.cookies.get(SESSION_COOKIE))
    user = await authenticate_password(db, username.strip(), password)
    if user is None:
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "version": __version__,
                "next": safe_next(next),
                "error": "Sorry, your username and password are incorrect - please try again.",
                "username": username,
            },
            status_code=401,
        )
    session_id = create_session(user.id, settings.SESSION_MAX_AGE_SECONDS, epoch=await session_epoch(db, user.id))
    response = RedirectResponse(url=safe_next(next), status_code=303)
    response.set_cookie(
        SESSION_COOKIE,
        session_id,
        max_age=settings.SESSION_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        secure=settings.BASE_URL.startswith("https://") or request.url.scheme == "https",
        path="/",
    )
    return response


@router.post("/logout")
async def logout(request: Request):
    from jira_emulator.auth.sessions import SESSION_COOKIE, delete_session

    delete_session(request.cookies.get(SESSION_COOKIE))
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


# ---------------------------------------------------------------------------
# Project permission schemes (admin). REST equivalents: routers/permissions.py.
# ---------------------------------------------------------------------------
def _permissions_redirect(path: str = "/admin/permissions", *, message: str | None = None, error: str | None = None):
    query = urlencode({key: value for key, value in {"message": message, "error": error}.items() if value})
    return RedirectResponse(url=f"{path}?{query}" if query else path, status_code=303)


async def _scheme_with_grants(db: AsyncSession, scheme_id: int):
    from sqlalchemy.orm import selectinload

    from jira_emulator.models.permission_scheme import PermissionScheme

    return (
        await db.execute(
            select(PermissionScheme)
            .options(selectinload(PermissionScheme.grants))
            .where(PermissionScheme.id == scheme_id)
        )
    ).scalar_one_or_none()


@router.get("/admin/permissions", response_class=HTMLResponse)
async def admin_permissions(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    from sqlalchemy.orm import selectinload

    from jira_emulator.models.permission_scheme import PermissionScheme, ProjectPermissionScheme

    default = await permission_service.default_scheme(db)
    schemes = (
        (
            await db.execute(
                select(PermissionScheme).options(selectinload(PermissionScheme.grants)).order_by(PermissionScheme.id)
            )
        )
        .scalars()
        .all()
    )
    assignments = dict(
        (await db.execute(select(ProjectPermissionScheme.project_id, ProjectPermissionScheme.scheme_id))).all()
    )
    projects = (await db.execute(select(Project).order_by(Project.key))).scalars().all()
    project_rows = [{"key": p.key, "name": p.name, "scheme_id": assignments.get(p.id, default.id)} for p in projects]
    return templates.TemplateResponse(
        request=request,
        name="admin_permissions.html",
        context={
            "version": __version__,
            "enforced": permission_service.enforcement_enabled(),
            "projects": project_rows,
            "schemes": [
                {
                    "id": s.id,
                    "name": s.name,
                    "description": s.description,
                    "is_default": s.is_default,
                    "grant_count": len(s.grants),
                    "projects": [row["key"] for row in project_rows if row["scheme_id"] == s.id],
                }
                for s in schemes
            ],
            "message": request.query_params.get("message"),
            "error": request.query_params.get("error"),
        },
    )


@router.post("/admin/permissions")
async def admin_permissions_create(
    db: AsyncSession = Depends(get_db, scope="function"),
    name: str = Form(""),
    description: str = Form(""),
):
    try:
        scheme = await permission_service.create_scheme(db, name, description)
    except ValueError as exc:
        return _permissions_redirect(error=str(exc))
    return _permissions_redirect(f"/admin/permissions/{scheme.id}", message="Permission scheme created.")


@router.post("/admin/permissions/assign")
async def admin_permissions_assign(
    db: AsyncSession = Depends(get_db, scope="function"),
    project_key: str = Form(...),
    scheme_id: int = Form(...),
):
    project = (await db.execute(select(Project).where(Project.key == project_key))).scalar_one_or_none()
    scheme = await _scheme_with_grants(db, scheme_id)
    if project is None or scheme is None:
        return _permissions_redirect(error="Project or permission scheme not found.")
    await permission_service.assign_scheme(db, project, scheme)
    return _permissions_redirect(message=f"{project.key} now uses {scheme.name}.")


@router.get("/admin/permissions/{scheme_id}", response_class=HTMLResponse)
async def admin_permission_scheme(
    request: Request, scheme_id: int, db: AsyncSession = Depends(get_db, scope="function")
):
    from jira_emulator.models.permission_scheme import ProjectPermissionScheme

    scheme = await _scheme_with_grants(db, scheme_id)
    if scheme is None:
        return HTMLResponse("<h1>Permission scheme not found</h1>", status_code=404)
    users = (await db.execute(select(User).order_by(func.lower(User.username)))).scalars().all()
    users_by_id = {str(u.id): u for u in users}
    if scheme.is_default:
        assigned = set((await db.execute(select(ProjectPermissionScheme.project_id))).scalars().all())
        projects = [
            p.key for p in (await db.execute(select(Project).order_by(Project.key))).scalars() if p.id not in assigned
        ]
    else:
        projects = list(
            (
                await db.execute(
                    select(Project.key)
                    .join(ProjectPermissionScheme, ProjectPermissionScheme.project_id == Project.id)
                    .where(ProjectPermissionScheme.scheme_id == scheme.id)
                    .order_by(Project.key)
                )
            )
            .scalars()
            .all()
        )
    order = list(permission_service.PROJECT_PERMISSIONS)
    grants = sorted(scheme.grants, key=lambda g: (order.index(g.permission) if g.permission in order else 999, g.id))
    return templates.TemplateResponse(
        request=request,
        name="admin_permission_scheme.html",
        context={
            "version": __version__,
            "scheme": scheme,
            "projects": projects,
            "grants": [
                {
                    "id": g.id,
                    "permission": g.permission,
                    "name": permission_service.PROJECT_PERMISSIONS.get(g.permission, (g.permission, ""))[0],
                    "holder_type": g.holder_type,
                    "holder_parameter": g.holder_parameter,
                    "user": users_by_id.get(g.holder_parameter or "") if g.holder_type == "user" else None,
                }
                for g in grants
            ],
            "users": [
                {
                    "username": u.username,
                    "display_name": u.display_name,
                    "is_admin": await auth_service.is_admin(db, u),
                }
                for u in users
                if u.active
            ],
            "permission_choices": [(key, name) for key, (name, _) in permission_service.PROJECT_PERMISSIONS.items()],
            "message": request.query_params.get("message"),
            "error": request.query_params.get("error"),
        },
    )


@router.post("/admin/permissions/{scheme_id}/grants")
async def admin_permission_grants_add(
    scheme_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    username: str = Form(...),
    permission: list[str] = Form(default=[]),
):
    path = f"/admin/permissions/{scheme_id}"
    scheme = await _scheme_with_grants(db, scheme_id)
    if scheme is None:
        return _permissions_redirect(error="Permission scheme not found.")
    user = await user_service.get_user_by_username(db, username)
    if user is None:
        return _permissions_redirect(path, error=f"User '{username}' does not exist.")
    if not permission:
        return _permissions_redirect(path, error="Choose at least one permission.")
    added = 0
    for key in permission:
        if any(
            g.permission == key and g.holder_type == "user" and g.holder_parameter == str(user.id)
            for g in scheme.grants
        ):
            continue
        try:
            await permission_service.add_grant(db, scheme, key, "user", str(user.id))
        except ValueError as exc:
            await db.rollback()
            return _permissions_redirect(path, error=str(exc))
        added += 1
    return _permissions_redirect(path, message=f"Added {added} grant(s) for {user.username}.")


@router.post("/admin/permissions/{scheme_id}/grants/{grant_id}/delete")
async def admin_permission_grant_delete(
    scheme_id: int, grant_id: int, db: AsyncSession = Depends(get_db, scope="function")
):
    from jira_emulator.models.permission_scheme import PermissionGrant

    grant = await db.get(PermissionGrant, grant_id)
    if grant is None or grant.scheme_id != scheme_id:
        return _permissions_redirect(f"/admin/permissions/{scheme_id}", error="Grant not found.")
    await db.delete(grant)
    return _permissions_redirect(f"/admin/permissions/{scheme_id}", message="Grant removed.")


@router.post("/admin/permissions/{scheme_id}/update")
async def admin_permission_scheme_update(
    scheme_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    name: str = Form(""),
    description: str = Form(""),
):
    path = f"/admin/permissions/{scheme_id}"
    scheme = await _scheme_with_grants(db, scheme_id)
    if scheme is None:
        return _permissions_redirect(error="Permission scheme not found.")
    try:
        await permission_service.rename_scheme(db, scheme, name, description)
    except ValueError as exc:
        return _permissions_redirect(path, error=str(exc))
    return _permissions_redirect(path, message="Scheme updated.")


@router.post("/admin/permissions/{scheme_id}/delete")
async def admin_permission_scheme_delete(scheme_id: int, db: AsyncSession = Depends(get_db, scope="function")):
    scheme = await _scheme_with_grants(db, scheme_id)
    if scheme is None:
        return _permissions_redirect(error="Permission scheme not found.")
    try:
        await permission_service.delete_scheme(db, scheme)
    except ValueError as exc:
        return _permissions_redirect(f"/admin/permissions/{scheme_id}", error=str(exc))
    return _permissions_redirect(message=f"Deleted {scheme.name}; its projects now use the default scheme.")
