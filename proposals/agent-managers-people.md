# Agent managers edit their own people, and administrators change emails

Status: plan v1, for review before implementation. Base: Hubzoid 2.2.7 branch
(`claude/project-thread-wln5ja`).

## Decisions already taken

- An agent manager is someone with `manage_access` on specific agents (a
  delegate). They may edit the **name and phone** of a person only when that
  person is "only in my agents": the person holds at least one grant in an
  agent the manager manages, and every grant they hold is in an agent the
  manager manages and inside the manager's ceiling there
  (`AccessService._holds_beyond` is false). So never an organization
  administrator, never another manager, never the manager themselves.
- For anyone else the manager changes access in their own agent only.
- People never edit their own email or phone. Account > Profile shows both read
  only (built separately in the People and sign-in UI work; not in this change).
  People already edit their own name (`hubzoid/auth/routes.py`, profile).
- Organization administrators get a real **Change email**.

## Part 1. Managers edit name and phone of their own people

### Service (`hubzoid/access/service.py`)

- New `may_edit_details(actor, scope, subject) -> bool`:
  org admin: any person account except themselves and service subjects
  (`workflow:`), `EVERYONE`. Delegate: the subject is a person (`@`), is not the
  actor, is not suspended, has at least one grant in `scope.hubs`, and
  `_holds_beyond(actor, scope, subject)` is false. Reuses the code `_may_renew`
  already uses.
