"""Issue service: CRUD operations and Jira-format response building."""

from datetime import datetime

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from jira_emulator.adf import adf_to_text, is_adf, serialize_adf, text_to_adf
from jira_emulator.description_limits import validate_description, validate_description_update_ops
from jira_emulator.models.attachment import Attachment
from jira_emulator.models.comment import Comment
from jira_emulator.models.component import Component, IssueComponent
from jira_emulator.models.custom_field import CustomField, IssueCustomFieldValue
from jira_emulator.models.issue import Issue
from jira_emulator.models.issue_history import IssueHistory
from jira_emulator.models.issue_type import IssueType
from jira_emulator.models.label import Label
from jira_emulator.models.link import IssueLink
from jira_emulator.models.priority import Priority
from jira_emulator.models.project import Project, ProjectWorkflow
from jira_emulator.models.resolution import Resolution
from jira_emulator.models.status import Status
from jira_emulator.models.user import User
from jira_emulator.models.version import IssueAffectsVersion, IssueFixVersion, Version
from jira_emulator.models.watcher import Watcher
from jira_emulator.models.workflow import Workflow, WorkflowTransition
from jira_emulator.services import history_service, user_service


def _infer_custom_field_type(value):
    """Infer the custom field storage type from a Python value."""
    if isinstance(value, (dict, list)):
        return "multiselect"
    if isinstance(value, (int, float)):
        return "number"
    return "string"


async def next_link_sequence(db: AsyncSession, source_issue_id: int) -> int:
    """Return the sequence for a new link from *source_issue_id*.

    New links go after the source issue's existing links. Deleting a link
    leaves the others' sequences alone, so this uses the highest value
    rather than a count to avoid duplicates.
    """
    highest = (
        await db.execute(select(func.max(IssueLink.sequence)).where(IssueLink.inward_issue_id == source_issue_id))
    ).scalar_one_or_none()
    return 0 if highest is None else highest + 1


async def _get_or_create_custom_field(db: AsyncSession, field_id: str, value):
    """Look up a CustomField by field_id; auto-create if missing."""
    result = await db.execute(select(CustomField).where(CustomField.field_id == field_id))
    cf = result.scalar_one_or_none()
    if cf is None:
        cf = CustomField(
            field_id=field_id,
            name=field_id,
            field_type=_infer_custom_field_type(value),
        )
        db.add(cf)
        await db.flush()
    return cf


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _format_datetime(dt: datetime | None) -> str | None:
    """Format a datetime as Jira-style ``2026-01-15T10:30:00.000+0000``."""
    if dt is None:
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}+0000"


def _format_user(user: User | None, base_url: str) -> dict | None:
    """Return a Jira UserRef dict or ``None``."""
    if user is None:
        return None
    return {
        "self": f"{base_url}/rest/api/2/user?username={user.username}",
        "name": user.username,
        "key": user.username,
        "emailAddress": user.email or "",
        "displayName": user.display_name,
        "active": user.active,
        "timeZone": "UTC",
    }


_IMAGE_MIME_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/svg+xml", "image/bmp", "image/tiff"}


def _format_attachments(issue: "Issue", base_url: str) -> list[dict]:
    """Format the attachments list for an issue response."""
    result = []
    for att in issue.attachments:
        is_image = att.mime_type in _IMAGE_MIME_TYPES
        entry = {
            "self": f"{base_url}/rest/api/2/attachment/{att.id}",
            "id": str(att.id),
            "filename": att.filename,
            "author": _format_user(att.author, base_url),
            "created": _format_datetime(att.created_at),
            "size": att.size,
            "mimeType": att.mime_type,
            "content": f"{base_url}/rest/api/2/attachment/content/{att.id}",
        }
        if is_image:
            entry["thumbnail"] = f"{base_url}/rest/api/2/attachment/thumbnail/{att.id}"
        result.append(entry)
    return result


def _format_rich_field(value: str | None, api_version: int) -> str | dict | None:
    """Format a rich-text field (description / comment body) for the response.

    * v3: return an ADF dict (wrapping plain text if needed).
    * v2: return plain text (extracting from stored ADF if needed).
    """
    if api_version == 3:
        return text_to_adf(value)
    # v2
    if value is not None and is_adf(value):
        return adf_to_text(value)
    return value


def _status_category_for(category: str) -> dict:
    """Map a Status.category value to Jira's statusCategory object."""
    mapping = {
        "new": {"self": "", "id": 2, "key": "new", "colorName": "blue-gray", "name": "To Do"},
        "indeterminate": {"self": "", "id": 4, "key": "indeterminate", "colorName": "yellow", "name": "In Progress"},
        "done": {"self": "", "id": 3, "key": "done", "colorName": "green", "name": "Done"},
    }
    return mapping.get(category, mapping["new"])


# ---------------------------------------------------------------------------
# Eager-loading helper
# ---------------------------------------------------------------------------


def _issue_load_options():
    """Return selectinload options that eagerly fetch every Issue relationship."""
    return [
        selectinload(Issue.project),
        selectinload(Issue.status),
        selectinload(Issue.priority),
        selectinload(Issue.issue_type),
        selectinload(Issue.assignee),
        selectinload(Issue.reporter),
        selectinload(Issue.resolution),
        selectinload(Issue.parent).selectinload(Issue.issue_type),
        selectinload(Issue.children).selectinload(Issue.status),
        selectinload(Issue.children).selectinload(Issue.priority),
        selectinload(Issue.children).selectinload(Issue.issue_type),
        selectinload(Issue.labels),
        selectinload(Issue.comments).selectinload(Comment.author),
        selectinload(Issue.component_associations).selectinload(IssueComponent.component),
        selectinload(Issue.fix_version_associations).selectinload(IssueFixVersion.version),
        selectinload(Issue.affects_version_associations).selectinload(IssueAffectsVersion.version),
        selectinload(Issue.custom_field_values).selectinload(IssueCustomFieldValue.custom_field),
        selectinload(Issue.watchers).selectinload(Watcher.user),
        selectinload(Issue.outward_links).selectinload(IssueLink.link_type),
        selectinload(Issue.outward_links).selectinload(IssueLink.inward_issue),
        selectinload(Issue.inward_links).selectinload(IssueLink.link_type),
        selectinload(Issue.inward_links).selectinload(IssueLink.outward_issue),
        selectinload(Issue.history_entries).selectinload(IssueHistory.author),
        selectinload(Issue.attachments).selectinload(Attachment.author),
        selectinload(Issue.properties),
    ]


