# Agent managers edit their own people

Status: implemented on this branch (final plan, after a Codex review of v1).
Base: Hubzoid 2.2.7 branch (`claude/project-thread-wln5ja`). Change email,
which v1 also covered, was dropped (see the end).

## Decisions taken

- An agent manager is someone with `manage_access` on specific agents (a
  delegate). They may change the **name and phone** of a person only when that
  person is "only in my agents": at least one grant in an agent the manager
  manages, and every grant in agents the manager manages and within what the
  manager could give there. So never an organization administrator, another
  manager, a blocked person, or the manager themselves.
- For anyone else the manager changes access in their own agent only. People
  can't change their own email or phone; Account > Profile shows both read only.
- A number a manager records is the person's number at once, in every agent.
  There is no approval step. (An earlier version kept a manager's number to
  the manager's own agents until an administrator confirmed it; it was dropped
  before release as more than this needs.)

## What it does

- Service (`hubzoid/access/service.py`): `_may_edit_details` (the rule above),
  `editable_details` for People from one snapshot, one refusal for every reason
  (`403 cannot_edit_details`). `set_phone`, new `set_name` (updates the account
  directory and `hz_identities.display`; `409 directory_managed` when a company
  directory owns the name), and `create_account` taking a phone from managers
  too, recorded in the same transaction as the binding. A taken number names
  its holder only to organization administrators.
- Storage: no new table. A manager's number is `hz_identities.phone`, as an
  administrator's is; a deleted account's number is freed.
- People screen: Name and Phone rows for whoever may change them, and a short
  reason for everyone else. Add user shows the optional Phone field to managers.
- API: `POST /portal/api/accounts/{subject}/phone` (managers too),
  `POST /portal/api/accounts/{subject}/name`. Docs:
  `docs/access-management.md`, `docs/PORTAL-ACCOUNT-CONTRACT.md`, `CHANGELOG.md`.

## Change email: dropped

Email addresses can't be changed. Someone who needs a new address gets a new
account (Add user), and the old one is deleted (Delete user frees its address).

## Tests

`tests/test_agent_manager_details.py`: who may and may not edit (other agent,
above the ceiling, administrators, self, blocked), name and phone set, a
manager's number working in every agent at once, uniqueness, Add user with a
phone, directory-managed names, People visibility, deleted accounts freeing a
number, and a manager not being told who holds a taken number.

## Out of scope

Self-service phone or email; per-agent phone numbers.
