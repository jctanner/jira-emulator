"""Regressions for the strict-auth / project-permission security review (CC-182)."""

import httpx
import pytest
from sqlalchemy import select

from tests.conftest import app_client
from tests.test_project_permissions import ADMIN, DRAFT, ENFORCED, STRICT_ADMIN_ENV, SUBMIT, _setup, basic

# The plain strict fixture (no enforcement) keeps the default bootstrap
# password, so its tests use their own header.
STRICT_ADMIN = basic("admin", "admin")


async def _grant(client: httpx.AsyncClient, scheme_id: int, account_id: str, *permissions: str) -> None:
    for permission in permissions:
        resp = await client.post(
            f"/rest/api/3/permissionscheme/{scheme_id}/permission",
            headers=ADMIN,
            json={"holder": {"type": "user", "parameter": account_id}, "permission": permission},
        )
        assert resp.status_code == 201, resp.text


@pytest.fixture()
async def enforced():
    async with app_client(**ENFORCED) as client:
        yield client, await _setup(client)


async def _login(client: httpx.AsyncClient, user: str, password: str) -> None:
    client.cookies.clear()
    assert (await client.post("/login", data={"username": user, "password": password})).status_code == 303


# --- account takeover chain -------------------------------------------------


async def test_self_password_change_needs_current_password_and_revokes_sessions(strict_client):
    await _login(strict_client, "admin", "admin")
    resp = await strict_client.put("/rest/api/2/myself/password", json={"password": "pwned"})
    assert resp.status_code == 403
    assert (await strict_client.get("/rest/api/2/myself", headers=STRICT_ADMIN)).status_code == 200
    resp = await strict_client.put(
        "/rest/api/2/myself/password", json={"password": "rotated", "currentPassword": "admin"}
    )
    assert resp.status_code == 204
    # The session that changed it is signed out too.
    assert (await strict_client.get("/rest/api/2/myself")).status_code == 401


async def test_uploaded_content_is_sandboxed(strict_client):
    key = (
        await strict_client.post(
            "/rest/api/2/issue",
            headers=STRICT_ADMIN,
            json={"fields": {"project": {"key": "TEST"}, "issuetype": {"name": "Task"}, "summary": "x"}},
        )
    ).json()["key"]
    up = await strict_client.post(
        f"/rest/api/2/issue/{key}/attachments",
        headers={**STRICT_ADMIN, "X-Atlassian-Token": "no-check"},
        files={"file": ("x.svg", b"<svg xmlns='http://www.w3.org/2000/svg' onload='alert(1)'/>", "image/svg+xml")},
    )
    att = up.json()[0]["id"]
    for path in [f"/rest/api/2/attachment/content/{att}", f"/rest/api/2/attachment/thumbnail/{att}"]:
        resp = await strict_client.get(path, headers=STRICT_ADMIN)
        assert resp.headers["x-content-type-options"] == "nosniff", path
        assert resp.headers["content-security-policy"] == "sandbox", path
    await _login(strict_client, "admin", "admin")
    view = await strict_client.get(f"/attachment/{att}/view")
    if view.headers.get("content-type", "").startswith("text/html") and "Content-Security-Policy" not in view.headers:
        # The markdown viewer template renders text attachments; raw files must be sandboxed.
        assert "<svg" not in view.text
    else:
        assert view.headers.get("content-security-policy") == "sandbox"


async def test_markdown_rendering_is_sanitized():
    """The page-side renderer passes HTML through an allowlist (exercised in a browser during review)."""
    from pathlib import Path

    base = (Path(__file__).parents[1] / "src/jira_emulator/web/templates/base.html").read_text()
    assert "el.innerHTML = sanitizeHtml(jiraWikiToHtml(text))" in base
    assert "el.innerHTML = sanitizeHtml(marked.parse(text))" in base


# --- permission bypasses ----------------------------------------------------


async def test_update_comment_needs_add_comments(enforced):
    client, data = enforced
    await _grant(client, data["scheme_id"], data["submit"], "EDIT_ISSUES")
    key = data["rfe"][1]
    resp = await client.put(
        f"/rest/api/2/issue/{key}", headers=SUBMIT, json={"update": {"comment": [{"add": {"body": "sneaky"}}]}}
    )
    assert resp.status_code == 403
    assert (await client.get(f"/rest/api/2/issue/{key}/comment", headers=ADMIN)).json()["total"] == 0


