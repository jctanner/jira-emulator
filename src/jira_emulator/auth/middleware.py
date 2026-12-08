"""Authentication middleware — extracts and validates credentials from requests."""

import base64
import logging

from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from jira_emulator.config import get_settings
from jira_emulator.database import get_db
from jira_emulator.models.user import User
from jira_emulator.services import auth_service
from jira_emulator.services.user_service import get_or_create_user, get_user_by_username

logger = logging.getLogger(__name__)


def _parse_basic_auth(header_value: str) -> tuple[str, str] | None:
    """Parse Basic auth header, return (username_or_email, password) or None."""
    try:
        scheme, _, encoded = header_value.partition(" ")
        if scheme.lower() != "basic":
            return None
        decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
        username, _, password = decoded.partition(":")
        if not username:
            return None
        return username, password
    except Exception:
        return None


def _parse_bearer_auth(header_value: str) -> str | None:
    """Parse Bearer auth header, return token string or None."""
    try:
        scheme, _, token = header_value.partition(" ")
        if scheme.lower() != "bearer":
            return None
        return token.strip() if token.strip() else None
    except Exception:
        return None


def _extract_username(username_or_email: str) -> str:
    """Extract a username from an email address or return as-is."""
    if "@" in username_or_email:
        return username_or_email.split("@")[0]
    return username_or_email


async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
) -> User:
    """FastAPI dependency that resolves the current user from the request.

    Behavior depends on AUTH_MODE setting:
    - permissive: accept any auth, extract username, auto-create users
    - strict: validate credentials, return 401 on failure
    - none: no auth required, return default user
    """
    settings = get_settings()
    auth_header = request.headers.get("Authorization", "")

    if settings.AUTH_MODE == "none":
        user = await get_user_by_username(db, settings.DEFAULT_USER)
        if user is None:
            user = await get_or_create_user(db, "Admin User", settings.DEFAULT_USER)
        request.state.user = user
    elif settings.AUTH_MODE == "strict":
        user = await _strict_auth(request, db, auth_header, settings)
    else:
        user = await _permissive_auth(request, db, auth_header, settings)

    # Project permission enforcement (strict mode only; see permission_service).
    from jira_emulator.services.permission_service import install_context

    await install_context(db, user)
    return user


def _unauthorized(message: str) -> HTTPException:
    return HTTPException(status_code=401, detail={"errorMessages": [message], "errors": {}})


async def _session_user(request: Request, db: AsyncSession) -> User | None:
    from jira_emulator.auth.sessions import SESSION_COOKIE, get_session
    from jira_emulator.services.auth_service import session_epoch

    session = get_session(request.cookies.get(SESSION_COOKIE))
    if session is None:
        return None
    user = await db.get(User, session.user_id)
    if user is None or not user.active:
        return None
    # A password rotation (possibly from the admin CLI, another process)
    # bumps the epoch; sessions minted before it are no longer valid.
    if await session_epoch(db, user.id) != session.epoch:
        return None
    return user


async def _strict_auth(request: Request, db: AsyncSession, auth_header: str, settings) -> User:
    """Strict mode: validate credentials or return 401.

    Basic accepts ``username|email:password`` or Jira Cloud's
    ``email:api_token`` (the token must belong to that user). Bearer accepts
    a PAT. Without an Authorization header, a signed-in browser session
    (``JSESSIONID`` cookie) is accepted, as in Jira.
    """
    if auth_header:
        basic = _parse_basic_auth(auth_header)
        if basic:
            username_or_email, secret = basic
            user = await auth_service.authenticate_basic(db, username_or_email, secret)
            if user is None:
                raise _unauthorized("Authentication failed")
            request.state.user = user
            return user

        bearer_token = _parse_bearer_auth(auth_header)
        if bearer_token:
            user = await auth_service.validate_api_token(db, bearer_token)
            if user is None:
                raise _unauthorized("Invalid or expired token")
            request.state.user = user
            return user

        raise _unauthorized("Authentication failed")

    user = await _session_user(request, db)
    if user is not None:
        # A cookie is sent automatically by the browser, so cookie-only writes
        # must come from the emulator's own origin (Jira's XSRF check).
        from jira_emulator.web.auth import SAFE_METHODS, _same_origin

        if request.method not in SAFE_METHODS and not _same_origin(request):
            raise HTTPException(status_code=403, detail={"errorMessages": ["XSRF check failed"], "errors": {}})
        request.state.user = user
        return user

    raise _unauthorized("Authentication required")


async def get_optional_user(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
) -> User | None:
    """Like get_current_user, but anonymous requests get ``None`` instead of 401.

    Invalid credentials are still rejected in strict mode. Used for routes
    Jira Cloud serves anonymously, such as ``serverInfo``.
    """
    settings = get_settings()
    if settings.AUTH_MODE == "strict" and not request.headers.get("Authorization"):
        user = await _session_user(request, db)
        if user is not None:
            request.state.user = user
            from jira_emulator.services.permission_service import install_context

            await install_context(db, user)
        else:
            from jira_emulator.services.permission_service import clear_context

            # Never inherit a context on an anonymous request.
            clear_context()
        return user
    return await get_current_user(request, db)


async def require_admin(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> User:
    """Administrative routes: in strict mode the user must hold the global admin role.

    permissive and none keep their legacy behaviour (no role check), because
    their identities are not verified.
    """
    if get_settings().AUTH_MODE == "strict" and not await auth_service.is_admin(db, current_user):
        raise HTTPException(
            status_code=403,
            detail={"errorMessages": ["You must be a Jira administrator to perform this operation."], "errors": {}},
        )
    return current_user


async def _permissive_auth(request: Request, db: AsyncSession, auth_header: str, settings) -> User:
    """Permissive mode: extract user info but don't validate passwords."""
    basic = _parse_basic_auth(auth_header)
    if basic:
        username_or_email, _ = basic
        username = _extract_username(username_or_email)
        user = await get_or_create_user(db, username, username)
        request.state.user = user
        return user

    bearer_token = _parse_bearer_auth(auth_header)
    if bearer_token:
        user = await auth_service.validate_api_token(db, bearer_token)
        if user:
            request.state.user = user
            return user

    # Fall back to default user
    user = await get_or_create_user(db, "Admin User", settings.DEFAULT_USER)
    request.state.user = user
    return user