# ---------------------------------------------------------------------------
# get_issue
# ---------------------------------------------------------------------------


async def _require_project_admin(db: AsyncSession, project_id: int) -> None:
    """Creating a component or version from issue fields is project administration."""
    from jira_emulator.services import permission_service as perms

    await perms.require(
        db,
        project_id,
        perms.ADMINISTER_PROJECTS,
        "Only a project administrator can create components and versions; use existing ones.",
    )


async def get_issue(db: AsyncSession, issue_id_or_key: str) -> Issue | None:
    """Retrieve a single issue by key (e.g. ``RHAIRFE-42``) or numeric id.

    With project permissions enforced, an issue the current user cannot
    browse is reported as missing, so every caller answers 404 the way Jira
    Cloud does and never reveals that the key exists.
    """
    stmt = select(Issue).options(*_issue_load_options())

    if "-" in str(issue_id_or_key):
        issue = (await db.execute(stmt.where(Issue.key == issue_id_or_key))).scalar_one_or_none()
    else:
        try:
            numeric_id = int(issue_id_or_key)
        except ValueError:
            return None
        issue = (await db.execute(stmt.where(Issue.id == numeric_id))).scalar_one_or_none()

    if issue is not None:
        from jira_emulator.services.permission_service import can_browse

        if not await can_browse(db, issue.project_id):
            return None
    return issue


# ---------------------------------------------------------------------------
# create_issue
# ---------------------------------------------------------------------------


