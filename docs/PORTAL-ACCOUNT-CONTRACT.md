# Portal account-state contract

How `/portal/api/access`, `/portal/api/people` and `POST /portal/api/people/block`
describe whether a person can use a hub, and *why* they can't when they can't.
The second half documents the account and change-request endpoints, and how a
caller authenticates.

## Callers and authority

Every endpoint takes the web app's session cookie (`hz_session`), verified
server-side. Writes must come from the same origin (`Origin` or `Referer` host
equals `Host`). An `Authorization` header is ignored; the Open WebUI API keys
that 1.x accepted are no longer read.

Authority is decided by `hubzoid/access/service.py` from the access store on
every write. A refusal from it has this body:

```json
{"detail": "Outside your access: ...", "code": "outside_ceiling"}
```

`detail` is safe to show. `code` is stable. Codes include `forbidden`,
`outside_ceiling`, `self_change`, `legacy`, `unknown_permission`, `blocked`,
`unavailable`, `conflict`, `account_exists`, `account_replaced`,
`invalid_password`, `invalid_request`, `accounts_unavailable`, `uncertain`,
`partial`, `role_partial`, `last_admin`, `google_managed`, `invalid_role`,
`pending`, `confirm_email`, `not_found`, `expired`, `not_pending`,
`plan_changed`, `session_required` and `too_many`.

## Two block markers, one enforcement answer

The access store keeps two independent per-subject markers. Enforcement
(`GrantStore.is_suspended`, and therefore `can()` / `permissions_for()`) treats a
subject as blocked when **either** is set.

| Marker | Set by | Cleared by |
|---|---|---|
| `suspended` | `POST /people/block` (API only; Settings no longer offers Block), a block made in an earlier release, or the store's `account_replaced` safeguard when a known email re-appears under a new account id. Blocking also **deletes every grant** for the subject. | `POST /people/block` with `suspended:false` (unblock; API only). Grants are **not** restored. |
| `account_unavailable` | The account is `pending` (signed up, not yet approved), or a complete directory read no longer lists an account that was previously bound. | Approving the account, or the account being present again (sign-in, or `POST /people/refresh`). Unblocking does not clear it. |

The API exposes both, plus their OR:

| Field | Type | Meaning |
|---|---|---|
| `suspended` | bool | Admin block marker. Unblocking can clear this. |
| `account_unavailable` | bool | Account-side block. Approve the account, or restore it, then refresh accounts. |
| `blocked` | bool | `suspended || account_unavailable`. Always equals what enforcement uses. **Gate "can I add access" on this, not on `status`.** |
| `status` | string | One display label, see precedence below. |

`blocked` is the only field that should drive "grants to this person will fail
(409)". `status` is for the badge.

## `status` precedence

Evaluated top to bottom; the first match wins.

| # | Condition | `status` |
|---|---|---|
| 1 | `suspended` | `blocked` |
| 2 | subject is `*` | `everyone` |
| 3 | subject starts with `workflow:` | `service` |
| 4 | no account id (`owui_id`, the stored name kept from 1.x; a pre-granted email, never signed in) | `awaiting-signup` |
| 5 | identity `pending` (a sign-up awaiting approval) | `pending-approval` |
| 6 | `account_unavailable` (bound account missing from the directory) | `blocked` |
| 7 | otherwise | `active` |

Reading the combinations the UI will actually meet:

| `status` | `suspended` | `account_unavailable` | `blocked` | Situation |
|---|---|---|---|---|
| `active` | false | false | false | Normal user. |
| `awaiting-signup` | false | false | false | Granted by email; hasn't signed in yet. Not blocked. |
| `pending-approval` | false | **true** | **true** | Signed up, awaiting approval. Blocked until approved; unblocking does nothing. |
| `blocked` | **true** | false | true | Admin block. Unblocking clears it. |
| `blocked` | false | **true** | true | Account deleted or missing. Unblocking does nothing. |
| `blocked` | **true** | **true** | true | Admin block on a pending or missing account. Unblocking clears the admin part only; `status` then becomes `pending-approval` or stays `blocked` with `account_unavailable=true`. |