async def test_components_and_versions_from_issue_fields_need_project_admin(enforced):
    client, data = enforced
    await _grant(client, data["scheme_id"], data["submit"], "EDIT_ISSUES")
    key = data["rfe"][1]
    for fields in ({"components": [{"name": "evil-comp"}]}, {"fixVersions": [{"name": "evil-ver"}]}):
        assert (
            await client.put(f"/rest/api/2/issue/{key}", headers=SUBMIT, json={"fields": fields})
        ).status_code == 403
    resp = await client.post(
        "/rest/api/2/issue",
        headers=SUBMIT,
        json={
            "fields": {
                "project": {"key": "RHAIRFE"},
                "issuetype": {"name": "Feature Request"},
                "summary": "s",
                "versions": [{"name": "evil-av"}],
            }
        },
    )
    assert resp.status_code == 403
    project = (await client.get("/rest/api/2/project/RHAIRFE", headers=ADMIN)).json()
    assert project["components"] == [] and project["versions"] == []
    # An existing component can still be used.
    await client.post("/rest/api/2/component", headers=ADMIN, json={"name": "ok", "project": "RHAIRFE"})
    ok = await client.put(f"/rest/api/2/issue/{key}", headers=SUBMIT, json={"fields": {"components": [{"name": "ok"}]}})
    assert ok.status_code == 204


async def test_rollback_needs_the_permissions_of_the_fields_it_reverts(enforced):
    client, data = enforced
    await _grant(client, data["scheme_id"], data["submit"], "EDIT_ISSUES")
    key = data["rfe"][1]
    transitions = (await client.get(f"/rest/api/2/issue/{key}/transitions", headers=ADMIN)).json()["transitions"]
    from jira_emulator.database import get_session_factory
    from jira_emulator.models.issue_history import IssueHistory

    # A baseline history entry to roll back to.
    await client.put(f"/rest/api/2/issue/{key}", headers=ADMIN, json={"fields": {"summary": "baseline"}})
    async with get_session_factory()() as db:
        base_id = (await db.execute(select(IssueHistory.id).order_by(IssueHistory.id.desc()).limit(1))).scalar_one()
    await client.post(
        f"/rest/api/2/issue/{key}/transitions", headers=ADMIN, json={"transition": {"id": transitions[0]["id"]}}
    )
    await client.put(f"/rest/api/2/issue/{key}", headers=ADMIN, json={"fields": {"assignee": {"name": "admin"}}})
    before = (await client.get(f"/rest/api/2/issue/{key}", headers=ADMIN)).json()["fields"]

    await _login(client, "rfe-submit-bot", "submit-pw")
    resp = await client.post(f"/issue/{key}/rollback/{base_id}")
    assert resp.status_code == 403
    after = (await client.get(f"/rest/api/2/issue/{key}", headers=ADMIN)).json()["fields"]
    assert after["status"]["name"] == before["status"]["name"]
    assert after["assignee"]["name"] == "admin"


async def test_non_admins_cannot_create_users_implicitly(enforced):
    client, data = enforced
    await _grant(client, data["scheme_id"], data["submit"], "MANAGE_WATCHERS", "ASSIGN_ISSUES", "EDIT_ISSUES")
    key = data["rfe"][1]
    resp = await client.post(f"/rest/api/2/issue/{key}/watchers", headers=SUBMIT, content='"brand-new-user"')
    assert resp.status_code == 400
    resp = await client.put(
        f"/rest/api/2/issue/{key}", headers=SUBMIT, json={"fields": {"assignee": {"name": "ghost"}}}
    )
    assert resp.status_code in (400, 404)
    for name in ("brand-new-user", "ghost"):
        assert (await client.get(f"/rest/api/2/user?username={name}", headers=ADMIN)).status_code == 404
    # Existing users still work.
    assert (
        await client.post(f"/rest/api/2/issue/{key}/watchers", headers=SUBMIT, content='"admin"')
    ).status_code == 204


