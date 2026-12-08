"""Browser sign-in for the web UI in strict mode."""

import base64

import httpx

from tests.conftest import app_client

ADMIN = {"Authorization": "Basic " + base64.b64encode(b"admin:admin").decode()}


async def _login(client: httpx.AsyncClient, username: str, password: str, next_url: str = "/") -> httpx.Response:
    return await client.post("/login", data={"username": username, "password": password, "next": next_url})


async def test_ui_requires_sign_in(strict_client: httpx.AsyncClient):
    for path in ["/", "/issues", "/admin/import", "/browse/TEST-1", "/api/web/create-metadata"]:
        resp = await strict_client.get(path)
        assert resp.status_code == 303, path
        assert resp.headers["location"].startswith("/login?next="), path
    # Writes without a session change nothing.
    resp = await strict_client.post("/admin/reset")
    assert resp.status_code == 303 and resp.headers["location"].startswith("/login")
    resp = await strict_client.post(
        "/issue/create", data={"project": "TEST", "issuetype": "Task", "summary": "anonymous"}
    )
    assert resp.status_code == 303
    search = await strict_client.get("/rest/api/2/search", params={"jql": "summary ~ anonymous"}, headers=ADMIN)
    assert search.json()["total"] == 0


async def test_login_page_and_failed_login(strict_client: httpx.AsyncClient):
    page = await strict_client.get("/login", params={"next": "/issues"})
    assert page.status_code == 200 and 'name="password"' in page.text
    bad = await _login(strict_client, "admin", "wrong")
    assert bad.status_code == 401 and "incorrect" in bad.text
    token = await _login(strict_client, "admin", "jira-emulator-default-token")
    assert token.status_code == 401, "API tokens are not sign-in passwords"
    assert "JSESSIONID" not in strict_client.cookies


async def test_login_session_attributes_actions_and_logout(strict_client: httpx.AsyncClient):
    await strict_client.post(
        "/rest/api/2/user",
        headers=ADMIN,
        json={"name": "carol", "password": "carol-pw", "emailAddress": "carol@example.com", "displayName": "Carol"},
    )
    resp = await _login(strict_client, "carol", "carol-pw", "/issues")
    assert resp.status_code == 303 and resp.headers["location"] == "/issues"
    set_cookie = resp.headers["set-cookie"].lower()
    assert "httponly" in set_cookie and "samesite=lax" in set_cookie
    home = await strict_client.get("/")
    assert home.status_code == 200 and "carol" in home.text and "Sign out" in home.text
    assert 'href="/admin/import"' not in home.text
    # Non-admins cannot open administration.
    assert (await strict_client.get("/admin/import")).status_code == 403
    assert (await strict_client.post("/admin/reset")).status_code == 403
    assert (await strict_client.post("/admin/users/carol/role", data={"admin": "true"})).status_code == 403
    # Actions are attributed to the signed-in user, not admin.
    created = await strict_client.post(
        "/issue/create", data={"project": "TEST", "issuetype": "Task", "summary": "by carol"}
    )
    assert created.status_code == 303
    key = created.headers["location"].rsplit("/", 1)[-1]
    issue = (await strict_client.get(f"/rest/api/2/issue/{key}", headers=ADMIN)).json()
    assert issue["fields"]["reporter"]["name"] == "carol"
    # The session cookie also authenticates REST, as in Jira.
    assert (await strict_client.get("/rest/api/2/myself")).json()["name"] == "carol"
    out = await strict_client.post("/logout")
    assert out.status_code == 303
    assert (await strict_client.get("/")).status_code == 303


async def test_cross_site_post_rejected(strict_client: httpx.AsyncClient):
    await _login(strict_client, "admin", "admin")
    evil = await strict_client.post(
        "/admin/users/admin/password", data={"password": "pwned"}, headers={"Origin": "https://evil.example"}
    )
    assert evil.status_code == 403
    assert (await strict_client.get("/rest/api/2/myself", headers=ADMIN)).status_code == 200
    same = await strict_client.post(
        "/admin/users/admin/profile",
        data={"display_name": "Admin User", "email": "admin@example.com"},
        headers={"Origin": "http://testserver"},
    )
    assert same.status_code == 303 and "Profile+updated" in same.headers["location"]


async def test_open_redirect_blocked(strict_client: httpx.AsyncClient):
    for target in ["//evil.example/", "https://evil.example/", "/\\evil.example"]:
        resp = await _login(strict_client, "admin", "admin", target)
        assert resp.headers["location"] == "/"


async def test_admin_role_management_ui(strict_client: httpx.AsyncClient):
    await strict_client.post(
        "/rest/api/2/user",
        headers=ADMIN,
        json={"name": "dave", "password": "dave-pw", "emailAddress": "dave@example.com", "displayName": "Dave"},
    )
    await _login(strict_client, "admin", "admin")
    page = await strict_client.get("/admin/users/dave")
    assert "Make administrator" in page.text
    assert (await strict_client.post("/admin/users/dave/role", data={"admin": "true"})).status_code == 303
    dave = {"Authorization": "Basic " + base64.b64encode(b"dave:dave-pw").decode()}
    assert (await strict_client.get("/api/admin/requests", headers=dave)).status_code == 200
    assert (await strict_client.post("/admin/users/dave/role", data={"admin": "false"})).status_code == 303
    assert (await strict_client.get("/api/admin/requests", headers=dave)).status_code == 403
    # The last administrator cannot remove their own role.
    resp = await strict_client.post("/admin/users/admin/role", data={"admin": "false"})
    assert "last+active+administrator" in resp.headers["location"]


async def test_permissive_ui_stays_open():
    async with app_client(AUTH_MODE="permissive") as client:
        assert (await client.get("/")).status_code == 200
        assert (await client.get("/login")).status_code == 303


async def test_login_and_logout_cross_site_posts_rejected(strict_client: httpx.AsyncClient):
    """Login/logout CSRF: a foreign origin cannot sign a victim in or out."""
    evil = {"Origin": "https://evil.example"}
    resp = await strict_client.post("/login", data={"username": "admin", "password": "admin"}, headers=evil)
    assert resp.status_code == 403
    assert "JSESSIONID" not in resp.headers.get("set-cookie", "")

    resp = await strict_client.post("/logout", headers=evil)
    assert resp.status_code == 403

    # Same-origin sign-in still works and replaces any prior session.
    resp = await strict_client.post(
        "/login", data={"username": "admin", "password": "admin"}, headers={"Origin": "http://testserver"}
    )
    assert resp.status_code == 303
    assert "JSESSIONID" in resp.headers.get("set-cookie", "")