async def create_issue(
    db: AsyncSession,
    fields: dict,
    current_user: User,
) -> Issue:
    """Create a new issue from the Jira-style *fields* dict.

    Raises ``ValueError`` when the project or issue type cannot be resolved.
    """

    # Validate before resolving or allocating anything so a rejected create
    # cannot mutate the issue sequence, issue table, or history.
    validate_description(fields.get("description"))

    # -- project --
    project_data = fields.get("project", {})
    project_key = project_data.get("key")
    if not project_key:
        raise ValueError("fields.project.key is required")

    result = await db.execute(select(Project).where(Project.key == project_key))
    project = result.scalar_one_or_none()
    from jira_emulator.services import permission_service as perms

    # Jira Cloud needs Browse projects and Create issues in the target
    # project. An unbrowsable project is reported as missing.
    if project is None or not await perms.can_browse(db, project.id):
        raise ValueError(f"Project '{project_key}' not found")
    await perms.require(db, project.id, perms.CREATE_ISSUES)
    if (fields.get("assignee") or {}).get("name"):
        await perms.require(db, project.id, perms.ASSIGN_ISSUES)
    if (fields.get("reporter") or {}).get("name") not in (None, "", current_user.username):
        await perms.require(
            db, project.id, "MODIFY_REPORTER", "You do not have permission to set the reporter of an issue."
        )

    # -- issue type --
    issue_type_data = fields.get("issuetype", {})
    issue_type_name = issue_type_data.get("name")
    if not issue_type_name:
        raise ValueError("fields.issuetype.name is required")

    result = await db.execute(select(IssueType).where(IssueType.name == issue_type_name))
    issue_type = result.scalar_one_or_none()
    if issue_type is None:
        raise ValueError(f"Issue type '{issue_type_name}' not found")

    # -- allocate key --
    # Reserve the number in one write statement. The upsert also creates a
    # missing sequence and repairs one that is behind explicitly imported
    # issue keys. SQLite serializes these writes, so concurrent sessions cannot
    # observe and reserve the same value.
    prefix = f"{project.key}-"
    result = await db.execute(
        text(
            """
            INSERT INTO issue_sequences (project_id, next_number)
            VALUES (
                :project_id,
                COALESCE(
                    (SELECT MAX(CAST(SUBSTR(key, :suffix_start) AS INTEGER))
                     FROM issues WHERE project_id = :project_id),
                    0
                ) + 2
            )
            ON CONFLICT(project_id) DO UPDATE SET
                next_number = MAX(
                    issue_sequences.next_number,
                    COALESCE(
                        (SELECT MAX(CAST(SUBSTR(key, :suffix_start) AS INTEGER))
                         FROM issues WHERE project_id = :project_id),
                        0
                    ) + 1
                ) + 1
            RETURNING next_number - 1
            """
        ),
        {"project_id": project.id, "suffix_start": len(prefix) + 1},
    )
    issue_number = result.scalar_one()
    issue_key = f"{project.key}-{issue_number}"

    # -- assignee --
    assignee: User | None = None
    assignee_data = fields.get("assignee")
    if assignee_data and assignee_data.get("name"):
        assignee = await user_service.resolve_user_reference(
            db,
            display_name=assignee_data.get("displayName") or assignee_data["name"],
            username=assignee_data["name"],
        )

    # -- reporter --
    reporter: User = current_user
    reporter_data = fields.get("reporter")
    if reporter_data and reporter_data.get("name"):
        reporter = await user_service.resolve_user_reference(
            db,
            display_name=reporter_data.get("displayName") or reporter_data["name"],
            username=reporter_data["name"],
        )

    # -- priority --
    priority: Priority | None = None
    priority_data = fields.get("priority")
    if priority_data and priority_data.get("name"):
        result = await db.execute(select(Priority).where(Priority.name == priority_data["name"]))
        priority = result.scalar_one_or_none()

    # -- initial status (via project workflow) --
    status: Status | None = None

    # Look up the project's workflow association
    # First try specific issue type, then fallback to default (issue_type_id IS NULL)
    result = await db.execute(
        select(ProjectWorkflow)
        .options(
            selectinload(ProjectWorkflow.workflow)
            .selectinload(Workflow.transitions)
            .selectinload(WorkflowTransition.from_status),
        )
        .where(
            ProjectWorkflow.project_id == project.id,
            (ProjectWorkflow.issue_type_id == issue_type.id) | (ProjectWorkflow.issue_type_id.is_(None)),
        )
        .order_by(ProjectWorkflow.issue_type_id.desc())  # prefer specific match
    )
    pw = result.scalars().first()

    if pw and pw.workflow and pw.workflow.transitions:
        # Find the first transition that has a from_status (i.e. the initial state)
        for t in pw.workflow.transitions:
            if t.from_status is not None:
                status = t.from_status
                break

    if status is None:
        # Fallback: look up a status named "New"
        result = await db.execute(select(Status).where(Status.name == "New"))
        status = result.scalar_one_or_none()

    if status is None:
        raise ValueError("Cannot determine initial status for issue")

    # -- parent --
    parent_id: int | None = None
    parent_data = fields.get("parent")
    if parent_data and parent_data.get("key"):
        parent_issue = await get_issue(db, parent_data["key"])
        if parent_issue:
            parent_id = parent_issue.id

    # -- build Issue --
    now = datetime.utcnow()
    issue = Issue(
        key=issue_key,
        project_id=project.id,
        issue_type_id=issue_type.id,
        summary=fields.get("summary", ""),
        description=serialize_adf(fields.get("description")),
        status_id=status.id,
        priority_id=priority.id if priority else None,
        assignee_id=assignee.id if assignee else None,
        reporter_id=reporter.id if reporter else None,
        parent_id=parent_id,
        created_at=now,
        updated_at=now,
    )
    db.add(issue)
    await db.flush()  # get issue.id

    # -- labels --
    seen_labels: set[str] = set()
    for label_text in fields.get("labels", []):
        if label_text not in seen_labels:
            db.add(Label(issue_id=issue.id, label=label_text))
            seen_labels.add(label_text)

    # -- components --
    seen_components: set[str] = set()
    for comp_data in fields.get("components", []):
        comp_name = comp_data.get("name")
        if not comp_name or comp_name in seen_components:
            continue
        seen_components.add(comp_name)
        # Look up existing component on the project
        result = await db.execute(
            select(Component).where(
                Component.project_id == project.id,
                Component.name == comp_name,
            )
        )
        component = result.scalar_one_or_none()
        if component is None:
            await _require_project_admin(db, project.id)
            component = Component(project_id=project.id, name=comp_name)
            db.add(component)
            await db.flush()
        db.add(IssueComponent(issue_id=issue.id, component_id=component.id))

    # -- fix versions --
    for fv_data in fields.get("fixVersions", []):
        fv_name = fv_data.get("name")
        if not fv_name:
            continue
        result = await db.execute(
            select(Version).where(
                Version.project_id == project.id,
                Version.name == fv_name,
            )
        )
        version = result.scalar_one_or_none()
        if version is None:
            await _require_project_admin(db, project.id)
            version = Version(project_id=project.id, name=fv_name)
            db.add(version)
            await db.flush()
        db.add(IssueFixVersion(issue_id=issue.id, version_id=version.id))

    # -- affects versions --
    for av_data in fields.get("versions", []):
        av_name = av_data.get("name")
        if not av_name:
            continue
        result = await db.execute(
            select(Version).where(
                Version.project_id == project.id,
                Version.name == av_name,
            )
        )
        version = result.scalar_one_or_none()
        if version is None:
            await _require_project_admin(db, project.id)
            version = Version(project_id=project.id, name=av_name)
            db.add(version)
            await db.flush()
        db.add(IssueAffectsVersion(issue_id=issue.id, version_id=version.id))

    # -- custom fields (auto-creates field definition if unknown) --
    for field_key, field_value in fields.items():
        if not field_key.startswith("customfield_"):
            continue
        cf = await _get_or_create_custom_field(db, field_key, field_value)

        cfv = IssueCustomFieldValue(issue_id=issue.id, custom_field_id=cf.id)

        if cf.field_type == "number":
            try:
                cfv.value_number = float(field_value) if field_value is not None else None
            except (TypeError, ValueError):
                cfv.value_string = str(field_value)
        elif cf.field_type == "date":
            cfv.value_string = str(field_value) if field_value is not None else None
        elif cf.field_type in ("select", "multiselect"):
            import json

            if isinstance(field_value, (dict, list)):
                cfv.value_json = json.dumps(field_value)
            else:
                cfv.value_string = str(field_value) if field_value is not None else None
        else:
            cfv.value_string = str(field_value) if field_value is not None else None

        db.add(cfv)

    await db.flush()
    return issue


# ---------------------------------------------------------------------------
# update_issue
# ---------------------------------------------------------------------------


async def update_issue(
    db: AsyncSession,
    issue_id_or_key: str,
    fields: dict | None = None,
    update_ops: dict | None = None,
    author_id: int | None = None,
) -> Issue:
    """Update an existing issue.

    *fields* is a dict of field-name -> new-value (full replacement).
    *update_ops* follows the Jira ``update`` payload semantics (add/remove/set).
    *author_id* is the user id to attribute changes to in the changelog.

    Raises ``ValueError`` if the issue is not found.
    """
    issue = await get_issue(db, issue_id_or_key)
    if issue is None:
        raise ValueError(f"Issue '{issue_id_or_key}' not found")

    from jira_emulator.services import permission_service as perms

    await perms.require(db, issue.project_id, perms.EDIT_ISSUES)

    def _changes(name: str, current: User | None) -> bool:
        if update_ops and name in update_ops:
            return True
        if not fields or name not in fields:
            return False
        wanted = (fields[name] or {}).get("name") if isinstance(fields[name], dict) else fields[name]
        return (wanted or None) != (current.username if current else None)

    if update_ops and "comment" in update_ops:
        await perms.require(db, issue.project_id, perms.ADD_COMMENTS)
    if _changes("assignee", issue.assignee):
        await perms.require(db, issue.project_id, perms.ASSIGN_ISSUES)
    if _changes("reporter", issue.reporter):
        await perms.require(
            db, issue.project_id, "MODIFY_REPORTER", "You do not have permission to set the reporter of an issue."
        )

    # Validate all possible description writes before applying any other field
    # or recording any history entry. This keeps a rejected update atomic from
    # the caller's perspective.
    if fields and "description" in fields:
        validate_description(fields["description"])
    validate_description_update_ops(update_ops)

    if fields:
        await _apply_field_updates(db, issue, fields, author_id=author_id)

    if update_ops:
        await _apply_update_ops(db, issue, update_ops, author_id=author_id)

    issue.updated_at = datetime.utcnow()
    await db.flush()
    return issue


