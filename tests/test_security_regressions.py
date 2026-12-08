"""Regressions for the strict-auth / project-permission security review (CC-182)."""

import httpx
import pytest
from sqlalchemy import select

from tests.conftest import app_client
from tests.test_project_permissions import ADMIN, DRAFT, ENFORCED, SUBMIT, _setup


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
    assert (await strict_client.get("/rest/api/2/myself", headers=ADMIN)).status_code == 200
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
            headers=ADMIN,
            json={"fields": {"project": {"key": "TEST"}, "issuetype": {"name": "Task"}, "summary": "x"}},
        )
    ).json()["key"]
    up = await strict_client.post(
        f"/rest/api/2/issue/{key}/attachments",
        headers={**ADMIN, "X-Atlassian-Token": "no-check"},
        files={"file": ("x.svg", b"<svg xmlns='http://www.w3.org/2000/svg' onload='alert(1)'/>", "image/svg+xml")},
    )
    att = up.json()[0]["id"]
    for path in [f"/rest/api/2/attachment/content/{att}", f"/rest/api/2/attachment/thumbnail/{att}"]:
        resp = await strict_client.get(path, headers=ADMIN)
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
        headers=ADMIN,
        json={"name": "u1", "password": "top-secret-pw", "emailAddress": "u1@example.com", "displayName": "u1"},
    )
    entries = (await strict_client.get("/api/admin/requests", headers=ADMIN)).json()
    text = str(entries)
    assert "top-secret-pw" not in text and '"password": "admin"' not in text and "redacted" in text


async def test_dynamic_webhooks_registered_before_enforcement_do_not_leak(tmp_path):
    from jira_emulator.database import get_session_factory
    from jira_emulator.models.webhook import WebhookOutbox

    url = f"sqlite+aiosqlite:///{tmp_path}/jira.db"
    async with app_client(AUTH_MODE="strict", DATABASE_URL=url, WEBHOOKS_ENABLED="true") as client:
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
    await _login(client, "admin", "admin")
    resp = await client.post(f"/issue/{data['rfe'][0]}/comment", data={"body": "reply", "parentId": other})
    assert resp.status_code == 400
