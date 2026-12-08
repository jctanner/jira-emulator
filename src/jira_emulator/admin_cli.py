"""Operator commands: ``jira-emulator admin <command>``.

Enrolment, rotation and recovery for an emulator database, run next to the
server (for example ``kubectl exec deploy/jira-emulator -- python -m
jira_emulator admin ...``). They work in every auth mode because they act on
the database directly, so they are the recovery path when no administrator
can sign in.

Secrets are never taken from command-line arguments (they would show in
process listings). A password comes from ``--password-stdin`` (first line of
standard input) or ``--password-env NAME``. A token is read the same way with
``--token-stdin`` / ``--token-env`` when the operator supplies its value, or
generated; only ``create-token`` writes a secret, the token, to stdout, and
nothing is logged.
"""

import argparse
import asyncio
import os
import sys
from typing import NoReturn

from sqlalchemy import select


def add_parser(subparsers) -> None:
    admin = subparsers.add_parser("admin", help="Manage users, credentials and administrators")
    cmds = admin.add_subparsers(dest="admin_command", required=True)

    def secret_args(p, kind: str, required: bool):
        group = p.add_mutually_exclusive_group(required=required)
        group.add_argument(f"--{kind}-stdin", action="store_true", help=f"Read the {kind} from standard input")
        group.add_argument(f"--{kind}-env", metavar="NAME", help=f"Read the {kind} from environment variable NAME")

    p = cmds.add_parser("list-users", help="List users, roles and credential status (no secrets)")

    p = cmds.add_parser("create-user", help="Create a user")
    p.add_argument("username")
    p.add_argument("--display-name")
    p.add_argument("--email")
    p.add_argument("--admin", action="store_true", help="Grant the global administrator role")
    secret_args(p, "password", required=True)

    p = cmds.add_parser("set-password", help="Set (rotate or recover) a user's password")
    p.add_argument("username")
    secret_args(p, "password", required=True)

    p = cmds.add_parser("create-token", help="Create an API token; prints it once to stdout")
    p.add_argument("username")
    p.add_argument("--name", required=True, help="Token name (unique per user)")
    p.add_argument("--expires-days", type=int, default=None)
    p.add_argument("--replace", action="store_true", help="Revoke an existing active token with this name first")
    secret_args(p, "token", required=False)

    p = cmds.add_parser("revoke-token", help="Revoke a user's API token(s)")
    p.add_argument("username")
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("--name")
    target.add_argument("--all", action="store_true")

    for name, help_text in (("grant-admin", "Grant the administrator role"), ("revoke-admin", "Remove it")):
        p = cmds.add_parser(name, help=help_text)
        p.add_argument("username")


def _read_secret(args: argparse.Namespace, kind: str) -> str | None:
    if getattr(args, f"{kind}_stdin", False):
        value = sys.stdin.readline().rstrip("\r\n")
    elif getattr(args, f"{kind}_env", None):
        name = getattr(args, f"{kind}_env")
        if name not in os.environ:
            _fail(f"environment variable {name} is not set")
        value = os.environ[name]
    else:
        return None
    if not value:
        _fail(f"the {kind} is empty")
    return value


def _fail(message: str) -> NoReturn:
    print(f"error: {message}", file=sys.stderr)
    sys.exit(2)


def run(args: argparse.Namespace) -> None:
    # Read secrets before touching the database so a bad invocation changes nothing.
    password = _read_secret(args, "password") if hasattr(args, "password_stdin") else None
    token = _read_secret(args, "token") if hasattr(args, "token_stdin") else None
    asyncio.run(_run(args, password, token))


async def _run(args: argparse.Namespace, password: str | None, token: str | None) -> None:
    import jira_emulator.models  # noqa: F401
    from jira_emulator.database import get_session_factory, init_db
    from jira_emulator.models.api_token import ApiToken
    from jira_emulator.models.role import ADMIN_ROLE
    from jira_emulator.models.user import User
    from jira_emulator.services import auth_service, bootstrap_service, user_service

    await init_db()
    async with get_session_factory()() as db:
        await bootstrap_service.ensure_roles(db)
        cmd = args.admin_command

        if cmd == "list-users":
            users = (await db.execute(select(User).order_by(User.username))).scalars().all()
            for u in users:
                tokens = (
                    (await db.execute(select(ApiToken).where(ApiToken.user_id == u.id, ApiToken.active.is_(True))))
                    .scalars()
                    .all()
                )
                role = "admin" if await auth_service.is_admin(db, u) else "user"
                print(
                    f"{u.username}\t{role}\t{'active' if u.active else 'inactive'}\t"
                    f"password={'set' if u.password_hash else 'none'}\ttokens={len(tokens)}"
                )
            return

        if cmd == "create-user":
            if password is None:
                _fail("a password is required")
            try:
                user = await user_service.create_managed_user(
                    db,
                    username=args.username,
                    display_name=args.display_name or args.username,
                    email=args.email or f"{args.username}@example.com",
                    password=password,
                )
            except ValueError as exc:
                _fail(str(exc))
            if args.admin:
                await bootstrap_service.grant_role(db, user, ADMIN_ROLE)
            await db.commit()
            print(f"created user {user.username}" + (" (administrator)" if args.admin else ""), file=sys.stderr)
            return

        found = await user_service.get_user_by_username(db, args.username)
        if found is None:
            _fail(f"user {args.username!r} does not exist")
        user = found

        if cmd == "set-password":
            if password is None:
                _fail("a password is required")
            await user_service.reset_password(db, user, password)
            await db.commit()
            print(f"password set for {user.username}", file=sys.stderr)
        elif cmd == "create-token":
            existing = (
                await db.execute(
                    select(ApiToken).where(
                        ApiToken.user_id == user.id, ApiToken.name == args.name, ApiToken.active.is_(True)
                    )
                )
            ).scalar_one_or_none()
            if existing is not None and not args.replace:
                _fail(f"an active token named {args.name!r} exists; pass --replace to rotate it")
            # Token names are unique per user, including revoked rows.
            stale = (
                await db.execute(select(ApiToken).where(ApiToken.user_id == user.id, ApiToken.name == args.name))
            ).scalar_one_or_none()
            if stale is not None:
                await db.delete(stale)
                await db.flush()
            record, raw = await auth_service.create_api_token(db, user, args.name, args.expires_days, raw_token=token)
            await db.commit()
            print(raw)
            print(f"token {record.name!r} created for {user.username}", file=sys.stderr)
        elif cmd == "revoke-token":
            stmt = select(ApiToken).where(ApiToken.user_id == user.id, ApiToken.active.is_(True))
            if args.name:
                stmt = stmt.where(ApiToken.name == args.name)
            rows = (await db.execute(stmt)).scalars().all()
            for row in rows:
                row.active = False
            await db.commit()
            print(f"revoked {len(rows)} token(s) for {user.username}", file=sys.stderr)
        elif cmd == "grant-admin":
            changed = await bootstrap_service.grant_role(db, user, ADMIN_ROLE)
            await db.commit()
            print(f"{user.username} {'is now' if changed else 'was already'} an administrator", file=sys.stderr)
        elif cmd == "revoke-admin":
            if await auth_service.is_admin(db, user) and await bootstrap_service.count_admins(db) <= 1:
                _fail("refusing to remove the last active administrator")
            changed = await bootstrap_service.revoke_role(db, user, ADMIN_ROLE)
            await db.commit()
            print(f"{user.username} {'is no longer' if changed else 'was not'} an administrator", file=sys.stderr)