async def _apply_field_updates(
    db: AsyncSession,
    issue: Issue,
    fields: dict,
    *,
    author_id: int | None = None,
) -> None:
    """Apply simple field-level updates to *issue*."""

    if "summary" in fields:
        old = issue.summary
        new = fields["summary"]
        if old != new:
            issue.summary = new
            await history_service.record_change(
                db,
                issue.id,
                author_id,
                "summary",
                old,
                None,
                new,
                None,
            )

    if "description" in fields:
        old = issue.description
        new = serialize_adf(fields["description"])
        if old != new:
            issue.description = new
            await history_service.record_change(
                db,
                issue.id,
                author_id,
                "description",
                old,
                None,
                new,
                None,
            )

    # priority
    if "priority" in fields:
        old_name = issue.priority.name if issue.priority else None
        old_id = str(issue.priority_id) if issue.priority_id else None
        priority_data = fields["priority"]
        if priority_data and priority_data.get("name"):
            result = await db.execute(select(Priority).where(Priority.name == priority_data["name"]))
            priority = result.scalar_one_or_none()
            if priority:
                issue.priority_id = priority.id
                if old_name != priority.name:
                    await history_service.record_change(
                        db,
                        issue.id,
                        author_id,
                        "priority",
                        old_name,
                        old_id,
                        priority.name,
                        str(priority.id),
                    )
        else:
            issue.priority_id = None
            if old_name is not None:
                await history_service.record_change(
                    db,
                    issue.id,
                    author_id,
                    "priority",
                    old_name,
                    old_id,
                    None,
                    None,
                )

    # assignee
    if "assignee" in fields:
        old_name = issue.assignee.display_name if issue.assignee else None
        old_id = issue.assignee.username if issue.assignee else None
        assignee_data = fields["assignee"]
        if assignee_data and assignee_data.get("name"):
            assignee = await user_service.resolve_user_reference(
                db,
                display_name=assignee_data.get("displayName") or assignee_data["name"],
                username=assignee_data["name"],
            )
            issue.assignee_id = assignee.id
            if old_id != assignee.username:
                await history_service.record_change(
                    db,
                    issue.id,
                    author_id,
                    "assignee",
                    old_name,
                    old_id,
                    assignee.display_name,
                    assignee.username,
                )
        else:
            issue.assignee_id = None
            if old_id is not None:
                await history_service.record_change(
                    db,
                    issue.id,
                    author_id,
                    "assignee",
                    old_name,
                    old_id,
                    None,
                    None,
                )

    # reporter
    if "reporter" in fields:
        old_name = issue.reporter.display_name if issue.reporter else None
        old_id = issue.reporter.username if issue.reporter else None
        reporter_data = fields["reporter"]
        if reporter_data and reporter_data.get("name"):
            reporter = await user_service.resolve_user_reference(
                db,
                display_name=reporter_data.get("displayName") or reporter_data["name"],
                username=reporter_data["name"],
            )
            issue.reporter_id = reporter.id
            if old_id != reporter.username:
                await history_service.record_change(
                    db,
                    issue.id,
                    author_id,
                    "reporter",
                    old_name,
                    old_id,
                    reporter.display_name,
                    reporter.username,
                )

    # resolution
    if "resolution" in fields:
        old_name = issue.resolution.name if issue.resolution else None
        old_id = str(issue.resolution_id) if issue.resolution_id else None
        resolution_data = fields["resolution"]
        if resolution_data and resolution_data.get("name"):
            result = await db.execute(select(Resolution).where(Resolution.name == resolution_data["name"]))
            resolution = result.scalar_one_or_none()
            if resolution:
                issue.resolution_id = resolution.id
                issue.resolved_at = datetime.utcnow()
                if old_name != resolution.name:
                    await history_service.record_change(
                        db,
                        issue.id,
                        author_id,
                        "resolution",
                        old_name,
                        old_id,
                        resolution.name,
                        str(resolution.id),
                    )
        else:
            issue.resolution_id = None
            issue.resolved_at = None
            if old_name is not None:
                await history_service.record_change(
                    db,
                    issue.id,
                    author_id,
                    "resolution",
                    old_name,
                    old_id,
                    None,
                    None,
                )

    # labels (full replacement)
    if "labels" in fields:
        old_labels = sorted(lbl.label for lbl in issue.labels)
        new_labels = sorted(fields["labels"])
        # Delete existing labels
        for lbl in list(issue.labels):
            await db.delete(lbl)
        await db.flush()
        seen = set()
        for label_text in fields["labels"]:
            if label_text not in seen:
                db.add(Label(issue_id=issue.id, label=label_text))
                seen.add(label_text)
        if old_labels != new_labels:
            await history_service.record_change(
                db,
                issue.id,
                author_id,
                "labels",
                " ".join(old_labels) if old_labels else None,
                None,
                " ".join(new_labels) if new_labels else None,
                None,
            )

    # components (full replacement)
    if "components" in fields:
        for ca in list(issue.component_associations):
            await db.delete(ca)
        await db.flush()
        seen_components: set[str] = set()
        for comp_data in fields["components"]:
            comp_name = comp_data.get("name")
            if not comp_name or comp_name in seen_components:
                continue
            seen_components.add(comp_name)
            result = await db.execute(
                select(Component).where(
                    Component.project_id == issue.project_id,
                    Component.name == comp_name,
                )
            )
            component = result.scalar_one_or_none()
            if component is None:
                await _require_project_admin(db, issue.project_id)
                component = Component(project_id=issue.project_id, name=comp_name)
                db.add(component)
                await db.flush()
            db.add(IssueComponent(issue_id=issue.id, component_id=component.id))

    # fixVersions (full replacement)
    if "fixVersions" in fields:
        for fva in list(issue.fix_version_associations):
            await db.delete(fva)
        await db.flush()
        for fv_data in fields["fixVersions"]:
            fv_name = fv_data.get("name")
            if not fv_name:
                continue
            result = await db.execute(
                select(Version).where(
                    Version.project_id == issue.project_id,
                    Version.name == fv_name,
                )
            )
            version = result.scalar_one_or_none()
            if version is None:
                await _require_project_admin(db, issue.project_id)
                version = Version(project_id=issue.project_id, name=fv_name)
                db.add(version)
                await db.flush()
            db.add(IssueFixVersion(issue_id=issue.id, version_id=version.id))

    # affects versions (full replacement)
    if "versions" in fields:
        for ava in list(issue.affects_version_associations):
            await db.delete(ava)
        await db.flush()
        for av_data in fields["versions"]:
            av_name = av_data.get("name")
            if not av_name:
                continue
            result = await db.execute(
                select(Version).where(
                    Version.project_id == issue.project_id,
                    Version.name == av_name,
                )
            )
            version = result.scalar_one_or_none()
            if version is None:
                await _require_project_admin(db, issue.project_id)
                version = Version(project_id=issue.project_id, name=av_name)
                db.add(version)
                await db.flush()
            db.add(IssueAffectsVersion(issue_id=issue.id, version_id=version.id))

    # custom fields (auto-creates field definition if unknown)
    for field_key, field_value in fields.items():
        if not field_key.startswith("customfield_"):
            continue
        cf = await _get_or_create_custom_field(db, field_key, field_value)

        # Find existing value or create new
        result = await db.execute(
            select(IssueCustomFieldValue).where(
                IssueCustomFieldValue.issue_id == issue.id,
                IssueCustomFieldValue.custom_field_id == cf.id,
            )
        )
        cfv = result.scalar_one_or_none()
        if cfv is None:
            cfv = IssueCustomFieldValue(issue_id=issue.id, custom_field_id=cf.id)
            db.add(cfv)

        # Clear all value columns first
        cfv.value_string = None
        cfv.value_number = None
        cfv.value_date = None
        cfv.value_json = None

        if field_value is not None:
            if cf.field_type == "number":
                try:
                    cfv.value_number = float(field_value)
                except (TypeError, ValueError):
                    cfv.value_string = str(field_value)
            elif cf.field_type == "date":
                cfv.value_string = str(field_value)
            elif cf.field_type in ("select", "multiselect"):
                import json

                if isinstance(field_value, (dict, list)):
                    cfv.value_json = json.dumps(field_value)
                else:
                    cfv.value_string = str(field_value)
            else:
                cfv.value_string = str(field_value)