async def test_jql_parent_does_not_reveal_hidden_issues(enforced):
    client, data = enforced
    hidden = data["eng"][1]
    child = (
        await client.post(
            "/rest/api/2/issue",
            headers=ADMIN,
            json={
                "fields": {
                    "project": {"key": "RHAIRFE"},
                    "issuetype": {"name": "Feature Request"},
                    "summary": "child",
                    "parent": {"key": hidden},
                }
            },
        )
    ).json()["key"]
    admin = (await client.post("/rest/api/2/search", headers=ADMIN, json={"jql": f"parent = {hidden}"})).json()
    assert [i["key"] for i in admin["issues"]] == [child]
    for jql in (f"parent = {hidden}", "parent = RHOAIENG-999"):
        resp = await client.post("/rest/api/2/search", headers=DRAFT, json={"jql": jql})
        assert resp.json()["total"] == 0, jql


async def test_permitted_projects_require_browse(enforced):
    client, data = enforced
    # A grant without Browse in a scheme assigned to RHOAIENG.
    scheme = (
        await client.post(
            "/rest/api/3/permissionscheme",
            headers=ADMIN,
            json={
                "name": "eng",
                "permissions": [{"holder": {"type": "user", "parameter": data["draft"]}, "permission": "EDIT_ISSUES"}],
            },
        )
    ).json()["id"]
    await client.put("/rest/api/3/project/RHOAIENG/permissionscheme", headers=ADMIN, json={"id": scheme})
    resp = await client.post("/rest/api/2/permissions/project", headers=DRAFT, json={"permissions": ["EDIT_ISSUES"]})
    assert resp.json()["projects"] == []


# --- cookies, CORS, audit, webhooks, error pages -----------------------------


async def test_cookie_rest_writes_need_same_origin_and_cors_has_no_credentials(strict_client):
    await _login(strict_client, "admin", "admin")
    body = {"fields": {"project": {"key": "TEST"}, "issuetype": {"name": "Task"}, "summary": "csrf"}}
    resp = await strict_client.post("/rest/api/2/issue", json=body, headers={"Origin": "http://localhost:5000"})
    assert resp.status_code == 403 and resp.json()["errorMessages"] == ["XSRF check failed"]
    assert (
        await strict_client.post("/rest/api/2/issue", json=body, headers={"Origin": "http://testserver"})
    ).status_code == 201
    pre = await strict_client.get("/rest/api/2/myself", headers={"Origin": "http://localhost:5000"})
    assert pre.headers.get("access-control-allow-credentials") != "true"


async def test_request_audit_never_keeps_passwords(strict_client):
    await strict_client.post("/rest/auth/1/session", json={"username": "admin", "password": "admin"})
    await strict_client.post(
        "/rest/api/2/user",
        headers=STRICT_ADMIN,
        json={"name": "u1", "password": "top-secret-pw", "emailAddress": "u1@example.com", "displayName": "u1"},
    )
    entries = (await strict_client.get("/api/admin/requests", headers=STRICT_ADMIN)).json()
    text = str(entries)
    assert "top-secret-pw" not in text and '"password": "admin"' not in text and "redacted" in text


async def test_dynamic_webhooks_registered_before_enforcement_do_not_leak(tmp_path):
    from jira_emulator.database import get_session_factory
    from jira_emulator.models.webhook import WebhookOutbox

    url = f"sqlite+aiosqlite:///{tmp_path}/jira.db"
    async with app_client(**STRICT_ADMIN_ENV, DATABASE_URL=url, WEBHOOKS_ENABLED="true") as client:
        await _setup(client)
        resp = await client.post(
            "/rest/api/2/webhook",
            headers=DRAFT,
            json={
                "url": "https://example.test/hook",
                "webhooks": [{"jqlFilter": "", "events": ["jira:issue_created"]}],
            },
        )
        assert resp.status_code == 200, resp.text
    async with app_client(DATABASE_URL=url, **ENFORCED) as client:
        async with get_session_factory()() as db:
            await db.execute(WebhookOutbox.__table__.delete())
            await db.commit()
        for project, issuetype in (("RHOAIENG", "Task"), ("RHAIRFE", "Feature Request")):
            await client.post(
                "/rest/api/2/issue",
                headers=ADMIN,
                json={"fields": {"project": {"key": project}, "issuetype": {"name": issuetype}, "summary": "hook"}},
            )
        async with get_session_factory()() as db:
            payloads = [row.payload for row in (await db.execute(select(WebhookOutbox))).scalars()]
    assert len(payloads) == 1 and "RHAIRFE-" in payloads[0] and "RHOAIENG-" not in payloads[0]


