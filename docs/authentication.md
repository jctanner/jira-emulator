# Authentication and administration

The emulator validates credentials by default (`AUTH_MODE=strict`). The
`permissive` and `none` modes remain as explicit legacy opt-outs for local
fixtures; they accept unverified identities and must not be combined with
project permission enforcement.

## Modes

| `AUTH_MODE` | Behaviour |
|---|---|
| `strict` (default) | Every authenticated route needs valid credentials; anything else gets 401. Administration needs the global admin role (403 otherwise). The web UI needs a browser sign-in. |
| `permissive` | Legacy. Basic auth takes the username without checking the password and creates unknown users; missing or invalid credentials fall back to `DEFAULT_USER`. No role checks. The web UI is open and acts as `admin`. |
| `none` | Legacy. Every request is `DEFAULT_USER`. No role checks. Open web UI. |

## Credentials accepted in strict mode

| Form | Accepted |
|---|---|
| `Authorization: Basic username:password` or `email:password` | Yes (Jira Data Center style) |
| `Authorization: Basic email:api_token` or `username:api_token` | Yes, when the token belongs to that user (Jira Cloud style) |
| `Authorization: Bearer <api_token>` | Yes (Jira Data Center PAT style) |
| `JSESSIONID` cookie from `POST /rest/auth/1/session` or the web sign-in | Yes, when no `Authorization` header is sent |

Rejected with 401: missing credentials, malformed headers, unknown users,
wrong passwords, unknown/expired/revoked tokens, tokens paired with another
user's name, and inactive users. No asserted username ever creates a user.
A request that sends credentials is judged only on them; a bad header is not
rescued by a session cookie.

Sign-in (`POST /rest/auth/1/session` and the `/login` page) takes a password;
API tokens are not sign-in passwords.

`GET /rest/api/{2,3}/serverInfo` is anonymous, as in Jira Cloud, so it is
the health/readiness probe. Supplied credentials are still validated there.

Error bodies use Jira's `{"errorMessages": [...], "errors": {}}` shape.

## Global roles

Two global roles exist: `admin` and `user` (tables `roles` and
`user_roles`, created additively on existing volumes). In strict mode the
admin role is required for:

- `/api/admin/*` (import, projects, reset, request audit, snapshots);
- `/admin/*` web pages and forms;
- `POST /rest/api/2/user`, `PUT /rest/api/2/user`,
  `PUT /rest/api/2/user/password` (other users' accounts);
- `/rest/webhooks/1.0/webhook*` (admin webhooks);
- permission scheme administration (see `project-permissions.md`).

Users keep self-service: `/myself`, `PUT /myself/password`, and their own
tokens under `/rest/pat/latest/tokens`. In strict mode a self-service
password change needs `currentPassword`, and any password change signs out
that user's sessions. The last active administrator cannot be deactivated or
lose the role.

## Bootstrap administrator

At startup, and after `POST /api/admin/reset` or a snapshot restore, the
emulator makes sure an active administrator exists:

1. If an active user already holds the admin role, nothing changes.
2. Otherwise, if `DEFAULT_USER` (default `admin`) exists, for example on a
   volume from before roles existed, it gets the admin role and **keeps its
   password and tokens**.
3. Otherwise `DEFAULT_USER` is created with `ADMIN_PASSWORD` (default
   `admin`) and one token named `Default Token` whose value is
   `ADMIN_API_TOKEN`, or the legacy `jira-emulator-default-token` when unset.

Changing `ADMIN_PASSWORD` or `ADMIN_API_TOKEN` never rewrites an existing
administrator. Startup warns, without printing values, when the
administrator still uses the well-known default password or token, or when
`ADMIN_PASSWORD` differs from the stored password. Credential values are
never logged.

A reset wipes all users, including bots and their tokens; it recreates only
the bootstrap administrator from the configuration. While
`JIRA_ENFORCE_PROJECT_PERMISSIONS=true` a reset that would rebuild the
administrator from well-known default configuration is refused with 409
before anything is dropped; rotate the configuration or the credentials
first. A snapshot restore whose credentials the gate refuses answers 409
with the reason (sessions are cleared either way).

## Enrolment, rotation and recovery

Run operator commands next to the server, against the same database. They
work in every mode and are the recovery path when nobody can sign in.
Secrets are read from stdin or a named environment variable, never from
arguments:

```bash
# Kubernetes example
kubectl exec -i deploy/jira-emulator -c jira-emulator -- \
  python -m jira_emulator admin set-password admin --password-stdin < new-password.txt

python -m jira_emulator admin list-users
python -m jira_emulator admin create-user rfe-creator-bot --password-env BOT_PASSWORD
python -m jira_emulator admin create-token rfe-creator-bot --name slack > token.txt   # token on stdout only
python -m jira_emulator admin create-token admin --name "Default Token" --replace --token-env NEW_TOKEN
python -m jira_emulator admin revoke-token admin --name "Default Token"
python -m jira_emulator admin grant-admin alice
python -m jira_emulator admin revoke-admin alice
```

Administrators can do the same in the web UI (`/admin/users/<name>`) or over
REST. A password reset in the UI signs that user's browser sessions out.

## Web UI sign-in

In strict mode every page redirects to `/login` until the user signs in.
The session cookie is `JSESSIONID` (HttpOnly, SameSite=Lax, Secure when
`BASE_URL` is https), lasts `SESSION_MAX_AGE_SECONDS` (default 12 hours),
and lives in memory: a restart, reset or restore signs everyone out.
`/admin/*` needs the admin role. Form posts whose `Origin`/`Referer` is not
the emulator's own origin or `BASE_URL` are rejected (CSRF) — including
`/login` and `/logout`, so a foreign page can neither sign a victim into an
attacker's account nor force a sign-out. Pages and forms act as the signed-in
user, so issues created in the UI have that reporter. Behind a TLS-terminating
proxy, set `BASE_URL` to the public https origin, or the emulator sees `http`
and rejects every same-origin form post.

Browser hardening in strict mode:

- REST writes authenticated only by the session cookie must also come from
  the emulator's own origin (`403 XSRF check failed` otherwise). Requests
  with Basic or Bearer credentials are unaffected.
- CORS does not allow credentials, so other origins (including other
  `localhost` ports) cannot use a signed-in session.
- Issue text rendered in the UI passes through an HTML allowlist (no
  scripts, event handlers or `javascript:` URLs), and uploaded files are
  served with `X-Content-Type-Options: nosniff` and
  `Content-Security-Policy: sandbox`.
- The request audit (`/api/admin/requests`) never keeps bodies of session
  logins, password changes, user creation, token creation or webhook
  registration (which carries a signing secret).
- Any password change — REST, web UI, or the admin CLI in another process —
  signs out that user's browser sessions immediately (a per-user session
  epoch is persisted in the database).

## Production posture of the shipped container

The container image runs its MCP sidecar (`EXPOSE 8081`) with the
administrator identity and, by default, the well-known bootstrap token, and
the sidecar itself has no inbound authentication. That is fine for local
development. For any shared or network-exposed deployment: set
`ADMIN_PASSWORD` and `ADMIN_API_TOKEN` (or rotate with the admin CLI), point
the sidecar's `JIRA_USER`/`JIRA_TOKEN` at a dedicated bot identity, and do
not expose port 8081 to untrusted networks.

## Migrating an existing deployment

1. Inventory every client and the credential it sends. A `JIRA_TOKEN`
   value in a manifest is not proof that it is valid in strict mode.
2. Make sure each client sends credentials that exist in the database:
   a password, or a token owned by the named user (Basic or Bearer).
   Unauthenticated health checks should call `serverInfo`.
3. Run a disposable copy of the volume (or a snapshot) with
   `AUTH_MODE=strict` and exercise the clients.
4. Switch the deployment to the new image (strict by default).

**Rollback:** set `AUTH_MODE=permissive` explicitly (and leave
`JIRA_ENFORCE_PROJECT_PERMISSIONS` unset) to restore the legacy behaviour
without a database change. The role tables are additive and are ignored by
older images.