async def _apply_update_ops(
    db: AsyncSession,
    issue: Issue,
    update_ops: dict,
    *,
    author_id: int | None = None,
) -> None:
    """Apply Jira ``update``-style operations (add/remove/set)."""

    # Description update operations are replacement operations. Validation is
    # performed in update_issue before any operation is applied.
    if "description" in update_ops:
        old = issue.description
        new = old
        for operation in update_ops["description"]:
            if isinstance(operation, dict) and "set" in operation:
                new = serialize_adf(operation["set"])
        if old != new:
            issue.description = new
            await history_service.record_change(
                db,
                issue.id,
                author_id,
                "description",
                old,
                None,
                new,
                None,
            )

    # labels
    if "labels" in update_ops:
        old_labels = sorted(lbl.label for lbl in issue.labels)
        for op in update_ops["labels"]:
            if "add" in op:
                existing = {lbl.label for lbl in issue.labels}
                if op["add"] not in existing:
                    db.add(Label(issue_id=issue.id, label=op["add"]))
            elif "remove" in op:
                for lbl in list(issue.labels):
                    if lbl.label == op["remove"]:
                        await db.delete(lbl)
            elif "set" in op:
                for lbl in list(issue.labels):
                    await db.delete(lbl)
                await db.flush()
                seen = set()
                for label_text in op["set"]:
                    if label_text not in seen:
                        db.add(Label(issue_id=issue.id, label=label_text))
                        seen.add(label_text)
        await db.flush()
        # Re-query to get current labels after ops
        result = await db.execute(select(Label).where(Label.issue_id == issue.id))
        new_labels = sorted(lbl.label for lbl in result.scalars().all())
        if old_labels != new_labels:
            await history_service.record_change(
                db,
                issue.id,
                author_id,
                "labels",
                " ".join(old_labels) if old_labels else None,
                None,
                " ".join(new_labels) if new_labels else None,
                None,
            )

    # components
    if "components" in update_ops:
        seen_added_components: set[str] = set()
        for op in update_ops["components"]:
            if "add" in op:
                comp_name = op["add"].get("name") if isinstance(op["add"], dict) else op["add"]
                if comp_name and comp_name not in seen_added_components:
                    seen_added_components.add(comp_name)
                    result = await db.execute(
                        select(Component).where(
                            Component.project_id == issue.project_id,
                            Component.name == comp_name,
                        )
                    )
                    component = result.scalar_one_or_none()
                    if component is None:
                        await _require_project_admin(db, issue.project_id)
                        component = Component(project_id=issue.project_id, name=comp_name)
                        db.add(component)
                        await db.flush()
                    existing = next(
                        (
                            ca
                            for ca in issue.component_associations
                            if ca.component_id == component.id or ca.component.name == comp_name
                        ),
                        None,
                    )
                    if existing is None:
                        db.add(IssueComponent(issue_id=issue.id, component_id=component.id))
            elif "remove" in op:
                comp_name = op["remove"].get("name") if isinstance(op["remove"], dict) else op["remove"]
                if comp_name:
                    for ca in list(issue.component_associations):
                        if ca.component.name == comp_name:
                            await db.delete(ca)

    # fixVersions
    if "fixVersions" in update_ops:
        for op in update_ops["fixVersions"]:
            if "add" in op:
                fv_name = op["add"].get("name") if isinstance(op["add"], dict) else op["add"]
                if fv_name:
                    result = await db.execute(
                        select(Version).where(
                            Version.project_id == issue.project_id,
                            Version.name == fv_name,
                        )
                    )
                    version = result.scalar_one_or_none()
                    if version is None:
                        await _require_project_admin(db, issue.project_id)
                        version = Version(project_id=issue.project_id, name=fv_name)
                        db.add(version)
                        await db.flush()
                    db.add(IssueFixVersion(issue_id=issue.id, version_id=version.id))
            elif "remove" in op:
                fv_name = op["remove"].get("name") if isinstance(op["remove"], dict) else op["remove"]
                if fv_name:
                    for fva in list(issue.fix_version_associations):
                        if fva.version.name == fv_name:
                            await db.delete(fva)
            elif "set" in op:
                for fva in list(issue.fix_version_associations):
                    await db.delete(fva)
                await db.flush()
                set_versions = op["set"]
                for fv_data in set_versions:
                    fv_name = fv_data.get("name") if isinstance(fv_data, dict) else fv_data
                    if not fv_name:
                        continue
                    result = await db.execute(
                        select(Version).where(
                            Version.project_id == issue.project_id,
                            Version.name == fv_name,
                        )
                    )
                    version = result.scalar_one_or_none()
                    if version is None:
                        await _require_project_admin(db, issue.project_id)
                        version = Version(project_id=issue.project_id, name=fv_name)
                        db.add(version)
                        await db.flush()
                    db.add(IssueFixVersion(issue_id=issue.id, version_id=version.id))

    # comment (add only)
    if "comment" in update_ops:
        for op in update_ops["comment"]:
            if "add" in op:
                comment_data = op["add"]
                raw_body = comment_data.get("body", "") if isinstance(comment_data, dict) else str(comment_data)
                body = serialize_adf(raw_body) or ""
                comment = Comment(issue_id=issue.id, body=body, author_id=author_id)
                db.add(comment)
                await db.flush()
                await history_service.record_change(
                    db,
                    issue.id,
                    author_id,
                    "Comment",
                    None,
                    None,
                    body,
                    str(comment.id),
                )


