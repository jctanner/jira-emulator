"""FastAPI application factory."""

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from jira_emulator import __version__
from jira_emulator.config import get_settings
from jira_emulator.database import get_database_lock, get_session_factory, init_db
from jira_emulator.exceptions import (
    DescriptionContentLimitExceededError,
    InvalidTransitionError,
    IssueNotFoundError,
    JQLParseError,
    LegacyApiRemovedError,
    ProjectNotFoundError,
)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown events."""
    settings = get_settings()

    # Configure logging
    logging.basicConfig(
        level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if settings.JIRA_ENFORCE_PROJECT_PERMISSIONS and settings.AUTH_MODE != "strict":
        raise RuntimeError(
            "JIRA_ENFORCE_PROJECT_PERMISSIONS=true requires AUTH_MODE=strict; project permissions "
            f"are never enforced on unverified identities (AUTH_MODE={settings.AUTH_MODE})"
        )

    # Import models so Base.metadata knows all tables
    import jira_emulator.models  # noqa: F401

    # Create tables
    await init_db()
    logger.info("Database tables created")

    # Seed data
    if settings.SEED_DATA:
        from jira_emulator.services.seed_service import load_seed_data

        factory = get_session_factory()
        async with factory() as db:
            try:
                await load_seed_data(db)
            except Exception:
                logger.exception("Failed to load seed data")

    from jira_emulator.services.bootstrap_service import ensure_bootstrap_admin

    async with get_session_factory()() as db:
        await ensure_bootstrap_admin(db, settings)

    logger.info("Auth mode: %s", settings.AUTH_MODE)
    if settings.AUTH_MODE != "strict":
        logger.warning("AUTH_MODE=%s accepts unverified identities; use it only for local fixtures", settings.AUTH_MODE)
    logger.info("Project permission enforcement: %s", settings.JIRA_ENFORCE_PROJECT_PERMISSIONS)
    logger.info("Web UI: %s", settings.BASE_URL)

    # Import on startup
    if settings.IMPORT_ON_STARTUP:
        import os

        import_dir = settings.IMPORT_DIR
        if os.path.isdir(import_dir):
            from jira_emulator.services.import_service import import_directory

            factory = get_session_factory()
            async with factory() as db:
                try:
                    result = await import_directory(db, import_dir)
                    await db.commit()
                    logger.info(
                        f"Startup import: {result.imported} imported, "
                        f"{result.updated} updated, {len(result.errors)} errors"
                    )
                except Exception:
                    logger.exception("Failed startup import")
        else:
            logger.warning(f"IMPORT_DIR '{import_dir}' does not exist, skipping startup import")

    worker_task = None
    database_lock = get_database_lock()
    app.state.database_operation_lock = database_lock
    # In-memory SQLite uses one shared connection; a background session would
    # contend with request sessions and make tests/non-server embeds unsafe.
    if settings.WEBHOOKS_ENABLED and settings.DATABASE_URL != "sqlite+aiosqlite://":
        from datetime import datetime, timedelta

        from jira_emulator.models.webhook import WebhookOutbox
        from jira_emulator.services.webhook_service import claim_due, deliver_once

        async def worker():
            while True:
                async with database_lock:
                    factory = get_session_factory()
                    async with factory() as db:
                        stale = (
                            (
                                await db.execute(
                                    __import__("sqlalchemy")
                                    .select(WebhookOutbox)
                                    .where(WebhookOutbox.state == "delivering")
                                )
                            )
                            .scalars()
                            .all()
                        )
                        for row in stale:
                            row.state = "pending"
                            row.next_attempt_at = datetime.utcnow()
                        await db.commit()
                        rows = await claim_due(db)
                    for row in rows:
                        # Re-authorize dynamic deliveries at send time: a
                        # grant removed after the event was queued (or an
                        # enforcement-enabled restart) must stop the delivery.
                        # The event's project is persisted on the row, so the
                        # check does not depend on the payload body.
                        if row.owner_user_id is not None:
                            from jira_emulator.services.webhook_service import recipient_may_receive

                            try:
                                async with factory() as db:
                                    try:
                                        payload = json.loads(row.payload) if row.payload else {}
                                    except ValueError:
                                        payload = {}
                                    fresh_row = await db.get(WebhookOutbox, row.id)
                                    if fresh_row is None:
                                        continue
                                    if not await recipient_may_receive(db, row.owner_user_id, payload, row.project_id):
                                        fresh_row.state = "dropped"
                                        fresh_row.last_error = "recipient no longer authorized"
                                        await db.commit()
                                        logging.getLogger(__name__).info(
                                            "Dropped queued webhook %s (%s): the recipient is no longer "
                                            "authorized to see it",
                                            row.id,
                                            row.event,
                                        )
                                        continue
                            except Exception:
                                # A transient failure must not kill the worker;
                                # leave the row pending and retry later.
                                async with factory() as db:
                                    fresh_row = await db.get(WebhookOutbox, row.id)
                                    if fresh_row is not None:
                                        fresh_row.state = "pending"
                                        await db.commit()
                                continue
                        ok, status, error = await deliver_once(row)
                        async with factory() as db:
                            fresh = await db.get(WebhookOutbox, row.id)
                            if fresh is None:
                                continue
                            fresh.last_status = status
                            fresh.last_error = error
                            if ok:
                                fresh.state = "delivered"
                                fresh.delivered_at = datetime.utcnow()
                            elif fresh.attempt_count >= 6 or (
                                status is not None and status < 500 and status not in {408, 409, 425, 429}
                            ):
                                fresh.state = "failed"
                                fresh.failed_at = datetime.utcnow()
                            else:
                                fresh.state = "pending"
                                fresh.next_attempt_at = datetime.utcnow() + timedelta(
                                    seconds=min(900, 2**fresh.attempt_count)
                                )
                            await db.commit()
                await asyncio.sleep(settings.WEBHOOK_WORKER_POLL_SECONDS)

        worker_task = asyncio.create_task(worker())
    try:
        yield
    finally:
        if worker_task:
            worker_task.cancel()
            try:
                await worker_task
            except asyncio.CancelledError:
                pass


def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    app = FastAPI(
        title="Jira Emulator",
        description="A lightweight Jira REST API v2 emulator",
        version=__version__,
        lifespan=lifespan,
    )

    # CORS. In strict mode browsers must not send the session cookie on
    # cross-origin requests; header credentials (Basic/Bearer) still work.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=get_settings().AUTH_MODE != "strict",
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Rewrite /rest/api/3/ -> /rest/api/2/ so v3 clients work
    class ApiVersionRewriteMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):
            if request.url.path.startswith("/rest/api/3/"):
                request.state.api_version = 3
                new_path = "/rest/api/2/" + request.url.path[len("/rest/api/3/") :]
                request.scope["path"] = new_path
            else:
                request.state.api_version = 2
            return await call_next(request)

    app.add_middleware(ApiVersionRewriteMiddleware)

    class DatabaseOperationMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):
            if request.url.path == "/api/admin/reset":
                return await call_next(request)
            async with app.state.database_operation_lock:
                return await call_next(request)

    app.add_middleware(DatabaseOperationMiddleware)

    # Request logging
    class RequestLoggingMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):
            start = time.perf_counter()
            response = await call_next(request)
            duration_ms = (time.perf_counter() - start) * 1000
            logger.info(
                "%s %s %d %.1fms",
                request.method,
                request.url.path,
                response.status_code,
                duration_ms,
            )
            return response

    app.add_middleware(RequestLoggingMiddleware)

    settings = get_settings()

    # Optional rate-limit fault injection. It sits outside the v3 rewrite so
    # rules match the path the client sent, and inside the request audit so
    # the audit records the 429s.
    if settings.RATE_LIMIT_FAULT:
        from jira_emulator.rate_limit_fault import FaultRule, RateLimitFaultMiddleware

        app.add_middleware(RateLimitFaultMiddleware, rule=FaultRule.parse(settings.RATE_LIMIT_FAULT))

    # Request audit, added last so it is outermost and records the path the
    # client sent (before the v3 rewrite).
    from jira_emulator.request_audit import RequestAudit, RequestAuditMiddleware

    app.state.request_audit = RequestAudit(settings.REQUEST_AUDIT_MAX_ENTRIES, settings.REQUEST_AUDIT_MAX_BODY_BYTES)
    app.add_middleware(RequestAuditMiddleware, audit=app.state.request_audit)

    # Register routers
    from jira_emulator.routers import (
        admin,
        attachments,
        auth,
        fields,
        issue_properties,
        issues,
        links,
        metadata,
        permissions,
        projects,
        remote_links,
        search,
        tokens,
        users,
        webhooks,
    )

    app.include_router(auth.router)
    app.include_router(attachments.router)
    app.include_router(issues.router)
    app.include_router(search.router)
    app.include_router(permissions.router)
    app.include_router(projects.router)
    app.include_router(metadata.router)
    app.include_router(fields.router)
    app.include_router(users.router)
    app.include_router(tokens.router)
    app.include_router(links.router)
    app.include_router(remote_links.router)
    app.include_router(issue_properties.router)
    app.include_router(admin.router)
    app.include_router(webhooks.api_router)
    app.include_router(webhooks.admin_router)

    # Web UI router
    from jira_emulator.web.routes import router as web_router

    app.include_router(web_router)

    from jira_emulator.web.auth import WebForbidden, WebLoginRequired, login_redirect_url

    @app.exception_handler(WebLoginRequired)
    async def web_login_required_handler(request: Request, exc: WebLoginRequired):
        from fastapi.responses import RedirectResponse

        return RedirectResponse(url=login_redirect_url(exc.next_url), status_code=303)

    @app.exception_handler(WebForbidden)
    async def web_forbidden_handler(request: Request, exc: WebForbidden):
        from html import escape

        from fastapi.responses import HTMLResponse

        return HTMLResponse(
            f"<h1>Forbidden</h1><p>{escape(exc.message)}</p><p><a href='/'>Home</a></p>", status_code=403
        )

    from fastapi import HTTPException as FastAPIHTTPException
    from fastapi.exception_handlers import http_exception_handler

    @app.exception_handler(FastAPIHTTPException)
    async def jira_http_exception_handler(request: Request, exc: FastAPIHTTPException):
        # Jira's error body is the ErrorCollection itself, not FastAPI's {"detail": ...}.
        if isinstance(exc.detail, dict) and "errorMessages" in exc.detail:
            return JSONResponse(status_code=exc.status_code, content=exc.detail, headers=exc.headers)
        return await http_exception_handler(request, exc)

    # Global exception handler for Jira-format errors
    @app.exception_handler(ValueError)
    async def value_error_handler(request: Request, exc: ValueError):
        return JSONResponse(
            status_code=400,
            content={"errorMessages": [str(exc)], "errors": {}},
        )

    @app.exception_handler(DescriptionContentLimitExceededError)
    async def description_content_limit_handler(request: Request, exc: DescriptionContentLimitExceededError):
        return JSONResponse(
            status_code=400,
            content={"errorMessages": [], "errors": {exc.field: exc.code}},
        )

    from jira_emulator.services.permission_service import PermissionDenied

    @app.exception_handler(PermissionDenied)
    async def permission_denied_handler(request: Request, exc: PermissionDenied):
        if not request.url.path.startswith(("/rest/", "/api/")):
            from html import escape

            from fastapi.responses import HTMLResponse

            return HTMLResponse(
                f"<h1>Forbidden</h1><p>{escape(exc.message)}</p><p><a href='/'>Home</a></p>", status_code=403
            )
        return JSONResponse(status_code=403, content={"errorMessages": [exc.message], "errors": {}})

    @app.exception_handler(LegacyApiRemovedError)
    async def legacy_api_removed_handler(request: Request, exc: LegacyApiRemovedError):
        return JSONResponse(status_code=410, content={"errorMessages": [str(exc)], "errors": {}})

    @app.exception_handler(IssueNotFoundError)
    async def issue_not_found_handler(request: Request, exc: IssueNotFoundError):
        return JSONResponse(
            status_code=404,
            content={"errorMessages": [str(exc)], "errors": {}},
        )

    @app.exception_handler(ProjectNotFoundError)
    async def project_not_found_handler(request: Request, exc: ProjectNotFoundError):
        return JSONResponse(
            status_code=404,
            content={"errorMessages": [str(exc)], "errors": {}},
        )

    @app.exception_handler(InvalidTransitionError)
    async def invalid_transition_handler(request: Request, exc: InvalidTransitionError):
        return JSONResponse(
            status_code=400,
            content={"errorMessages": [str(exc)], "errors": {}},
        )

    @app.exception_handler(JQLParseError)
    async def jql_parse_error_handler(request: Request, exc: JQLParseError):
        return JSONResponse(
            status_code=400,
            content={"errorMessages": [str(exc)], "errors": {}},
        )

    return app
