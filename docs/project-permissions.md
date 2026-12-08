# Project permissions (Jira Cloud permission schemes)

Opt-in support for Jira Cloud **company-managed** project permission schemes,
so a non-admin identity (for example a bot) can be limited to specific
projects and actions. It is off by default.

```bash
AUTH_MODE=strict JIRA_ENFORCE_PROJECT_PERMISSIONS=true python -m jira_emulator serve
```

Startup fails if `JIRA_ENFORCE_PROJECT_PERMISSIONS=true` is combined with
`AUTH_MODE=permissive` or `none`: permissions are never enforced on
unverified identities. Startup also fails while the bootstrap administrator
still uses the well-known default password or the well-known default API
token — an administrator anyone can impersonate would make the whole model
meaningless. Rotate both (see `docs/authentication.md`) before enabling the
flag. With the flag off, schemes can still be prepared, and
every authenticated user keeps full access to every project, as before.

## Model

- **Schemes** hold **grants**: a `permission` key and a `holder`.
- Each project is associated with one scheme. A project with no association
  uses the **Default Permission Scheme**, created empty: no grant means no
  access. Deleting a scheme sends its projects back to the default.
- Holders: only `user` (`parameter` and `value` are the accountId, which is
  the emulator's numeric user id; see `GET /rest/api/2/user?username=`).
  Other Jira holder types (`group`, `projectRole`, `applicationRole`,
  `anyone`, `reporter`, `assignee`, …) are rejected with 400 and never
  grant anything.
- Permission keys: Jira Cloud's built-in project permissions. Global
  permissions (`ADMINISTER`, …) cannot be granted through a scheme; the
  global admin role (see `authentication.md`) plays *Administer Jira*.
- **Emulator simplification:** global administrators have every project
  permission without a grant.

Tables `permission_schemes`, `permission_grants` and
`project_permission_schemes` are created additively; existing projects,
issues and users are untouched.

## API (REST v2 and v3)

| Route | Who |
|---|---|
| `GET/POST /permissionscheme`, `GET/PUT/DELETE /permissionscheme/{id}` | admin |
| `GET/POST /permissionscheme/{id}/permission`, `GET/DELETE …/permission/{grantId}` | admin |
| `PUT /project/{keyOrId}/permissionscheme` (`{"id": schemeId}`) | admin |
| `GET /project/{keyOrId}/permissionscheme` | admin or `ADMINISTER_PROJECTS` (404 if the project is not browsable) |
| `GET /mypermissions?permissions=…[&projectKey|projectId|issueKey|issueId]` | any user |
| `POST /permissions/project` (`{"permissions": [...]}`) | any user |
| `GET /permissions` | admin |

Shapes follow the Cloud v3 contracts: schemes include `permissions` only with
`expand=permissions` (or `all`), except in create/update responses; grant
holders include `user` with `expand=user`. `PUT /permissionscheme/{id}` with
`permissions` replaces every grant. `mypermissions` needs `permissions`
(400 otherwise) and answers 404 for a project or issue the user cannot
browse; with no context it reports a permission held in any project. It
uses the same evaluator as enforcement. Permission `id`s are
emulator-assigned. Non-admins get 403 from `GET /permissionscheme` (Jira
Cloud lists schemes to any user).

The admin web UI at `/admin/permissions` creates, renames and deletes
schemes, adds and removes user grants, and assigns schemes to projects.

## What is enforced

| Permission | Enforced on |
|---|---|
| `BROWSE_PROJECTS` | Project list/lookup, components, every issue read (by key or id, sub-resources, attachments by id, bulk fetch), all JQL searches, totals, pagination and `approximate-count` (as a SQL condition, never by filtering a page), web UI lists and pages. Hidden issues and projects answer 404 exactly like missing ones; links, parents and subtasks in hidden projects are left out of responses. |
| `CREATE_ISSUES` (+ Browse) | `POST /issue`, web create. An unbrowsable target project is reported as not found (400). |
| `EDIT_ISSUES` | `PUT /issue`, issue properties (set/delete), web edit and rollback. |
| `ASSIGN_ISSUES` | Setting an assignee on create, changing it on edit or transition. |
| `MODIFY_REPORTER` | Setting a reporter other than yourself on create, or changing it on edit. |
| `DELETE_ISSUES` | `DELETE /issue`, web delete. |
| `TRANSITION_ISSUES` | `POST …/transitions` and the web status change; `GET …/transitions` lists nothing without it. |
| `ADD_COMMENTS` | `POST …/comment`, web comment. |
| `CREATE_ATTACHMENTS` | Attachment upload (REST and web). |
| `DELETE_ALL_ATTACHMENTS` / `DELETE_OWN_ATTACHMENTS` | Attachment delete. |
| `LINK_ISSUES` | Issue links — in *both* linked issues' projects, and both must be browsable, as in Jira Cloud — and remote links. |
| `MANAGE_WATCHERS` | Adding or removing a watcher other than yourself. |
| `ADMINISTER_PROJECTS` | Creating versions and creating, updating or deleting components. |

Further rules that close indirect paths:

- `update.comment` in `PUT /issue` needs `ADD_COMMENTS`.
- Creating a component or version implicitly, by naming an unknown one in
  issue `components`, `fixVersions` or `versions`, needs
  `ADMINISTER_PROJECTS`; existing ones can be used with the edit/create
  permission.
- Web rollback needs `EDIT_ISSUES` plus the permission of every field it
  reverts (`TRANSITION_ISSUES` for status, `ASSIGN_ISSUES`,
  `MODIFY_REPORTER`).
- Non-admins cannot create users implicitly by naming an unknown assignee,
  reporter or watcher (400); administrators keep the emulator's
  create-on-reference convenience.
- JQL `parent = KEY` cannot resolve an issue in a hidden project, so a hidden
  parent behaves exactly like a missing one.
- `POST /permissions/project` lists only projects the user can browse.

Fail-closed areas while enforcement is on:

- Dynamic webhooks (`/rest/api/2/webhook*`) can only be managed by
  administrators, and existing dynamic webhooks (registered before
  enforcement, or by a user later demoted) only receive events the owner can
  see in full: the event's project *and every issue the payload names* (a
  link event names both issues), re-checked at delivery time. Admin webhooks
  are always admin-only.
