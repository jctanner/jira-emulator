"""Strict authentication (the default), bootstrap identity and admin protection.

The rest of the suite runs in the explicit legacy ``AUTH_MODE=permissive``;
these tests exercise the default ``strict`` mode.
"""

import base64
import logging
import os
import subprocess
import sys
from datetime import datetime, timedelta

import httpx
import pytest

from tests.conftest import app_client

DEFAULT_TOKEN = "jira-emulator-default-token"


def basic(user: str, secret: str) -> dict[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{secret}".encode()).decode()}


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


ADMIN = basic("admin", "admin")


async def _create_user(client: httpx.AsyncClient, name: str, password: str = "pw-" + "x" * 8) -> None:
    resp = await client.post(
        "/rest/api/2/user",
        headers=ADMIN,
        json={"name": name, "password": password, "emailAddress": f"{name}@example.com", "displayName": name},
    )
    assert resp.status_code == 201, resp.text


async def _token(client: httpx.AsyncClient, headers: dict, name: str = "t", days: int | None = None) -> dict:
    body = {"name": name}
    if days is not None:
        body["expirationDuration"] = days
    resp = await client.post("/rest/pat/latest/tokens", headers=headers, json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_default_auth_mode_is_strict(monkeypatch):
    from jira_emulator.config import Settings

    monkeypatch.delenv("AUTH_MODE", raising=False)
    assert Settings().AUTH_MODE == "strict"
    assert Settings().JIRA_ENFORCE_PROJECT_PERMISSIONS is False


# ---------------------------------------------------------------------------
# Rejections
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("version", [2, 3])
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Basic"},
        {"Authorization": "Basic !!!not-base64"},
        {"Authorization": "Basic " + base64.b64encode(b"no-colon").decode()},
        {"Authorization": "Basic " + base64.b64encode(b":admin").decode()},
        basic("admin", "wrong"),
        basic("admin", ""),
        basic("nobody", "admin"),
        bearer("bogus"),
        {"Authorization": "Bearer"},
        {"Authorization": "Digest abc"},
    ],
    ids=[
        "missing",
        "basic-empty",
        "basic-bad-b64",
        "basic-no-colon",
        "basic-no-user",
        "wrong-password",
        "empty-password",
        "unknown-user",
        "bogus-bearer",
        "bearer-empty",
        "other-scheme",
    ],
)
async def test_strict_rejects(strict_client: httpx.AsyncClient, headers, version):
    resp = await strict_client.get(f"/rest/api/{version}/myself", headers=headers)
    assert resp.status_code == 401
    assert resp.json()["errorMessages"]


async def test_asserted_username_never_creates_a_user(strict_client: httpx.AsyncClient):
    for _ in range(2):
        assert (await strict_client.get("/rest/api/2/myself", headers=basic("ghost", "x"))).status_code == 401
    resp = await strict_client.get("/rest/api/2/user", params={"username": "ghost"}, headers=ADMIN)
    assert resp.status_code == 404


async def test_expired_revoked_and_inactive_tokens_rejected(strict_client: httpx.AsyncClient):
    await _create_user(strict_client, "bot", "bot-password")
    bot = basic("bot", "bot-password")

    expiring = await _token(strict_client, bot, "expiring", days=1)
    from jira_emulator.database import get_session_factory
    from jira_emulator.models.api_token import ApiToken

    async with get_session_factory()() as db:
        row = await db.get(ApiToken, int(expiring["id"]))
        row.expires_at = datetime.utcnow() - timedelta(minutes=1)
        await db.commit()
    assert (await strict_client.get("/rest/api/2/myself", headers=bearer(expiring["rawToken"]))).status_code == 401
    assert (
        await strict_client.get("/rest/api/2/myself", headers=basic("bot", expiring["rawToken"]))
    ).status_code == 401

    revoked = await _token(strict_client, bot, "revoked")
    assert (await strict_client.get("/rest/api/2/myself", headers=bearer(revoked["rawToken"]))).status_code == 200
    resp = await strict_client.delete(f"/rest/pat/latest/tokens/{revoked['id']}", headers=bot)
    assert resp.status_code == 204
    assert (await strict_client.get("/rest/api/2/myself", headers=bearer(revoked["rawToken"]))).status_code == 401

    live = await _token(strict_client, bot, "live")
    from jira_emulator.services import user_service

    async with get_session_factory()() as db:
        user = await user_service.get_user_by_username(db, "bot")
        user.active = False
        await db.commit()
    assert (await strict_client.get("/rest/api/2/myself", headers=bearer(live["rawToken"]))).status_code == 401
    assert (await strict_client.get("/rest/api/2/myself", headers=bot)).status_code == 401


