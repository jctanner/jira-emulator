"""Project service: list and get operations."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from jira_emulator.models.project import Project, ProjectIssueType


async def list_projects(db: AsyncSession) -> list[Project]:
    """All projects the current user may browse (all of them unless enforced)."""
    from jira_emulator.services.permission_service import visible_project_ids

    stmt = select(Project).order_by(Project.key)
    visible = await visible_project_ids(db)
    if visible is not None:
        stmt = stmt.where(Project.id.in_(sorted(visible)))
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def get_project(db: AsyncSession, key_or_id: str) -> Project | None:
    """Get a project the current user may browse by key or numeric id.

    Unbrowsable projects are reported as missing (Jira Cloud's 404).
    """
    project = await _get_project_unchecked(db, key_or_id)
    if project is not None:
        from jira_emulator.services.permission_service import can_browse

        if not await can_browse(db, project.id):
            return None
    return project


async def _get_project_unchecked(db: AsyncSession, key_or_id: str) -> Project | None:
    """Get project by key or numeric id."""
    stmt = select(Project).options(
        selectinload(Project.components),
        selectinload(Project.versions),
        selectinload(Project.issue_type_associations).selectinload(ProjectIssueType.issue_type),
    )
    # Try as key first
    result = await db.execute(stmt.where(Project.key == key_or_id))
    project = result.scalar_one_or_none()
    if project:
        return project

    # Try as numeric id
    try:
        pid = int(key_or_id)
        result = await db.execute(stmt.where(Project.id == pid))
        return result.scalar_one_or_none()
    except ValueError:
        return None
