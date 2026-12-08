"""Authentication service: password hashing, token generation, credential validation."""

import secrets
from datetime import datetime, timedelta

import bcrypt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from jira_emulator.models.api_token import ApiToken
from jira_emulator.models.user import User


def hash_password(password: str) -> str:
    """Hash a plaintext password with bcrypt."""
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    """Verify a plaintext password against a bcrypt hash."""
    return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))


def generate_token() -> str:
    """Generate a cryptographically secure random token."""
    return secrets.token_urlsafe(32)


def hash_token(raw_token: str) -> str:
    """Hash a raw API token with bcrypt for storage."""
    return bcrypt.hashpw(raw_token.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_token_hash(raw_token: str, token_hash: str) -> bool:
    """Verify a raw token against its stored bcrypt hash."""
    return bcrypt.checkpw(raw_token.encode("utf-8"), token_hash.encode("utf-8"))


async def create_api_token(
    db: AsyncSession,
    user: User,
    name: str,
    expiration_days: int | None = None,
    raw_token: str | None = None,
) -> tuple[ApiToken, str]:
    """Create a new API token for a user.

    Returns (ApiToken model, raw_token_string). The raw token is only
    available at creation time.
    """
    raw_token = raw_token or generate_token()

    expires_at = None
    if expiration_days is not None:
        expires_at = datetime.utcnow() + timedelta(days=expiration_days)

    token = ApiToken(
        user_id=user.id,
        name=name,
        token_hash=hash_token(raw_token),
        token_prefix=raw_token[:8],
        expires_at=expires_at,
    )
    db.add(token)
    await db.flush()
    return token, raw_token


def _token_candidates(raw_token: str):
    """Active tokens whose stored non-secret prefix matches (or is unknown)."""
    return (
        select(ApiToken)
        .options(selectinload(ApiToken.user))
        .where(
            ApiToken.active == True,  # noqa: E712
            (ApiToken.token_prefix == raw_token[:8]) | (ApiToken.token_prefix.is_(None)),
        )
    )


async def _match_token(db: AsyncSession, raw_token: str, stmt) -> User | None:
    now = datetime.utcnow()
    for token in (await db.execute(stmt)).scalars().all():
        if token.expires_at and token.expires_at < now:
            continue
        if not token.user.active:
            continue
        if verify_token_hash(raw_token, token.token_hash):
            token.last_used_at = now
            await db.flush()
            return token.user
    return None


async def validate_api_token(db: AsyncSession, raw_token: str) -> User | None:
    """Validate a Bearer token and return its owning active User, or None."""
    if not raw_token:
        return None
    return await _match_token(db, raw_token, _token_candidates(raw_token))


async def _find_login_user(db: AsyncSession, username_or_email: str) -> User | None:
    result = await db.execute(
        select(User).where((User.username == username_or_email) | (User.email == username_or_email))
    )
    user = result.scalars().first()
    if user is None or not user.active:
        return None
    return user


async def authenticate_password(db: AsyncSession, username_or_email: str, password: str) -> User | None:
    """Username/email + password only (browser and session login)."""
    user = await _find_login_user(db, username_or_email)
    if user is None or user.password_hash is None or not password:
        return None
    if not verify_password(password, user.password_hash):
        return None
    return user


async def authenticate_basic(db: AsyncSession, username_or_email: str, secret: str) -> User | None:
    """Basic auth: the secret is the user's password or one of *their* API tokens.

    Jira Cloud's Basic form is ``email:api_token``; Jira Data Center also
    accepts ``username:password``. A token only authenticates the user it
    belongs to, so a valid token cannot be paired with another username.
    """
    user = await authenticate_password(db, username_or_email, secret)
    if user is not None:
        return user
    owner = await _find_login_user(db, username_or_email)
    if owner is None or not secret:
        return None
    return await _match_token(db, secret, _token_candidates(secret).where(ApiToken.user_id == owner.id))


async def user_has_role(db: AsyncSession, user: User, role_name: str) -> bool:
    from jira_emulator.models.role import Role, UserRole

    result = await db.execute(
        select(UserRole.id)
        .join(Role, Role.id == UserRole.role_id)
        .where(UserRole.user_id == user.id, Role.name == role_name)
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def is_admin(db: AsyncSession, user: User) -> bool:
    from jira_emulator.models.role import ADMIN_ROLE

    return await user_has_role(db, user, ADMIN_ROLE)


async def change_password(
    db: AsyncSession,
    user: User,
    new_password: str,
    current_password: str | None = None,
) -> bool:
    """Change a user's password. If current_password given, verify it first."""
    if current_password is not None:
        if user.password_hash is None:
            return False
        if not verify_password(current_password, user.password_hash):
            return False

    user.password_hash = hash_password(new_password)
    await db.flush()
    return True