async def test_web_error_pages_escape_input(strict_client):
    await _login(strict_client, "admin", "admin")
    resp = await strict_client.post("/issue/%3Cscript%3Ex%3C%2Fscript%3E/rollback/1")
    assert "<script>" not in resp.text


async def test_web_comment_parent_must_belong_to_the_issue(enforced):
    client, data = enforced
    other = (
        await client.post(f"/rest/api/2/issue/{data['eng'][0]}/comment", headers=ADMIN, json={"body": "hidden"})
    ).json()["id"]
    await _login(client, "admin", "admin-test-password")
    resp = await client.post(f"/issue/{data['rfe'][0]}/comment", data={"body": "reply", "parentId": other})
    assert resp.status_code == 400


async def test_rollback_with_a_foreign_history_id_is_a_404(enforced):
    """A history id from another (hidden) issue must look exactly like a missing one."""
    client, data = enforced
    from jira_emulator.database import get_session_factory
    from jira_emulator.models.issue_history import IssueHistory

    await client.post(
        f"/rest/api/3/permissionscheme/{data['scheme_id']}/permission",
        headers=ADMIN,
        json={"permission": "EDIT_ISSUES", "holder": {"type": "user", "parameter": data["submit"]}},
    )
    from jira_emulator.models.issue import Issue

    # Generate a history entry on the hidden issue (edits record history).
    await client.put(f"/rest/api/2/issue/{data['eng'][0]}", headers=ADMIN, json={"fields": {"summary": "edited"}})
    async with get_session_factory()() as db:
        hidden_id = (await db.execute(select(Issue.id).where(Issue.key == data["eng"][0]))).scalar_one()
        foreign = (
            await db.execute(select(IssueHistory.id).where(IssueHistory.issue_id == hidden_id).limit(1))
        ).scalar_one()
    await _login(client, "rfe-submit-bot", "submit-pw")
    foreign_resp = await client.post(f"/issue/{data['rfe'][0]}/rollback/{foreign}")
    missing_resp = await client.post(f"/issue/{data['rfe'][0]}/rollback/999999")
    assert foreign_resp.status_code == missing_resp.status_code == 404


async def test_strict_without_enforcement_does_not_create_users_implicitly(strict_client):
    """User management is admin-only in strict mode, with or without the flag."""
    from tests.test_strict_auth import _create_user

    await _create_user(strict_client, "alice")
    alice = basic("alice", "pw-" + "x" * 8)
    resp = await strict_client.post(
        "/rest/api/2/issue",
        headers=alice,
        json={
            "fields": {
                "project": {"key": "RHAIRFE"},
                "issuetype": {"name": "Task"},
                "summary": "names an unknown assignee",
                "assignee": {"name": "ghost-user"},
            }
        },
    )
    assert resp.status_code in (400, 403)
    assert (await strict_client.get("/rest/api/2/user?username=ghost-user", headers=STRICT_ADMIN)).status_code == 404


async def _dynamic_link_webhook(db, owner_id: int, url: str) -> None:
    """Insert a dynamic webhook subscribed to link events.

    The registration API does not offer ``issuelink_created`` to dynamic
    webhooks, so a legacy/imported registration is constructed directly —
    exactly the pre-enforcement state the delivery filter exists for.
    """
    import json as _json
    from datetime import datetime, timedelta

    from jira_emulator.models.webhook import Webhook

    db.add(
        Webhook(
            kind="dynamic",
            owner_user_id=owner_id,
            url=url,
            events=_json.dumps(["issuelink_created"]),
            jql_filter="",
            expires_at=datetime.utcnow() + timedelta(days=30),
        )
    )
    await db.flush()


