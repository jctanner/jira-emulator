"""Issue CRUD endpoints and comments: /rest/api/2/issue/..."""

import logging
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from jira_emulator.adf import serialize_adf
from jira_emulator.auth.middleware import get_current_user
from jira_emulator.config import get_settings
from jira_emulator.database import get_db
from jira_emulator.exceptions import DescriptionContentLimitExceededError
from jira_emulator.models.comment import Comment
from jira_emulator.models.project import Project
from jira_emulator.models.user import User
from jira_emulator.models.watcher import Watcher
from jira_emulator.schemas.comment import CreateCommentRequest
from jira_emulator.schemas.issue import (
    CreateIssueRequest,
    TransitionRequest,
    UpdateIssueRequest,
)
from jira_emulator.services import bulkfetch_service, history_service, issue_service, permission_service
from jira_emulator.services.issue_service import _format_rich_field
from jira_emulator.services.user_service import get_or_create_user, resolve_user_reference
from jira_emulator.services.webhook_service import enqueue_event

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/rest/api/2")


def _get_api_version(request: Request) -> int:
    return getattr(request.state, "api_version", 2)


def _format_datetime(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}+0000"


def _format_user(user: User | None, base_url: str) -> dict | None:
    if user is None:
        return None
    return {
        "self": f"{base_url}/rest/api/2/user?username={user.username}",
        "name": user.username,
        "key": user.username,
        "emailAddress": user.email or "",
        "displayName": user.display_name,
        "active": user.active,
    }


def _jira_error(messages: list[str], errors: dict | None = None) -> dict:
    return {"errorMessages": messages, "errors": errors or {}}


# ---------------------------------------------------------------------------
# Issue CRUD
# ---------------------------------------------------------------------------


