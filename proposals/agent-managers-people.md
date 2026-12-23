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

## Change email: dropped

Email addresses can't be changed. Someone who needs a new address gets a new
account (Add user), and the old one is deleted (Delete user frees its address).

## Tests

`tests/test_agent_manager_details.py`: who may and may not edit (other agent,
above the ceiling, administrators, self, blocked), name and phone set, a
manager's number matching only in their agents and stopping when they stop
managing, Confirm, uniqueness across both tables, Add user with a phone,
directory-managed names, People visibility, deleted accounts freeing a
manager's number, and a manager not being told who holds a taken number.

## Out of scope

Self-service phone or email; per-agent phone numbers.