- `set_phone(actor, subject, phone)`: replace `require_org_admin` with
  `may_edit_details`. Refusal for delegates is one message for every reason
  (`403 cannot_edit_details`, "Only an organization administrator can change
  this person's details."), so it does not reveal what else the person holds.
  A delegate's write records `phone_set_by = actor.subject`; an org admin's
  write records `phone_set_by = NULL` (trusted).
- New `set_name(actor, subject, name)`: same authority; name 1 to 200
  characters after strip; updates the account directory
  (`AccountDirectory.update(name=)`) and `hz_identities.display`. Audited
  `account_name`. Needs a linked account (`owui_id`), else 409 `no_account`.
- `create_account` / `POST /accounts`: accept `phone` from delegates. The new
  account only holds grants inside the delegate's ceiling, so it is "only in
  my agents" by construction; the phone is stored with `phone_set_by` = the
  delegate. `check_phone` runs before the account is created (as today).
- New `confirm_phone(actor, subject)`: org admins only; sets `phone_set_by`
  to NULL. Audited `phone_confirmed`.
- People list and person details (`portal.py` people endpoints,
  `account_info`): add per-row `can_edit_details` for the viewer. Phone is
  returned to a delegate only for rows where `can_edit_details` is true (today
  it is removed for every delegate row). Add `phone_set_by` (the manager's
  email, or null) for org admins and for that delegate.
  `account_info` today requires an org admin; add a delegate path that returns
  only name, subject, phone, `phone_set_by`, `can_edit_details` for a person
  they may edit, else 403 like other delegate refusals.

### Storage (migration, expand only)

- `op_0101` (next revision after the latest): add `hz_identities.phone_set_by
  TEXT NULL`. Existing numbers were set by organization administrators, so
  NULL keeps them trusted.
- `GrantStore.set_phone(..., set_by=None)` writes it in the same statement.
  `GrantStore.subject_for_phone` gains a sibling `phone_owner(phone) ->
  (subject, set_by) | None`.

### Inbound matching (`hubzoid/access/resolver.py`)

- `_ConsolePhones` knows its hub (`hub_key(hub_dir)`, the folder name the grants
  use). A recorded number counts as the person only when `set_by` is NULL, or
  `set_by` currently holds `manage_access` directly on this hub and is not
  suspended. Otherwise it is treated like an unknown number (falls back to the
  hub roster, as today).
- This is the security boundary: even if the person later gains access to
  another agent (or a grant races the edit), a number a manager typed works
  only in agents that manager manages until an org admin sets or confirms it.
  If the manager loses `manage_access`, their numbers stop matching there too
  (an org admin can Confirm).

### Settings UI (`portal/`)

- People > person > Account: the Phone row shows for org admins (as today)
  and for delegates when `can_edit_details`. A delegate gets the same
  `PhoneEditor`. A number with `phone_set_by` shows "Set by <manager>, works in
  their agents only" and, for org admins, a **Confirm** button.
- Name: an edit control next to the name in the person header for org admins
  and for delegates when `can_edit_details`.
- For a delegate viewing someone they can't edit: no Phone row; a short line
  "An organization administrator manages this person's details."
- Add user (`AccessDrawer.tsx`): show the optional Phone field to delegates
  too (today `me.org_admin` only).
- The agent's Access tab row opens the same person details, so no second
  editor.

### Management API and docs

- `POST /portal/api/accounts/{subject}/phone` accepts delegates (rules above).
- New `POST /portal/api/accounts/{subject}/name` `{name}`.
- New `POST /portal/api/accounts/{subject}/phone/confirm`.
- `docs/access-management.md` ("Delegated management and its ceiling", "User
  details"), `docs/PORTAL-ACCOUNT-CONTRACT.md`, `CHANGELOG.md`.

## Part 2. Change email (organization administrators)

### Rule

`POST /portal/api/accounts/{subject}/email` `{email, confirm_email}` where
`confirm_email` must equal the current email (typed, like Delete user). Org
admins only, never their own account (it would sign them out mid-request;
they ask another administrator).

Refused (nothing changes) when:

- the new email is invalid, equal to the old, or already used by any account
  (active, pending, or a deleted tombstone marker `DELETED_PREFIX`), or any
  grant or identity row already names it (pre-granted email);
- the account is managed by a company directory (SCIM, `source`), or is the
  first owner (`HUBZOID_ADMIN_EMAIL`), or is a service subject;
- Google sign-in is limited to domains (`OAUTH_ALLOWED_DOMAINS`) and the
  account is Google only or the whole organization signs in with Google, and
  the new email is outside them;
- the person is suspended (reactivate first);
- the person has workflow runs in progress that run as them (finish or cancel
  first), since a run carries its identity.

### What moves, in one transaction on the operational database

A single registry, `hubzoid/access/email_change.py: EMAIL_COLUMNS`, lists every
(table, column) that stores a person's email as a key or a live copy. The
change updates each with `UPDATE t SET c=:new WHERE c=:old`, guarded by the
access revision (`require_revision`) and bumping it. Current inventory from the
migrations (each to be confirmed while implementing):

| Group | Table.column |
|---|---|
| Account | `hz_users.email` |
| Access | `hz_grants.subject`, `hz_identities.subject` and `.email`, `hz_identity_attrs.subject`, `hz_workflow_access.subject` |
| Owned | `hz_artifacts.owner`, `hz_artifact_shares.principal`, `hz_report_series.owner`, `hz_personal_schedules.owner`, `hz_workflow_kv*.owner`, `hz_email_deliveries.owner`, `hz_conversations.owner_email`, `hz_personal_memory.email` |
| Connections | `hz_connector_tokens.email`, `hz_connect_states.subject` |
| Metadata keys | `hz_meta` keys `sign_in:<email>` |

Left under the old email on purpose (history): `hz_usage`, `hz_access_decisions`,
`hz_access_audit`, `hz_audit_events`, `created_by`/`decided_by`/`actor` columns.
One `account_email_changed` audit event records old and new.

A test reads every migration's tables and fails when a column whose name is in
a person-column list (`subject`, `owner`, `email`, `owner_email`, `principal`,
`user_email`) is neither in `EMAIL_COLUMNS` nor in an explicit "history"
allowlist, so a future table can't silently miss the move.

### Sign-in after the change

- Every session of the account ends; unused sign-in links stop.
- External sign-in links (Google, Microsoft, SSO rows in
  `hz_user_identities`) for the account are removed, because they attached to
  the old email.
- Password or link deployments: a one-time sign-in link for the new address is
  returned once, like Reset password.
- Google only: the person signs in with Google using the new email.
- API keys and assistant connections keep working (they hang off the account
  id and resolve the email at request time). To confirm while implementing.

### Afterwards

- The old email is held like a deleted account's (`mark_account_removed` +
  marker), so a later sign-up with it inherits nothing; only an org admin can
  create an account with it again.
- Files in hub folders that mention the old email (a hub's own
  `identity/access.py`, workflow owners or recipients) are not rewritten. The
  response lists those hub-relative paths (a bounded scan of text files under
  each registered hub) for the administrator to fix.
- Telegram bindings (`.inbound/telegram-bindings`) for the old email are
  rewritten to the new one, or removed so the person re-enrols. To decide
  while implementing.

### UI

People > person > `…` menu > **Change email** (org admins): new email, type the
current email to confirm, review the consequences (signed out everywhere, Google
or Microsoft link removed, files to fix), then the one-time link.

## Tests

- Service: delegate may/may not edit (only in my agents; holds another agent;
  holds a capability above my ceiling; org admin target; self; suspended; no
  grant in my agents); name set; phone set by delegate records `set_by`; admin
  set clears it; confirm; Add user with phone as delegate.
- Resolver: manager-set number matches in the manager's agent, not in another
  agent; after the manager loses manage_access; after confirm matches everywhere.
- Change email: every registry column moves; history stays; refusals; sessions
  and external links end; old email reserved; the registry-completeness test.
- Portal: delegate phone and name editors, Add user phone field.

## Out of scope

Self-service phone or email; per-agent phone numbers; the Account > Profile
display (separate work).
