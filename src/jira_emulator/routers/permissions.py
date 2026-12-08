"""Jira Cloud permission schemes, project associations and permission queries.

Routes (REST v2 and v3; v3 is rewritten to v2):

* ``GET|POST /permissionscheme``, ``GET|PUT|DELETE /permissionscheme/{id}``
* ``GET|POST /permissionscheme/{id}/permission``,
  ``GET|DELETE /permissionscheme/{id}/permission/{grantId}``
* ``GET|PUT /project/{projectKeyOrId}/permissionscheme``
* ``GET /mypermissions``, ``GET /permissions``, ``POST /permissions/project``

Scheme administration needs the global admin role (Jira's *Administer
Jira*). Only ``user`` holders are supported; see ``permission_service``.
"""

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from jira_emulator.auth.middleware import get_current_user, require_admin
from jira_emulator.config import get_settings
from jira_emulator.database import get_db
from jira_emulator.models.permission_scheme import PermissionGrant, PermissionScheme
from jira_emulator.models.user import User
from jira_emulator.services import auth_service, issue_service, project_service
from jira_emulator.services import permission_service as perms

router = APIRouter(prefix="/rest/api/2")

_EXPANDS = "permissions,user,group,projectRole,field,all"
_ALL_KEYS = list(perms.PROJECT_PERMISSIONS) + list(perms.GLOBAL_PERMISSIONS)
# Emulator-assigned, stable permission ids.
_PERMISSION_IDS = {key: str(index) for index, key in enumerate(_ALL_KEYS, start=1)}


def _error(status: int, message: str, errors: dict | None = None) -> HTTPException:
    return HTTPException(
        status_code=status, detail={"errorMessages": [message] if message else [], "errors": errors or {}}
    )


def _expands(expand: str | None) -> set[str]:
    return {part.strip() for part in (expand or "").split(",") if part.strip()}


def _user_json(user: User, base_url: str) -> dict:
    return {
        "self": f"{base_url}/rest/api/2/user?accountId={user.id}",
        "accountId": str(user.id),
        "name": user.username,
        "key": user.username,
        "displayName": user.display_name,
        "emailAddress": user.email or "",
        "active": user.active,
    }


async def _grant_json(db: AsyncSession, grant: PermissionGrant, expand: set[str]) -> dict:
    base_url = get_settings().BASE_URL
    holder: dict = {
        "type": grant.holder_type,
        "parameter": grant.holder_parameter,
        "value": grant.holder_parameter,
        "expand": "user",
    }
    if grant.holder_type == "user" and expand & {"user", "all"} and grant.holder_parameter:
        try:
            user = await db.get(User, int(grant.holder_parameter))
        except ValueError:
            user = None
        if user is not None:
            holder["user"] = _user_json(user, base_url)
    return {
        "id": grant.id,
        "self": f"{base_url}/rest/api/2/permissionscheme/{grant.scheme_id}/permission/{grant.id}",
        "holder": holder,
        "permission": grant.permission,
    }


async def _scheme_json(db: AsyncSession, scheme: PermissionScheme, expand: set[str], with_grants: bool = False) -> dict:
    data = {
        "expand": _EXPANDS,
        "id": scheme.id,
        "self": f"{get_settings().BASE_URL}/rest/api/2/permissionscheme/{scheme.id}",
        "name": scheme.name,
        "description": scheme.description or "",
    }
    if with_grants or expand & {"permissions", "all"}:
        data["permissions"] = [await _grant_json(db, g, expand) for g in scheme.grants]
    return data


async def _load_scheme(db: AsyncSession, scheme_id: int) -> PermissionScheme | None:
    return (
        await db.execute(
            select(PermissionScheme)
            .options(selectinload(PermissionScheme.grants))
            .where(PermissionScheme.id == scheme_id)
        )
    ).scalar_one_or_none()


async def _scheme_or_404(db: AsyncSession, scheme_id: int) -> PermissionScheme:
    scheme = await _load_scheme(db, scheme_id)
    if scheme is None:
        raise _error(404, f"The permission scheme with id {scheme_id} does not exist.")
    return scheme


async def _add_grants(db: AsyncSession, scheme: PermissionScheme, grants: list) -> None:
    for body in grants:
        if not isinstance(body, dict):
            raise _error(400, "The permission grant is invalid.")
        holder = body.get("holder") if isinstance(body.get("holder"), dict) else {}
        value, parameter = holder.get("value"), holder.get("parameter")
        if value is not None and parameter is not None and value != parameter:
            raise _error(400, "The holder's value and parameter do not match.")
        try:
            await perms.add_grant(
                db,
                scheme,
                body.get("permission"),
                holder.get("type"),
                value or parameter,
            )
        except ValueError as exc:
            raise _error(400, str(exc))


