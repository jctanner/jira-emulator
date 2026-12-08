"""Bootstrap identity: global roles and the first administrator.

Runs at startup and after a database reset or snapshot restore. It is
idempotent and never overwrites an existing password or API token:

* A database with no administrator gets one. If ``DEFAULT_USER`` already
  exists (an older volume from before roles), that user is granted the admin
  role and keeps its credentials. Otherwise the user is created with
  ``ADMIN_PASSWORD`` and ``ADMIN_API_TOKEN`` (or the legacy default token).
* Operators rotate or recover credentials with ``jira-emulator admin ...``
  (see ``__main__.py``), not by changing environment variables.

Credential values are never logged.
"""

import logging

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from jira_emulator.models.api_token import ApiToken
from jira_emulator.models.role import ADMIN_ROLE, USER_ROLE, Role, UserRole
from jira_emulator.models.user import User
from jira_emulator.services import auth_service

logger = logging.getLogger(__name__)

DEFAULT_API_TOKEN = "jira-emulator-default-token"
DEFAULT_ADMIN_PASSWORD = "admin"


async def ensure_roles(db: AsyncSession) -> dict[str, Role]:
    roles = {r.name: r for r in (await db.execute(select(Role))).scalars().all()}
    for name in (ADMIN_ROLE, USER_ROLE):
        if name not in roles:
            role = Role(name=name)
            db.add(role)
            roles[name] = role
    await db.flush()
    return roles


async def grant_role(db: AsyncSession, user: User, role_name: str) -> bool:
    """Grant a global role; returns False if the user already had it."""
    roles = await ensure_roles(db)
    role = roles[role_name]
    exists = (
        await db.execute(select(UserRole.id).where(UserRole.user_id == user.id, UserRole.role_id == role.id))
    ).scalar_one_or_none()
    if exists is not None:
        return False
    db.add(UserRole(user_id=user.id, role_id=role.id))
    await db.flush()
    return True


async def revoke_role(db: AsyncSession, user: User, role_name: str) -> bool:
    roles = await ensure_roles(db)
    row = (
        await db.execute(select(UserRole).where(UserRole.user_id == user.id, UserRole.role_id == roles[role_name].id))
    ).scalar_one_or_none()
    if row is None:
        return False
    await db.delete(row)
    await db.flush()
    return True


async def count_admins(db: AsyncSession) -> int:
    return (
        await db.execute(
            select(func.count(UserRole.id))
            .join(Role, Role.id == UserRole.role_id)
            .join(User, User.id == UserRole.user_id)
            .where(Role.name == ADMIN_ROLE, User.active.is_(True))
        )
    ).scalar_one()


async def ensure_bootstrap_admin(db: AsyncSession, settings) -> None:
    """Make sure an active administrator exists. Commits."""
    await ensure_roles(db)
    if await count_admins(db) == 0:
        username = settings.DEFAULT_USER
        user = (await db.execute(select(User).where(User.username == username))).scalar_one_or_none()
        if user is None:
            user = User(
                username=username,
                display_name="Admin User",
                email=f"{username}@example.com",
                password_hash=auth_service.hash_password(settings.ADMIN_PASSWORD),
            )
            db.add(user)
            await db.flush()
            raw_token = settings.ADMIN_API_TOKEN or DEFAULT_API_TOKEN
            db.add(
                ApiToken(
                    user_id=user.id,
                    name="Default Token",
                    token_hash=auth_service.hash_token(raw_token),
                    token_prefix=raw_token[:8],
                )
            )
            logger.info("Bootstrap administrator '%s' created", username)
        else:
            if not user.active:
                logger.warning(
                    "User '%s' is inactive and there is no other administrator; it was granted the admin "
                    "role but stays inactive until an operator reactivates it",
                    username,
                )
            else:
                logger.info("Granted the admin role to existing user '%s'; its credentials are unchanged", username)
        await grant_role(db, user, ADMIN_ROLE)
    from jira_emulator.services.permission_service import default_scheme

    await default_scheme(db)
    await db.commit()
    await _report_credentials(db, settings)


def _has_default_password(user: User) -> bool:
    return user.password_hash is not None and auth_service.verify_password(DEFAULT_ADMIN_PASSWORD, user.password_hash)


