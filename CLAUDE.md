# CLAUDE.md — Jira Emulator

## What is this?

A lightweight Jira REST API emulator built with Python/FastAPI and SQLite. Designed for offline development, testing, CI/CD integration, and Claude AI integration via MCP. It provides feature parity with real Jira for common operations (issues, JQL search, workflows, auth, attachments).

**We must support and test three API surfaces: REST API v2, REST API v3, and the MCP service.** All three are first-class interfaces and must have test coverage. Any new feature or endpoint must work across v2 and v3, and corresponding MCP tools must be updated when applicable.

## Tech Stack

- **Python 3.11+**, **FastAPI**, **Uvicorn** (async web framework)
- **SQLAlchemy 2.0+** with asyncio + **aiosqlite** (async SQLite ORM)
- **Pydantic 2.5+** (request/response validation)
- **Lark** (JQL parser with context-free grammar)
- **Jinja2** (web UI templates, Pico CSS)
- **bcrypt** (password hashing)
- **FastMCP** (Model Context Protocol server for Claude integration)
- **Docker/Podman** + **supervisord** (containerization)

## Common Commands

**Always use the Makefile targets** — they handle `uv run`, correct env vars, and container orchestration. Do not invoke `pytest`, `uvicorn`, or container commands directly.

```bash
make test           # Run pytest suite: uv run pytest tests/ -x -q
make serve          # Start dev server with auto-reload (port 8080)
make serve-mcp      # Start MCP server (port 8081)
make serve-all      # Start both API and MCP servers
make run            # Build and run container (podman, port 8080)
make stop           # Stop container
make restart        # Stop + run
make logs           # Follow container logs
make status         # Show container status
make clean          # Remove container, image, and data volume
```

## Project Layout

```
src/jira_emulator/
  app.py              # FastAPI app factory, lifespan, exception handlers
  config.py           # Environment-based settings (pydantic)
  database.py         # SQLAlchemy engine/session factory
  __main__.py         # CLI entry point (serve, import)
  adf.py              # Atlassian Document Format serialization
  exceptions.py       # Custom exception hierarchy
  auth/middleware.py   # get_current_user / get_optional_user / require_admin dependencies
  auth/sessions.py     # In-memory JSESSIONID sessions (REST session login + web sign-in)
  admin_cli.py         # `python -m jira_emulator admin ...` enrolment/rotation commands
  jql/                # JQL search engine (Lark grammar, parser, transformer, functions)
  models/             # SQLAlchemy ORM models (~21 tables)
  routers/            # FastAPI route handlers (issues, search, projects, auth, etc.)
  services/           # Business logic layer (issue, search, import, auth, workflow, etc.)
  schemas/            # Pydantic request/response models
  web/                # Web UI (Jinja2 templates + routes)
tests/                # pytest test suite (~18 test files, ~110 test cases)
  conftest.py         # Fixtures: fresh in-memory SQLite DB per test, seed data
  fixtures/           # Test data (JSON import examples)
mcp_servers/          # FastMCP server for Claude integration (7 tools)
references/           # Jira API specs, JQL spec, auth spec, workflow research
```

## Architecture

- **Service layer pattern**: Routers handle HTTP concerns; services encapsulate business logic; models define schema; schemas define API contracts.
- **Async-first**: asyncio throughout (FastAPI, SQLAlchemy AsyncSession, httpx).
- **Dependency injection**: FastAPI `Depends()` for auth (`get_current_user`), DB sessions (`get_db`), config.
- **Error responses** follow Jira format: `{"errorMessages": ["..."], "errors": {...}}`

## Testing

- **pytest + pytest-asyncio** with `httpx.AsyncClient`
- Each test gets a fresh in-memory SQLite database (via `conftest.py` fixtures)
- Auth header in tests: Base64-encoded `admin:admin`
- The `client` fixture runs the explicit legacy `AUTH_MODE=permissive`; `strict_client` (and `app_client(**env)`) run the strict default. Auth and permission behaviour must be tested in strict mode.
- Run a single test: `pytest tests/test_issues.py::test_create_issue -x -v`
- **All three API surfaces must be tested**: REST API v2 (`/rest/api/2/...`), REST API v3 (`/rest/api/3/...`), and MCP tools. When adding or modifying functionality, ensure test coverage exists for each surface.

## Key Configuration (Environment Variables)

