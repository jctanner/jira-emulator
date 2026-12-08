"""Opt-in Jira Cloud project permission schemes (JIRA_ENFORCE_PROJECT_PERMISSIONS).

Fixture: RHAIRFE uses an "RFE bots" scheme; every other project uses the
(empty) default scheme. ``rfe-draft-bot`` has Browse on RHAIRFE only;
``rfe-submit-bot`` has Browse and Create on RHAIRFE only; ``outsider`` has no
grants. RHOAIENG holds issues linked to an RHAIRFE issue.
"""

import base64
from collections.abc import AsyncIterator

import httpx
import pytest

from tests.conftest import app_client

# The enforcement gate refuses well-known bootstrap credentials, so strict
# fixtures run with an explicit administrator password and token.
STRICT_ADMIN_ENV = {
    "AUTH_MODE": "strict",
    "ADMIN_PASSWORD": "admin-test-password",
    "ADMIN_API_TOKEN": "admin-test-token",
}
ENFORCED = {**STRICT_ADMIN_ENV, "JIRA_ENFORCE_PROJECT_PERMISSIONS": "true"}
ADMIN = {"Authorization": "Basic " + base64.b64encode(b"admin:admin-test-password").decode()}


def basic(user: str, secret: str) -> dict:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{secret}".encode()).decode()}


DRAFT = basic("rfe-draft-bot", "draft-pw")
SUBMIT = basic("rfe-submit-bot", "submit-pw")
OUTSIDER = basic("outsider", "outsider-pw")