async def _has_default_token(db: AsyncSession, user: User) -> bool:
    # Tokens with an unknown (null) prefix are included, matching what
    # authentication accepts.
    tokens = (
        await db.execute(
            select(ApiToken).where(
                ApiToken.user_id == user.id,
                ApiToken.active.is_(True),
            )
        )
    ).scalars()
    return any(auth_service.verify_token_hash(DEFAULT_API_TOKEN, t.token_hash) for t in tokens)


async def _active_admins(db: AsyncSession) -> list[User]:
    from jira_emulator.models.role import ADMIN_ROLE, Role, UserRole

    return list(
        (
            await db.execute(
                select(User)
                .join(UserRole, UserRole.user_id == User.id)
                .join(Role, Role.id == UserRole.role_id)
                .where(Role.name == ADMIN_ROLE, User.active.is_(True))
                .order_by(User.id)
            )
        )
        .scalars()
        .all()
    )


async def well_known_admin_credentials(db: AsyncSession) -> list[str]:
    """Descriptions of well-known credentials held by *any* active administrator.

    The startup gate refuses enforcement while any of these are live: an
    administrator anyone can impersonate makes the whole permission model
    meaningless.
    """
    findings: list[str] = []
    for admin in await _active_admins(db):
        if _has_default_password(admin):
            findings.append(f"administrator '{admin.username}' still uses the well-known default password")
        if await _has_default_token(db, admin):
            findings.append(f"administrator '{admin.username}' still uses the well-known default API token")
    return findings


def reset_would_recreate_well_known_credentials(settings) -> bool:
    """Would a reset (which rebuilds the admin from configuration) recreate
    well-known credentials? Used to refuse the reset before any table is
    dropped, so the gate can never fire on a half-reset database."""
    if settings.ADMIN_PASSWORD == DEFAULT_ADMIN_PASSWORD:
        return True
    return not settings.ADMIN_API_TOKEN or settings.ADMIN_API_TOKEN == DEFAULT_API_TOKEN


GATE_MESSAGE = (
    "JIRA_ENFORCE_PROJECT_PERMISSIONS=true refuses to run while an administrator uses well-known "
    "credentials. Rotate them with 'jira-emulator admin set-password' and 'jira-emulator admin "
    "revoke-token', or set ADMIN_PASSWORD / ADMIN_API_TOKEN in the environment, then restart."
)


async def _report_credentials(db: AsyncSession, settings) -> None:
    """Warn about well-known or unapplied bootstrap credentials, without values.

    With project permission enforcement on, well-known credentials are not
    merely warned about: startup fails instead (see well_known_admin_credentials).
    """
    if settings.JIRA_ENFORCE_PROJECT_PERMISSIONS:
        findings = await well_known_admin_credentials(db)
        if findings:
            raise RuntimeError("; ".join(findings) + ". " + GATE_MESSAGE)
    user = (await db.execute(select(User).where(User.username == settings.DEFAULT_USER))).scalar_one_or_none()
    if user is None or not await auth_service.is_admin(db, user):
        return
    default_password = _has_default_password(user)
    default_token = await _has_default_token(db, user)
    if default_password:
        logger.warning(
            "Administrator '%s' still has the well-known default password; rotate it with "
            "'jira-emulator admin set-password'",
            user.username,
        )
    elif (
        "ADMIN_PASSWORD" in settings.model_fields_set
        and user.password_hash
        and not auth_service.verify_password(settings.ADMIN_PASSWORD, user.password_hash)
    ):
        logger.warning(
            "ADMIN_PASSWORD does not match the stored password for '%s'. It applies only when the "
            "administrator is first created; use 'jira-emulator admin set-password' to rotate it",
            user.username,
        )
    if default_token:
        logger.warning(
            "Administrator '%s' has an active well-known default API token; revoke it once clients use their own token",
            user.username,
        )


async def reinitialize_identity(settings) -> None:
    """After a reset or snapshot restore: create missing tables, ensure an admin, drop sessions.

    The bootstrap gate may raise (enforcement + well-known credentials);
    sessions are cleared regardless, so no stale session survives an
    identity change even when the gate fires.
    """
    from jira_emulator.auth.sessions import clear_sessions
    from jira_emulator.database import get_session_factory, init_db

    try:
        await init_db()
        async with get_session_factory()() as db:
            await ensure_bootstrap_admin(db, settings)
    finally:
        clear_sessions()