| Variable | Default | Description |
|---|---|---|
| `AUTH_MODE` | `strict` | `strict` validates credentials; `permissive` / `none` are legacy fixture opt-outs (see `docs/authentication.md`) |
| `ADMIN_PASSWORD` / `ADMIN_API_TOKEN` | `admin` / legacy default token | Bootstrap administrator; applied only on first creation, never on restart |
| `JIRA_ENFORCE_PROJECT_PERMISSIONS` | `false` | Jira Cloud project permission schemes; startup fails unless `AUTH_MODE=strict` and the admin uses neither well-known default credential |
| `DATABASE_URL` | `sqlite+aiosqlite:///data/jira.db` | Database connection |
| `PORT` | `8080` | Server port |
| `SEED_DATA` | `true` | Auto-load sample projects/workflows |
| `IMPORT_ON_STARTUP` | `false` | Auto-import JSON on startup |
| `ATTACHMENT_DIR` | `/data/attachments` | File upload storage |
| `REQUEST_AUDIT_MAX_ENTRIES` | `2000` | Request audit size; `0` disables |
| `REQUEST_AUDIT_MAX_BODY_BYTES` | `131072` | Request body bytes kept per audit entry |
| `RATE_LIMIT_FAULT` | empty (off) | Return Jira Cloud 429s with its rate-limit headers, e.g. `reason=jira-burst-based,every=3,methods=POST`; options in `rate_limit_fault.py` |
| `LEGACY_SEARCH` | `enabled` | `removed` makes `/search`, `/search/id` and `/expression/eval` return Jira Cloud's 410 (the MCP search tool uses `/search`, so it fails too) |

## Database Snapshots (Containerized Mode)

The emulator supports database backup and restore via the admin API, useful for test isolation and data recovery:

- `POST /api/admin/snapshots` — Create a snapshot of the current database and attachment files
- `GET /api/admin/snapshots` — List available snapshots
- `POST /api/admin/snapshots/{id}/restore` — Restore a snapshot in place (no process restart); the data is live when the call returns
- `DELETE /api/admin/snapshots/{id}` — Delete a snapshot and its attachment copy

Snapshots are stored in the persistent `/data` volume when running in a container: `snapshot_<label>_<ts>.db` plus `snapshot_<label>_<ts>.db.attachments/`. Restoring an older database-only snapshot leaves the attachment files alone.

## Request Audit

Every non-GET request under `/rest/` is recorded in memory (method, path as sent, query, body capped at `REQUEST_AUDIT_MAX_BODY_BYTES`, status, Basic-auth user), so test harnesses can check exactly what a client wrote. `GET /api/admin/requests?since=<seq>` reads it; `DELETE /api/admin/requests` clears it. It keeps the last `REQUEST_AUDIT_MAX_ENTRIES` (default 2000; 0 disables) and does not survive a restart.

## Conventions

- **DateTime format**: ISO 8601 with milliseconds: `2026-04-02T14:47:28.592+0000`
- **Issue keys**: Per-project auto-incrementing sequence (e.g., `RHAIRFE-1`, `RHAIRFE-2`)
- **API versioning**: Both v2 and v3 are first-class. v3 requests are rewritten to v2 endpoints internally via middleware (`app.py`), with `request.state.api_version` used to branch response format where they differ (e.g., pagination, ADF). Both must be tested independently.
- **Pagination**: v2 uses `startAt` (0-indexed) + `maxResults` (default 50). v3 uses `nextPageToken` (opaque base64 cursor) + `maxResults` + `isLast`. The v3 response omits `startAt` and includes `nextPageToken` only when more results exist.
- **Search endpoints**: All combinations are implemented:
  - Legacy `GET /search`, `POST /search`: v2 uses offset pagination with `total`; v3 uses cursor pagination (`nextPageToken`/`isLast`) and keeps `total`. Jira Cloud removed these in 2025, but jira-python and existing emulator clients still use them.
  - Enhanced `GET /search/jql`, `POST /search/jql`: Jira Cloud's contract on **both v2 and v3**. It uses cursor pagination with no `total`/`startAt`/`maxResults`, `fields` defaults to `id`, unbounded JQL (empty or `ORDER BY` only) is rejected with 400, and `expand` is a string.
  - `POST /search/approximate-count`: `{"count": n}` for bounded JQL.
- **JQL empty values**: `!=` and `NOT IN` never match an issue whose field is empty, as in Jira; write `OR field is EMPTY` to include those issues.
- **Auth and permissions**: `docs/authentication.md` (strict default, bootstrap, admin role, browser sign-in, operator CLI) and `docs/project-permissions.md` (opt-in permission schemes). Reads that can reveal issues must go through `issue_service.get_issue`, `project_service`, or the search services, which apply `permission_service`; every mutation must call `permission_service.require` with its permission.
- **Jira Cloud fidelity**: `docs/plans/jira-cloud-behaviour-audit-2026-11.md` tracks Jira Cloud changes and which ones the emulator mirrors.
- **Seed projects**: RHOAIENG, RHAIRFE, RHAISTRAT, TEST with standard workflows

## References

The `references/` directory contains Jira API specifications used to build this emulator:
- REST API v2 endpoint catalog
- JQL operators, fields, and functions
- Authentication methods (Basic, Bearer/PAT, Cookie)
- Attachment upload/download specs
- Workflow and status customization
- API v2 to v3 migration notes
