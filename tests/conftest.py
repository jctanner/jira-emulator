"""Shared pytest fixtures for the Jira Emulator test suite.

Each test function gets a fresh in-memory SQLite database with seed data
loaded via the application lifespan.  The async HTTP client talks directly
to the ASGI app -- no real network socket is opened.
"""

import atexit
import contextlib
import os
import shutil
import tempfile
from collections.abc import AsyncIterator

import httpx
import pytest

# ---------------------------------------------------------------------------
# Environment variables MUST be set before any application code is imported
# so that pydantic-settings picks them up from the environment.
# ---------------------------------------------------------------------------
os.environ["DATABASE_URL"] = "sqlite+aiosqlite://"
os.environ["AUTH_MODE"] = "permissive"
os.environ["SEED_DATA"] = "true"
# The default, /data/attachments, is the container volume and is not writable
# on CI runners or developer machines. Tests that need their own directory
# still override this with monkeypatch.
_ATTACHMENT_DIR = tempfile.mkdtemp(prefix="jira-emulator-test-attachments-")
atexit.register(shutil.rmtree, _ATTACHMENT_DIR, ignore_errors=True)
os.environ["ATTACHMENT_DIR"] = _ATTACHMENT_DIR

# Base64-encoded "admin:admin"
AUTH_HEADER = {"Authorization": "Basic YWRtaW46YWRtaW4="}


@contextlib.asynccontextmanager
async def app_client(**env: str) -> AsyncIterator[httpx.AsyncClient]:
    """A client for a fresh app with temporary environment overrides.

    The suite's default is the explicit legacy ``AUTH_MODE=permissive``;
    tests of the strict default pass ``AUTH_MODE="strict"``.
    """
    saved = {key: os.environ.get(key) for key in env}
    os.environ.update(env)
    try:
        from jira_emulator.auth.sessions import clear_sessions
        from jira_emulator.config import get_settings
        from jira_emulator.database import reset_engine

        get_settings.cache_clear()
        reset_engine()
        clear_sessions()

        from jira_emulator.app import create_app, lifespan

        app = create_app()
        async with (
            lifespan(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as ac,
        ):
            yield ac
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        from jira_emulator.config import get_settings

        get_settings.cache_clear()


@pytest.fixture()
async def client() -> AsyncIterator[httpx.AsyncClient]:
    """Yield an httpx.AsyncClient wired to a fresh FastAPI app instance.

    Each test gets a fresh in-memory database with seed data, through the
    app lifespan, in the explicit legacy ``AUTH_MODE=permissive``.
    """
    async with app_client() as ac:
        yield ac


@pytest.fixture()
async def strict_client() -> AsyncIterator[httpx.AsyncClient]:
    """Like ``client`` but in the default ``AUTH_MODE=strict``."""
    async with app_client(AUTH_MODE="strict") as ac:
        yield ac