Before this change `status` tested `is_suspended` first, so a pending user always
rendered as `blocked` and `pending-approval` was unreachable.

## Endpoints

### `GET /portal/api/me`

`subject`, `org_admin` and `manageable` as before, plus:

| Field | Meaning |
|---|---|
| `grantable` | `{hub: [permission]}` this caller may grant or remove in each hub they manage. A delegate's list is their current access there minus `manage_access`. A legacy hub has `[]`. |
| `account_admin` | Whether the caller may approve, reset, change the role of or delete accounts (organization administrators). |
| `can_create_accounts` | Organization administrators, and delegates managing at least one managed hub. |
| `accounts_configured` | Always `true` since 2.0 (accounts are the web app's own); kept for clients that read it. |
| `web_app` | Always `true` since 2.0; kept for clients that read it. |
| `via` | `session`. |

`GET /me?brief=1` omits these (the chat sidebar link polls it).

### `GET /portal/api/access?hub=…`

Each element of `rows[]` now carries `suspended`, `account_unavailable`,
`blocked` and the corrected `status` alongside the existing fields (`subject`,
`display`, `kind`, `perms`, `inherited`, `effective`, `center`). The response
also carries `grantable` (the caller's ceiling in this hub, display only) and
`viewer` (the caller's subject).

Note: an admin block deletes all grants, so a `suspended=true` row normally
disappears from `/access` altogether. Rows with `blocked=true` on this endpoint
are almost always `account_unavailable` (pending or missing accounts keep their
grants).

### `GET /portal/api/people`

Each element of `people[]` carries the same four fields. `blocked` keeps its old
meaning (`is_suspended`). `pending` is the raw identity column and is **not** the
same as `status === "pending-approval"`: pre-granted emails also have
`pending=1` with no `owui_id` (that is `awaiting-signup`). Use `status`.

`can_edit_details` says whether the viewer may change the person's name and
phone. `phone` (digits) is present for organization administrators, and for an
agent manager only where `can_edit_details` is true. `phone_set_by` is the
email of the agent manager who recorded the number, while it works only in
agents they manage; null once an organization administrator set or confirmed it.

### `POST /portal/api/access/grant`

Unchanged behaviour, clearer 409s:

| Cause | 409 `code` | `detail` |
|---|---|---|
| `suspended` | `blocked` | `This person is blocked, so they can't be given access.` |
| `status` `pending-approval` (a sign-up awaiting approval) | `pending` | Says the person signed up and is awaiting approval, and who approves it: an organization administrator is told to approve the account (here, or under People) and then give access; anyone else to ask an organization administrator. The body carries `subject`. |
| `account_unavailable` otherwise (a removed or missing account) | `unavailable` | `This account is unavailable in the chat app (awaiting approval or removed). Approve or restore it in People, then refresh accounts.` |

`POST /portal/api/access/apply` and a role change refuse the same way. An
organization administrator's "Approve and give access" is
`POST /portal/api/accounts/{subject}/approve` followed by the grant.

Revokes to blocked subjects still succeed.

### `POST /portal/api/people/block` `{subject, suspended?: true}`

Org admin only. Settings no longer calls it: it stays for API callers, and
for unblocking someone blocked in an earlier release. Returns the post-action
account state instead of a bare `{ok:true}`:

```json
{
  "ok": true,
  "subject": "bob@x.org",
  "changed": true,
  "message": null,
  "suspended": false,
  "account_unavailable": false,
  "blocked": false,
  "status": "active"
}
```

| Field | Meaning |
|---|---|
| `ok` | Request handled (kept for compatibility; always `true` on 2xx). |
| `changed` | Whether the store was written. Block: always `true`. Unblock: `true` only if the admin marker was set. |
| `message` | `null`, or a sentence to show the admin when the person is **still blocked** after an unblock. Prefixed `Admin block cleared.` when the admin marker was removed but the account is still unavailable, or `Not blocked by an admin.` when there was nothing to clear. |
| `suspended`, `account_unavailable`, `blocked`, `status` | State after the action, same semantics as above. |

Rules:

- An unblock with `changed=false` writes nothing: no audit row, no marker
  change. (It is still audited as `reactivate` when it does change something.)
- The `account_unavailable` marker is never touched by this endpoint. Enforcement
  is exactly as strong as before.
- Errors are unchanged: 403 for non-org admins or cross-origin, 409 for
  `LastAdminError` (blocking the last org admin), `*`, or an empty subject.

### `POST /portal/api/accounts`

```json
{"email": "ann@example.org", "name": "Ann", "sign_in": "password",
 "grants": [{"hub": "finance", "permission": "ledger"}]}
```

`sign_in` is `password` or `google`. Left out, it is `password`, or `google`
when [everyone signs in with Google](auth.md#everyone-signs-in-with-google);
then `/me` reports `sign_in.method: "google"` and asking for a password, a reset
or a sign-in link answers 409 `google_sign_in`. A `password` account is
created without a password and the result carries a one-time sign-in link
(`link`, `expires_at`) for the person to set one; an API caller may send
`password` instead. `google` is accepted only when `/me` reports Google sign-in
as available (Google configured and `OAUTH_MERGE_ACCOUNTS_BY_EMAIL=true`); the
account then has no password.

Creates an account with role `user` and applies the grants in one store
transaction. Returns `{ok, subject, owui_id, name, role, grants, revision}`
(plus `link` and `expires_at`) and never a password. A delegate must include at least one grant, and every
grant must be within their ceiling. An optional `phone` is recorded in the same
transaction and returned as `phone`, with `phone_set_by` when an agent manager
gave it (it works only in agents they manage until an administrator confirms
it); 409 `phone_taken` refuses before anything is created. Validation errors name the fields and never
echo a value.

| Status and code | Meaning |
|---|---|
| 409 `account_exists` | The email already has an account. Nothing was created or changed. The body carries `subject`. Settings then gives the reviewed access with `POST /accounts/grant`. |
| 409 `pending` | The email signed up and is awaiting approval. Nothing was created. The body carries `subject`. An organization administrator approves the account (`POST /accounts/{subject}/approve`), then gives access with `POST /accounts/grant`. |
| 409 `account_replaced` | The email belonged to a deleted account. Only an organization administrator can re-create it. |
| 409 `blocked` | The email is blocked. Nothing was created. |
| 403 `outside_ceiling`, `forbidden` | A grant the caller may not give. Nothing was created. |
| 422 `rejected`, `invalid_password` | The account store refused the email (for example a `localhost` address), or a sent password broke the minimum rule (8 characters, at most 72 bytes). |
| 503 `uncertain` | The account store did not confirm the result. The account may exist; a retry is safe. |
| 502 `partial` | The account was created but granting failed. The account is kept without access; the body names it. Retry with `POST /accounts/grant`. |

A retry never creates a second account: after `uncertain` or `partial`, the
account is found by email.

### `POST /portal/api/accounts/grant`

`{email, grants}` gives access to an existing account: Add user's **Try again**
after a `partial` create, an Add user whose email already has an account, and
API callers. It returns 404 `no_account` when the
email has no account, and never creates an account or an email-only grant.
There is no account search endpoint for people who manage only some agents.

The result carries `can_renew_invitation`: true when nobody has used the
account yet and the caller may make it a new link. When a later agent fails,
the refusal is `partial_access`, with `granted` and `failed`.

### `POST /portal/api/accounts/{subject}/invitation`

Body `{}`. A new one-time link (`{ok, subject, link, expires_at}`) for an
account nobody has used: active, role `user`, no password, no sign-in, no
linked provider and no used link. The earlier link stops working.
Organization administrators may call it, and so may the manager who made the
latest link while the account holds access in an agent they manage and nothing
beyond what they could give. Everyone else, and every other account, gets the
same 403 `cannot_renew`, so the answer tells nothing about the account. 409
`account_used` when the person signs in at the same moment, 409 `conflict` when
someone else has just made them a link or access kept changing. After a 503 the
new link may have been made and the earlier one stopped: call it again.

### Account actions (organization administrators)

| Method and path | Body | Notes |
|---|---|---|
| `GET /accounts/{subject}` | | `{subject, name, role, sign_in, console_admin, chat_admin, administrator}`. `role` is the account's role; `chat_admin` keeps its 1.x name. `sign_in` is `password`, `google` or null. `administrator` is `admin`, `user`, `console_only`, `chat_only` or `pending`. Reading never changes either side |
| `POST /accounts/{subject}/password` | `{}` or `{password}` | Without a password, returns a one-time link (`link`, `expires_at`) to share. Either way the account's other sessions end. 409 `google_managed` for a Google-only account |
| `POST /accounts/{subject}/approve` | | `pending` to `user`, then the identity is marked available |
| `POST /accounts/{subject}/role` | `{role: "user"\|"admin"}` | The Administrator role: the account's role first, then organization-wide `manage_access`. Returns `{ok, subject, role, changed, console_admin, chat_admin, administrator}`. 502 `role_partial` when only one side changed (the body carries `retry: true` and both sides); repeating the request finishes it. 409 `pending` before approval, 409 `last_admin` for the last administrator on either side |
| `DELETE /accounts/{subject}` | `{confirm_email}` | Removes every grant, then the account (a tombstone that keeps their chats; sessions, keys, sign-ins and connections end, share links stop); marks the email removed and frees their phone number. 422 `confirm_email` if the email doesn't match. 409 `last_admin` if it would remove the last administrator on either side. 502 `partial` if grants were removed but the account was not |

Each refuses your own account (`self_change`), and checks that the account
linked to the subject still has that email (`account_changed`).

### A person's name and phone

Organization administrators, and agent managers for people whose details they
manage ([access management](access-management.md#a-persons-name-and-phone-implemented)).
Anyone else gets 403 `cannot_edit_details`, whatever the reason.

| Method and path | Body | Notes |
|---|---|---|
| `POST /accounts/{subject}/name` | `{name}` | 1 to 200 characters. Returns `{ok, subject, name}`. 409 `directory_managed` when a company directory manages the name, 409 `no_account` before the person has an account |
| `POST /accounts/{subject}/phone` | `{phone}` | Empty clears it. Returns `{ok, subject, phone, phone_set_by}`. An agent manager's number has `phone_set_by` and works only in agents they manage. An organization administrator may set their own. 409 `phone_taken`, 422 `invalid_phone` |
| `POST /accounts/{subject}/phone/confirm` | | Organization administrators. Makes an agent manager's number work in every agent. 409 `nothing_to_confirm` when there is none |

### Change requests

Proposed by the agent's access tools (the `access_tools` capability). Only the proposer can
read, confirm or reject one. Anyone else gets 404.

| Method and path | Body | Notes |
|---|---|---|
| `GET /change-requests/{id}` | | The plan, `plan_hash`, status, expiry, current access and `problem` (why it could not apply now, or null) |
| `POST /change-requests/{id}/confirm` | `{plan_hash, password?}` | Session cookie. `password` sets a new account's password |
| `POST /change-requests/{id}/reject` | | Session cookie |

Statuses: `pending`, `applying`, `confirmed`, `rejected`, `expired`, `failed`.
A confirmation claims the request atomically, so it applies at most once, and
re-checks the proposer's current access. A request whose password was refused
stays `pending`. Any other failure marks it `failed`.

## UI guidance

- Disable *adds* in the Access drawer when `row.blocked`, not when
  `row.status === "blocked"` (pending users are blocked with a different label).
- Show `administrator` values `console_only` and `chat_only` as needing
  attention, and let the admin choose a role. Never fix them on read.
- On `role_partial`, show the message and offer to repeat the same request.
- A caller that unblocks through `POST /people/block` should render from its
  response body, and show `message` when `blocked && !suspended` afterwards.