# ---------------------------------------------------------------------------
# Valid credentials resolve to the right identity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        ADMIN,
        basic("admin@example.com", "admin"),
        basic("admin", DEFAULT_TOKEN),
        basic("admin@example.com", DEFAULT_TOKEN),
        bearer(DEFAULT_TOKEN),
    ],
    ids=["basic-password", "basic-email-password", "basic-token", "basic-email-token-cloud", "bearer-token"],
)
async def test_strict_accepts(strict_client: httpx.AsyncClient, headers):
    for version in (2, 3):
        resp = await strict_client.get(f"/rest/api/{version}/myself", headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["name"] == "admin"


async def test_basic_token_is_bound_to_its_owner(strict_client: httpx.AsyncClient):
    await _create_user(strict_client, "alice", "alice-password")
    alice_token = (await _token(strict_client, basic("alice", "alice-password")))["rawToken"]
    resp = await strict_client.get("/rest/api/2/myself", headers=basic("alice", alice_token))
    assert resp.json()["name"] == "alice"
    # Another user's token cannot be paired with a different username.
    assert (await strict_client.get("/rest/api/2/myself", headers=basic("admin", alice_token))).status_code == 401
    assert (await strict_client.get("/rest/api/2/myself", headers=basic("alice", DEFAULT_TOKEN))).status_code == 401


async def test_server_info_is_anonymous_but_checks_supplied_credentials(strict_client: httpx.AsyncClient):
    assert (await strict_client.get("/rest/api/3/serverInfo")).status_code == 200
    assert (await strict_client.get("/rest/api/2/serverInfo", headers=basic("admin", "nope"))).status_code == 401
    assert (await strict_client.get("/rest/api/2/priority")).status_code == 401


async def test_session_login_takes_password_not_token(strict_client: httpx.AsyncClient):
    bad = await strict_client.post("/rest/auth/1/session", json={"username": "admin", "password": DEFAULT_TOKEN})
    assert bad.status_code == 401
    ok = await strict_client.post("/rest/auth/1/session", json={"username": "admin", "password": "admin"})
    assert ok.status_code == 200
    cookie = {"JSESSIONID": ok.json()["session"]["value"]}
    strict_client.cookies.update(cookie)
    assert (await strict_client.get("/rest/api/2/myself")).json()["name"] == "admin"
    assert (await strict_client.delete("/rest/auth/1/session")).status_code == 204
    assert (await strict_client.get("/rest/api/2/myself")).status_code == 401


# ---------------------------------------------------------------------------
# Administrative operations need the global admin role
# ---------------------------------------------------------------------------


async def test_non_admin_cannot_administer(strict_client: httpx.AsyncClient):
    await _create_user(strict_client, "dev", "dev-password")
    dev = basic("dev", "dev-password")
    denied = [
        ("GET", "/api/admin/snapshots", None),
        ("GET", "/api/admin/requests", None),
        ("POST", "/api/admin/projects", {"key": "EVIL", "name": "Evil"}),
        ("POST", "/api/admin/reset", None),
        ("POST", "/rest/api/2/user", {"name": "x", "password": "p", "emailAddress": "x@e.com", "displayName": "x"}),
        ("PUT", "/rest/api/2/user?username=admin", {"displayName": "pwned"}),
        ("PUT", "/rest/api/2/user/password?username=admin", {"password": "pwned"}),
        ("PUT", "/rest/api/3/user/password?username=dev", {"password": "pwned"}),
        ("GET", "/rest/webhooks/1.0/webhook", None),
        ("POST", "/rest/webhooks/1.0/webhook", {"name": "w", "url": "https://example.com", "events": []}),
    ]
    for method, path, body in denied:
        resp = await strict_client.request(method, path, headers=dev, json=body)
        assert resp.status_code == 403, (method, path, resp.status_code, resp.text)
    # Nothing changed.
    assert (await strict_client.get("/rest/api/2/myself", headers=ADMIN)).json()["displayName"] == "Admin User"
    assert (await strict_client.get("/rest/api/2/project/EVIL", headers=ADMIN)).status_code == 404
    # Ordinary work and self-service still work with the flag off.
    assert (await strict_client.get("/rest/api/2/myself", headers=dev)).status_code == 200
    resp = await strict_client.post(
        "/rest/api/2/issue",
        headers=dev,
        json={"fields": {"project": {"key": "TEST"}, "issuetype": {"name": "Task"}, "summary": "s"}},
    )
    assert resp.status_code == 201
    resp = await strict_client.put(
        "/rest/api/2/myself/password", headers=dev, json={"password": "dev-2", "currentPassword": "dev-password"}
    )
    assert resp.status_code == 204
    # The admin can.
    assert (await strict_client.get("/api/admin/requests", headers=ADMIN)).status_code == 200


# ---------------------------------------------------------------------------
# Bootstrap identity: env applies on first creation only; never overwritten
# ---------------------------------------------------------------------------


async def test_bootstrap_uses_configured_credentials_and_reset_keeps_them():
    env = {"AUTH_MODE": "strict", "ADMIN_PASSWORD": "boot-pass-1", "ADMIN_API_TOKEN": "boot-token-abcdef-1"}
    async with app_client(**env) as client:
        assert (await client.get("/rest/api/2/myself", headers=ADMIN)).status_code == 401
        assert (await client.get("/rest/api/2/myself", headers=bearer(DEFAULT_TOKEN))).status_code == 401
        assert (await client.get("/rest/api/2/myself", headers=basic("admin", "boot-pass-1"))).status_code == 200
        assert (await client.get("/rest/api/2/myself", headers=bearer("boot-token-abcdef-1"))).status_code == 200
        resp = await client.post("/api/admin/reset", headers=bearer("boot-token-abcdef-1"))
        assert resp.status_code == 200
        # Reset re-creates the administrator from the configuration, not admin/admin.
        assert (await client.get("/rest/api/2/myself", headers=ADMIN)).status_code == 401
        assert (await client.get("/rest/api/2/myself", headers=basic("admin", "boot-pass-1"))).status_code == 200


async def test_existing_database_credentials_are_not_overwritten(tmp_path, caplog):
    db_url = f"sqlite+aiosqlite:///{tmp_path}/jira.db"
    async with app_client(AUTH_MODE="strict", DATABASE_URL=db_url, ADMIN_PASSWORD="first-pass") as client:
        assert (await client.get("/rest/api/2/myself", headers=basic("admin", "first-pass"))).status_code == 200

    caplog.set_level(logging.INFO)
    async with app_client(AUTH_MODE="strict", DATABASE_URL=db_url, ADMIN_PASSWORD="second-pass") as client:
        assert (await client.get("/rest/api/2/myself", headers=basic("admin", "first-pass"))).status_code == 200
        assert (await client.get("/rest/api/2/myself", headers=basic("admin", "second-pass"))).status_code == 401
    assert "ADMIN_PASSWORD does not match the stored password" in caplog.text
    assert "first-pass" not in caplog.text and "second-pass" not in caplog.text


async def test_pre_roles_volume_admin_keeps_credentials_and_gains_role(tmp_path):
    """An older volume (no role tables) upgrades additively."""
    import sqlite3

    db_file = tmp_path / "jira.db"
    db_url = f"sqlite+aiosqlite:///{db_file}"
    async with app_client(AUTH_MODE="strict", DATABASE_URL=db_url, ADMIN_PASSWORD="old-pass") as client:
        assert (await client.get("/rest/api/2/myself", headers=basic("admin", "old-pass"))).status_code == 200
    conn = sqlite3.connect(db_file)
    conn.execute("DROP TABLE user_roles")
    conn.execute("DROP TABLE roles")
    conn.commit()
    conn.close()
    async with app_client(AUTH_MODE="strict", DATABASE_URL=db_url, ADMIN_PASSWORD="ignored") as client:
        assert (await client.get("/rest/api/2/myself", headers=basic("admin", "old-pass"))).status_code == 200
        assert (await client.get("/api/admin/requests", headers=basic("admin", "old-pass"))).status_code == 200


async def test_startup_never_logs_credentials(caplog):
    caplog.set_level(logging.DEBUG)
    secret_pw, secret_token = "zz-unique-password-91", "zz-unique-token-value-92"
    async with app_client(AUTH_MODE="strict", ADMIN_PASSWORD=secret_pw, ADMIN_API_TOKEN=secret_token):
        pass
    assert secret_pw not in caplog.text
    assert secret_token not in caplog.text
    async with app_client(AUTH_MODE="strict"):
        pass
    assert DEFAULT_TOKEN not in caplog.text
    assert "well-known default password" in caplog.text


@pytest.mark.parametrize("mode", ["permissive", "none"])
async def test_enforcement_requires_strict_auth(mode):
    with pytest.raises(RuntimeError, match="requires AUTH_MODE=strict"):
        async with app_client(AUTH_MODE=mode, JIRA_ENFORCE_PROJECT_PERMISSIONS="true"):
            pass


async def test_permissive_legacy_opt_out_still_works(client: httpx.AsyncClient):
    """The explicit legacy mode keeps accepting unverified identities."""
    resp = await client.get("/rest/api/2/myself", headers=basic("someone-new", "anything"))
    assert resp.status_code == 200 and resp.json()["name"] == "someone-new"
    assert (await client.get("/rest/api/2/myself")).json()["name"] == "admin"


# ---------------------------------------------------------------------------
# Operator CLI: enrolment and rotation without logging secrets
# ---------------------------------------------------------------------------


def _cli(db_url: str, *args: str, stdin: str = "", env: dict | None = None) -> subprocess.CompletedProcess:
    full_env = {**os.environ, "DATABASE_URL": db_url, "AUTH_MODE": "strict", **(env or {})}
    return subprocess.run(
        [sys.executable, "-m", "jira_emulator", "admin", *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=full_env,
        timeout=120,
    )


async def test_admin_cli_enrol_and_rotate(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path}/jira.db"
    async with app_client(AUTH_MODE="strict", DATABASE_URL=db_url):
        pass

    r = _cli(db_url, "create-user", "rfe-bot", "--password-env", "BOT_PW", env={"BOT_PW": "bot-pass-123"})
    assert r.returncode == 0, r.stderr
    r = _cli(db_url, "create-token", "rfe-bot", "--name", "slack")
    assert r.returncode == 0, r.stderr
    token = r.stdout.strip()
    assert token and token not in r.stderr
    r = _cli(db_url, "create-token", "rfe-bot", "--name", "slack")
    assert r.returncode != 0 and "--replace" in r.stderr
    r = _cli(db_url, "set-password", "admin", "--password-stdin", stdin="rotated-admin\n")
    assert r.returncode == 0, r.stderr
    assert "rotated-admin" not in r.stdout + r.stderr
    r = _cli(db_url, "revoke-token", "admin", "--all")
    assert r.returncode == 0, r.stderr
    r = _cli(db_url, "revoke-admin", "admin")
    assert r.returncode != 0 and "last active administrator" in r.stderr
    r = _cli(db_url, "list-users")
    assert "rfe-bot\tuser\tactive\tpassword=set\ttokens=1" in r.stdout

    async with app_client(AUTH_MODE="strict", DATABASE_URL=db_url) as client:
        me = await client.get("/rest/api/3/myself", headers=basic("rfe-bot@example.com", token))
        assert me.status_code == 200 and me.json()["name"] == "rfe-bot"
        assert (await client.get("/rest/api/2/myself", headers=bearer(token))).status_code == 200
        assert (await client.get("/rest/api/2/myself", headers=ADMIN)).status_code == 401
        assert (await client.get("/rest/api/2/myself", headers=bearer(DEFAULT_TOKEN))).status_code == 401
        assert (await client.get("/rest/api/2/myself", headers=basic("admin", "rotated-admin"))).status_code == 200
        # The bot is not an administrator.
        assert (await client.get("/api/admin/requests", headers=bearer(token))).status_code == 403


async def test_session_cookie_with_bad_authorization_header_is_rejected(strict_client):
    """A request that supplies credentials is judged on them, even with a live session."""
    resp = await strict_client.post("/rest/auth/1/session", json={"username": "admin", "password": "admin"})
    assert resp.status_code == 200
    cookie = {"JSESSIONID": resp.json()["session"]["value"]}

    assert (await strict_client.get("/rest/auth/1/session", cookies=cookie)).status_code == 200
    bad_bearer = await strict_client.get("/rest/auth/1/session", cookies=cookie, headers=bearer("bogus"))
    assert bad_bearer.status_code == 401
    bad_basic = await strict_client.get("/rest/api/2/myself", cookies=cookie, headers=basic("admin", "wrong"))
    assert bad_basic.status_code == 401
    good_basic = await strict_client.get("/rest/api/2/myself", cookies=cookie, headers=ADMIN)
    assert good_basic.status_code == 200


async def test_malformed_basic_encoding_is_rejected(strict_client):
    """Credentials wrapped in malformed base64 never authenticate (b64decode validates)."""
    valid = base64.b64encode(b"admin:admin").decode()
    for malformed in (valid + "!garbage", "YWR!taW46YWRtaW4=", valid[:-1]):
        header = {"Authorization": "Basic " + malformed}
        assert (await strict_client.get("/rest/api/2/myself", headers=header)).status_code == 401, malformed


async def test_oversized_password_is_a_401_not_a_400(strict_client):
    """bcrypt refuses >72-byte secrets; that must look like a wrong password."""
    long_secret = "x" * 80
    assert (await strict_client.get("/rest/api/2/myself", headers=basic("admin", long_secret))).status_code == 401


async def test_cli_password_rotation_ends_live_sessions(tmp_path):
    """A CLI rotation (separate process) invalidates sessions the server already issued."""
    db_url = f"sqlite+aiosqlite:///{tmp_path}/jira.db"
    async with app_client(AUTH_MODE="strict", DATABASE_URL=db_url) as client:
        resp = await client.post("/rest/auth/1/session", json={"username": "admin", "password": "admin"})
        cookie = {"JSESSIONID": resp.json()["session"]["value"]}
        assert (await client.get("/rest/api/2/myself", cookies=cookie)).status_code == 200

        r = _cli(db_url, "set-password", "admin", "--password-stdin", stdin="rotated-admin\n")
        assert r.returncode == 0, r.stderr

        # The pre-rotation session is dead without a server restart.
        assert (await client.get("/rest/api/2/myself", cookies=cookie)).status_code == 401
        login = await client.post("/rest/auth/1/session", json={"username": "admin", "password": "rotated-admin"})
        assert login.status_code == 200


async def test_enforcement_refuses_well_known_admin_credentials(tmp_path):
    """The permission model is only as good as the administrator identity."""
    db_url = f"sqlite+aiosqlite:///{tmp_path}/jira.db"
    # A volume bootstrapped with the default password and token.
    async with app_client(AUTH_MODE="strict", DATABASE_URL=db_url):
        pass
    with pytest.raises(RuntimeError, match="refuses to run"):
        async with app_client(AUTH_MODE="strict", JIRA_ENFORCE_PROJECT_PERMISSIONS="true", DATABASE_URL=db_url):
            pass
    # A strong password alone is not enough while the default token is active.
    db2 = f"sqlite+aiosqlite:///{tmp_path}/jira2.db"
    async with app_client(AUTH_MODE="strict", DATABASE_URL=db2, ADMIN_PASSWORD="a-strong-password"):
        pass
    with pytest.raises(RuntimeError, match="refuses to run"):
        async with app_client(
            AUTH_MODE="strict",
            JIRA_ENFORCE_PROJECT_PERMISSIONS="true",
            DATABASE_URL=db2,
            ADMIN_PASSWORD="a-strong-password",
        ):
            pass


async def test_every_route_declares_an_authenticating_dependency():
    """Route inventory: no /rest or /api route forgets authentication."""
    from jira_emulator.app import create_app

    app = create_app()
    authenticators = {"get_current_user", "require_admin", "get_optional_user", "_webhook_user", "web_access"}
    # Anonymous by design: sign-in/out, the anonymous health probe, and the
    # reset route, which authenticates and checks the admin role itself.
    anonymous = {
        "/login",
        "/logout",
        "/rest/auth/1/session",
        "/rest/api/2/serverInfo",
        "/rest/api/3/serverInfo",
        "/api/admin/reset",
    }
    for route in app.routes:
        path = getattr(route, "path", "")
        if not path.startswith(("/rest/", "/api/")) or path in anonymous:
            continue
        deps = [route.dependant.call] + [d.call for d in route.dependant.dependencies]
        names = {getattr(d, "__name__", "") for d in deps}
        assert names & authenticators, f"{path} has no authenticating dependency: {names}"


async def test_reset_refused_under_enforcement_with_default_config(tmp_path):
    """Reset must not recreate well-known credentials under enforcement.

    The hazard: credentials rotated with the CLI (so the volume is strong
    and enforcement starts) while the *configuration* still holds the
    defaults, which a reset would rebuild the administrator from.
    """
    db_url = f"sqlite+aiosqlite:///{tmp_path}/jira.db"
    # Phase 1: plain strict with default configuration, then rotate via the CLI.
    async with app_client(AUTH_MODE="strict", DATABASE_URL=db_url):
        pass
    r = _cli(db_url, "set-password", "admin", "--password-stdin", stdin="rotated-admin\n")
    assert r.returncode == 0, r.stderr
    r = _cli(db_url, "revoke-token", "admin", "--all")
    assert r.returncode == 0, r.stderr
    # Phase 2: enforcement starts (the volume's credentials are strong)...
    rotated = basic("admin", "rotated-admin")
    async with app_client(AUTH_MODE="strict", JIRA_ENFORCE_PROJECT_PERMISSIONS="true", DATABASE_URL=db_url) as client:
        assert (await client.get("/rest/api/2/myself", headers=rotated)).status_code == 200
        # ...but a reset would rebuild the administrator from the default
        # configuration, so it must be refused before any table is dropped.
        resp = await client.post("/api/admin/reset", headers=rotated)
        assert resp.status_code == 409
        assert "well-known" in resp.text
        # The database is untouched: the rotated password still works.
        assert (await client.get("/rest/api/2/myself", headers=rotated)).status_code == 200


async def test_webhook_secret_update_body_is_redacted_from_the_audit(strict_client):
    """Both webhook registration and update bodies carry a signing secret."""
    create = await strict_client.post(
        "/rest/webhooks/1.0/webhook",
        headers={**ADMIN, "Content-Type": "application/json"},
        json={
            "name": "hook",
            "url": "https://example.test/hook",
            "events": ["jira:issue_created"],
            "secret": "top-secret-1",
        },
    )
    assert create.status_code in (200, 201), create.text
    webhook_id = create.json()["self"].rstrip("/").split("/")[-1]
    update = await strict_client.put(
        f"/rest/webhooks/1.0/webhook/{webhook_id}",
        headers={**ADMIN, "Content-Type": "application/json"},
        json={
            "name": "hook",
            "url": "https://example.test/hook2",
            "events": ["jira:issue_updated"],
            "secret": "top-secret-2",
        },
    )
    assert update.status_code in (200, 204), update.text
    audit = (await strict_client.get("/api/admin/requests", headers=ADMIN)).json()
    bodies = " ".join(str(e.get("body")) for e in audit["requests"])
    assert "top-secret-1" not in bodies and "top-secret-2" not in bodies


async def test_attachment_filename_cannot_escape_the_directory(strict_client):
    key = (
        await strict_client.post(
            "/rest/api/2/issue",
            headers=ADMIN,
            json={"fields": {"project": {"key": "RHAIRFE"}, "issuetype": {"name": "Task"}, "summary": "fn"}},
        )
    ).json()["key"]
    resp = await strict_client.post(
        f"/rest/api/2/issue/{key}/attachments",
        headers=ADMIN,
        files={"file": ("../../evil.txt", b"content", "text/plain")},
    )
    assert resp.status_code == 200, resp.text
    att = resp.json()[0]
    assert "/" not in att["filename"] and att["filename"] == "evil.txt"