# ---------------------------------------------------------------------------
# delete_issue
# ---------------------------------------------------------------------------


async def delete_issue(db: AsyncSession, issue_id_or_key: str) -> bool:
    """Delete an issue.  Returns ``True`` if deleted, ``False`` if not found."""
    issue = await get_issue(db, issue_id_or_key)
    if issue is None:
        return False
    from jira_emulator.services import permission_service as perms

    await perms.require(db, issue.project_id, perms.DELETE_ISSUES)
    await db.delete(issue)
    await db.flush()
    return True


# ---------------------------------------------------------------------------
# format_changelog_histories
# ---------------------------------------------------------------------------


def format_changelog_histories(issue: Issue, base_url: str) -> list[dict]:
    """Return the issue's change history as Jira changelog histories, oldest first.

    Entries recorded by one author in the same second form one history, as
    one Jira edit does.  Used by ``expand=changelog`` and by
    ``GET /issue/{key}/changelog``.
    """
    changelog_histories: list[dict] = []
    history_entries = issue.history_entries if hasattr(issue, "history_entries") else []
    if history_entries:
        # Group entries by (author_id, created_at rounded to same second)
        from itertools import groupby

        def _group_key(entry: IssueHistory) -> tuple:
            ts = entry.created_at.replace(microsecond=0) if entry.created_at else None
            return (entry.author_id, ts)

        sorted_entries = sorted(history_entries, key=lambda e: (e.created_at, e.id))
        for _, group_iter in groupby(sorted_entries, key=_group_key):
            items_in_group = list(group_iter)
            first = items_in_group[0]
            changelog_histories.append(
                {
                    "id": str(first.id),
                    "author": _format_user(first.author, base_url),
                    "created": _format_datetime(first.created_at),
                    "items": [
                        {
                            "field": entry.field,
                            "fieldtype": entry.field_type,
                            "from": entry.from_id,
                            "fromString": entry.from_value,
                            "to": entry.to_id,
                            "toString": entry.to_value,
                        }
                        for entry in items_in_group
                    ],
                }
            )

    return changelog_histories


# ---------------------------------------------------------------------------
# format_issue_response
# ---------------------------------------------------------------------------