# ---------------------------------------------------------------------------
# Schemes
# ---------------------------------------------------------------------------


@router.get("/permissionscheme")
async def list_schemes(
    expand: str | None = None,
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    await perms.default_scheme(db)
    schemes = (
        (
            await db.execute(
                select(PermissionScheme).options(selectinload(PermissionScheme.grants)).order_by(PermissionScheme.id)
            )
        )
        .scalars()
        .all()
    )
    ex = _expands(expand)
    return {"permissionSchemes": [await _scheme_json(db, s, ex) for s in schemes]}


@router.post("/permissionscheme", status_code=201)
async def create_scheme(
    body: dict = Body(...),
    expand: str | None = None,
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    try:
        scheme = await perms.create_scheme(db, body.get("name"), body.get("description"))
    except ValueError as exc:
        raise _error(400, "", {"name": str(exc)})
    await _add_grants(db, scheme, body.get("permissions") or [])
    return await _scheme_json(db, await _load_scheme(db, scheme.id), _expands(expand), with_grants=True)


@router.get("/permissionscheme/{schemeId}")
async def get_scheme(
    schemeId: int,
    expand: str | None = None,
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    return await _scheme_json(db, await _scheme_or_404(db, schemeId), _expands(expand))


@router.put("/permissionscheme/{schemeId}")
async def update_scheme(
    schemeId: int,
    body: dict = Body(...),
    expand: str | None = None,
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Update name/description; a ``permissions`` list replaces every grant."""
    scheme = await _scheme_or_404(db, schemeId)
    if "name" in body or "description" in body:
        try:
            await perms.rename_scheme(
                db, scheme, body.get("name", scheme.name), body.get("description", scheme.description)
            )
        except ValueError as exc:
            raise _error(400, "", {"name": str(exc)})
    if "permissions" in body:
        scheme.grants.clear()
        await db.flush()
        await _add_grants(db, scheme, body.get("permissions") or [])
    await db.flush()
    return await _scheme_json(db, await _load_scheme(db, scheme.id), _expands(expand), with_grants=True)


@router.delete("/permissionscheme/{schemeId}", status_code=204)
async def delete_scheme(
    schemeId: int,
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    scheme = await _scheme_or_404(db, schemeId)
    try:
        await perms.delete_scheme(db, scheme)
    except ValueError as exc:
        raise _error(400, str(exc))
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# Grants
# ---------------------------------------------------------------------------


@router.get("/permissionscheme/{schemeId}/permission")
async def list_grants(
    schemeId: int,
    expand: str | None = None,
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    scheme = await _scheme_or_404(db, schemeId)
    ex = _expands(expand)
    return {
        "expand": "user,group,projectRole,field,all",
        "permissions": [await _grant_json(db, g, ex) for g in scheme.grants],
    }


@router.post("/permissionscheme/{schemeId}/permission", status_code=201)
async def create_grant(
    schemeId: int,
    body: dict = Body(...),
    expand: str | None = None,
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    scheme = await _scheme_or_404(db, schemeId)
    await _add_grants(db, scheme, [body])
    return await _grant_json(db, scheme.grants[-1], _expands(expand))


@router.get("/permissionscheme/{schemeId}/permission/{permissionId}")
async def get_grant(
    schemeId: int,
    permissionId: int,
    expand: str | None = None,
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    grant = await db.get(PermissionGrant, permissionId)
    if grant is None or grant.scheme_id != schemeId:
        raise _error(404, f"The permission grant with id {permissionId} does not exist.")
    return await _grant_json(db, grant, _expands(expand))


@router.delete("/permissionscheme/{schemeId}/permission/{permissionId}", status_code=204)
async def delete_grant(
    schemeId: int,
    permissionId: int,
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    grant = await db.get(PermissionGrant, permissionId)
    if grant is None or grant.scheme_id != schemeId:
        # Jira Cloud answers 400 for an unknown grant id here.
        raise _error(400, f"The permission grant with id {permissionId} does not exist.")
    await db.delete(grant)
    await db.flush()
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# Project association
# ---------------------------------------------------------------------------


async def _browsable_project(db: AsyncSession, key_or_id: str):
    project = await project_service.get_project(db, key_or_id)
    if project is None:
        raise _error(404, f"No project could be found with key '{key_or_id}'.")
    return project


@router.get("/project/{projectKeyOrId}/permissionscheme")
async def get_project_scheme(
    projectKeyOrId: str,
    expand: str | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    project = await _browsable_project(db, projectKeyOrId)
    strict = get_settings().AUTH_MODE == "strict"
    if (
        strict
        and not await auth_service.is_admin(db, current_user)
        and not await perms.can(db, project.id, perms.ADMINISTER_PROJECTS)
    ):
        raise _error(403, "You do not have permission to view this project's configuration.")
    scheme = await perms.scheme_for_project(db, project.id)
    return await _scheme_json(db, await _load_scheme(db, scheme.id), _expands(expand))


@router.put("/project/{projectKeyOrId}/permissionscheme")
async def assign_project_scheme(
    projectKeyOrId: str,
    body: dict = Body(...),
    expand: str | None = None,
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    project = await _browsable_project(db, projectKeyOrId)
    scheme_id = body.get("id")
    if not isinstance(scheme_id, int):
        raise _error(400, "", {"id": "The permission scheme id is required."})
    scheme = await _scheme_or_404(db, scheme_id)
    await perms.assign_scheme(db, project, scheme)
    return await _scheme_json(db, scheme, _expands(expand))


# ---------------------------------------------------------------------------
# Permission queries
# ---------------------------------------------------------------------------


def _permission_entry(key: str) -> dict:
    name, description = perms.PROJECT_PERMISSIONS.get(key) or perms.GLOBAL_PERMISSIONS[key]
    return {
        "id": _PERMISSION_IDS[key],
        "key": key,
        "name": name,
        "type": "PROJECT" if key in perms.PROJECT_PERMISSIONS else "GLOBAL",
        "description": description,
    }


@router.get("/mypermissions")
async def my_permissions(
    permissions: str | None = Query(None),
    projectKey: str | None = None,
    projectId: str | None = None,
    issueKey: str | None = None,
    issueId: str | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """The same evaluator as actual authorization (Jira Cloud contract)."""
    keys = [k.strip() for k in (permissions or "").split(",") if k.strip()]
    if not keys:
        raise _error(400, "The permissions parameter is required.")
    unknown = [k for k in keys if k not in _PERMISSION_IDS]
    if unknown:
        raise _error(400, f"Permission {unknown[0]} does not exist.")

    project_ids: list[int] | None
    if issueKey or issueId:
        issue = await issue_service.get_issue(db, issueKey or issueId)
        if issue is None:
            raise _error(404, "Issue does not exist or you do not have permission to see it.")
        project_ids = [issue.project_id]
    elif projectKey or projectId:
        project = await project_service.get_project(db, projectKey or projectId)
        if project is None:
            raise _error(404, f"No project could be found with key '{projectKey or projectId}'.")
        project_ids = [project.id]
    else:
        project_ids = None  # global context: held in any project

    strict = get_settings().AUTH_MODE == "strict"
    admin = await auth_service.is_admin(db, current_user) if strict else True
    ctx = perms.current_context()
    if project_ids is None and ctx is not None and not ctx.unrestricted and perms.enforcement_enabled():
        from jira_emulator.models.project import Project

        project_ids = list((await db.execute(select(Project.id))).scalars().all())

    result = {}
    for key in keys:
        entry = _permission_entry(key)
        if key in perms.GLOBAL_PERMISSIONS:
            have = admin if key in ("ADMINISTER", "SYSTEM_ADMIN") else True
        elif not perms.enforcement_enabled() or ctx.unrestricted:
            # Enforcement off keeps the legacy answer: every authenticated
            # user holds every project permission. With enforcement on and
            # no context the evaluation below answers False (fail closed).
            have = True
        else:
            have = False
            for pid in project_ids or []:
                if await ctx.has(db, pid, key):
                    have = True
                    break
        entry["havePermission"] = have
        result[key] = entry
    return {"permissions": result}


@router.get("/permissions")
async def all_permissions(_admin: User = Depends(require_admin)):
    return {"permissions": {key: _permission_entry(key) for key in _ALL_KEYS}}


@router.post("/permissions/project")
async def permitted_projects(
    body: dict = Body(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    keys = body.get("permissions")
    if not isinstance(keys, list) or not keys:
        raise _error(400, "", {"permissions": "At least one project permission is required."})
    for key in keys:
        if key not in perms.PROJECT_PERMISSIONS:
            raise _error(400, f"Project permission {key} does not exist.")
    projects = await perms.projects_with_all(db, current_user, keys)
    return {"projects": [{"id": p.id, "key": p.key} for p in projects]}
