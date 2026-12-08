"""Browser sign-in for the web UI.

In ``AUTH_MODE=strict`` every web route needs a signed-in session (the
``JSESSIONID`` cookie, shared with ``/rest/auth/1/session``), ``/admin/*``
needs the global admin role, and state-changing requests must come from the
emulator's own origin. Sign-in takes a password; API tokens are not login
passwords. ``permissive`` and ``none`` keep the legacy open UI, acting as
the default administrator.
"""

from urllib.parse import urlencode, urlsplit

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from jira_emulator.auth.middleware import _session_user
from jira_emulator.config import get_settings
from jira_emulator.database import get_db
from jira_emulator.models.user import User
from jira_emulator.services import auth_service

PUBLIC_PATHS = {"/login", "/logout"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


class WebLoginRequired(Exception):
    def __init__(self, next_url: str):
        self.next_url = next_url


class WebForbidden(Exception):
    def __init__(self, message: str):
        self.message = message


def login_redirect_url(next_url: str) -> str:
    return "/login?" + urlencode({"next": next_url})


def safe_next(next_url: str | None) -> str:
    """Only same-site relative paths; never an absolute or scheme-relative URL."""
    if not next_url or not next_url.startswith("/") or next_url.startswith("//") or "\\" in next_url:
        return "/"
    return next_url


def _origin_key(source: str) -> tuple[str, str, int] | None:
    """(scheme, hostname, effective port) of an Origin/Referer value, or None if unparseable."""
    try:
        parts = urlsplit(source)
        port = parts.port
        if port is None:
            port = 443 if parts.scheme == "https" else 80
        return (parts.scheme.lower(), (parts.hostname or "").lower(), port)
    except ValueError:
        # Malformed port or bracket syntax: treat as a foreign origin.
        return None


def _same_origin(request: Request) -> bool:
    """Reject cross-site form posts (CSRF). Same-origin requests carry Origin or Referer."""
    source = request.headers.get("origin") or request.headers.get("referer")
    if not source:
        # Non-browser clients send neither; the SameSite cookie already keeps
        # browsers from sending the session cross-site.
        return True
    allowed = {_origin_key(str(request.url))}
    base = urlsplit(get_settings().BASE_URL)
    if base.scheme and base.hostname:
        allowed.add(_origin_key(get_settings().BASE_URL))
    allowed.discard(None)
    key = _origin_key(source)
    return key is not None and key in allowed


async def web_access(request: Request, db: AsyncSession = Depends(get_db, scope="function")) -> None:
    """Router-level dependency for every web UI route."""
    if get_settings().AUTH_MODE != "strict":
        return
    # Every state-changing request must come from the emulator's own origin —
    # including /login and /logout, or a foreign page could silently sign a
    # victim into (or out of) an account (login/logout CSRF).
    if request.method not in SAFE_METHODS and not _same_origin(request):
        raise WebForbidden("Cross-site request rejected.")
    if request.url.path in PUBLIC_PATHS:
        return
    user = await _session_user(request, db)
    if user is None:
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        raise WebLoginRequired(target if request.method in SAFE_METHODS else request.url.path)
    request.state.user = user
    request.state.is_admin = await auth_service.is_admin(db, user)
    from jira_emulator.services.permission_service import install_context

    await install_context(db, user)
    if (request.url.path.startswith("/admin") or request.url.path.startswith("/api/web/admin")) and not (
        request.state.is_admin
    ):
        raise WebForbidden("You must be a Jira administrator to open this page.")


async def web_actor(request: Request, db: AsyncSession) -> User:
    """The user a web action is attributed to."""
    user = getattr(request.state, "user", None)
    if user is not None:
        return user
    from jira_emulator.services.user_service import get_or_create_user

    return await get_or_create_user(db, "admin", "admin")