async def _user(client: httpx.AsyncClient, name: str, password: str) -> str:
    resp = await client.post(
        "/rest/api/2/user",
        headers=ADMIN,
        json={"name": name, "password": password, "emailAddress": f"{name}@example.com", "displayName": name},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["accountId"]


async def _issue(client: httpx.AsyncClient, project: str, summary: str, issuetype: str = "Task") -> str:
    resp = await client.post(
        "/rest/api/2/issue",
        headers=ADMIN,
        json={"fields": {"project": {"key": project}, "issuetype": {"name": issuetype}, "summary": summary}},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["key"]


async def _setup(client: httpx.AsyncClient) -> dict:
    draft = await _user(client, "rfe-draft-bot", "draft-pw")
    submit = await _user(client, "rfe-submit-bot", "submit-pw")
    await _user(client, "outsider", "outsider-pw")
    resp = await client.post(
        "/rest/api/3/permissionscheme",
        headers=ADMIN,
        json={
            "name": "RFE bots",
            "description": "RHAIRFE access for the RFE Creator bots",
            "permissions": [
                {"holder": {"type": "user", "parameter": draft}, "permission": "BROWSE_PROJECTS"},
                {"holder": {"type": "user", "value": submit}, "permission": "BROWSE_PROJECTS"},
                {"holder": {"type": "user", "parameter": submit}, "permission": "CREATE_ISSUES"},
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    scheme_id = resp.json()["id"]
    assert (
        await client.put("/rest/api/3/project/RHAIRFE/permissionscheme", headers=ADMIN, json={"id": scheme_id})
    ).status_code == 200
    rfe = [await _issue(client, "RHAIRFE", f"rfe {i}", "Feature Request") for i in range(2)]
    eng = [await _issue(client, "RHOAIENG", f"eng secret {i}") for i in range(3)]
    resp = await client.post(
        "/rest/api/2/issueLink",
        headers=ADMIN,
        json={"type": {"name": "Blocks"}, "inwardIssue": {"key": rfe[0]}, "outwardIssue": {"key": eng[0]}},
    )
    assert resp.status_code == 201, resp.text
    return {"scheme_id": scheme_id, "rfe": rfe, "eng": eng, "draft": draft, "submit": submit}


@pytest.fixture()
async def enforced() -> AsyncIterator[tuple[httpx.AsyncClient, dict]]:
    async with app_client(**ENFORCED) as client:
        yield client, await _setup(client)


# ---------------------------------------------------------------------------
# Visibility
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("version", [2, 3])
async def test_draft_bot_sees_only_rhairfe_projects(enforced, version):
    client, data = enforced
    projects = (await client.get(f"/rest/api/{version}/project", headers=DRAFT)).json()
    assert [p["key"] for p in projects] == ["RHAIRFE"]
    for key in ["RHOAIENG", "TEST", "NOPE"]:
        resp = await client.get(f"/rest/api/{version}/project/{key}", headers=DRAFT)
        assert resp.status_code == 404
    assert (await client.get(f"/rest/api/{version}/project/RHOAIENG/components", headers=DRAFT)).status_code == 404


@pytest.mark.parametrize("version", [2, 3])
async def test_search_totals_counts_and_pagination_reveal_nothing(enforced, version):
    client, data = enforced
    broad = "project in (RHAIRFE, RHOAIENG, TEST) ORDER BY key"
    admin_total = (await client.get(f"/rest/api/{version}/search", params={"jql": broad}, headers=ADMIN)).json()
    assert admin_total["total"] == 5

    legacy = await client.get(f"/rest/api/{version}/search", params={"jql": broad, "maxResults": 1}, headers=DRAFT)
    body = legacy.json()
    assert body["total"] == 2
    assert [i["key"] for i in body["issues"]] == [data["rfe"][0]]
    # Unbounded legacy JQL and text matches against hidden issues.
    assert (
        await client.post(f"/rest/api/{version}/search", json={"jql": "created is not EMPTY"}, headers=DRAFT)
    ).json()["total"] == 2
    secret = await client.post(f"/rest/api/{version}/search", json={"jql": 'summary ~ "secret"'}, headers=DRAFT)
    assert secret.json()["total"] == 0
    hidden_key = await client.post(
        f"/rest/api/{version}/search", json={"jql": f"key = {data['eng'][0]}"}, headers=DRAFT
    )
    assert hidden_key.status_code == 200 and hidden_key.json()["total"] == 0

    # Enhanced search: cursor pages only ever contain RHAIRFE issues.
    seen, token = [], None
    while True:
        params = {"jql": "created is not EMPTY ORDER BY key", "maxResults": 1, "fields": "key"}
        if token:
            params["nextPageToken"] = token
        page = (await client.get(f"/rest/api/{version}/search/jql", params=params, headers=DRAFT)).json()
        seen += [i["key"] for i in page["issues"]]
        if page["isLast"]:
            break
        token = page["nextPageToken"]
    assert seen == data["rfe"]

    count = await client.post(
        f"/rest/api/{version}/search/approximate-count", json={"jql": "created is not EMPTY"}, headers=DRAFT
    )
    assert count.json() == {"count": 2}
    bulk = await client.post(
        f"/rest/api/{version}/issue/bulkfetch",
        json={"issueIdsOrKeys": data["rfe"] + data["eng"], "fields": ["summary"]},
        headers=DRAFT,
    )
    assert sorted(i["key"] for i in bulk.json()["issues"]) == sorted(data["rfe"])


@pytest.mark.parametrize("version", [2, 3])
async def test_known_key_lookup_cannot_bypass(enforced, version):
    client, data = enforced
    hidden = data["eng"][0]
    missing = await client.get(f"/rest/api/{version}/issue/RHOAIENG-999", headers=DRAFT)
    resp = await client.get(f"/rest/api/{version}/issue/{hidden}", headers=DRAFT)
    assert resp.status_code == missing.status_code == 404
    issue_id = (await client.get(f"/rest/api/2/issue/{hidden}", headers=ADMIN)).json()["id"]
    assert (await client.get(f"/rest/api/{version}/issue/{issue_id}", headers=DRAFT)).status_code == 404
    for suffix in ["changelog", "comment", "transitions", "watchers", "properties", "remotelink"]:
        sub = await client.get(f"/rest/api/{version}/issue/{hidden}/{suffix}", headers=DRAFT)
        assert sub.status_code == 404, suffix
    mine = await client.get(
        f"/rest/api/{version}/mypermissions?issueKey={hidden}&permissions=BROWSE_PROJECTS", headers=DRAFT
    )
    assert mine.status_code == 404
    # The visible issue does not reveal its link to the hidden one.
    visible = (await client.get(f"/rest/api/{version}/issue/{data['rfe'][0]}", headers=DRAFT)).json()
    assert visible["fields"]["issuelinks"] == []
    assert hidden not in str(visible)
    full = (await client.get(f"/rest/api/{version}/issue/{data['rfe'][0]}", headers=ADMIN)).json()
    assert len(full["fields"]["issuelinks"]) == 1


async def test_hidden_attachment_and_component_access(enforced):
    client, data = enforced
    hidden = data["eng"][0]
    upload = await client.post(
        f"/rest/api/2/issue/{hidden}/attachments",
        headers={**ADMIN, "X-Atlassian-Token": "no-check"},
        files={"file": ("secret.txt", b"classified", "text/plain")},
    )
    assert upload.status_code == 200, upload.text
    att_id = upload.json()[0]["id"]
    for path in [f"/rest/api/2/attachment/{att_id}", f"/rest/api/2/attachment/content/{att_id}"]:
        assert (await client.get(path, headers=DRAFT)).status_code == 404
        assert (await client.get(path, headers=ADMIN)).status_code == 200
    assert (await client.delete(f"/rest/api/2/attachment/{att_id}", headers=DRAFT)).status_code == 404
    comp = await client.post("/rest/api/2/component", headers=ADMIN, json={"name": "core", "project": "RHOAIENG"})
    cid = comp.json()["id"]
    assert (await client.get(f"/rest/api/2/component/{cid}", headers=DRAFT)).status_code == 404
    listing = (await client.get("/rest/api/2/component", headers=DRAFT)).json()
    assert listing["total"] == 0


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------


def _new_issue(project: str, **extra) -> dict:
    return {
        "fields": {"project": {"key": project}, "issuetype": {"name": "Feature Request"}, "summary": "new", **extra}
    }


@pytest.mark.parametrize("version", [2, 3])
async def test_draft_bot_cannot_create(enforced, version):
    client, data = enforced
    before = (await client.get("/rest/api/2/search", params={"jql": "project = RHAIRFE"}, headers=ADMIN)).json()
    resp = await client.post(f"/rest/api/{version}/issue", headers=DRAFT, json=_new_issue("RHAIRFE"))
    assert resp.status_code == 403
    assert resp.json()["errorMessages"] == ["You do not have permission to create issues in this project."]
    hidden = await client.post(f"/rest/api/{version}/issue", headers=DRAFT, json=_new_issue("RHOAIENG"))
    assert hidden.status_code == 400
    after = (await client.get("/rest/api/2/search", params={"jql": "project = RHAIRFE"}, headers=ADMIN)).json()
    assert after["total"] == before["total"]


@pytest.mark.parametrize("version", [2, 3])
async def test_submit_bot_creates_only_in_rhairfe_and_nothing_else(enforced, version):
    client, data = enforced
    created = await client.post(f"/rest/api/{version}/issue", headers=SUBMIT, json=_new_issue("RHAIRFE"))
    assert created.status_code == 201, created.text
    key = created.json()["key"]
    issue = (await client.get(f"/rest/api/2/issue/{key}", headers=ADMIN)).json()
    assert issue["fields"]["reporter"]["name"] == "rfe-submit-bot"
    status_before = issue["fields"]["status"]["name"]

    assert (
        await client.post(f"/rest/api/{version}/issue", headers=SUBMIT, json=_new_issue("RHOAIENG"))
    ).status_code == 400
    forged = await client.post(
        f"/rest/api/{version}/issue", headers=SUBMIT, json=_new_issue("RHAIRFE", reporter={"name": "admin"})
    )
    assert forged.status_code == 403
    assigned = await client.post(
        f"/rest/api/{version}/issue", headers=SUBMIT, json=_new_issue("RHAIRFE", assignee={"name": "admin"})
    )
    assert assigned.status_code == 403

    transitions = (await client.get(f"/rest/api/{version}/issue/{key}/transitions", headers=SUBMIT)).json()
    assert transitions["transitions"] == []
    admin_transitions = (await client.get(f"/rest/api/2/issue/{key}/transitions", headers=ADMIN)).json()["transitions"]
    denied = [
        ("PUT", f"/rest/api/{version}/issue/{key}", {"fields": {"summary": "edited"}}),
        ("DELETE", f"/rest/api/{version}/issue/{key}", None),
        ("POST", f"/rest/api/{version}/issue/{key}/transitions", {"transition": {"id": admin_transitions[0]["id"]}}),
        ("POST", f"/rest/api/{version}/issue/{key}/comment", {"body": "hi"}),
        ("PUT", f"/rest/api/{version}/issue/{key}/properties/k", {"v": 1}),
        (
            "POST",
            f"/rest/api/{version}/issue/{key}/remotelink",
            {"object": {"url": "https://example.com", "title": "x"}},
        ),
        (
            "POST",
            f"/rest/api/{version}/issueLink",
            {"type": {"name": "Blocks"}, "inwardIssue": {"key": key}, "outwardIssue": {"key": data["rfe"][0]}},
        ),
        ("POST", f"/rest/api/{version}/component", {"name": "c", "project": "RHAIRFE"}),
    ]
    for method, path, body in denied:
        resp = await client.request(method, path, headers=SUBMIT, json=body)
        assert resp.status_code == 403, (method, path, resp.status_code, resp.text)
    attach = await client.post(
        f"/rest/api/{version}/issue/{key}/attachments",
        headers={**SUBMIT, "X-Atlassian-Token": "no-check"},
        files={"file": ("a.txt", b"x", "text/plain")},
    )
    assert attach.status_code == 403
    watch_other = await client.post(f"/rest/api/{version}/issue/{key}/watchers", headers=SUBMIT, content='"admin"')
    assert watch_other.status_code == 403

    after = (await client.get(f"/rest/api/2/issue/{key}?expand=changelog", headers=ADMIN)).json()
    assert after["fields"]["summary"] == "new"
    assert after["fields"]["status"]["name"] == status_before
    assert after["fields"]["comment"]["total"] == 0
    assert after["fields"]["issuelinks"] == [] and after["fields"]["attachment"] == []
    assert (await client.get(f"/rest/api/2/issue/{key}/properties", headers=ADMIN)).json()["keys"] == []


async def test_granted_writes_work(enforced):
    client, data = enforced
    resp = await client.post(
        f"/rest/api/3/permissionscheme/{data['scheme_id']}/permission",
        headers=ADMIN,
        json={"holder": {"type": "user", "parameter": data["submit"]}, "permission": "EDIT_ISSUES"},
    )
    assert resp.status_code == 201, resp.text
    key = data["rfe"][0]
    assert (
        await client.put(f"/rest/api/2/issue/{key}", headers=SUBMIT, json={"fields": {"summary": "edited"}})
    ).status_code == 204
    assert (await client.get(f"/rest/api/2/issue/{key}", headers=ADMIN)).json()["fields"]["summary"] == "edited"
    # Still no Assign: changing the assignee is refused even with Edit.
    resp = await client.put(
        f"/rest/api/2/issue/{key}", headers=SUBMIT, json={"fields": {"assignee": {"name": "admin"}}}
    )
    assert resp.status_code == 403


async def test_outsider_and_admin(enforced):
    client, data = enforced
    assert (await client.get("/rest/api/2/project", headers=OUTSIDER)).json() == []
    assert (await client.get("/rest/api/2/search", params={"jql": "created is not EMPTY"}, headers=OUTSIDER)).json()[
        "total"
    ] == 0
    assert (await client.get(f"/rest/api/2/issue/{data['rfe'][0]}", headers=OUTSIDER)).status_code == 404
    # Administrators keep every project permission.
    assert len((await client.get("/rest/api/2/project", headers=ADMIN)).json()) == 5


# ---------------------------------------------------------------------------
# mypermissions and permitted projects use the same evaluator
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("version", [2, 3])
async def test_mypermissions(enforced, version):
    client, _ = enforced
    base = f"/rest/api/{version}/mypermissions"
    keys = "BROWSE_PROJECTS,CREATE_ISSUES,EDIT_ISSUES,ADMINISTER"
    draft = (await client.get(f"{base}?projectKey=RHAIRFE&permissions={keys}", headers=DRAFT)).json()["permissions"]
    assert {k: v["havePermission"] for k, v in draft.items()} == {
        "BROWSE_PROJECTS": True,
        "CREATE_ISSUES": False,
        "EDIT_ISSUES": False,
        "ADMINISTER": False,
    }
    assert draft["BROWSE_PROJECTS"]["type"] == "PROJECT" and draft["ADMINISTER"]["type"] == "GLOBAL"
    submit = (await client.get(f"{base}?permissions=CREATE_ISSUES", headers=SUBMIT)).json()
    assert submit["permissions"]["CREATE_ISSUES"]["havePermission"] is True
    assert (
        await client.get(f"{base}?projectKey=RHOAIENG&permissions=BROWSE_PROJECTS", headers=DRAFT)
    ).status_code == 404
    assert (await client.get(base, headers=DRAFT)).status_code == 400
    assert (await client.get(f"{base}?permissions=NOT_A_PERMISSION", headers=DRAFT)).status_code == 400
    admin = (await client.get(f"{base}?projectKey=RHOAIENG&permissions={keys}", headers=ADMIN)).json()
    assert all(v["havePermission"] for v in admin["permissions"].values())
    permitted = await client.post(
        f"/rest/api/{version}/permissions/project",
        headers=SUBMIT,
        json={"permissions": ["BROWSE_PROJECTS", "CREATE_ISSUES"]},
    )
    assert [p["key"] for p in permitted.json()["projects"]] == ["RHAIRFE"]


# ---------------------------------------------------------------------------
# Scheme administration
# ---------------------------------------------------------------------------


async def test_non_admins_cannot_administer_or_escalate(enforced):
    client, data = enforced
    sid = data["scheme_id"]
    for headers in (DRAFT, SUBMIT, OUTSIDER):
        attempts = [
            ("GET", "/rest/api/3/permissionscheme", None),
            ("POST", "/rest/api/3/permissionscheme", {"name": "mine"}),
            ("PUT", f"/rest/api/3/permissionscheme/{sid}", {"name": "mine"}),
            ("DELETE", f"/rest/api/3/permissionscheme/{sid}", None),
            (
                "POST",
                f"/rest/api/3/permissionscheme/{sid}/permission",
                {"holder": {"type": "user", "parameter": data["draft"]}, "permission": "CREATE_ISSUES"},
            ),
            ("PUT", "/rest/api/3/project/RHOAIENG/permissionscheme", {"id": sid}),
            ("PUT", "/rest/api/3/project/RHAIRFE/permissionscheme", {"id": sid}),
            ("GET", "/rest/api/3/permissions", None),
            ("PUT", "/rest/api/2/user/password?username=admin", {"password": "x"}),
            ("POST", "/rest/api/2/webhook", {"webhooks": []}),
            ("GET", "/rest/webhooks/1.0/webhook", None),
        ]
        for method, path, body in attempts:
            resp = await client.request(method, path, headers=headers, json=body)
            assert resp.status_code == 403, (headers, method, path, resp.status_code)
    assert (await client.get("/rest/api/3/project/RHAIRFE/permissionscheme", headers=DRAFT)).status_code == 403
    mine = await client.get("/rest/api/3/mypermissions?projectKey=RHAIRFE&permissions=CREATE_ISSUES", headers=DRAFT)
    assert mine.json()["permissions"]["CREATE_ISSUES"]["havePermission"] is False


async def test_scheme_api_contract_and_validation(enforced):
    client, data = enforced
    sid = data["scheme_id"]
    plain = (await client.get(f"/rest/api/3/permissionscheme/{sid}", headers=ADMIN)).json()
    assert "permissions" not in plain and plain["name"] == "RFE bots"
    expanded = (await client.get(f"/rest/api/3/permissionscheme/{sid}?expand=permissions,user", headers=ADMIN)).json()
    grant = expanded["permissions"][0]
    assert grant["holder"]["type"] == "user" and grant["holder"]["user"]["name"] == "rfe-draft-bot"
    assert grant["self"].endswith(f"/permissionscheme/{sid}/permission/{grant['id']}")
    listed = (await client.get("/rest/api/2/permissionscheme", headers=ADMIN)).json()["permissionSchemes"]
    assert {s["name"] for s in listed} == {"Default Permission Scheme", "RFE bots"}
    assert (await client.get("/rest/api/3/project/RHAIRFE/permissionscheme", headers=ADMIN)).json()["id"] == sid

    bad = [
        {"holder": {"type": "group", "parameter": "jira-users"}, "permission": "BROWSE_PROJECTS"},
        {"holder": {"type": "anyone"}, "permission": "BROWSE_PROJECTS"},
        {"holder": {"type": "user", "parameter": "999999"}, "permission": "BROWSE_PROJECTS"},
        {"holder": {"type": "user", "parameter": data["draft"]}, "permission": "ADMINISTER"},
        {"holder": {"type": "user", "parameter": data["draft"]}, "permission": "NOT_REAL"},
        {"holder": {"type": "user", "parameter": data["draft"]}, "permission": "BROWSE_PROJECTS"},  # duplicate
    ]
    for body in bad:
        resp = await client.post(f"/rest/api/3/permissionscheme/{sid}/permission", headers=ADMIN, json=body)
        assert resp.status_code == 400, (body, resp.text)
    # An invalid grant in a create leaves no scheme behind.
    resp = await client.post(
        "/rest/api/3/permissionscheme",
        headers=ADMIN,
        json={
            "name": "broken",
            "permissions": [{"holder": {"type": "group", "parameter": "g"}, "permission": "BROWSE_PROJECTS"}],
        },
    )
    assert resp.status_code == 400
    names = {
        s["name"] for s in (await client.get("/rest/api/2/permissionscheme", headers=ADMIN)).json()["permissionSchemes"]
    }
    assert "broken" not in names

    default_id = next(s["id"] for s in listed if s["name"] == "Default Permission Scheme")
    assert (await client.delete(f"/rest/api/3/permissionscheme/{default_id}", headers=ADMIN)).status_code == 400
    # Deleting the RFE scheme sends RHAIRFE back to the default: the bots lose access.
    assert (await client.delete(f"/rest/api/3/permissionscheme/{sid}", headers=ADMIN)).status_code == 204
    assert (await client.get("/rest/api/3/project/RHAIRFE/permissionscheme", headers=ADMIN)).json()["id"] == default_id
    assert (await client.get("/rest/api/2/project", headers=DRAFT)).json() == []


async def test_grant_removal_takes_effect_immediately(enforced):
    client, data = enforced
    sid = data["scheme_id"]
    grants = (await client.get(f"/rest/api/3/permissionscheme/{sid}/permission", headers=ADMIN)).json()["permissions"]
    draft_browse = next(g for g in grants if g["holder"]["parameter"] == data["draft"])
    assert (
        await client.delete(f"/rest/api/3/permissionscheme/{sid}/permission/{draft_browse['id']}", headers=ADMIN)
    ).status_code == 204
    assert (await client.get(f"/rest/api/2/issue/{data['rfe'][0]}", headers=DRAFT)).status_code == 404


# ---------------------------------------------------------------------------
# Flag off, startup safety and existing data
# ---------------------------------------------------------------------------


async def test_flag_off_keeps_existing_authorization():
    async with app_client(**STRICT_ADMIN_ENV) as client:
        data = await _setup(client)
        assert len((await client.get("/rest/api/2/project", headers=OUTSIDER)).json()) == 5
        assert (await client.get(f"/rest/api/2/issue/{data['eng'][0]}", headers=DRAFT)).status_code == 200
        assert (await client.post("/rest/api/2/issue", headers=DRAFT, json=_new_issue("RHAIRFE"))).status_code == 201
        mine = (await client.get("/rest/api/2/mypermissions?permissions=EDIT_ISSUES", headers=DRAFT)).json()
        assert mine["permissions"]["EDIT_ISSUES"]["havePermission"] is True
        # Schemes can still be prepared before enforcement is switched on.
        assert (await client.get("/rest/api/2/permissionscheme", headers=ADMIN)).status_code == 200


async def test_existing_database_without_permission_tables(tmp_path):
    """An older volume with synthetic data upgrades additively; no grant means no access."""
    import sqlite3

    db_file = tmp_path / "jira.db"
    url = f"sqlite+aiosqlite:///{db_file}"
    async with app_client(
        AUTH_MODE="permissive",
        DATABASE_URL=url,
        ADMIN_PASSWORD="admin-test-password",
        ADMIN_API_TOKEN="admin-test-token",
    ) as client:
        await _user(client, "rfe-draft-bot", "draft-pw")
        keys = [await _issue(client, "RHAIRFE", f"legacy {i}", "Feature Request") for i in range(3)]
    conn = sqlite3.connect(db_file)
    for table in ["project_permission_schemes", "permission_grants", "permission_schemes", "user_roles", "roles"]:
        conn.execute(f"DROP TABLE {table}")
    conn.commit()
    conn.close()

    async with app_client(DATABASE_URL=url, **ENFORCED) as client:
        assert (await client.get(f"/rest/api/2/issue/{keys[0]}", headers=ADMIN)).status_code == 200
        assert (await client.get(f"/rest/api/2/issue/{keys[0]}", headers=DRAFT)).status_code == 404
        assert (await client.get("/rest/api/2/search", params={"jql": "created is not EMPTY"}, headers=DRAFT)).json()[
            "total"
        ] == 0
        listed = (await client.get("/rest/api/2/permissionscheme", headers=ADMIN)).json()["permissionSchemes"]
        assert [s["name"] for s in listed] == ["Default Permission Scheme"]
        assert (await client.get("/rest/api/2/search", params={"jql": "project = RHAIRFE"}, headers=ADMIN)).json()[
            "total"
        ] == 3


# ---------------------------------------------------------------------------
# Web UI
# ---------------------------------------------------------------------------


async def _web_login(client: httpx.AsyncClient, user: str, password: str) -> None:
    client.cookies.clear()
    resp = await client.post("/login", data={"username": user, "password": password, "next": "/"})
    assert resp.status_code == 303, resp.text


async def test_web_ui_respects_permissions(enforced):
    client, data = enforced
    await _web_login(client, "rfe-draft-bot", "draft-pw")
    home = await client.get("/")
    assert 'href="/project/RHAIRFE"' in home.text and 'href="/project/RHOAIENG"' not in home.text
    assert (await client.get("/project/RHOAIENG")).status_code == 404
    assert (await client.get(f"/issue/{data['eng'][0]}")).status_code == 404
    issues = await client.get("/issues", params={"jql": "created is not EMPTY"})
    assert f'href="/issue/{data["rfe"][0]}"' in issues.text
    assert f'href="/issue/{data["eng"][0]}"' not in issues.text and "eng secret" not in issues.text
    assert (await client.get("/api/web/create-metadata")).json()["projects"] == []
    created = await client.post(
        "/issue/create", data={"project": "RHAIRFE", "issuetype": "Feature Request", "summary": "ui"}
    )
    assert created.status_code == 403
    comment = await client.post(f"/issue/{data['rfe'][0]}/comment", data={"body": "hi"})
    assert comment.status_code == 403
    assert (await client.get("/admin/permissions")).status_code == 403

    await _web_login(client, "rfe-submit-bot", "submit-pw")
    meta = (await client.get("/api/web/create-metadata")).json()
    assert [p["key"] for p in meta["projects"]] == ["RHAIRFE"]
    created = await client.post(
        "/issue/create", data={"project": "RHAIRFE", "issuetype": "Feature Request", "summary": "ui"}
    )
    assert created.status_code == 303
    edit = await client.post(f"/issue/{data['rfe'][0]}/edit", data={"summary": "ui edit"})
    assert edit.status_code == 403


async def test_admin_ui_manages_schemes(enforced):
    client, data = enforced
    await _web_login(client, "admin", "admin-test-password")
    page = await client.get("/admin/permissions")
    assert page.status_code == 200 and "Enforcement is <strong>on</strong>" in page.text and "RFE bots" in page.text
    resp = await client.post("/admin/permissions", data={"name": "Engineering", "description": "eng"})
    assert resp.status_code == 303
    eng_id = int(resp.headers["location"].split("/admin/permissions/")[1].split("?")[0])
    resp = await client.post(
        f"/admin/permissions/{eng_id}/grants",
        data={"username": "outsider", "permission": ["BROWSE_PROJECTS", "CREATE_ISSUES"]},
    )
    assert resp.status_code == 303 and "Added+2" in resp.headers["location"]
    resp = await client.post("/admin/permissions/assign", data={"project_key": "RHOAIENG", "scheme_id": str(eng_id)})
    assert resp.status_code == 303
    detail = await client.get(f"/admin/permissions/{eng_id}")
    assert "outsider" in detail.text and "RHOAIENG" in detail.text

    # The UI changes are what REST enforces.
    projects = (await client.get("/rest/api/2/project", headers=OUTSIDER)).json()
    assert [p["key"] for p in projects] == ["RHOAIENG"]
    rest = (await client.get(f"/rest/api/3/permissionscheme/{eng_id}?expand=permissions", headers=ADMIN)).json()
    assert sorted(g["permission"] for g in rest["permissions"]) == ["BROWSE_PROJECTS", "CREATE_ISSUES"]

    grant_id = rest["permissions"][0]["id"]
    assert (await client.post(f"/admin/permissions/{eng_id}/grants/{grant_id}/delete")).status_code == 303
    assert (await client.post(f"/admin/permissions/{eng_id}/delete")).status_code == 303
    assert (await client.get("/rest/api/2/project", headers=OUTSIDER)).json() == []


@pytest.mark.parametrize("version", [2, 3])
async def test_label_list_is_scoped_to_browsable_projects(enforced, version):
    """Labels are issue data: a bot must not enumerate labels from hidden projects."""
    client, data = enforced
    await client.put(
        f"/rest/api/2/issue/{data['eng'][0]}",
        headers=ADMIN,
        json={"fields": {"labels": ["eng-secret-label"]}},
    )
    await client.put(
        f"/rest/api/2/issue/{data['rfe'][0]}",
        headers=ADMIN,
        json={"fields": {"labels": ["rfe-public-label"]}},
    )
    resp = await client.get(f"/rest/api/{version}/label", headers=DRAFT)
    assert resp.status_code == 200
    body = resp.json()
    assert body["values"] == ["rfe-public-label"]
    assert body["total"] == 1
    # Prefix probing reveals nothing either.
    probe = await client.get(f"/rest/api/{version}/label", params={"query": "eng"}, headers=DRAFT)
    assert probe.json()["values"] == []
    # With no grants at all, no labels are visible.
    outsider = await client.get(f"/rest/api/{version}/label", headers=OUTSIDER)
    assert outsider.json()["values"] == []


async def test_enforcement_fails_closed_without_a_context():
    """With enforcement on, a missing permission context denies, never allows."""
    async with app_client(**ENFORCED):
        from jira_emulator.database import get_session_factory
        from jira_emulator.services import permission_service as perms

        async with get_session_factory()() as db:
            assert await perms.visible_project_ids(db) == frozenset()
            assert not await perms.can(db, 1, perms.BROWSE_PROJECTS)
