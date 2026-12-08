# Jira Cloud permission schemes: contract notes

Extracted 2026-12-07 from Atlassian's published Jira Cloud platform REST v3
OpenAPI document (`swagger-v3.v3.json`, version
`1001.0.0-SNAPSHOT-4559e3c2`). The rendered developer.atlassian.com pages
are client-side only; the OpenAPI document is the machine-readable source.

## Endpoints

| Method and path | Success | Errors |
|---|---|---|
| `GET /rest/api/3/permissionscheme?expand=` | 200 `PermissionSchemes {permissionSchemes[]}` | 401 |
| `POST /rest/api/3/permissionscheme?expand=` body `PermissionScheme` | 201 `PermissionScheme` | 400 invalid; 401; 403 no permission; 422 grant limit |
| `GET /rest/api/3/permissionscheme/{schemeId}?expand=` | 200 | 401; 404 not found or no permission |
| `PUT /rest/api/3/permissionscheme/{schemeId}?expand=` | 200 | 400; 401; 403; 404; 422 |
| `DELETE /rest/api/3/permissionscheme/{schemeId}` | 204 | 401; 403; 404 |
| `GET /rest/api/3/permissionscheme/{schemeId}/permission?expand=` | 200 `PermissionGrants {expand, permissions[]}` | 401; 404 |
| `POST /rest/api/3/permissionscheme/{schemeId}/permission?expand=` body `PermissionGrant` | 201 `PermissionGrant` | 400 invalid expand or **the same permission grant is present**; 401; 403; 422 |
| `GET /rest/api/3/permissionscheme/{schemeId}/permission/{permissionId}?expand=` | 200 | 401; 404 |
| `DELETE /rest/api/3/permissionscheme/{schemeId}/permission/{permissionId}` | 204 | **400 if the grant is not found**; 401; 403 |
| `GET /rest/api/3/project/{projectKeyOrId}/permissionscheme?expand=` | 200 `PermissionScheme` | 401; 403 cannot view project configuration; 404 project not found or not viewable |
| `PUT /rest/api/3/project/{projectKeyOrId}/permissionscheme?expand=` body `IdBean {id}` | 200 `PermissionScheme` | 401; 403; 404 project or scheme not found |
| `GET /rest/api/3/mypermissions?projectKey&projectId&issueKey&issueId&permissions&…` | 200 `Permissions` | 400 `permissions` empty or invalid key; 401; 404 project/issue not found or not viewable |
| `GET /rest/api/3/permissions` | 200 `Permissions` | 401; 403 |
| `POST /rest/api/3/permissions/project` body `PermissionsKeysBean {permissions[]}` | 200 `PermittedProjects {projects[{id,key}]}` | 400 unknown project permission; 401 |
| `GET /rest/api/3/issue/{issueIdOrKey}` | 200 | 401; 404 not found **or no permission to view** |
| `GET /rest/api/3/project/{projectIdOrKey}` | 200 | 401; 404 not found **or no permission to view** |
| `POST /rest/api/3/issue` | 201 | requires *Browse projects* and *Create issues* in the target project |
| `GET /rest/api/3/serverInfo` | 200 | anonymous allowed; 401 only for incorrect credentials |

`mypermissions` semantics: global context = permission held in any project;
project context = in that project; issue context = in the issue's project.
"This operation can be accessed anonymously."

## Schemas

- `PermissionScheme {expand, id, self, name (required, unique), description, permissions[], scope}`
- `PermissionGrant {id, self, holder, permission}`
- `PermissionHolder {type (required), parameter, value, expand}`; for `user`,
  `parameter` and `value` are the accountId.
- `UserPermission {id, key, name, type, description, havePermission, deprecatedKey}`

## Holder types

`anyone`, `applicationRole`, `assignee`, `group` (parameter name, value
group id), `groupCustomField`, `projectLead`, `projectRole`, `reporter`,
`sd.customer.portal.only`, `user` (accountId), `userCustomField`.

## Built-in project permissions

Administration: `ADMINISTER_PROJECTS`, `EDIT_WORKFLOW`, `EDIT_ISSUE_LAYOUT`.
Project: `BROWSE_PROJECTS`, `MANAGE_SPRINTS_PERMISSION`, `SERVICEDESK_AGENT`,
`VIEW_DEV_TOOLS`, `VIEW_READONLY_WORKFLOW`. Issue: `ASSIGNABLE_USER`,
`ASSIGN_ISSUES`, `CLOSE_ISSUES`, `CREATE_ISSUES`, `DELETE_ISSUES`,
`EDIT_ISSUES`, `LINK_ISSUES`, `MODIFY_REPORTER`, `MOVE_ISSUES`,
`RESOLVE_ISSUES`, `SCHEDULE_ISSUES`, `SET_ISSUE_SECURITY`,
`TRANSITION_ISSUES`. Voters and watchers: `MANAGE_WATCHERS`,
`VIEW_VOTERS_AND_WATCHERS`. Comments: `ADD_COMMENTS`, `DELETE_ALL_COMMENTS`,
`DELETE_OWN_COMMENTS`, `EDIT_ALL_COMMENTS`, `EDIT_OWN_COMMENTS`.
Attachments: `CREATE_ATTACHMENTS`, `DELETE_ALL_ATTACHMENTS`,
`DELETE_OWN_ATTACHMENTS`. Time tracking: `DELETE_ALL_WORKLOGS`,
`DELETE_OWN_WORKLOGS`, `EDIT_ALL_WORKLOGS`, `EDIT_OWN_WORKLOGS`,
`WORK_ON_ISSUES`.

The emulator's supported subset is in `docs/project-permissions.md`.
