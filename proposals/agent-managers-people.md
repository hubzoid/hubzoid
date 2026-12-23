# Agent managers edit their own people

Status: implemented on this branch (final plan, after a Codex review of v1).
Base: Hubzoid 2.2.7 branch (`claude/project-thread-wln5ja`). Change email,
which v1 also covered, comes next as its own change (see the end).

## Decisions taken

- An agent manager is someone with `manage_access` on specific agents (a
  delegate). They may change the **name and phone** of a person only when that
  person is "only in my agents": at least one grant in an agent the manager
  manages, and every grant in agents the manager manages and within what the
  manager could give there. So never an organization administrator, another
  manager, a blocked person, or the manager themselves.
- For anyone else the manager changes access in their own agent only. People
  can't change their own email or phone; Account > Profile shows both read only.
- A number a manager records works only in agents that manager manages until an
  organization administrator confirms it.

## What it does

- Service (`hubzoid/access/service.py`): `_may_edit_details` (the rule above),
  `editable_details` for People from one snapshot, one refusal for every reason
  (`403 cannot_edit_details`). `set_phone`, new `set_name` (updates the account
  directory and `hz_identities.display`; `409 directory_managed` when a company
  directory owns the name), new `confirm_phone` (organization administrators),
  and `create_account` taking a phone from managers too, recorded in the same
  transaction as the binding. A taken number names its holder only to
  organization administrators.
- Storage: migration `op_0103` adds `hz_manager_phones` (subject, phone unique,
  `set_by` = the manager's account id, created). Kept apart from
  `hz_identities.phone`, so an older process during an upgrade never matches a
  manager's number. Confirm moves it to `hz_identities.phone`. Numbers stay
  unique across both tables; a deleted account's number (either table) is freed.
- Inbound matching (`hubzoid/access/resolver.py`): a manager's number counts
  only in a hub where its setter still holds `manage_access` and isn't blocked.
- People screen: Name and Phone rows for whoever may change them, "Set by …"
  with Confirm for administrators, and a short reason for everyone else. Add
  user shows the optional Phone field to managers.
- API: `POST /portal/api/accounts/{subject}/phone` (managers too),
  `POST /portal/api/accounts/{subject}/name`,
  `POST /portal/api/accounts/{subject}/phone/confirm`. Docs:
  `docs/access-management.md`, `docs/PORTAL-ACCOUNT-CONTRACT.md`, `CHANGELOG.md`.

## Next: Change email (organization administrators), its own pull request

Not in this change. Kept here as the starting point; the Codex review's
findings on it (directory-managed accounts, every stored copy of an email,
sessions and external links, a reserved old address) shape its own plan.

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

`tests/test_agent_manager_details.py`: who may and may not edit (other agent,
above the ceiling, administrators, self, blocked), name and phone set, a
manager's number matching only in their agents and stopping when they stop
managing, Confirm, uniqueness across both tables, Add user with a phone,
directory-managed names, People visibility, deleted accounts freeing a
manager's number, and a manager not being told who holds a taken number.

## Out of scope

Self-service phone or email; per-agent phone numbers.