@router.post("/issue", status_code=201)
async def create_issue(
    body: CreateIssueRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Create a new issue."""
    settings = get_settings()
    base_url = settings.BASE_URL

    try:
        issue = await issue_service.create_issue(db, body.fields, current_user)
    except DescriptionContentLimitExceededError:
        raise
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=_jira_error([str(exc)]),
        )

    project_key = (body.fields.get("project") or {}).get("key", "")
    await enqueue_event(
        db,
        "jira:issue_created",
        {
            "timestamp": int(datetime.utcnow().timestamp() * 1000),
            "webhookEvent": "jira:issue_created",
            "user": _format_user(current_user, base_url),
            "issue": {"id": str(issue.id), "key": issue.key, "fields": {"summary": issue.summary}},
            "issue_event_type_name": "issue_created",
            "urlContext": {
                "issue.id": issue.id,
                "issue.key": issue.key,
                "project.id": issue.project_id,
                "project.key": project_key,
            },
        },
        project_id=issue.project_id,
        issue_fields={"project": project_key, "issueKey": issue.key},
        trace=request.headers.get("X-Atlassian-Webhook-Trace"),
    )
    return {
        "id": str(issue.id),
        "key": issue.key,
        "self": f"{base_url}/rest/api/2/issue/{issue.id}",
    }


class BulkFetchRequest(BaseModel):
    """Jira's ``BulkFetchIssueRequestBean``. ``expand`` is a list here, unlike elsewhere."""

    model_config = ConfigDict(extra="forbid")

    issueIdsOrKeys: list[str] = Field(default_factory=list)
    fields: list[str] | None = None
    expand: list[str] | None = None
    properties: list[str] | None = None
    fieldsByKeys: bool = False


@router.post("/issue/bulkfetch")
async def bulk_fetch_issues(
    body: BulkFetchRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Fetch up to 100 issues, or 1000 for an efficient request, in ascending id order.

    A ``ValueError`` (too many or no issues, too many property keys) becomes
    Jira's 400 error response through the app's handler.
    """
    return await bulkfetch_service.bulk_fetch(
        db,
        issue_ids_or_keys=body.issueIdsOrKeys,
        fields=body.fields,
        expand=body.expand,
        properties=body.properties,
        base_url=get_settings().BASE_URL,
        api_version=_get_api_version(request),
    )


@router.get("/issue/{issueIdOrKey}")
async def get_issue(
    issueIdOrKey: str,
    request: Request,
    fields: str | None = Query(default=None),
    expand: str | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Get a single issue by key or id."""
    settings = get_settings()
    base_url = settings.BASE_URL

    issue = await issue_service.get_issue(db, issueIdOrKey)
    if issue is None:
        raise HTTPException(
            status_code=404,
            detail=_jira_error([f"Issue Does Not Exist: {issueIdOrKey}"]),
        )

    fields_filter = None
    if fields:
        fields_filter = [f.strip() for f in fields.split(",")]

    return await issue_service.format_issue_response(
        issue,
        base_url,
        db,
        fields_filter=fields_filter,
        api_version=_get_api_version(request),
        expand=expand,
    )


@router.put("/issue/{issueIdOrKey}")
async def update_issue(
    issueIdOrKey: str,
    body: UpdateIssueRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Update an existing issue."""
    try:
        await issue_service.update_issue(
            db,
            issueIdOrKey,
            fields=body.fields,
            update_ops=body.update,
            author_id=current_user.id,
        )
    except DescriptionContentLimitExceededError:
        raise
    except ValueError as exc:
        raise HTTPException(
            status_code=404,
            detail=_jira_error([str(exc)]),
        )

    issue = await issue_service.get_issue(db, issueIdOrKey)
    if issue:
        project = await db.get(Project, issue.project_id)
        project_key = project.key if project else ""
        await enqueue_event(
            db,
            "jira:issue_updated",
            {
                "timestamp": int(datetime.utcnow().timestamp() * 1000),
                "webhookEvent": "jira:issue_updated",
                "user": _format_user(current_user, get_settings().BASE_URL),
                "issue": {"id": str(issue.id), "key": issue.key, "fields": {"summary": issue.summary}},
                "issue_event_type_name": "issue_generic",
                "changelog": {
                    "id": issue.id,
                    "items": [{"field": key, "fieldtype": "jira"} for key in (body.fields or {})],
                },
                "urlContext": {
                    "issue.id": issue.id,
                    "issue.key": issue.key,
                    "project.id": issue.project_id,
                    "project.key": project_key,
                },
            },
            project_id=issue.project_id,
            issue_fields={"project": project_key, "issueKey": issue.key},
            changed_fields=set((body.fields or {}).keys()),
            trace=request.headers.get("X-Atlassian-Webhook-Trace"),
        )
    return Response(status_code=204)


@router.delete("/issue/{issueIdOrKey}")
async def delete_issue(
    issueIdOrKey: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Delete an issue."""
    issue = await issue_service.get_issue(db, issueIdOrKey)
    deleted = await issue_service.delete_issue(db, issueIdOrKey)
    if not deleted:
        raise HTTPException(
            status_code=404,
            detail=_jira_error([f"Issue Does Not Exist: {issueIdOrKey}"]),
        )
    if issue:
        project = await db.get(Project, issue.project_id)
        project_key = project.key if project else ""
        await enqueue_event(
            db,
            "jira:issue_deleted",
            {
                "timestamp": int(datetime.utcnow().timestamp() * 1000),
                "webhookEvent": "jira:issue_deleted",
                "user": _format_user(current_user, get_settings().BASE_URL),
                "issue": {"id": str(issue.id), "key": issue.key, "fields": {"summary": issue.summary}},
                "issue_event_type_name": "issue_deleted",
                "urlContext": {
                    "issue.id": issue.id,
                    "issue.key": issue.key,
                    "project.id": issue.project_id,
                    "project.key": project_key,
                },
            },
            project_id=issue.project_id,
            issue_fields={"project": project_key, "issueKey": issue.key},
            trace=request.headers.get("X-Atlassian-Webhook-Trace"),
        )
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# Comments
# ---------------------------------------------------------------------------


@router.get("/issue/{issueIdOrKey}/changelog")
async def get_issue_changelog(
    issueIdOrKey: str,
    startAt: int = Query(default=0, ge=0),
    maxResults: int = Query(default=100, ge=1),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Page through an issue's change history, oldest first (Jira's PageBean)."""
    settings = get_settings()
    base_url = settings.BASE_URL

    issue = await issue_service.get_issue(db, issueIdOrKey)
    if issue is None:
        raise HTTPException(
            status_code=404,
            detail=_jira_error([f"Issue Does Not Exist: {issueIdOrKey}"]),
        )

    # Jira caps a changelog page at 100 histories.
    maxResults = min(maxResults, 100)
    histories = issue_service.format_changelog_histories(issue, base_url)
    values = histories[startAt : startAt + maxResults]
    return {
        "self": f"{base_url}/rest/api/2/issue/{issueIdOrKey}/changelog?startAt={startAt}&maxResults={maxResults}",
        "maxResults": maxResults,
        "startAt": startAt,
        "total": len(histories),
        "isLast": startAt + len(values) >= len(histories),
        "values": values,
    }


@router.get("/issue/{issueIdOrKey}/comment")
async def list_comments(
    issueIdOrKey: str,
    request: Request,
    startAt: int = Query(default=0),
    maxResults: int = Query(default=50),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """List comments for an issue."""
    settings = get_settings()
    base_url = settings.BASE_URL

    issue = await issue_service.get_issue(db, issueIdOrKey)
    if issue is None:
        raise HTTPException(
            status_code=404,
            detail=_jira_error([f"Issue Does Not Exist: {issueIdOrKey}"]),
        )

    from sqlalchemy.orm import selectinload

    result = await db.execute(
        select(Comment)
        .options(selectinload(Comment.author))
        .where(Comment.issue_id == issue.id)
        .order_by(Comment.created_at)
        .offset(startAt)
        .limit(maxResults)
    )
    comments = list(result.scalars().all())

    # Get total count
    from sqlalchemy import func

    count_result = await db.execute(select(func.count()).select_from(Comment).where(Comment.issue_id == issue.id))
    total = count_result.scalar() or 0

    api_version = _get_api_version(request)
    comment_dicts = []
    for c in comments:
        d = {
            "self": f"{base_url}/rest/api/2/issue/{issue.id}/comment/{c.id}",
            "id": str(c.id),
            "author": _format_user(c.author, base_url),
            "updateAuthor": _format_user(c.author, base_url),
            "body": _format_rich_field(c.body, api_version),
            "created": _format_datetime(c.created_at),
            "updated": _format_datetime(c.updated_at),
            "visibility": ({"type": c.visibility_type, "value": c.visibility_value} if c.visibility_type else None),
        }
        if c.parent_id is not None:
            d["parentId"] = c.parent_id
        comment_dicts.append(d)

    return {
        "startAt": startAt,
        "maxResults": maxResults,
        "total": total,
        "comments": comment_dicts,
    }


@router.post("/issue/{issueIdOrKey}/comment", status_code=201)
async def add_comment(
    issueIdOrKey: str,
    body: CreateCommentRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Add a comment to an issue."""
    settings = get_settings()
    base_url = settings.BASE_URL

    issue = await issue_service.get_issue(db, issueIdOrKey)
    if issue is None:
        raise HTTPException(
            status_code=404,
            detail=_jira_error([f"Issue Does Not Exist: {issueIdOrKey}"]),
        )

    await permission_service.require(db, issue.project_id, permission_service.ADD_COMMENTS)

    # Ensure author user exists
    author = await get_or_create_user(
        db,
        display_name=current_user.display_name,
        username=current_user.username,
    )

    stored_body = serialize_adf(body.body) or ""

    parent_id = None
    if body.parentId is not None:
        parent_comment = await db.execute(
            select(Comment).where(Comment.id == body.parentId, Comment.issue_id == issue.id)
        )
        parent = parent_comment.scalar_one_or_none()
        if parent is None:
            raise HTTPException(
                status_code=400,
                detail=_jira_error([f"Parent comment {body.parentId} not found on this issue."]),
            )
        # Jira threading is single-level only. If the caller replies to a
        # child comment, resolve up to the thread root so all replies in
        # a thread share the same parentId.
        if parent.parent_id is not None:
            logger.info(
                "Resolving parentId %d to thread root %d (single-level threading)",
                body.parentId,
                parent.parent_id,
            )
            parent_id = parent.parent_id
        else:
            parent_id = parent.id

    now = datetime.utcnow()
    comment = Comment(
        issue_id=issue.id,
        author_id=author.id,
        parent_id=parent_id,
        body=stored_body,
        visibility_type=body.visibility.get("type") if body.visibility else None,
        visibility_value=body.visibility.get("value") if body.visibility else None,
        created_at=now,
        updated_at=now,
    )
    db.add(comment)
    await db.flush()

    await history_service.record_change(
        db,
        issue.id,
        author.id,
        "Comment",
        None,
        None,
        comment.body,
        str(comment.id),
    )

    api_version = _get_api_version(request)
    resp = {
        "self": f"{base_url}/rest/api/2/issue/{issue.id}/comment/{comment.id}",
        "id": str(comment.id),
        "author": _format_user(author, base_url),
        "updateAuthor": _format_user(author, base_url),
        "body": _format_rich_field(comment.body, api_version),
        "created": _format_datetime(comment.created_at),
        "updated": _format_datetime(comment.updated_at),
    }
    if comment.parent_id is not None:
        resp["parentId"] = comment.parent_id
    project = await db.get(Project, issue.project_id)
    await enqueue_event(
        db,
        "comment_created",
        {
            "timestamp": int(datetime.utcnow().timestamp() * 1000),
            "webhookEvent": "comment_created",
            "user": _format_user(current_user, base_url),
            "issue": {"id": str(issue.id), "key": issue.key},
            "comment": resp,
            "urlContext": {
                "issue.id": issue.id,
                "issue.key": issue.key,
                "comment.id": comment.id,
                "project.id": issue.project_id,
                "project.key": project.key if project else "",
            },
        },
        project_id=issue.project_id,
        issue_fields={"project": project.key if project else "", "issueKey": issue.key},
        trace=request.headers.get("X-Atlassian-Webhook-Trace"),
    )
    return resp


# ---------------------------------------------------------------------------
# Transitions
# ---------------------------------------------------------------------------


@router.get("/issue/{issueIdOrKey}/transitions")
async def get_transitions(
    issueIdOrKey: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Get available transitions for an issue."""
    settings = get_settings()
    base_url = settings.BASE_URL

    issue = await issue_service.get_issue(db, issueIdOrKey)
    if issue is None:
        raise HTTPException(
            status_code=404,
            detail=_jira_error([f"Issue Does Not Exist: {issueIdOrKey}"]),
        )

    from jira_emulator.services import workflow_service
    from jira_emulator.services.issue_service import _status_category_for

    transitions = await workflow_service.get_available_transitions(db, issue)

    trans_list = []
    for t in transitions:
        to_status = t.to_status
        cat = _status_category_for(to_status.category)
        trans_list.append(
            {
                "id": str(t.id),
                "name": t.name,
                "to": {
                    "self": f"{base_url}/rest/api/2/status/{to_status.id}",
                    "description": "",
                    "iconUrl": "",
                    "name": to_status.name,
                    "id": str(to_status.id),
                    "statusCategory": cat,
                },
            }
        )

    return {"expand": "transitions", "transitions": trans_list}


@router.post("/issue/{issueIdOrKey}/transitions")
async def perform_transition(
    issueIdOrKey: str,
    body: TransitionRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Perform a transition on an issue."""
    issue = await issue_service.get_issue(db, issueIdOrKey)
    if issue is None:
        raise HTTPException(
            status_code=404,
            detail=_jira_error([f"Issue Does Not Exist: {issueIdOrKey}"]),
        )

    from jira_emulator.services import workflow_service

    transition_id = int(body.transition.get("id", 0))
    try:
        await workflow_service.execute_transition(
            db,
            issue,
            transition_id,
            author_id=current_user.id,
            fields=body.fields,
        )
    except DescriptionContentLimitExceededError:
        raise
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=_jira_error([str(exc)]),
        )

    return Response(status_code=204)


# ---------------------------------------------------------------------------
# Watchers (stubs)
# ---------------------------------------------------------------------------


@router.get("/issue/{issueIdOrKey}/watchers")
async def get_watchers(
    issueIdOrKey: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Get watchers for an issue."""
    settings = get_settings()
    base_url = settings.BASE_URL

    issue = await issue_service.get_issue(db, issueIdOrKey)
    if issue is None:
        raise HTTPException(
            status_code=404,
            detail=_jira_error([f"Issue Does Not Exist: {issueIdOrKey}"]),
        )

    from sqlalchemy.orm import selectinload

    result = await db.execute(select(Watcher).options(selectinload(Watcher.user)).where(Watcher.issue_id == issue.id))
    watchers = list(result.scalars().all())

    watcher_list = []
    for w in watchers:
        watcher_list.append(_format_user(w.user, base_url))

    return {
        "self": f"{base_url}/rest/api/2/issue/{issue.key}/watchers",
        "isWatching": any(w.user_id == current_user.id for w in watchers),
        "watchCount": len(watchers),
        "watchers": watcher_list,
    }


@router.post("/issue/{issueIdOrKey}/watchers", status_code=204)
async def add_watcher(
    issueIdOrKey: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Add a watcher to an issue. Body is a JSON string with the username."""
    issue = await issue_service.get_issue(db, issueIdOrKey)
    if issue is None:
        raise HTTPException(
            status_code=404,
            detail=_jira_error([f"Issue Does Not Exist: {issueIdOrKey}"]),
        )

    # Body is a plain JSON string (e.g. "\"username\"")
    raw_body = await request.body()
    username = raw_body.decode("utf-8").strip().strip('"')
    if not username:
        username = current_user.username
    if username != current_user.username:
        # Watching yourself needs only Browse; adding others needs Manage watchers.
        await permission_service.require(db, issue.project_id, permission_service.MANAGE_WATCHERS)

    try:
        watcher_user = await resolve_user_reference(db, username, username)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_jira_error([str(exc)]))

    # Check if already watching
    existing = await db.execute(
        select(Watcher).where(
            Watcher.issue_id == issue.id,
            Watcher.user_id == watcher_user.id,
        )
    )
    if existing.scalar_one_or_none() is None:
        db.add(Watcher(issue_id=issue.id, user_id=watcher_user.id))
        await db.flush()

    return Response(status_code=204)


@router.delete("/issue/{issueIdOrKey}/watchers")
async def remove_watcher(
    issueIdOrKey: str,
    username: str = Query(...),
    request: Request = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Remove a watcher from an issue."""
    issue = await issue_service.get_issue(db, issueIdOrKey)
    if issue is None:
        raise HTTPException(
            status_code=404,
            detail=_jira_error([f"Issue Does Not Exist: {issueIdOrKey}"]),
        )

    from jira_emulator.services.user_service import get_user_by_username

    if username != current_user.username:
        await permission_service.require(db, issue.project_id, permission_service.MANAGE_WATCHERS)
    watcher_user = await get_user_by_username(db, username)
    if watcher_user is None:
        return Response(status_code=204)

    result = await db.execute(
        select(Watcher).where(
            Watcher.issue_id == issue.id,
            Watcher.user_id == watcher_user.id,
        )
    )
    watcher = result.scalar_one_or_none()
    if watcher:
        await db.delete(watcher)
        await db.flush()

    return Response(status_code=204)
