"""Metadata listing endpoints: priorities, statuses, resolutions, issue types, labels."""

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from jira_emulator.auth.middleware import get_current_user, get_optional_user
from jira_emulator.config import get_settings
from jira_emulator.database import get_db
from jira_emulator.models.issue import Issue
from jira_emulator.models.issue_type import IssueType
from jira_emulator.models.label import Label
from jira_emulator.models.priority import Priority
from jira_emulator.models.resolution import Resolution
from jira_emulator.models.status import Status
from jira_emulator.models.user import User

router = APIRouter(prefix="/rest/api/2")

# Fake Jira Cloud-style domain used for serverInfo identity fields. This is
# emulator-appropriate and must never reflect a real Atlassian/Red Hat host.
SERVER_INFO_BASE_URL = "https://jira-emulator.atlassian.net"


def _status_category_for(category: str) -> dict:
    """Map a status category string to a Jira StatusCategory dict."""
    categories = {
        "new": {"self": "", "id": "2", "key": "new", "colorName": "blue-gray", "name": "To Do"},
        "indeterminate": {"self": "", "id": "4", "key": "indeterminate", "colorName": "yellow", "name": "In Progress"},
        "done": {"self": "", "id": "3", "key": "done", "colorName": "green", "name": "Done"},
    }
    return categories.get(category, categories["indeterminate"])


@router.get("/serverInfo")
async def get_server_info(
    request: Request,
    current_user: User | None = Depends(get_optional_user),
):
    """Return Jira-compatible server information for connectivity/capability checks."""
    return {
        "baseUrl": SERVER_INFO_BASE_URL,
        "displayUrl": SERVER_INFO_BASE_URL,
        "displayUrlServicedeskHelpCenter": SERVER_INFO_BASE_URL,
        "displayUrlCSMHelpSeeker": SERVER_INFO_BASE_URL,
        "displayUrlConfluence": SERVER_INFO_BASE_URL,
        "version": "1000.0.0",
        "versionNumbers": [1000, 0, 0],
        "deploymentType": "Cloud",
        "buildNumber": 100000,
        "buildDate": "2026-01-01T00:00:00.000+0000",
        "scmInfo": "0" * 40,
        "serverTitle": "Jira Emulator",
        "defaultLocale": {"locale": "en_US"},
        "serverTimeZone": "Etc/UTC",
    }


@router.get("/priority")
async def list_priorities(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """List all priorities."""
    settings = get_settings()
    base_url = settings.BASE_URL

    result = await db.execute(select(Priority).order_by(Priority.sort_order))
    priorities = list(result.scalars().all())

    return [
        {
            "self": f"{base_url}/rest/api/2/priority/{p.id}",
            "id": str(p.id),
            "name": p.name,
            "iconUrl": p.icon_url or "",
            "statusColor": "",
            "description": "",
        }
        for p in priorities
    ]


@router.get("/status")
async def list_statuses(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """List all statuses."""
    settings = get_settings()
    base_url = settings.BASE_URL

    result = await db.execute(select(Status).order_by(Status.id))
    statuses = list(result.scalars().all())

    return [
        {
            "self": f"{base_url}/rest/api/2/status/{s.id}",
            "id": str(s.id),
            "name": s.name,
            "description": s.description or "",
            "iconUrl": "",
            "statusCategory": _status_category_for(s.category),
        }
        for s in statuses
    ]


@router.get("/resolution")
async def list_resolutions(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """List all resolutions."""
    settings = get_settings()
    base_url = settings.BASE_URL

    result = await db.execute(select(Resolution).order_by(Resolution.id))
    resolutions = list(result.scalars().all())

    return [
        {
            "self": f"{base_url}/rest/api/2/resolution/{r.id}",
            "id": str(r.id),
            "name": r.name,
            "description": r.description or "",
        }
        for r in resolutions
    ]


@router.get("/issuetype")
async def list_issue_types(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """List all issue types."""
    settings = get_settings()
    base_url = settings.BASE_URL

    result = await db.execute(select(IssueType).order_by(IssueType.id))
    issue_types = list(result.scalars().all())

    return [
        {
            "self": f"{base_url}/rest/api/2/issuetype/{it.id}",
            "id": str(it.id),
            "name": it.name,
            "description": it.description or "",
            "iconUrl": it.icon_url or "",
            "subtask": it.subtask,
        }
        for it in issue_types
    ]


@router.get("/label")
async def list_labels(
    startAt: int = Query(default=0, ge=0),
    maxResults: int = Query(default=1000, ge=0),
    query: str | None = Query(default=None),
    scope: str | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Jira's paginated label list (``GET /rest/api/{2,3}/label``).

    ``query`` is a case-insensitive *prefix* filter applied before
    pagination. ``scope`` (RECENT_PROJECTS / ALL_BROWSEABLE_PROJECTS) is
    accepted. Labels belong to issues, so with project permission
    enforcement on, only labels from projects the caller may browse are
    listed.
    """
    stmt = select(Label.label).distinct().join(Issue, Issue.id == Label.issue_id)
    from jira_emulator.services.permission_service import visible_project_ids

    visible = await visible_project_ids(db)
    if visible is not None:
        stmt = stmt.where(Issue.project_id.in_(sorted(visible)))
    if query:
        escaped = query.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        stmt = stmt.where(func.lower(Label.label).like(f"{escaped}%", escape="\\"))
    labels = sorted((await db.execute(stmt)).scalars().all())
    page = labels[startAt : startAt + maxResults]
    return {
        "isLast": startAt + len(page) >= len(labels),
        "maxResults": maxResults,
        "startAt": startAt,
        "total": len(labels),
        "values": page,
    }