- `/api/admin/*`, imports, snapshots, reset and user management are
  admin-only in strict mode regardless of the flag.

The MCP server calls the REST API with its configured credentials, so it is
subject to the same checks as that identity.

## Not supported (first slice)

- Issue security levels, team-managed (next-gen) project permissions,
  project roles, groups and application roles.
- Comment edit/delete permissions and worklog permissions (the emulator has
  no comment edit/delete or worklog routes).
- `CLOSE_ISSUES`, `RESOLVE_ISSUES`, `MOVE_ISSUES`, `SCHEDULE_ISSUES`,
  `SET_ISSUE_SECURITY`, `ASSIGNABLE_USER` and other keys can be granted but
  nothing in the emulator checks them.
- Global reference metadata that does not reveal issues (statuses,
  priorities, issue types, fields, link types, users) stays visible to every
  authenticated user. Labels, however, belong to issues, so
  `GET /rest/api/{2,3}/label` only lists labels from projects the caller may
  browse.

## Example: a read-only bot and a submit bot

```bash
J=https://jira.example; A='-u admin:…'
DRAFT=$(curl -s $A "$J/rest/api/2/user?username=rfe-draft-bot" | jq -r .accountId)
SUBMIT=$(curl -s $A "$J/rest/api/2/user?username=rfe-submit-bot" | jq -r .accountId)
SCHEME=$(curl -s $A -H 'Content-Type: application/json' -X POST "$J/rest/api/3/permissionscheme" -d '{
  "name": "RFE bots",
  "permissions": [
    {"holder": {"type": "user", "parameter": "'$DRAFT'"},  "permission": "BROWSE_PROJECTS"},
    {"holder": {"type": "user", "parameter": "'$SUBMIT'"}, "permission": "BROWSE_PROJECTS"},
    {"holder": {"type": "user", "parameter": "'$SUBMIT'"}, "permission": "CREATE_ISSUES"}
  ]}' | jq .id)
curl -s $A -H 'Content-Type: application/json' -X PUT "$J/rest/api/3/project/RHAIRFE/permissionscheme" -d "{\"id\": $SCHEME}"
```

## Rollback

Unset `JIRA_ENFORCE_PROJECT_PERMISSIONS` (or set it to `false`) and restart.
Schemes and grants stay in the database, unused, until enforcement is
switched on again.