async def test_webhook_link_events_do_not_leak_the_hidden_side(tmp_path):
    """A dynamic webhook owner who cannot browse one side gets no link event at all."""
    from jira_emulator.database import get_session_factory
    from jira_emulator.models.webhook import WebhookOutbox

    url = f"sqlite+aiosqlite:///{tmp_path}/jira.db"
    async with app_client(**STRICT_ADMIN_ENV, DATABASE_URL=url) as client:
        data = await _setup(client)
        # Find the admin user id for the positive control.
        async with get_session_factory()() as db:
            from jira_emulator.models.user import User

            admin_id = (await db.execute(select(User.id).where(User.username == "admin"))).scalar_one()
            await _dynamic_link_webhook(db, data["draft"], "https://example.test/draft-hook")
            await _dynamic_link_webhook(db, admin_id, "https://example.test/admin-hook")
            await db.commit()
    async with app_client(DATABASE_URL=url, **ENFORCED) as client:
        # _setup already links rfe[0] <-> eng[0]; use rfe[1] so this is a
        # fresh link (a duplicate link returns 201 without enqueuing).
        link = await client.post(
            "/rest/api/2/issueLink",
            headers=ADMIN,
            json={
                "type": {"name": "Blocks"},
                "inwardIssue": {"key": data["rfe"][1]},
                "outwardIssue": {"key": data["eng"][0]},
            },
        )
        assert link.status_code == 201, link.text
        async with get_session_factory()() as db:
            rows = list((await db.execute(select(WebhookOutbox))).scalars())
    # The draft bot (cannot browse RHOAIENG) receives nothing...
    assert all("draft-hook" not in row.url for row in rows), [row.url for row in rows]
    # ...while the unrestricted admin owner does: the outbox is not simply empty.
    assert any("admin-hook" in row.url for row in rows), [row.url for row in rows]


async def test_linking_requires_link_issues_in_both_projects(enforced):
    """Jira Cloud: link creation needs Link issues in every project involved."""
    client, data = enforced
    await client.post(
        f"/rest/api/3/permissionscheme/{data['scheme_id']}/permission",
        headers=ADMIN,
        json={"permission": "LINK_ISSUES", "holder": {"type": "user", "parameter": data["submit"]}},
    )
    # Give submit Browse on the default scheme too, so both sides are visible
    # and the denial can only come from the missing Link issues grant.
    schemes = (await client.get("/rest/api/3/permissionscheme", headers=ADMIN)).json()["permissionSchemes"]
    default_scheme = next(s["id"] for s in schemes if s["name"] == "Default Permission Scheme")
    await client.post(
        f"/rest/api/3/permissionscheme/{default_scheme}/permission",
        headers=ADMIN,
        json={"permission": "BROWSE_PROJECTS", "holder": {"type": "user", "parameter": data["submit"]}},
    )
    body = {"type": {"name": "Blocks"}, "inwardIssue": {"key": data["rfe"][0]}, "outwardIssue": {"key": data["eng"][0]}}
    # submit has Link issues on RHAIRFE only, not on RHOAIENG (default scheme).
    denied = await client.post("/rest/api/2/issueLink", headers=SUBMIT, json=body)
    assert denied.status_code == 403
    # An administrator (unrestricted) can link.
    allowed = await client.post("/rest/api/2/issueLink", headers=ADMIN, json=body)
    assert allowed.status_code == 201


async def test_delivery_recheck_uses_the_persisted_project_scope(enforced):
    """The outbox row's project scope drives delivery-time re-authorization.

    Covers the case the body cannot: an event whose payload names no live
    issue (e.g. attachment_deleted) must still be re-checked against the
    event's project, which is persisted on the row.
    """
    client, data = enforced
    from jira_emulator.database import get_session_factory
    from jira_emulator.models.issue import Issue
    from jira_emulator.models.webhook import WebhookOutbox
    from jira_emulator.services.webhook_service import recipient_may_receive

    async with get_session_factory()() as db:
        hidden_project = (await db.execute(select(Issue.project_id).where(Issue.key == data["eng"][0]))).scalar_one()
        draft_id = data["draft"]
        row = WebhookOutbox(
            id="recheck-probe",
            owner_user_id=draft_id,
            project_id=hidden_project,
            url="https://example.test/hook",
            event="attachment_deleted",
            payload="",  # excludeBody-style row: no references in the body
        )
        db.add(row)
        await db.flush()
        # No payload references: only the persisted project decides.
        assert not await recipient_may_receive(db, draft_id, {}, row.project_id)
        # An unrestricted owner passes the same check.
        from jira_emulator.models.user import User

        admin_id = (await db.execute(select(User.id).where(User.username == "admin"))).scalar_one()
        assert await recipient_may_receive(db, admin_id, {}, row.project_id)
        await db.rollback()