async def format_issue_response(
    issue: Issue,
    base_url: str,
    db: AsyncSession,
    fields_filter: list[str] | None = None,
    api_version: int = 2,
    expand: str | None = None,
) -> dict:
    """Build the full Jira REST-style JSON response for a single issue.

    If *fields_filter* is provided and is not ``["*all"]``, only the
    listed field names are included in the ``fields`` dict.
    """

    # -- project ref --
    project_ref = {
        "self": f"{base_url}/rest/api/2/project/{issue.project.id}",
        "id": str(issue.project.id),
        "key": issue.project.key,
        "name": issue.project.name,
        "projectTypeKey": issue.project.project_type_key,
    }

    # -- issue type ref --
    issue_type_ref = {
        "self": f"{base_url}/rest/api/2/issuetype/{issue.issue_type.id}",
        "id": str(issue.issue_type.id),
        "description": issue.issue_type.description or "",
        "iconUrl": issue.issue_type.icon_url or "",
        "name": issue.issue_type.name,
        "subtask": issue.issue_type.subtask,
    }

    # -- status ref --
    status_ref = {
        "self": f"{base_url}/rest/api/2/status/{issue.status.id}",
        "description": issue.status.description or "",
        "iconUrl": "",
        "name": issue.status.name,
        "id": str(issue.status.id),
        "statusCategory": _status_category_for(issue.status.category),
    }

    # -- priority ref --
    priority_ref = None
    if issue.priority:
        priority_ref = {
            "self": f"{base_url}/rest/api/2/priority/{issue.priority.id}",
            "iconUrl": issue.priority.icon_url or "",
            "name": issue.priority.name,
            "id": str(issue.priority.id),
        }

    # -- resolution ref --
    resolution_ref = None
    if issue.resolution:
        resolution_ref = {
            "self": f"{base_url}/rest/api/2/resolution/{issue.resolution.id}",
            "id": str(issue.resolution.id),
            "description": issue.resolution.description or "",
            "name": issue.resolution.name,
        }

    # -- labels --
    labels = [lbl.label for lbl in issue.labels]

    # -- components --
    components = [
        {
            "self": f"{base_url}/rest/api/2/component/{ca.component.id}",
            "id": str(ca.component.id),
            "name": ca.component.name,
            "description": ca.component.description or "",
        }
        for ca in issue.component_associations
    ]

    # -- fix versions --
    fix_versions = [
        {
            "self": f"{base_url}/rest/api/2/version/{fva.version.id}",
            "id": str(fva.version.id),
            "name": fva.version.name,
            "description": fva.version.description or "",
            "released": fva.version.released,
            "releaseDate": str(fva.version.release_date) if fva.version.release_date else None,
        }
        for fva in issue.fix_version_associations
    ]

    # -- affects versions --
    affects_versions = [
        {
            "self": f"{base_url}/rest/api/2/version/{ava.version.id}",
            "id": str(ava.version.id),
            "name": ava.version.name,
            "description": ava.version.description or "",
            "released": ava.version.released,
            "releaseDate": str(ava.version.release_date) if ava.version.release_date else None,
        }
        for ava in issue.affects_version_associations
    ]

    # -- comments --
    comment_list = []
    for c in issue.comments:
        cd = {
            "self": f"{base_url}/rest/api/2/issue/{issue.id}/comment/{c.id}",
            "id": str(c.id),
            "author": _format_user(c.author, base_url),
            "body": _format_rich_field(c.body, api_version),
            "updateAuthor": _format_user(c.author, base_url),
            "created": _format_datetime(c.created_at),
            "updated": _format_datetime(c.updated_at),
            "visibility": ({"type": c.visibility_type, "value": c.visibility_value} if c.visibility_type else None),
        }
        if c.parent_id is not None:
            cd["parentId"] = c.parent_id
        comment_list.append(cd)

    comment_section = {
        "comments": comment_list,
        "maxResults": len(comment_list),
        "total": len(comment_list),
        "startAt": 0,
    }

    # Related issues the user cannot browse are left out, as in Jira Cloud.
    from jira_emulator.services.permission_service import visible_project_ids

    visible = await visible_project_ids(db)

    def _visible(related) -> bool:
        return related is not None and (visible is None or related.project_id in visible)

    # -- issue links --
    issuelinks: list[dict] = []
    # outward_links: links where this issue is the stored outward side.
    # Real Jira returns the other issue under inwardIssue because, from the
    # current issue's perspective, the other issue is on the inward-labelled
    # side of the relationship (for example: current issue "is blocked by"
    # the other issue).
    for ol in issue.outward_links:
        if not _visible(ol.inward_issue):
            continue
        issuelinks.append(
            {
                "id": str(ol.id),
                "self": f"{base_url}/rest/api/2/issueLink/{ol.id}",
                "type": {
                    "id": str(ol.link_type.id),
                    "name": ol.link_type.name,
                    "inward": ol.link_type.inward_description or "",
                    "outward": ol.link_type.outward_description or "",
                    "self": f"{base_url}/rest/api/2/issueLinkType/{ol.link_type.id}",
                },
                "inwardIssue": {
                    "id": str(ol.inward_issue.id),
                    "key": ol.inward_issue.key,
                    "self": f"{base_url}/rest/api/2/issue/{ol.inward_issue.id}",
                    "fields": {
                        "summary": ol.inward_issue.summary,
                    },
                },
            }
        )
    # inward_links: links where this issue is the stored inward side.
    # Real Jira returns the other issue under outwardIssue because, from the
    # current issue's perspective, the other issue is on the outward-labelled
    # side of the relationship (for example: current issue "blocks" the other
    # issue).
    for il in issue.inward_links:
        if not _visible(il.outward_issue):
            continue
        issuelinks.append(
            {
                "id": str(il.id),
                "self": f"{base_url}/rest/api/2/issueLink/{il.id}",
                "type": {
                    "id": str(il.link_type.id),
                    "name": il.link_type.name,
                    "inward": il.link_type.inward_description or "",
                    "outward": il.link_type.outward_description or "",
                    "self": f"{base_url}/rest/api/2/issueLinkType/{il.link_type.id}",
                },
                "outwardIssue": {
                    "id": str(il.outward_issue.id),
                    "key": il.outward_issue.key,
                    "self": f"{base_url}/rest/api/2/issue/{il.outward_issue.id}",
                    "fields": {
                        "summary": il.outward_issue.summary,
                    },
                },
            }
        )

    # -- parent --
    parent_ref = None
    if issue.parent and _visible(issue.parent):
        parent_ref = {
            "id": str(issue.parent.id),
            "key": issue.parent.key,
            "self": f"{base_url}/rest/api/2/issue/{issue.parent.id}",
            "fields": {
                "summary": issue.parent.summary,
                "issuetype": {
                    "self": f"{base_url}/rest/api/2/issuetype/{issue.parent.issue_type_id}",
                    "id": str(issue.parent.issue_type_id),
                    "name": issue.parent.issue_type.name if issue.parent.issue_type else "",
                    "subtask": False,
                },
            },
        }

    # -- watchers --
    watcher_count = len(issue.watchers)

    # -- custom fields: gather all registered custom fields --
    result = await db.execute(select(CustomField).order_by(CustomField.field_id))
    all_custom_fields = list(result.scalars().all())

    # Build a map of custom_field_id -> IssueCustomFieldValue for this issue
    cf_value_map: dict[int, IssueCustomFieldValue] = {cfv.custom_field_id: cfv for cfv in issue.custom_field_values}

    custom_fields_dict: dict[str, object] = {}
    for cf in all_custom_fields:
        cfv = cf_value_map.get(cf.id)
        if cfv is None:
            custom_fields_dict[cf.field_id] = None
        elif cf.field_type == "number":
            custom_fields_dict[cf.field_id] = cfv.value_number
        elif cf.field_type in ("select", "multiselect") and cfv.value_json:
            import json

            try:
                custom_fields_dict[cf.field_id] = json.loads(cfv.value_json)
            except (json.JSONDecodeError, TypeError):
                custom_fields_dict[cf.field_id] = cfv.value_string
        else:
            custom_fields_dict[cf.field_id] = cfv.value_string

    # -- subtasks / children --
    subtasks_list = []
    if hasattr(issue, "children") and issue.children:
        for child in issue.children:
            if not _visible(child):
                continue
            child_type = {
                "self": f"{base_url}/rest/api/2/issuetype/{child.issue_type_id}",
                "id": str(child.issue_type_id),
                "name": child.issue_type.name if child.issue_type else "",
                "subtask": True,
            }
            child_status = None
            if child.status:
                child_status = {
                    "self": f"{base_url}/rest/api/2/status/{child.status.id}",
                    "name": child.status.name,
                    "id": str(child.status.id),
                    "statusCategory": _status_category_for(child.status.category),
                }
            child_priority = None
            if child.priority:
                child_priority = {
                    "self": f"{base_url}/rest/api/2/priority/{child.priority.id}",
                    "id": str(child.priority.id),
                    "name": child.priority.name,
                }
            subtasks_list.append(
                {
                    "id": str(child.id),
                    "key": child.key,
                    "self": f"{base_url}/rest/api/2/issue/{child.id}",
                    "fields": {
                        "summary": child.summary,
                        "issuetype": child_type,
                        "status": child_status,
                        "priority": child_priority,
                    },
                }
            )

    # -- due date --
    due_date_str = str(issue.due_date) if issue.due_date else None

    # -- build full fields dict --
    all_fields: dict[str, object] = {
        "issuetype": issue_type_ref,
        "project": project_ref,
        "summary": issue.summary,
        "description": _format_rich_field(issue.description, api_version),
        "status": status_ref,
        "priority": priority_ref,
        "resolution": resolution_ref,
        "assignee": _format_user(issue.assignee, base_url),
        "reporter": _format_user(issue.reporter, base_url),
        "creator": _format_user(issue.reporter, base_url),
        "labels": labels,
        "components": components,
        "fixVersions": fix_versions,
        "versions": affects_versions,
        "comment": comment_section,
        "issuelinks": issuelinks,
        "parent": parent_ref,
        "duedate": due_date_str,
        "created": _format_datetime(issue.created_at),
        "updated": _format_datetime(issue.updated_at),
        "resolutiondate": _format_datetime(issue.resolved_at),
        "watches": {
            "self": f"{base_url}/rest/api/2/issue/{issue.key}/watchers",
            "watchCount": watcher_count,
            "isWatching": False,
        },
        "subtasks": subtasks_list,
        "attachment": _format_attachments(issue, base_url),
        "worklog": {"startAt": 0, "maxResults": 20, "total": 0, "worklogs": []},
        "timetracking": {},
        "environment": None,
        "aggregatetimeoriginalestimate": None,
        "aggregatetimeestimate": None,
        "aggregatetimespent": None,
        "timeestimate": None,
        "timeoriginalestimate": None,
        "timespent": None,
        "votes": {
            "self": f"{base_url}/rest/api/2/issue/{issue.key}/votes",
            "votes": 0,
            "hasVoted": False,
        },
    }

    # Merge custom fields into the fields dict
    all_fields.update(custom_fields_dict)

    # -- apply fields filter --
    if fields_filter and fields_filter != ["*all"]:
        if fields_filter == ["*navigable"]:
            # Navigable fields are the standard display fields
            navigable = {
                "issuetype",
                "project",
                "summary",
                "description",
                "status",
                "priority",
                "resolution",
                "assignee",
                "reporter",
                "creator",
                "labels",
                "components",
                "fixVersions",
                "versions",
                "comment",
                "issuelinks",
                "parent",
                "duedate",
                "created",
                "updated",
                "resolutiondate",
                "watches",
                "subtasks",
            }
            filtered: dict[str, object] = {}
            for f in navigable:
                if f in all_fields:
                    filtered[f] = all_fields[f]
            all_fields = filtered
        else:
            filtered = {}
            for f in fields_filter:
                if f in all_fields:
                    filtered[f] = all_fields[f]
            all_fields = filtered

    # -- changelog --
    changelog_histories = format_changelog_histories(issue, base_url)

    changelog = {
        "startAt": 0,
        "maxResults": len(changelog_histories),
        "total": len(changelog_histories),
        "histories": changelog_histories,
    }

    response = {
        "expand": "renderedFields,names,schema,operations,editmeta,changelog",
        "id": str(issue.id),
        "self": f"{base_url}/rest/api/2/issue/{issue.id}",
        "key": issue.key,
        "fields": all_fields,
        "changelog": changelog,
    }

    expand_set = {e.strip().lower() for e in (expand or "").split(",")} if expand else set()
    if "properties" in expand_set:
        props = issue.properties if hasattr(issue, "properties") else []
        response["properties"] = {
            "keys": [
                {
                    "self": f"{base_url}/rest/api/2/issue/{issue.key}/properties/{p.key}",
                    "key": p.key,
                }
                for p in props
            ]
        }

    return response
