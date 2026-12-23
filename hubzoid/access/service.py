# Hubzoid access management. Apache-2.0 licensed like the rest of the repository.
"""The one authorization service for people, accounts and access changes.

Every Console route, every `/portal/api` caller and every agent tool goes
through `AccessService`. Route handlers and tools
never decide authority themselves: they build an `Actor` from a verified
identity and call a method here.

Rules (checked on every write, from the store, never from the caller):
  * Organization administrators (org-wide `manage_access`) keep their scope:
    every registered agent, organization administrators, public access and
    account actions.
  * A hub delegate (per-hub `manage_access`) may change access only in hubs
    they manage, and only within their ceiling: their own current effective
    permissions in that hub, minus `manage_access`. The ceiling bounds grants
    and revokes alike (a `use_hub` revoke removes everything, so it is refused
    when the person holds something outside the ceiling). Delegates cannot
    grant `manage_access`, change their own access, change public access or an
    organization administrator, or make account-wide changes. A capability
    registered with `delegate_grantable=False` is outside every delegate's
    ceiling.
  * Nobody, organization administrators included, can create new access for
    everyone signed in (`*`). An existing grant keeps working and only an
    organization administrator can remove it.
  * Only catalogue capabilities with an explicit grant can be granted. An
    `included` capability comes with `use_hub` and has no grant of its own; an
    obsolete grant (its capability is gone) can be removed, never granted.
  * Accounts are created with the chat-app role `user`. The password is never
    stored, logged, audited, returned or placed in a change request. A Google
    sign-in-only account gets a random password generated here that nobody is
    told, and is offered only when the chat app links Google sign-in to an
    existing account by email (`accounts.sign_in_options`). How an account was
    created is recorded (`sign_in:<email>` metadata) so the Console shows a
    Google-only account's password as managed through Google. In the default
    (Hubzoid) mode the Console sets no password: a new account and a password
    reset return a one-time sign-in link (`links_mode`), and a Google sign-in
    only account has no password at all.
  * Creating an account and granting its initial access touch two systems
    that cannot commit together. The account is never deleted to fake a
    rollback: if access fails after the account exists, the result says so
    (`partial`) and a retry grants access to that account
    (`grant_existing_account`), never creating a second one. A duplicate email
    changes nothing: the caller is told the user exists and edits them instead.
  * One Administrator role (`set_role`, organization administrators only)
    covers Hubzoid administration (org-wide `manage_access`) and the chat
    app's settings (its `admin` role). Both sides are set through their own
    services, chat app first; when one side fails the result names exactly
    which side is set (`role_partial`) and a retry completes it. A person whose
    two sides disagree is shown as such and never promoted implicitly. The last
    administrator (either side) can't be demoted or deleted.
  * Agent tools only propose (`propose`). A change request applies after the
    same person confirms the exact plan (`confirm`) with a verified web
    session: single use, short lived, re-checked at confirmation, audited.
  * Reads follow the same scope: `hub_access` and `person_access` cover only
    agents the actor manages (every agent for organization administrators).
  * Store or directory errors deny (fail closed).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from sqlalchemy import text

from .. import capabilities, deployment
from ..read_once import per_request
from .identity import normalize
from .store import (
    DELETED_MARKER,
    EVERYONE,
    MANAGE_ACCESS,
    NO_NEW_EVERYONE,
    ORG,
    USE_HUB,
    LastAdminError,
    PhoneTaken,
    RevisionConflict,
    phone_digits,
)

log = logging.getLogger("hubzoid.access")

#: Surfaces an Actor may carry. `console` is the Admin Console web session.
SURFACES = frozenset({"console", "owui", "web", "api", "mcp", "whatsapp", "telegram"})
#: Surfaces the proposal tools run on. Proposing is harmless and confirmation
#: needs a verified web session, so the messaging surfaces are included.
#: Anonymous, `workflow`, `system` and every Slack surface are refused.
TOOL_SURFACES = frozenset({"owui", "web", "api", "mcp", "whatsapp", "telegram"})
MAX_PENDING_REQUESTS = 20
# Seconds past its expiry after which a confirmation still marked "applying"
# was interrupted (applying takes seconds), and what the person is told.
APPLYING_GRACE_SECONDS = 300
INTERRUPTED = ("This change was interrupted while it was being applied. Check the person's access in "
               "Settings, then ask again if it is not there.")
# Refusals that happen before anything is written; a confirmation that hits one
# leaves its request pending so the manager can correct the input.
_RETRYABLE = frozenset({"rejected", "invalid_password", "google_sign_in"})
_REQUEST_ID = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")

UNAVAILABLE_MSG = (
    "This account is unavailable in the chat app (awaiting approval or removed). "
    "Approve or restore it in People, then refresh accounts."
)
PENDING_MSG = (
    "This person already signed up and is awaiting approval. An organization "
    "administrator approves the account under People, then access can be given."
)
PENDING_ADMIN_MSG = (
    "This person already signed up and is awaiting approval. Approve the account "
    "(here, or under People), then give access."
)
NO_ACCOUNT_MSG = (
    "This person has no account yet, and sign-up is off here, so they could never use "
    "this access. Nothing was changed. Use Add user to invite them: it creates their "
    "account and a sign-in link."
)
EXISTS_MSG = (
    "A user with this email already exists. Nothing was changed: edit that user's "
    "access instead."
)
#: Metadata markers kept next to the store (`GrantStore.metadata`).
#: `sign_in:<email>` is how the Console created the account ("password" or
#: "google"); `account_deleted:<email>` is the chat-app id of an account the
#: Console deleted, so People no longer lists that person.
SIGN_IN_PREFIX = "sign_in:"
#: `google_only:<account id>`: Google sign-in only is enforced for this
#: account (`auth.oidc.google_only`). Keyed by the account id, which is never
#: reused, and written before the account is created or switched, so the
#: restriction never lags the account. `sign_in:<email>` is only what People shows.
GOOGLE_ONLY_PREFIX = "google_only:"
#: One sign-in change per account at a time (`AccessService.switch_sign_in`).
SIGN_IN_LEASE_PREFIX = "sign_in_change:"
#: Far longer than a switch takes (a few writes); taken over after it, from a holder that died.
SIGN_IN_LEASE_SECONDS = 300.0


def google_only_token() -> str:
    """The value saved under `GOOGLE_ONLY_PREFIX`: any value means Google
    sign-in only (`auth.oidc.google_only`); each save gets its own."""
    import uuid

    return uuid.uuid4().hex
DELETED_PREFIX = DELETED_MARKER  # "account_deleted:"
ROLES = ("user", "admin")


@dataclass(frozen=True)
class Actor:
    """Who is acting. Built only from a verified identity: a Hubzoid session, an
    API key, or the bridge's trusted request identity. Never from
    a request body or a model argument."""

    subject: str  # normalized
    surface: str  # console|owui|web|api|mcp|whatsapp|telegram
    via: str  # "session" | "api-key" | "app-jwt" | "bridge"
    credential_id: str = ""  # the API key id or "app:<id>", for the record


@dataclass(frozen=True)
class Scope:
    org_admin: bool
    hubs: tuple[str, ...]  # hubs this actor may manage

    @property
    def any(self) -> bool:
        return self.org_admin or bool(self.hubs)


class Denied(Exception):
    """A refused request. `status` is an HTTP status, `code` a stable token and
    `message` safe to show (never a secret). `extra` carries structured, equally
    safe detail for callers (for example the account a partial result created)."""

    def __init__(self, status: int, code: str, message: str, *, extra: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra or {}


def ttl() -> int:
    raw = os.environ.get("HUBZOID_CHANGE_REQUEST_TTL", "").strip()
    try:
        value = int(raw) if raw else 900
    except ValueError:
        value = 900
    return max(60, min(value, 86400))


def check_password(password: str | None) -> str:
    """The minimum rule applied before a password is sent to the chat app. The
    message never repeats the password."""
    if not isinstance(password, str) or not password:
        raise Denied(422, "invalid_password", "Enter a password.")
    if len(password) < 8:
        raise Denied(422, "invalid_password", "Use a password of at least 8 characters.")
    if len(password.encode("utf-8")) > 72:
        raise Denied(422, "invalid_password", "Use a password of at most 72 bytes.")
    return password


def check_hubzoid_password(password: str | None) -> str:
    """Default mode's password rule (``hubzoid.auth.passwords``: 8 to 1024
    characters, hashed with Argon2id). The message never repeats the password."""
    from ..auth import passwords

    try:
        return passwords.check(password)
    except passwords.PasswordRejected as exc:
        raise Denied(422, "invalid_password", exc.message)


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def plan_hash(request_id: str, actor: str, plan: dict) -> str:
    return hashlib.sha256(
        _canonical({"id": request_id, "actor": actor, "plan": plan}).encode()
    ).hexdigest()


def _ops_from(grant: Iterable[str], revoke: Iterable[str]) -> list[tuple[str, str]]:
    # Revokes first, then grants, as the Console editor sends them.
    return [("revoke", normalize(p)) for p in revoke] + [("grant", normalize(p)) for p in grant]


class AccessService:
    """Authorization for Console, management API and agent tools. Cheap to
    construct; holds no per-request state."""

    def __init__(self, hub_dir: Path, *, accounts=None):
        self.hub_dir = Path(hub_dir)
        self._accounts_override = accounts

    # ---- plumbing -------------------------------------------------------------

    @property
    def store(self):
        from . import store_for

        try:
            return store_for(self.hub_dir)
        except Exception:  # noqa: BLE001
            log.exception("access service: store unavailable")
            raise Denied(503, "store_unavailable",
                         "Access data is unavailable. Try again shortly.")

    def accounts(self):
        """The account directory: Hubzoid's own accounts."""
        if self._accounts_override is not None:
            return self._accounts_override
        from . import accounts as accountlib

        try:
            return accountlib.for_deployment(self.hub_dir)
        except accountlib.AccountError as exc:
            raise Denied(exc.status, exc.code, exc.message)

    def links_mode(self) -> bool:
        """True when new accounts and password resets get a one-time sign-in
        link instead of a password typed in Settings: the directory in use
        says so (``HubzoidAccounts``)."""
        if self._accounts_override is not None:
            return bool(getattr(self._accounts_override, "links", False))
        try:
            return bool(getattr(self.accounts(), "links", False))
        except Denied:
            return False

    def _hubs(self) -> list[dict]:
        try:
            return deployment.hubs(self.hub_dir)
        except Exception:  # noqa: BLE001
            log.exception("access service: deployment unreadable")
            raise Denied(503, "deployment_unavailable",
                         "The deployment configuration is unavailable. Try again shortly.")

    def _hub_path(self, hub: str) -> Path:
        for h in self._hubs():
            if h["key"] == hub:
                return Path(h["path"])
        raise Denied(404, "unknown_hub", "Hub is not registered in this deployment")

    @per_request(copy=True)
    def catalog(self, hub: str) -> list[dict]:
        """Every capability this hub offers (`capabilities.catalog`): built-ins,
        connectors and restricted tools, plus granted ids that no longer exist,
        marked obsolete so they stay visible and removable."""
        hub = normalize(hub)
        path = self._hub_path(hub)
        try:
            granted = {p for (_s, _h, p) in self.store.list_grants(hub)}
        except Exception:  # noqa: BLE001 — without the store nothing is obsolete-listed
            log.warning("access service: grants unreadable while listing %s", hub)
            granted = set()
        return capabilities.catalog(path, granted=granted)

    def _audit(self, actor: Actor | str, action: str, **fields) -> None:
        who = actor.subject if isinstance(actor, Actor) else actor
        if isinstance(actor, Actor):
            fields.setdefault("surface", actor.surface)
        self.store.audit_event(who, action, **fields)

    # ---- who may do what --------------------------------------------------------

    def scope(self, actor: Actor) -> Scope:
        """The hubs `actor` manages, from the store. Blocked or unknown actors,
        workflow identities and the public wildcard manage nothing."""
        subject = normalize(actor.subject)
        if not subject or subject == EVERYONE or subject.startswith("workflow:"):
            return Scope(False, ())
        gs = self.store
        hubs = self._hubs()
        try:
            org = gs.can(subject, ORG, MANAGE_ACCESS)
            managed = tuple(
                h["key"] for h in hubs if org or gs.can(subject, h["key"], MANAGE_ACCESS)
            )
        except Exception:  # noqa: BLE001
            log.exception("access service: scope check failed")
            raise Denied(503, "store_unavailable",
                         "Access data is unavailable. Try again shortly.")
        return Scope(org, managed)

    def _require_scope(self, actor: Actor) -> Scope:
        scope = self.scope(actor)
        if not scope.any:
            raise Denied(403, "forbidden",
                         "Sign in with an account allowed to manage agent access.")
        return scope

    def require_org_admin(self, actor: Actor, message: str = "Organization admin required") -> Scope:
        scope = self.scope(actor)
        if not scope.org_admin:
            raise Denied(403, "org_admin_required", message)
        return scope

    def ceiling(self, actor: Actor, hub: str) -> frozenset[str]:
        """What `actor` may grant or revoke in `hub`. An organization
        administrator: every capability in the catalog. A delegate: their own
        current effective permissions there, minus `manage_access`."""
        hub = normalize(hub)
        scope = self._require_scope(actor)
        return self._ceiling(actor, scope, hub)

    def _ceiling(self, actor: Actor, scope: Scope, hub: str) -> frozenset[str]:
        if not scope.org_admin and hub not in scope.hubs:
            raise Denied(403, "forbidden", f"Cannot manage {hub}")
        entries = self.catalog(hub)
        obsolete = {e["permission"] for e in entries if e.get("obsolete")}
        grantable = {e["permission"] for e in entries if _grantable(e)}
        if scope.org_admin:
            return frozenset(grantable | obsolete)
        delegable = {e["permission"] for e in entries
                     if _grantable(e) and e.get("delegate_grantable", True)}
        try:
            held = self.store.permissions_for(actor.subject, hub)
        except Exception:  # noqa: BLE001
            raise Denied(503, "store_unavailable",
                         "Access data is unavailable. Try again shortly.")
        # An obsolete grant can only be removed, and only by someone who holds it.
        return frozenset((held & (delegable | obsolete)) - {MANAGE_ACCESS})

    def grantable(self, actor: Actor) -> dict[str, list[str]]:
        """{hub: [permission]} this actor may grant, for every hub they manage."""
        scope = self.scope(actor)
        return {hub: sorted(self._ceiling(actor, scope, hub)) for hub in scope.hubs}

    def can_create_accounts(self, actor: Actor) -> bool:
        scope = self.scope(actor)
        return scope.org_admin or bool(scope.hubs)

    # ---- reading access -----------------------------------------------------------

    def _readable(self, scope: Scope, hub: str) -> str:
        """`hub`, normalized, when `scope` may read it. Scope before existence,
        so a delegate learns nothing about agents they don't manage."""
        hub = normalize(hub)
        if not scope.org_admin and hub not in scope.hubs:
            raise Denied(403, "forbidden", f"Cannot manage {hub}")
        self._hub_path(hub)
        return hub

    def hub_access(self, actor: Actor, hub: str, *, scope: Scope | None = None) -> dict:
        """Everyone with access to one agent: the Console's Access tab and the
        `who_has_access` tool. Organization administrators and managers of
        `hub` only (403). `scope` is the actor's scope when the caller already
        resolved it for this request (the Console does, per request); by
        default it is read from the store.

        Returns hub, revision, public, public_reliant and rows
        sorted by subject. A row is a subject holding something in `hub`, or an
        organization administrator: subject, perms (direct grants here),
        inherited (organization-wide grants), kind (person|service), center,
        display, the account flags and status (`_account_state`) and effective
        (what the enforcer allows now: nothing while blocked, though `perms`
        keeps the grants). One consistent read of (revision, every grant): the
        revision describes exactly these rows, so an editor's concurrency guard
        is not defeated by new rows arriving under an old revision."""
        hub = self._readable(self.scope(actor) if scope is None else scope, hub)
        gs = self.store
        # One consistent read of (revision, every grant): the returned revision
        # describes exactly the rows below, so the editor's concurrency guard is
        # not defeated by new rows arriving under an old revision (or the reverse).
        revision, all_grants = gs.access_snapshot()
        rows = {}
        for subject, domain, perm in all_grants:
            if domain == hub or (domain == ORG and perm == MANAGE_ACCESS):
                row = rows.setdefault(
                    subject,
                    dict(
                        subject=subject,
                        perms=[],
                        inherited=[],
                        kind="service" if subject.startswith("workflow:") else "person",
                    ),
                )
                row["perms" if domain == hub else "inherited"].append(perm)
        def effective_for(subject: str) -> list[str]:
            # Mirrors GrantStore.permissions_for over the same snapshot: direct +
            # org-wide + public wildcard. Suspended subjects hold nothing.
            return sorted({
                p
                for (s, h, p) in all_grants
                if (s == subject or s == EVERYONE) and (h == hub or h == ORG)
            })

        # Every person's attribute, identity and account state in a few reads
        # over the same grants, not a few per row (hubzoid#207).
        snap = PeopleSnapshot(gs, all_grants)
        centers = gs.attr_values(hub, "center")
        identities = {i["subject"]: i for i in gs.identities()}
        for subject, row in rows.items():
            row["center"] = centers.get(normalize(subject))
            identity = identities.get(normalize(subject)) or {}
            row["display"] = identity.get("display") or subject
            state = snap.state(subject, identity)
            row.update(state)
            # Effective access must match the enforcer: a blocked account (admin
            # suspension OR an unavailable chat account) holds nothing, though its
            # direct grants are preserved separately in `perms`.
            row["effective"] = [] if state["blocked"] else effective_for(subject)
        public = any(
            s == EVERYONE and (h == hub or h == ORG) and p == USE_HUB
            for (s, h, p) in all_grants
        )
        # Chat accounts that enter only through "everyone signed in": signed
        # up, approved, not blocked, and without a direct grant in this hub.
        # Shown before an administrator removes that grant.
        public_reliant = 0
        if public:
            direct = {s for (s, h, p) in all_grants if h == hub and p == USE_HUB}
            for ident in identities.values():
                subject = ident["subject"]
                if (ident.get("owui_id") and not ident.get("pending") and subject != EVERYONE
                        and not subject.startswith("workflow:") and subject not in direct
                        and not snap.blocked(subject)):
                    public_reliant += 1
        return dict(hub=hub, revision=revision,
                    public=public, public_reliant=public_reliant,
                    rows=sorted(rows.values(), key=lambda r: r["subject"]))

    def person_access(self, actor: Actor, subject: str, hub: str | None = None) -> dict:
        """One person's (or service's) access in the agents `actor` manages, or
        only in `hub`, with where each capability comes from (`SOURCES`).
        Managers only (403); agents outside the actor's scope are never read.

        Returns subject, display, kind, organization_admin (holds the
        organization-wide grant), the account flags and status, revision and
        hubs: one entry per agent in scope, in deployment order, with hub,
        name, capabilities ([{permission, sources}], from the
        grants) and effective (what the enforcer allows now: nothing while
        blocked).

        `known` says whether the actor may see the person at all: an
        organization administrator always; a delegate only when the person
        holds a grant of their own in an agent the delegate manages (as on
        the Console's People and Access pages). Otherwise display, account
        state and organization_admin are withheld (None): "everyone signed
        in" alone never exposes someone from outside the delegate's agents."""
        scope = self._require_scope(actor)
        subject = normalize(subject)
        if not subject or subject == EVERYONE:
            raise Denied(422, "invalid_subject", "Name one person or service.")
        hubs = [self._readable(scope, hub)] if hub else list(scope.hubs)
        names = {h["key"]: h.get("name") or h["key"] for h in self._hubs()}
        gs = self.store
        revision, all_grants = gs.access_snapshot()
        managed = set(scope.hubs)
        known = scope.org_admin or any(s == subject and h in managed for s, h, _p in all_grants)
        if not known:
            hidden = dict(suspended=None, account_unavailable=None, blocked=None, status=None)
            entries = []
            for key in hubs:
                # Only what everyone signed in gets: never this person's own
                # (e.g. organization) grants, which the delegate may not see.
                public = {p: ["everyone"] for p, src in _sources(all_grants, subject, key).items()
                          if "everyone" in src}
                entries.append(dict(
                    hub=key, name=names.get(key, key),
                    capabilities=[dict(permission=p, sources=s) for p, s in public.items()],
                    effective=None,
                ))
            return dict(subject=subject, display=None,
                        kind="service" if subject.startswith("workflow:") else "person",
                        organization_admin=None, known=False, **hidden, revision=revision,
                        hubs=entries)
        identity = gs.identity(subject) or {}
        state = _account_state(gs, subject, identity)
        entries = []
        for key in hubs:
            sources = _sources(all_grants, subject, key)
            entries.append(dict(
                hub=key, name=names.get(key, key),
                capabilities=[dict(permission=p, sources=s) for p, s in sources.items()],
                effective=[] if state["blocked"] else sorted(sources),
            ))
        return dict(
            subject=subject, display=identity.get("display") or subject,
            kind="service" if subject.startswith("workflow:") else "person",
            organization_admin=(subject, ORG, MANAGE_ACCESS) in all_grants,
            known=True, **state, revision=revision, hubs=entries,
        )

    # ---- access changes -----------------------------------------------------------

    def _check_ops(self, actor: Actor, scope: Scope, subject: str, hub: str,
                   ops: list[tuple[str, str]], *, new_account: bool = False
                   ) -> list[tuple[str, str]]:
        """Validate one subject's change set in one hub. Returns normalized ops.
        Order of checks is part of the API contract (status codes).
        `new_account`: the grants accompany an account being created now, whose
        binding clears a stale "unavailable" marker in the same transaction."""
        gs = self.store
        subject, hub = normalize(subject), normalize(hub)
        ops = [(a, normalize(p)) for a, p in ops]
        if not subject:
            raise Denied(422, "invalid_subject", "a person or service is required")
        if any(a not in ("grant", "revoke") for a, _ in ops):
            raise Denied(422, "invalid_action", "Each change must grant or revoke")
        if hub == ORG:
            if not scope.org_admin or subject == EVERYONE or any(
                p != MANAGE_ACCESS for _, p in ops
            ):
                raise Denied(403, "forbidden",
                             "Only organization admins can manage organization administrators")
            # Invite-only covers organization administrators too: an email
            # with no account could never use the grant.
            if (any(a == "grant" for a, _ in ops) and not new_account
                    and self._needs_invite(subject)):
                raise Denied(409, "no_account", NO_ACCOUNT_MSG, extra=dict(subject=subject))
            return ops
        if not scope.org_admin and hub not in scope.hubs:
            raise Denied(403, "forbidden", f"Cannot manage {hub}")
        self._hub_path(hub)
        entries = {e["permission"]: e for e in self.catalog(hub)}
        existing = None
        for action, p in ops:
            entry = entries.get(p)
            if entry is not None and _grantable(entry):
                continue
            if existing is None:
                existing = set(gs.list_grants(hub))
            # A removed or renamed tool can still be revoked, never granted.
            if action == "revoke" and (subject, hub, p) in existing:
                continue
            if entry is not None and entry.get("default") == "included":
                raise Denied(422, "included",
                             f"{entry['label']} comes with Use this agent; it has no grant of its own.")
            raise Denied(422, "unknown_permission", "Unknown permission for this hub")
        if subject == EVERYONE:
            if any(a == "grant" for a, _ in ops):
                raise Denied(403, "no_new_everyone", NO_NEW_EVERYONE)
            if not (scope.org_admin and all(p == USE_HUB for _, p in ops)):
                raise Denied(403, "forbidden",
                             "Only organization admins may remove access for everyone signed in")
        if not scope.org_admin:
            self._check_delegate(actor, scope, subject, hub, ops)
        if any(a == "grant" for a, _ in ops):
            flags = _account_flags(gs, subject)
            if flags["suspended"]:
                raise Denied(409, "blocked", "This person is blocked, so they can't be given access.")
            if flags["account_unavailable"] and not new_account:
                _refuse_unavailable(gs, subject, scope.org_admin)
            if not new_account and self._needs_invite(subject):
                raise Denied(409, "no_account", NO_ACCOUNT_MSG, extra=dict(subject=subject))
        return ops

    def _needs_invite(self, subject: str) -> bool:
        """Invite-only: whether giving access to this email would be a dead end.

        In the default mode with self sign-up off (``ENABLE_SIGNUP`` and
        ``ENABLE_OAUTH_SIGNUP`` both unset), only an administrator creates
        accounts, so access given to an email with no account could never be
        used: the person can't create one. Such a grant is refused and points
        to Add user, which creates the account and its sign-in link. Service
        identities have no account and are never refused; neither is a
        deployment where people can still sign up (they claim the access then),
        nor one whose accounts live in another app (``links_mode`` false)."""
        if subject == EVERYONE or subject.startswith("workflow:") or "@" not in subject:
            return False
        if not self.links_mode():
            return False
        from ..auth import oidc
        from ..auth.routes import signup_open

        if signup_open(self.hub_dir) or oidc.joins_at_sign_in(
                subject, google_org=self._google_organization()):
            return False
        from .accounts import AccountError

        try:
            return self.accounts().find(subject) is None
        except (AccountError, Denied):
            return False  # unknown: the grant is harmless, refuse nothing

    def _check_delegate(self, actor: Actor, scope: Scope, subject: str, hub: str,
                        ops: list[tuple[str, str]]) -> None:
        gs = self.store
        target_manages = gs.can(subject, hub, MANAGE_ACCESS)
        for action, p in ops:
            if p == MANAGE_ACCESS or (action == "revoke" and p == USE_HUB and target_manages):
                raise Denied(403, "forbidden",
                             "Only organization admins may change administrator access")
        if subject == normalize(actor.subject):
            raise Denied(403, "self_change",
                         "You can't change your own access. Ask an organization administrator.")
        if gs.can(subject, ORG, MANAGE_ACCESS):
            raise Denied(403, "forbidden",
                         "Only organization admins may change an organization administrator's access")
        ceiling = self._ceiling(actor, scope, hub)
        outside = sorted({p for _, p in ops} - ceiling)
        try:
            held = self.store.permissions_for(actor.subject, hub) if outside else set()
        except Exception:  # noqa: BLE001 — wording only; the refusal below stands
            held = set()
        admins_only = [p for p in outside if p in held]
        if admins_only:
            # Held but not delegable: "not yours" would be untrue.
            raise Denied(
                403, "outside_ceiling",
                f"Only organization administrators can grant or remove {self._labels(hub, admins_only)}, "
                "even for people who hold it.",
            )
        if outside:
            raise Denied(
                403, "outside_ceiling",
                "Outside your access: you can only grant or remove capabilities you hold in "
                f"{hub}. Not yours: {self._labels(hub, outside)}.",
            )
        if any(a == "revoke" and p == USE_HUB for a, p in ops):
            held = {p for (s, h, p) in gs.list_grants(hub) if s == subject}
            beyond = sorted(held - ceiling - {USE_HUB})
            if beyond:
                raise Denied(
                    403, "outside_ceiling",
                    "Outside your access: removing all access would also remove capabilities "
                    f"you do not hold ({self._labels(hub, beyond)}). Ask an organization administrator.",
                )

    def _labels(self, hub: str, perms) -> str:
        """Console labels with their ids, for messages read by people and by the
        agent tools that pass the id back."""
        try:
            names = {e["permission"]: e["label"] for e in self.catalog(hub)}
        except Denied:
            names = {}
        return ", ".join(f"{names[p]} ({p})" if names.get(p) and names[p] != p else p for p in perms)

    def apply_access_change(self, actor: Actor, subject: str, hub: str,
                            ops: list[tuple[str, str]], *,
                            expected_revision: int | None = None,
                            request_id: str | None = None) -> int:
        """Check and apply one subject's change set in one hub atomically.
        The authority check and the write describe the same policy revision:
        when the caller gave none, a concurrent change re-runs the check."""
        gs = self.store
        for _attempt in range(3):
            scope = self._require_scope(actor)
            revision = gs.revision() if expected_revision is None else expected_revision
            checked = self._check_ops(actor, scope, subject, hub, ops)
            try:
                applied = gs.apply_changes(
                    normalize(subject), normalize(hub), checked,
                    expected_revision=revision,
                    actor=actor.subject, surface=actor.surface, request_id=request_id,
                )
                return applied
            except RevisionConflict as exc:
                if expected_revision is not None:
                    raise Denied(409, "conflict", str(exc))
            except (ValueError, LastAdminError) as exc:
                raise Denied(409, "conflict", str(exc))
        raise Denied(409, "conflict",
                     "Access kept changing while saving. Reload and try again.")

    def set_blocked(self, actor: Actor, subject: str, suspended: bool) -> bool:
        """Block or reactivate (organization administrators). Returns whether the
        admin marker changed; reactivating a subject that is not admin-blocked
        writes nothing."""
        self.require_org_admin(actor)
        gs = self.store
        subject = normalize(subject)
        if not subject or subject == EVERYONE:
            raise Denied(409, "invalid_subject", "a person or service is required")
        before = _account_flags(gs, subject)
        changed = suspended or before["suspended"]
        if changed:
            end_sessions = self._session_ender(subject) if suspended else None
            try:
                gs.suspend(subject, actor=actor.subject, suspended=suspended,
                           surface=actor.surface, in_transaction=end_sessions)
            except (LastAdminError, ValueError) as exc:
                raise Denied(409, "conflict", str(exc))
        return changed

    def _session_ender(self, subject: str):
        """Default mode: what ends a blocked person's sessions for good, run in
        the block's own transaction (``GrantStore.suspend``): the account's
        version moves, then every session is revoked
        (``UserStore.end_sessions_in``). A sign-in racing the block then either
        starts no session or has the one it started revoked, and lifting the
        block never brings an old sign-in (or a stolen cookie) back. Without
        the account store nothing is blocked (fail closed: the administrator
        retries)."""
        try:
            from ..auth import users

            accounts = users.store(self.hub_dir)
        except Exception:  # noqa: BLE001
            log.exception("block: account store unavailable")
            raise Denied(503, "store_unavailable",
                         "Accounts are unavailable right now. Try again shortly.")
        return lambda conn: accounts.end_sessions_in(conn, subject)

    def refresh_accounts(self, actor: Actor) -> int:
        """Re-read the account directory (organization administrators)."""
        self.require_org_admin(actor)
        directory_rows = getattr(self.accounts(), "directory", None)
        try:
            rows = directory_rows() if callable(directory_rows) else []
            self.store.reconcile_accounts(
                [dict(id=r["owui_id"], email=r["email"], name=r["display"], role=r["role"])
                 for r in rows]
            )
        except Exception:  # noqa: BLE001
            log.exception("account directory refresh failed")
            raise Denied(503, "accounts_unavailable",
                         "Account refresh failed. Try again shortly.")
        return len(rows)

    # ---- accounts ---------------------------------------------------------------

    def _account_target(self, actor: Actor, subject: str) -> dict:
        """Common guard for account-wide actions (organization administrators)."""
        self.require_org_admin(
            actor, "Only administrators can change a user's account or role.")
        subject = normalize(subject)
        if not subject or subject == EVERYONE or subject.startswith("workflow:"):
            raise Denied(422, "invalid_subject", "Choose a person's account.")
        if subject == normalize(actor.subject):
            raise Denied(409, "self_change",
                         "Change your own account in the chat app's settings.")
        identity = self.store.identity(subject) or {}
        if not identity.get("owui_id"):
            raise Denied(409, "no_account",
                         "No chat account is linked to this person yet. Refresh accounts first.")
        return identity

    def _live_account(self, directory, identity: dict) -> dict:
        from .accounts import AccountError

        try:
            account = directory.get(identity["owui_id"])
        except AccountError as exc:
            raise Denied(exc.status, exc.code, exc.message)
        if not account or normalize(account.get("email") or "") != identity["subject"]:
            raise Denied(409, "account_changed",
                         "The chat account linked to this person changed or was removed. "
                         "Refresh accounts and try again.")
        return account

    def _directory_call(self, fn, *args, **kwargs):
        from .accounts import AccountError

        try:
            return fn(*args, **kwargs)
        except AccountError as exc:
            raise Denied(exc.status, exc.code, exc.message)

    def sign_in_options(self) -> dict:
        """How a new account can sign in here (`accounts.sign_in_options`)."""
        from . import accounts as accountlib

        return accountlib.sign_in_options(self.hub_dir)

    def _google_organization(self) -> bool:
        """Whether everyone here who would use a password signs in with Google."""
        return self.sign_in_options().get("method") == "google"

    def _refuse_password_sign_in(self) -> None:
        if self._google_organization():
            raise Denied(409, "google_sign_in",
                         "People here sign in with Google, so there is no password or sign-in "
                         "link to make. An administrator can change that in Settings, "
                         "Organization, Sign-in.")

    def _new_password(self, email: str, password: str | None, sign_in: str) -> str | None:
        """The password to create the account with, checked before anything is
        created. Google sign-in only: a random one nobody is told.

        Default mode (``links_mode``): None unless the caller chose a password,
        because the person sets their own through a one-time link; a Google
        sign-in only account has no password at all."""
        links = self.links_mode()
        if sign_in == "password":
            self._refuse_password_sign_in()
            if links:
                return check_hubzoid_password(password) if password else None
            return check_password(password)
        if sign_in != "google":
            raise Denied(422, "invalid_sign_in", "Choose how they sign in.")
        if password:
            raise Denied(422, "invalid_request",
                         "An account that signs in with Google has no password to set.")
        self._check_google(email)
        if links:
            return None
        from .accounts import unusable_password

        return unusable_password()

    def _check_google(self, email: str) -> None:
        """Google sign-in only is offered when Google attaches to an existing
        account by email here, for the domains it accepts."""
        options = self.sign_in_options()
        if not options.get("google"):
            raise Denied(409, "google_unavailable",
                         "Google sign-in isn't set up to attach to accounts on this deployment. "
                         "Create the account with a password.")
        domains = options.get("google_domains")
        if domains is not None and email.rsplit("@", 1)[-1] not in domains:
            allowed = ", ".join(d for d in domains if d) or "no domains"
            raise Denied(422, "google_domain",
                         f"Google sign-in here accepts only these domains: {allowed}.")

    def create_account(self, actor: Actor, *, email: str, name: str, password: str | None = None,
                       grants: list[tuple[str, str]], sign_in: str | None = None,
                       request_id: str | None = None, phone: str | None = None) -> dict:
        """Create a chat login (role `user`), bind it and apply initial grants.

        An optional `phone` is recorded with the binding, in the same
        transaction. An agent manager may give one too: the new person holds
        only access the manager could give, so their number is recorded as
        that manager's (`set_phone`).

        `sign_in` is "password" (the caller's password) or "google" (Google
        sign-in only; see `_new_password`); None is the organization's way.
        Everything that can be checked is checked before the chat app is called. Binding and grants then commit
        in one store transaction. If that fails the account still exists: it is
        bound on its own when possible and the refusal says the account was
        created without access (`partial`), so a retry grants access to it
        instead of creating it again.

        Default mode (``links_mode``): a password account created without a
        password comes with a one-time sign-in link, in the result as
        ``link`` and ``expires_at`` (also on a `partial` refusal, since the
        account exists). A Google sign-in only account has no password."""
        email = normalize(email)
        if not _EMAIL.match(email) or len(email) > 320:
            raise Denied(422, "invalid_email", "Enter a valid email address.")
        name = (name or "").strip()
        if not name or len(name) > 200:
            raise Denied(422, "invalid_name", "Enter the person's name.")
        links = self.links_mode()
        if sign_in is None:
            sign_in = "google" if not password and self._google_organization() else "password"
        by_hub = self._group_grants(grants)
        # Someone who already has an account is told so first: how a new account
        # would sign in (its password, Google's domains) doesn't apply to them.
        scope, replace = self._check_new_account(actor, email, by_hub)
        secret = self._new_password(email, password, sign_in)
        wants_link = links and sign_in == "password" and not secret
        digits = self.check_phone(email, phone, name_holder=scope.org_admin) if phone else ""
        phone_set_by = self._actor_account(actor) if digits and not scope.org_admin else None
        phone_release = self._gone_holder(email, digits) if digits else None
        directory = self.accounts()
        from .accounts import AccountError

        new_id = None
        if links and sign_in == "google":
            import uuid

            new_id = str(uuid.uuid4())
            self._enforce_google_only(new_id)  # before it exists: never unrestricted
        try:
            if links:
                created = directory.create(email=email, name=name, password=secret, role="user",
                                           password_enabled=sign_in == "password",
                                           **({"account_id": new_id} if new_id else {}))
            else:
                created = directory.create(email=email, name=name, password=secret, role="user")
        except AccountError as exc:
            if exc.code == "account_exists":
                # Nothing is written: their account, password and access stay as they are.
                raise Denied(409, "account_exists", EXISTS_MSG, extra=dict(subject=email))
            if not exc.certain:
                raise Denied(503, "uncertain",
                             "The chat app didn't confirm whether the account was created. Try "
                             "again: if it was created, you'll be told the user exists, and it "
                             "won't be created twice.")
            raise Denied(exc.status, exc.code, exc.message)
        finally:
            secret = None  # noqa: F841 — not kept past the chat-app call
        if normalize(created.get("email") or "") != email or created.get("role") != "user":
            if self._remove_new(directory, created):
                raise Denied(502, "chat_app_error",
                             "The chat app created an unexpected account; it was removed.")
            raise Denied(502, "chat_app_error",
                         "The chat app created an unexpected account and it could not be removed. "
                         f"Check the account for {email} in the chat app.")
        account = dict(subject=email, name=name, sign_in=sign_in)
        self._record_sign_in(email, sign_in)
        try:
            revision = self._bind_with_grants(actor, email, created, name, by_hub,
                                              replace=replace, request_id=request_id,
                                              phone=digits, phone_set_by=phone_set_by,
                                              phone_release=phone_release)
        except Exception as exc:  # noqa: BLE001 — the account exists: report exactly that
            if isinstance(exc, Denied):
                reason = exc.message
            else:
                log.exception("account create: access could not be saved for a new account")
                reason = "Access could not be saved."
            bound = self._bind_only(actor, email, created, name, replace=replace,
                                    request_id=request_id)
            link = self._sign_in_link(directory, created, actor) if wants_link else {}
            raise Denied(
                502, "partial",
                f"The account for {email} was created, but access was not granted. {reason} "
                "Try again to grant access; the account won't be created twice.",
                extra=dict(account=account, access_granted=False, recorded=bound, reason=reason,
                           **link),
            )
        link = self._sign_in_link(directory, created, actor) if wants_link else {}
        if by_hub:
            self._teammate_added()
        return dict(
            subject=email, owui_id=created["id"], name=name, role="user", sign_in=sign_in,
            grants={h: sorted(p) for h, p in by_hub.items()}, revision=revision,
            **({"phone": digits, "phone_set_by": actor.subject if phone_set_by else None}
               if digits else {}),
            **link,
        )

    def _sign_in_link(self, directory, created: dict, actor: Actor) -> dict:
        """The one-time link for a new account (default mode), or a note saying
        it could not be made. The account exists either way; Reset password
        makes a new link."""
        try:
            return directory.issue_link(created["id"], purpose="set_password",
                                        created_by=actor.subject)
        except Exception:  # noqa: BLE001 — never undo the account over the link
            log.warning("account create: the sign-in link could not be made")
            return dict(link=None, link_error="The account was created, but its sign-in link "
                                              "could not be made. Use Reset password to make one.")

    def _bind_with_grants(self, actor: Actor, email: str, created: dict, name: str,
                          by_hub: dict[str, set[str]], *, replace: bool,
                          request_id: str | None, phone: str | None = None,
                          phone_set_by: str | None = None,
                          phone_release: str | None = None) -> int:
        """Bind the new account and apply its grants in one transaction, with
        the authority check re-run against the revision it writes on."""
        gs = self.store
        for _attempt in range(3):
            scope = self._require_scope(actor)
            base = gs.revision()
            planned = {
                hub: self._check_ops(actor, scope, email, hub,
                                     [("grant", p) for p in sorted(perms)], new_account=True)
                for hub, perms in by_hub.items()
            }
            try:
                return gs.bind_new_account(
                    email, owui_id=created["id"], display=name, grants=planned,
                    actor=actor.subject, expected_revision=base, replace=replace,
                    surface=actor.surface, request_id=request_id,
                    phone=phone, phone_set_by=phone_set_by, phone_release=phone_release,
                )
            except RevisionConflict:
                continue
            except ValueError as exc:
                raise Denied(409, "conflict", str(exc))
        raise Denied(409, "conflict", "Access kept changing while saving.")

    def _bind_only(self, actor: Actor, email: str, created: dict, name: str, *,
                   replace: bool, request_id: str | None) -> bool:
        """After a failed grant: record the new account without access (audited
        `account_create`), so People lists it and a retry finds it here. The
        periodic account sync also binds it later if this fails."""
        try:
            self.store.bind_new_account(
                email, owui_id=created["id"], display=name, grants={}, actor=actor.subject,
                replace=replace, surface=actor.surface, request_id=request_id,
            )
            return True
        except Exception:  # noqa: BLE001
            log.warning("account create: the new account could not be recorded yet")
            return False

    def _group_grants(self, grants: list[tuple[str, str]]) -> dict[str, set[str]]:
        by_hub: dict[str, set[str]] = {}
        for hub, perm in grants or []:
            hub, perm = normalize(hub), normalize(perm)
            if not hub or not perm:
                raise Denied(422, "invalid_grant", "Each grant needs an agent and a capability")
            if hub == ORG:
                raise Denied(422, "invalid_grant",
                             "Initial access is given per agent. Organization administrator "
                             "rights are granted under People once the account exists.")
            by_hub.setdefault(hub, set()).add(perm)
        return by_hub

    def _check_new_account(self, actor: Actor, email: str,
                           by_hub: dict[str, set[str]]) -> tuple[Scope, bool]:
        """Everything that must hold before a new account is created. Returns
        (scope, replace) where replace means re-creating an email whose earlier
        account is gone (organization administrators only)."""
        scope = self._require_scope(actor)
        if not scope.org_admin:
            if not scope.hubs:
                raise Denied(403, "forbidden",
                             "Creating accounts needs an agent whose access you manage here.")
            if not by_hub:
                raise Denied(422, "grant_required",
                             "Choose access in at least one agent you manage.")
        gs = self.store
        flags = _account_flags(gs, email)
        if flags["suspended"]:
            raise Denied(409, "blocked",
                         "This person is blocked, so they can't be given access.")
        identity = gs.identity(email) or {}
        replace = False
        if identity.get("owui_id"):
            # Default mode: an identity still bound to an account that no longer
            # exists (removed outside the Console, or never migrated) is the
            # same case as an unavailable one.
            gone = self.links_mode() and self._account_gone(identity["owui_id"])
            if identity.get("pending") and not gone:
                raise Denied(409, "pending", PENDING_ADMIN_MSG if scope.org_admin else PENDING_MSG,
                             extra=dict(subject=email))
            if not flags["account_unavailable"] and not gone:
                raise Denied(409, "account_exists", EXISTS_MSG, extra=dict(subject=email))
            if not scope.org_admin:
                raise Denied(409, "account_replaced",
                             "This email belonged to an earlier chat account. Ask an "
                             "organization administrator to re-create it.")
            replace = True
        if not scope.org_admin:
            # Whoever sets the password can use every grant already waiting for
            # this email, so a delegate may create it only when all of those are
            # within their own ceiling.
            if self._holds_beyond(actor, scope, email):
                raise Denied(403, "outside_ceiling",
                             "This email already holds access you don't manage. Ask an "
                             "organization administrator to create the account.")
        for hub, perms in by_hub.items():
            self._check_ops(actor, scope, email, hub, [("grant", p) for p in sorted(perms)],
                            new_account=True)
        return scope, replace

    def _holds_beyond(self, actor: Actor, scope: Scope, email: str) -> bool:
        """Whether `email` holds any access a delegate could not give themselves."""
        ceilings: dict[str, frozenset[str]] = {}
        for _s, hub, perm in (g for g in self.store.list_grants() if g[0] == email):
            if hub == ORG or hub not in scope.hubs:
                return True
            if hub not in ceilings:
                ceilings[hub] = self._ceiling(actor, scope, hub)
            if perm not in ceilings[hub]:
                return True
        return False

    def _may_renew(self, actor: Actor, scope: Scope, email: str, identity: dict) -> bool:
        """Whether `actor` may make a new link for this open invitation. A link
        signs in as that person, so apart from organization administrators only
        the manager who made the latest one may, and only while everything the
        account holds is access they could give, in an agent they manage."""
        if email == normalize(actor.subject) or not identity.get("owui_id"):
            return False
        directory = self.accounts()
        if not callable(getattr(directory, "renew_invitation", None)) or self._google_organization():
            return False
        state = self._directory_call(directory.invitation, identity["owui_id"])
        if not state["open"] or self.store.is_suspended(email):
            return False
        if scope.org_admin:
            return True
        return (normalize(state["invited_by"] or "") == normalize(actor.subject)
                and any(s == email and h in scope.hubs for s, h, _p in self.store.list_grants())
                and not self._holds_beyond(actor, scope, email))

    def renew_invitation(self, actor: Actor, subject: str) -> dict:
        """A new one-time link for someone who was invited and never signed in:
        ``{"link", "expires_at"}``. The earlier link stops working. Never for an
        account in use: that is Reset password, for organization administrators."""
        from .. import read_once

        gs, email = self.store, normalize(subject)
        for _ in range(3):  # access changed while checking: check again
            read_once.forget()  # nothing this request read before the revision
            revision = gs.revision()
            scope = self._require_scope(actor)
            identity = gs.identity(email) or {}
            if not self._may_renew(actor, scope, email, identity):
                # One answer for every reason, so it tells nothing about the account.
                raise Denied(403, "cannot_renew",
                             "You can't make a new sign-in link for this person. Ask an "
                             "organization administrator, or whoever invited them.")
            directory = self.accounts()
            self._live_account(directory, identity)
            try:
                result = self._directory_call(
                    directory.renew_invitation, identity["owui_id"], created_by=actor.subject,
                    latest_by=None if scope.org_admin else actor.subject,
                    check=lambda conn, revision=revision: gs.require_revision(conn, revision))
            except RevisionConflict:
                continue
            self._audit(actor, "account_invitation_renewed", subject=email, hub=ORG)
            return result
        raise Denied(409, "conflict", "Access kept changing, so no link was made. Try again.")

    def _account_gone(self, account_id: str) -> bool:
        """Whether the directory no longer has this account (default mode)."""
        from .accounts import AccountError

        try:
            return self.accounts().get(account_id) is None
        except (AccountError, Denied):
            return False  # unknown: treat the binding as current (the safer refusal)

    def _record_sign_in(self, email: str, sign_in: str) -> None:
        """Remember how this account signs in, so People shows a Google-only
        account's password as managed through Google. Best effort: a missing
        marker only means the Console offers a reset it would otherwise explain
        away. Enforcement is `_enforce_google_only`."""
        try:
            self.store.set_metadata(SIGN_IN_PREFIX + normalize(email), sign_in)
        except Exception:  # noqa: BLE001
            log.warning("account sign-in: how the account signs in could not be recorded")

    def _enforce_google_only(self, account_id: str) -> None:
        """Record Google sign-in only for this account id before the account
        is created or switched (`GOOGLE_ONLY_PREFIX`). While the account still
        has password sign-in on, it restricts nothing, so a create or switch
        that then fails leaves nothing to undo. Refuses with 503 when it can't
        be saved: nothing has changed then."""
        try:
            # A fresh value each time, so a switch back to password removes
            # only the record it saw (`_lift_google_only`), never one a
            # concurrent switch to Google only has just written.
            self.store.set_metadata(GOOGLE_ONLY_PREFIX + str(account_id), google_only_token())
        except Exception:  # noqa: BLE001
            log.error("account sign-in: Google sign-in only could not be recorded")
            raise Denied(503, "unavailable",
                         "How this account signs in could not be saved, so nothing was changed. "
                         "Try again.")

    def _google_only_record(self, account_id: str):
        try:
            return self.store.metadata(GOOGLE_ONLY_PREFIX + str(account_id))
        except Exception:  # noqa: BLE001 - then nothing is lifted, which restricts nothing more
            log.warning("account sign-in: the Google sign-in only record could not be read")
            return None

    def _lift_google_only(self, account_id: str, seen) -> None:
        """Back on password sign-in: the record read before the switch goes,
        and only if it is still that record (best effort, since a password
        account ignores it). A switch to Google only that ran meanwhile wrote
        a new record and turned passwords off: its record stays."""
        if seen is None:
            return
        try:
            self.store.clear_metadata(GOOGLE_ONLY_PREFIX + str(account_id), only_if=seen)
        except Exception:  # noqa: BLE001
            log.warning("account sign-in: the Google sign-in only record could not be cleared")

    def _remove_new(self, directory, created: dict) -> bool:
        try:
            getattr(directory, "discard", directory.delete)(created["id"])
            return True
        except Exception:  # noqa: BLE001
            log.error("account create: could not remove an unexpected account")
            return False

    def grant_existing_account(self, actor: Actor, *, email: str,
                               grants: list[tuple[str, str]],
                               request_id: str | None = None) -> dict:
        """Give an existing chat account access: the retry after a partial
        create, and API callers. Never creates an account, and never grants to
        an email that has no account (that is `apply_access_change`'s explicit
        path).

        The account is found here, or in the chat app when this deployment has
        not recorded it yet (then it is recorded, as an account refresh would).
        Each agent's grants commit atomically, agent by agent; when a later
        agent fails the refusal says which agents were granted (`partial_access`)."""
        email = normalize(email)
        if not _EMAIL.match(email) or len(email) > 320:
            raise Denied(422, "invalid_email", "Choose an account by its email address.")
        by_hub = self._group_grants(grants)
        if not by_hub:
            raise Denied(422, "grant_required", "Choose the access to give.")
        scope = self._require_scope(actor)
        for hub, perms in by_hub.items():  # authority first: nothing is looked up or written
            self._check_ops(actor, scope, email, hub, [("grant", p) for p in sorted(perms)])
        identity = self._existing_account(email)
        granted: dict[str, list[str]] = {}
        hubs = sorted(by_hub)
        for i, hub in enumerate(hubs):
            try:
                self.apply_access_change(actor, email, hub,
                                         [("grant", p) for p in sorted(by_hub[hub])],
                                         request_id=request_id)
            except Denied as exc:
                if not granted:
                    raise
                raise Denied(
                    exc.status, "partial_access",
                    f"Access was granted in {', '.join(granted)}, but not in {hub}. {exc.message}",
                    extra=dict(granted=granted, failed=hubs[i:]),
                )
            granted[hub] = sorted(by_hub[hub])
        self._teammate_added()
        out = dict(subject=email, name=identity.get("display") or None, grants=granted)
        try:
            out["can_renew_invitation"] = self._may_renew(actor, scope, email, identity)
        except Exception:  # noqa: BLE001 - the access is given; a new link is only an extra
            log.warning("account grant: whether the invitation is still open could not be read")
            out["can_renew_invitation"] = False
        return out

    def _teammate_added(self) -> None:
        """Another person now has usable access: the once-per-install
        `first_teammate_added` usage milestone (docs/telemetry.md)."""
        from .. import telemetry

        telemetry.milestone("first_teammate_added", self.hub_dir, store=True)

    def _existing_account(self, email: str) -> dict:
        """The recorded chat account for `email`, recording it from the chat app
        when it exists there but not here yet. 404 `no_account` otherwise."""
        gs = self.store
        identity = gs.identity(email) or {}
        if identity.get("owui_id"):
            return identity
        missing = Denied(404, "no_account",
                         "No account uses this email. Create a new account instead.")
        found = self._directory_call(self.accounts().find, email)
        if not found or not found.get("id"):
            raise missing
        gs.upsert_identity(email=email, owui_id=found["id"], display=found.get("name"),
                           pending=found.get("role") == "pending")
        return gs.identity(email) or {}

    def account_info(self, actor: Actor, subject: str) -> dict:
        """A person's account, read live (organization administrators): the
        chat-app role, both halves of the Administrator role, and how they sign
        in (`sign_in` is "google", "password", or None when not recorded).
        `administrator` is "admin" or "user" when both halves agree,
        "console_only" or "chat_only" when they don't (shown, never fixed
        implicitly), and "pending" while the account awaits approval."""
        identity = self._account_target(actor, subject)
        account = self._live_account(self.accounts(), identity)
        # The directory says how the account signs in, else what the Console
        # recorded when it created the account.
        sign_in = account.get("sign_in") or self._sign_in_of(identity["subject"])
        return dict(subject=identity["subject"], name=account.get("name"),
                    role=account.get("role"), sign_in=sign_in,
                    **self.phone_view(self.store.manager_phone(identity["subject"]),
                                      identity.get("phone"), viewer=actor),
                    **_role_view(self._console_admin(identity["subject"]), account.get("role")))

    def _console_admin(self, subject: str) -> bool:
        """Hubzoid administration: a direct org-wide `manage_access` grant."""
        subject = normalize(subject)
        return any(s == subject and p == MANAGE_ACCESS for (s, _h, p) in self.store.list_grants(ORG))

    def _sign_in_of(self, subject: str) -> str | None:
        try:
            value = self.store.metadata(SIGN_IN_PREFIX + normalize(subject))
        except Exception:  # noqa: BLE001 — unknown, so a reset stays offered
            return None
        return value if value in ("password", "google") else None

    def set_password(self, actor: Actor, subject: str, password: str | None = None) -> dict | None:
        """Reset a person's password (organization administrators).

        With ``links_mode``: without a password, the current one stops
        working, their sessions end, and the result is a one-time link for them
        to set a new one, ``{"link", "expires_at"}``. With a password, it is set
        and their sessions end; the result is ``{}``."""
        identity = self._account_target(actor, subject)
        if self._sign_in_of(identity["subject"]) == "google":
            raise Denied(409, "google_managed",
                         "This user signs in with Google, so their password is managed "
                         "through Google.")
        if self.links_mode():
            return self._reset_with_link(actor, identity, password)
        check_password(password)
        directory = self.accounts()
        self._live_account(directory, identity)
        self._directory_call(directory.update, identity["owui_id"], password=password)
        self._audit(actor, "account_password_reset", subject=identity["subject"], hub=ORG)
        return None

    def set_sign_in(self, actor: Actor, subject: str, sign_in: str) -> dict:
        """Switch how an existing account signs in (organization administrators).

        "google": Google sign-in only, offered where Google attaches to
        accounts by email for this domain (as for a new Google-only account).
        The password is cleared and every session and API key ends. An account
        that has been used must have Google linked to sign in with it, so the
        result says ``needs_link`` when it hasn't: if the person can't sign in,
        switch them back. "password": password sign-in again, with a one-time
        link (``{"link", "expires_at"}``) for them to set it."""
        if sign_in not in ("google", "password"):
            raise Denied(422, "invalid_sign_in", "Choose Google sign-in only or password.")
        return self.switch_sign_in(actor, self._account_target(actor, subject), sign_in)

    def switch_sign_in(self, actor: Actor | str, identity: dict, sign_in: str) -> dict:
        """`set_sign_in` for a caller already allowed to change the account:
        an organization administrator (`set_sign_in`) or the operator at the
        command line (`hubzoid admin set-sign-in`). ``identity`` holds the
        account's ``subject`` (email) and ``owui_id`` (account id).

        One change to an account's sign-in runs at a time, across processes
        (a lease in the access store): the Google-only record and the
        password switch are two writes, so overlapping switches could
        otherwise leave passwords off without the record."""
        key = SIGN_IN_LEASE_PREFIX + str(identity["owui_id"])
        try:
            lease = self.store.take_lease(key, seconds=SIGN_IN_LEASE_SECONDS)
        except Exception:  # noqa: BLE001
            log.error("account sign-in: the account could not be reserved for the change")
            raise Denied(503, "unavailable",
                         "How this account signs in could not be changed right now, so nothing was "
                         "changed. Try again.")
        if lease is None:
            raise Denied(409, "sign_in_change_running",
                         "Another change to how this account signs in is still running. Try again "
                         "in a moment.")
        try:
            return self._switch_sign_in(actor, identity, sign_in)
        finally:
            try:
                self.store.release_lease(key, lease)
            except Exception:  # noqa: BLE001 - it lapses on its own
                log.warning("account sign-in: the reservation for the change could not be released")

    def _switch_sign_in(self, actor: Actor | str, identity: dict, sign_in: str) -> dict:
        directory = self.accounts()
        if not callable(getattr(directory, "set_sign_in", None)):
            raise Denied(409, "unsupported", "This deployment can't change how an account signs in.")
        account = self._live_account(directory, identity)
        current = account.get("sign_in")
        if current == "directory":
            raise Denied(409, "directory_managed",
                         "This user signs in through your company directory, which manages "
                         "their sign-in.")
        email = identity["subject"]
        if current == sign_in == "google":
            # Passwords off reads as "google" for any external sign-in: an
            # account on Microsoft alone isn't Google only yet.
            self._refuse_other_sign_in(identity["owui_id"])
        if current == sign_in:
            if sign_in == "google":
                # Enforced from now on (auth.oidc.google_only), also for an
                # account made Google only before 2.2.5.
                self._enforce_google_only(identity["owui_id"])
                self._record_sign_in(email, sign_in)
            return dict(subject=email, sign_in=sign_in, changed=False)
        if sign_in == "google":
            self._check_google(email)
        else:
            self._refuse_password_sign_in()
        if sign_in == "password" and not self.sign_in_options().get("password"):
            raise Denied(409, "password_sign_in_off",
                         "Password sign-in is turned off on this deployment (ENABLE_LOGIN_FORM or "
                         "ENABLE_PASSWORD_AUTH), so a password link would not work. Turn it on first.")
        who = actor.subject if isinstance(actor, Actor) else actor
        seen = None
        if sign_in == "google":
            # Recorded first, so the switch never stands without its
            # enforcement, whatever happens to the switch itself.
            self._enforce_google_only(identity["owui_id"])
        else:
            seen = self._google_only_record(identity["owui_id"])
        result = self._directory_call(directory.set_sign_in, identity["owui_id"], sign_in,
                                      created_by=who)
        if sign_in == "password":
            self._lift_google_only(identity["owui_id"], seen)
        self._record_sign_in(email, sign_in)
        self._audit(actor, "account_sign_in_changed", subject=email, hub=ORG)
        out = dict(subject=email, sign_in=sign_in, changed=True)
        if sign_in == "google":
            out.update(google_linked=bool(result.get("google_linked")),
                       needs_link=bool(result.get("used")) and not result.get("google_linked"))
        else:
            out.update(link=result.get("link"), expires_at=result.get("expires_at"))
        return out

    def _refuse_other_sign_in(self, account_id: str) -> None:
        from ..access.accounts import other_sign_in

        try:
            names = other_sign_in(self.hub_dir, account_id)
        except Exception:  # noqa: BLE001 - unknown: never lock them out of their only way in
            log.warning("account sign-in: the account's other sign-ins could not be read")
            raise Denied(503, "unavailable",
                         "This account's sign-ins could not be checked, so nothing was changed. "
                         "Try again.")
        if names:
            raise Denied(409, "other_sign_in_linked",
                         f"This account also signs in with {names}, which Google sign-in only would "
                         "not turn off. Keep the password, or have them unlink it under Settings > "
                         "Security first.")

    def _reset_with_link(self, actor: Actor, identity: dict, password: str | None) -> dict:
        self._refuse_password_sign_in()
        if password:
            check_hubzoid_password(password)
        directory = self.accounts()
        account = self._live_account(directory, identity)
        if account.get("sign_in") == "directory":
            raise Denied(409, "directory_managed",
                         "This user signs in through your company directory, which manages "
                         "their sign-in.")
        if account.get("sign_in") == "google":
            raise Denied(409, "google_managed",
                         "This user signs in with Google, so their password is managed "
                         "through Google.")
        if password:
            self._directory_call(directory.update, identity["owui_id"], password=password)
            result: dict = {}
        else:
            result = self._directory_call(directory.reset_with_link, identity["owui_id"],
                                          created_by=actor.subject)
        self._audit(actor, "account_password_reset", subject=identity["subject"], hub=ORG)
        return result

    def check_phone(self, subject: str, phone: str | None, *, name_holder: bool = True) -> str:
        """The digits `phone` would be stored as for `subject`, or Denied when
        it is not a number or someone else has it. A number held by someone
        whose account is gone is free (`set_phone` takes it from them). The
        refusal names who has it: only organization administrators ask.
        Writes nothing."""
        try:
            digits = phone_digits(phone)
        except ValueError as exc:
            raise Denied(422, "invalid_phone", str(exc))
        owner = self._phone_holder(subject, digits)
        if owner and not self._holder_gone(owner):
            if not name_holder:
                raise Denied(409, "phone_taken", "This number already belongs to someone else.")
            identity = self.store.identity(owner) or {}
            who = f"{identity['display']} ({owner})" if identity.get("display") else owner
            raise Denied(409, "phone_taken",
                         f"This number already belongs to {who}. Remove it there first.",
                         extra={"holder": owner})
        return digits

    def _phone_holder(self, subject: str, digits: str) -> str | None:
        """Who else has these digits recorded, confirmed or set by an agent
        manager, if anyone."""
        others = self.store.phone_holders(digits) - {normalize(subject)} if digits else set()
        return min(others) if others else None

    def _gone_holder(self, subject: str, digits: str) -> str | None:
        """The other holder of `digits` when their account is gone, which the
        write then releases; None otherwise. Only a holder checked here is
        released: if the number went to a live person since, the write's own
        check in its transaction refuses it (PhoneTaken)."""
        owner = self._phone_holder(subject, digits) if digits else None
        return owner if owner and self._holder_gone(owner) else None

    def _holder_gone(self, owner: str) -> bool:
        """Whether a number's holder no longer has an account, so the number
        can go to someone else: deleted (`account_removed`), its chat account
        gone from the account directory, or a record that was never a
        person's account (no email). Unknown counts as not gone, and so does
        someone known only by email (given access or invited before they have
        an account): the number was given to them and waits for them."""
        if "@" not in owner or self.store.account_removed(owner):
            return True
        identity = self.store.identity(owner) or {}
        if not identity.get("owui_id"):
            return False
        try:
            return self.accounts().get(identity["owui_id"]) is None
        except Exception:  # noqa: BLE001 — the directory can't say: keep it theirs
            return False

    # ---- a person's details: name and phone -------------------------------------

    def _may_edit_details(self, actor: Actor, scope: Scope, subject: str,
                          grants: list[tuple[str, str, str]] | None = None, *,
                          suspended: bool | None = None,
                          ceilings: dict[str, frozenset[str]] | None = None) -> bool:
        """Whether `actor` may change this person's name and phone. Organization
        administrators: any person. An agent manager: someone else, not blocked,
        whose access is all in agents they manage and within what they could
        give there (`_holds_beyond`), with at least one grant in one of them.
        Anyone holding more is someone else's to manage, so their details,
        which sign them in everywhere, stay with organization administrators.
        `grants`, `suspended` and `ceilings` let a caller checking many people
        read each once (`editable_details`)."""
        subject = normalize(subject)
        if not subject or subject == EVERYONE or "@" not in subject \
                or subject.startswith("workflow:"):
            return False
        if scope.org_admin:
            return True
        if subject == normalize(actor.subject):
            return False
        if self.store.is_suspended(subject) if suspended is None else suspended:
            return False
        held = [g for g in (self.store.list_grants() if grants is None else grants)
                if g[0] == subject]
        if not any(h in scope.hubs for _s, h, _p in held):
            return False
        ceilings = {} if ceilings is None else ceilings
        for _s, hub, perm in held:
            if hub == ORG or hub not in scope.hubs:
                return False
            if hub not in ceilings:
                ceilings[hub] = self._ceiling(actor, scope, hub)
            if perm not in ceilings[hub]:
                return False
        return True

    def editable_details(self, actor: Actor, subjects, snapshot: "PeopleSnapshot") -> set[str]:
        """The subjects among `subjects` whose details `actor` may change, from
        one People snapshot: no reads per person."""
        scope = self.scope(actor)
        if not scope.any:
            return set()
        by_subject: dict[str, list] = {}
        for g in snapshot.grants:
            by_subject.setdefault(g[0], []).append(g)
        ceilings: dict[str, frozenset[str]] = {}
        return {normalize(s) for s in subjects
                if self._may_edit_details(actor, scope, s, by_subject.get(normalize(s), []),
                                          suspended=snapshot.blocked(s),
                                          ceilings=ceilings)}

    def _details_target(self, actor: Actor, subject: str) -> Scope:
        """The guard for a change to someone's name or phone. One refusal for
        every reason, so a manager learns nothing about access they can't see."""
        scope = self._require_scope(actor)
        if not self._may_edit_details(actor, scope, subject):
            raise Denied(403, "cannot_edit_details",
                         "Only an organization administrator can change this person's details.")
        return scope

    def _actor_account(self, actor: Actor) -> str:
        """The acting manager's account id, which their numbers are recorded
        against (it stays the same if their email changes)."""
        account = (self.store.identity(actor.subject) or {}).get("owui_id")
        if not account:
            raise Denied(409, "no_account",
                         "Your account isn't linked yet. Sign out and in again, then retry.")
        return str(account)

    def set_phone(self, actor: Actor, subject: str, phone: str | None) -> dict:
        """Record or clear the number a person's WhatsApp and Telegram messages
        come from. Organization administrators: anyone, their own included, and
        the number is confirmed. An agent manager: people only in agents they
        manage (`_may_edit_details`); their number matches senders only in
        agents they manage until an organization administrator confirms it."""
        subject = normalize(subject)
        if not subject or subject == EVERYONE or "@" not in subject:
            raise Denied(422, "invalid_subject", "Choose a person's account.")
        scope = self._details_target(actor, subject)
        set_by = None if scope.org_admin else self._actor_account(actor)
        digits = self.check_phone(subject, phone, name_holder=scope.org_admin)
        try:
            digits = self.store.set_phone(subject, phone, actor=actor.subject, set_by=set_by,
                                          surface=actor.surface,
                                          release=self._gone_holder(subject, digits))
        except PhoneTaken as exc:
            raise Denied(409, "phone_taken", str(exc))
        except ValueError as exc:
            raise Denied(422, "invalid_phone", str(exc))
        return dict(subject=subject, phone=digits or None,
                    phone_set_by=actor.subject if (digits and set_by) else None)

    def confirm_phone(self, actor: Actor, subject: str, phone: str | None = None) -> dict:
        """Confirm the number an agent manager set (organization
        administrators), so it matches in every agent the person can use.
        `phone`, the number the administrator was shown, must still be the one
        waiting; otherwise 409 `phone_changed` and nothing is confirmed."""
        self.require_org_admin(actor, "Only administrators can confirm a phone number.")
        subject = normalize(subject)
        try:
            expected = phone_digits(phone) if phone else None
        except ValueError as exc:
            raise Denied(422, "invalid_phone", str(exc))
        try:
            digits = self.store.confirm_phone(subject, actor=actor.subject, expected=expected,
                                              surface=actor.surface)
        except PhoneTaken as exc:
            raise Denied(409, "phone_taken", str(exc))
        if digits is None:
            if expected and self.store.manager_phone(subject):
                raise Denied(409, "phone_changed",
                             "The number changed since you opened this person. "
                             "Check it, then confirm again.")
            raise Denied(409, "nothing_to_confirm",
                         "This person has no number waiting to be confirmed.")
        return dict(subject=subject, phone=digits, phone_set_by=None)

    def phone_view(self, manager_phone: dict | None, confirmed: str | None,
                   setter_of=None, *, viewer: Actor | None = None) -> dict:
        """A person's number for Settings: `phone` and, for a number an agent
        manager set, `phone_set_by`: that manager's email, read now, for an
        organization administrator or the manager themselves; "another agent
        manager" for any other `viewer`. A confirmed number wins. `setter_of`
        maps a manager's account id to their email; by default it is read from
        the store."""
        if manager_phone and not confirmed:
            setter_of = setter_of or self.store.subject_for_account
            setter = setter_of(manager_phone["set_by"])
            if viewer is not None and setter != normalize(viewer.subject) \
                    and not self.scope(viewer).org_admin:
                setter = "another agent manager"
            return dict(phone=manager_phone["phone"], phone_set_by=setter or "a former manager")
        return dict(phone=confirmed, phone_set_by=None)

    def set_name(self, actor: Actor, subject: str, name: str) -> dict:
        """Change a person's name (organization administrators; an agent
        manager for people only in agents they manage). The account directory
        holds the name; the access identity's copy follows it."""
        subject = normalize(subject)
        name = (name or "").strip()
        if not name or len(name) > 200:
            raise Denied(422, "invalid_name", "Enter a name of at most 200 characters.")
        self._details_target(actor, subject)
        identity = self.store.identity(subject) or {}
        if not identity.get("owui_id"):
            raise Denied(409, "no_account",
                         "No account is linked to this person yet. Refresh accounts first.")
        directory = self.accounts()
        account = self._live_account(directory, identity)
        if account.get("managed"):
            raise Denied(409, "directory_managed",
                         "Your company directory manages this person's name. Change it there.")
        self._directory_call(directory.update, identity["owui_id"], name=name)
        self.store.upsert_identity(email=subject, owui_id=identity["owui_id"], display=name,
                                   pending=account.get("role") == "pending")
        self._audit(actor, "account_name", subject=subject, hub=ORG)
        return dict(subject=subject, name=name)

    def approve_account(self, actor: Actor, subject: str) -> None:
        identity = self._account_target(actor, subject)
        directory = self.accounts()
        account = self._live_account(directory, identity)
        if account.get("role") != "pending":
            raise Denied(409, "not_pending", "This account is not awaiting approval.")
        self._directory_call(directory.update, identity["owui_id"], role="user")
        self.store.upsert_identity(email=identity["subject"], owui_id=identity["owui_id"],
                                   pending=False)
        self._audit(actor, "account_approve", subject=identity["subject"], hub=ORG)

    def set_role(self, actor: Actor, subject: str, role: str) -> dict:
        """Make a person an Administrator ("admin") or a User ("user"): one
        call that sets both halves through their own services, the chat app's
        role (`AccountDirectory.update`) first, then Hubzoid administration
        (an org-wide `manage_access` grant through `apply_access_change`).

        Organization administrators only, never their own role. Everything
        checkable is checked before either side changes: a pending account, a
        blocked one being promoted, and the last administrator on either side
        being demoted. A side already at the requested role is left alone, so a
        retry after a partial result finishes the job. When the second side
        fails the refusal is `role_partial` and says exactly which side is set;
        nothing is rolled back and success is never claimed."""
        role = normalize(role)
        if role not in ROLES:
            raise Denied(422, "invalid_role", "Choose User or Administrator.")
        identity = self._account_target(actor, subject)
        subject = identity["subject"]
        directory = self.accounts()
        account = self._live_account(directory, identity)
        chat_role = account.get("role")
        if chat_role == "pending":
            raise Denied(409, "pending", "Approve this account first.")
        want = role == "admin"
        console = self._console_admin(subject)
        chat = chat_role == "admin"
        if console == want and chat == want:
            return dict(subject=subject, role=role, changed=False, **_role_view(console, chat_role))
        name = account.get("name") or subject
        if want and not console:
            flags = _account_flags(self.store, subject)
            if flags["suspended"]:
                raise Denied(409, "blocked", "This user is blocked, so they can't be made an "
                                             "administrator. Nothing was changed.")
            if flags["account_unavailable"]:
                _refuse_unavailable(self.store, subject, True)
        if not want:
            self._check_last_admin(directory, subject, console=console, chat=chat)
        if chat != want:
            from .accounts import AccountError

            try:
                directory.update(identity["owui_id"], role=role)
            except AccountError as exc:
                if not exc.certain:
                    raise Denied(
                        503, "uncertain",
                        "The chat app didn't confirm the role change, so Console "
                        "administration was left as it was. Reload to see their current "
                        "role, then try again.",
                        extra=dict(role=role, console_admin=console, chat_admin=None,
                                   administrator=None),
                    )
                raise Denied(
                    exc.status, exc.code,
                    f"The chat app refused the role change: {exc.message} Nothing was changed.",
                    extra=dict(role=role, **_role_view(console, chat_role)),
                )
            chat, chat_role = want, role
            try:
                self._audit(actor, "account_role", subject=subject, hub=ORG, permission=role)
            except Exception:  # noqa: BLE001 — the change happened; the next step reports the store
                log.warning("role change: the chat-app role audit row could not be written")
        if console != want:
            try:
                self.apply_access_change(actor, subject, ORG,
                                         [("grant" if want else "revoke", MANAGE_ACCESS)])
            except Denied as exc:
                reason = exc.message.rstrip(".")
                where = (f"{name} is an administrator in the chat app but not in the Console"
                         if want else
                         f"{name} is a user in the chat app but still an administrator in "
                         "the Console")
                raise Denied(
                    502, "role_partial",
                    f"{where}: {reason}. Try again to finish the change.",
                    extra=dict(role=role, retry=True, **_role_view(console, chat_role)),
                )
            console = want
        return dict(subject=subject, role=role, changed=True, **_role_view(console, chat_role))

    def _check_last_admin(self, directory, subject: str, *, console: bool, chat: bool) -> None:
        """Refuse to demote or delete the last administrator on either side:
        Hubzoid administration (the store's LastAdminError guard still runs
        atomically on the write itself) and the chat app, whose administrators
        are checked when the directory can list them. The Console's service
        account counts only when someone administers with it (it also holds
        Hubzoid administration); otherwise it is not a person."""
        if console:
            others = {s for (s, _h, p) in self.store.list_grants(ORG)
                      if p == MANAGE_ACCESS and s not in (subject, EVERYONE)}
            if not others:
                raise Denied(409, "last_admin",
                             "This is the last administrator. Make someone else an "
                             "Administrator first.")
        if chat:
            others = self._other_chat_admins(directory, subject)
            if others is not None and not others:
                raise Denied(409, "last_admin",
                             "This is the last administrator in the chat app. Make someone "
                             "else an Administrator first.")

    def _other_chat_admins(self, directory, subject: str) -> set[str] | None:
        """Chat-app administrators other than `subject` (and the service
        account, unless it is also a Hubzoid administrator), or None when the
        directory can't list them."""
        lister = getattr(directory, "admins", None)
        if not callable(lister):
            return None
        try:
            admins = {normalize(e) for e in lister()}
        except Exception:  # noqa: BLE001 — "where available": the store guard still applies
            log.warning("accounts: chat-app administrators could not be listed")
            return None
        return admins - {normalize(subject), ""}

    def delete_account(self, actor: Actor, subject: str) -> None:
        """Delete a user: every grant (`revoke_all`), then their account. The
        account becomes a tombstone that keeps their chats; its sessions, keys,
        sign-ins and personal connections end, and their share links stop.
        Their phone number is freed. Kept: the identity row (marked removed,
        so the email inherits nothing and only an organization administrator
        can re-create it), Activity history, usage records and artifacts they
        saved (their public links stop working with the owner's access). The
        last administrator on either side can't be deleted."""
        identity = self._account_target(actor, subject)
        directory = self.accounts()
        account = self._live_account(directory, identity)
        subject = identity["subject"]
        self._check_last_admin(directory, subject, console=self._console_admin(subject),
                               chat=account.get("role") == "admin")
        gs = self.store
        try:
            gs.revoke_all(subject, actor=actor.subject, surface=actor.surface)
        except (LastAdminError, ValueError) as exc:
            raise Denied(409, "last_admin", str(exc))
        try:
            directory.delete(identity["owui_id"])
        except Exception as exc:  # noqa: BLE001
            detail = getattr(exc, "message", "")
            raise Denied(502, "partial",
                         "Access was removed, but the chat account could not be deleted. "
                         f"{detail} Try again.".strip())
        gs.mark_account_removed(subject, actor=actor.subject, surface=actor.surface)
        try:
            gs.set_metadata(DELETED_PREFIX + subject, identity["owui_id"])
        except Exception:  # noqa: BLE001 — People would only keep listing them as unavailable
            log.warning("account delete: the deletion marker could not be recorded")

    # ---- change requests --------------------------------------------------------

    def propose(self, actor: Actor, plan: dict) -> dict:
        """Validate a proposed change against the actor's current authority and
        store it for confirmation. Nothing changes until `confirm`."""
        if actor.surface not in SURFACES or not normalize(actor.subject):
            raise Denied(403, "surface", "Access changes can't be proposed from here.")
        scope = self._require_scope(actor)
        canonical, kind, hub, target = self._canonical_plan(actor, scope, plan)
        gs = self.store
        now = time.time()
        engine = gs.engine
        subject = normalize(actor.subject)
        self._expire(now, actor=subject)
        with engine.begin() as conn:
            pending = conn.execute(
                text("SELECT count(*) FROM hz_change_requests "
                     "WHERE actor=:a AND status='pending' AND expires >= :now"),
                {"a": subject, "now": now},
            ).scalar() or 0
            if pending >= MAX_PENDING_REQUESTS:
                raise Denied(429, "too_many",
                             f"You have {MAX_PENDING_REQUESTS} changes waiting for confirmation. "
                             "Confirm or reject some in Settings first.")
            request_id = secrets.token_urlsafe(24)
            expires = now + ttl()
            conn.execute(
                text(
                    "INSERT INTO hz_change_requests (id, created, expires, actor, surface, kind, "
                    "hub, target, plan, plan_hash, base_revision, status) VALUES "
                    "(:id, :c, :e, :a, :s, :k, :h, :t, :p, :ph, :r, 'pending')"
                ),
                {"id": request_id, "c": now, "e": expires, "a": subject, "s": actor.surface,
                 "k": kind, "h": hub, "t": target, "p": _canonical(canonical),
                 "ph": plan_hash(request_id, subject, canonical), "r": gs.revision()},
            )
            gs.write_audit(conn, subject, "change_proposed", subject=target, hub=hub,
                           surface=actor.surface, request_id=request_id)
        return dict(id=request_id, expires=expires, summary=self.summary(canonical),
                    confirm_path=f"/settings#/confirm/{request_id}")

    def _canonical_plan(self, actor: Actor, scope: Scope, plan: dict):
        if not isinstance(plan, dict):
            raise Denied(422, "invalid_plan", "A change plan is required.")
        kind = plan.get("kind")
        hub = normalize(plan.get("hub") or "")
        if not hub or hub == ORG:
            raise Denied(422, "invalid_plan", "Name the agent the change applies to.")

        def names(key):
            values = plan.get(key) or []
            if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                raise Denied(422, "invalid_plan", f"{key} must be a list of capability names")
            return sorted({normalize(v) for v in values if normalize(v)})

        grant, revoke = names("grant"), names("revoke")
        if kind == "access":
            subject = normalize(plan.get("subject") or "")
            if not subject:
                raise Denied(422, "invalid_plan", "Name the person whose access changes.")
            if not grant and not revoke:
                raise Denied(422, "invalid_plan", "The change grants or removes nothing.")
            if set(grant) & set(revoke):
                raise Denied(422, "invalid_plan", "A capability can't be both granted and removed.")
            self._check_ops(actor, scope, subject, hub, _ops_from(grant, revoke))
            return (dict(kind="access", hub=hub, subject=subject, grant=grant, revoke=revoke),
                    "access", hub, subject)
        if kind == "account":
            email = normalize(plan.get("email") or "")
            name = (plan.get("name") or "").strip()
            if not _EMAIL.match(email) or len(email) > 320:
                raise Denied(422, "invalid_email", "Enter a valid email address.")
            if not name or len(name) > 200:
                raise Denied(422, "invalid_name", "Enter the person's name.")
            if revoke:
                raise Denied(422, "invalid_plan", "A new account has nothing to remove.")
            grant = sorted(set(grant) | {USE_HUB})
            self._check_new_account(actor, email, {hub: set(grant)})
            return (dict(kind="account", hub=hub, email=email, name=name, grant=grant),
                    "account", hub, email)
        raise Denied(422, "invalid_plan", "Unknown kind of change.")

    def summary(self, plan: dict) -> str:
        try:
            labels = {p["permission"]: p["label"] for p in self.catalog(plan["hub"])}
        except Denied:
            labels = {}

        def lab(ps):
            return ", ".join(labels.get(p, p) for p in ps)

        if plan["kind"] == "account":
            return (f"Create a chat account for {plan['name']} <{plan['email']}> with access to "
                    f"{plan['hub']}: {lab(plan['grant'])}.")
        parts = []
        if plan["grant"]:
            parts.append(f"allow {lab(plan['grant'])}")
        if plan["revoke"]:
            parts.append(f"remove {lab(plan['revoke'])}")
        return f"For {plan['subject']} in {plan['hub']}: " + "; ".join(parts) + "."

    def _row(self, request_id: str) -> dict | None:
        if not isinstance(request_id, str) or not _REQUEST_ID.match(request_id):
            return None
        with self.store.engine.connect() as conn:
            row = conn.execute(
                text("SELECT id, created, expires, actor, surface, kind, hub, target, plan, "
                     "plan_hash, base_revision, status, decided, decided_by, result "
                     "FROM hz_change_requests WHERE id=:id"),
                {"id": request_id},
            ).mappings().fetchone()
        return dict(row) if row else None

    def _own_row(self, actor: Actor, request_id: str) -> dict:
        row = self._row(request_id)
        # Someone else's request is indistinguishable from a missing one.
        if not row or row["actor"] != normalize(actor.subject):
            raise Denied(404, "not_found", "This change request doesn't exist or isn't yours.")
        return row

    def _expire(self, now: float, *, actor: str | None = None,
                request_id: str | None = None) -> None:
        """Mark overdue pending requests expired, one audit row each."""
        gs = self.store
        where = "status='pending' AND expires < :now"
        params: dict = {"now": now}
        if actor:
            where += " AND actor=:a"
            params["a"] = actor
        if request_id:
            where += " AND id=:id"
            params["id"] = request_id
        with gs.engine.begin() as conn:
            rows = conn.execute(
                text(f"SELECT id, actor, surface, hub, target FROM hz_change_requests WHERE {where}"),
                params,
            ).fetchall()
            for rid, who, surface, hub, target in rows:
                done = conn.execute(
                    text("UPDATE hz_change_requests SET status='expired', decided=:now "
                         "WHERE id=:id AND status='pending'"),
                    {"id": rid, "now": now},
                ).rowcount
                if done:
                    gs.write_audit(conn, who, "change_expired", subject=target, hub=hub,
                                   surface=surface, request_id=rid)
            # A confirmation whose process stopped while applying it (a crash, a
            # restart) is left "applying". Well past its expiry nothing is still
            # working on it: it shows as failed, so the person checks and asks again.
            stale = where.replace("status='pending' AND expires < :now",
                                  "status='applying' AND expires < :stale")
            assert stale != where, "the pending filter above changed: update this sweep"
            rows = conn.execute(
                text(f"SELECT id, actor, surface, hub, target FROM hz_change_requests WHERE {stale}"),
                {**params, "stale": now - APPLYING_GRACE_SECONDS},
            ).fetchall()
            for rid, who, surface, hub, target in rows:
                done = conn.execute(
                    text("UPDATE hz_change_requests SET status='failed', decided=:now, decided_by='system', "
                         "result=:r WHERE id=:id AND status='applying'"),
                    {"id": rid, "now": now, "r": INTERRUPTED},
                ).rowcount
                if done:
                    gs.write_audit(conn, who, "change_failed", subject=target, hub=hub,
                                   surface=surface, request_id=rid)

    def get_request(self, actor: Actor, request_id: str) -> dict:
        row = self._own_row(actor, request_id)
        now = time.time()
        if row["status"] in ("pending", "applying") and row["expires"] < now:
            self._expire(now, request_id=row["id"])
            row = self._own_row(actor, request_id)
        plan = json.loads(row["plan"])
        view = dict(
            id=row["id"], status=row["status"], kind=row["kind"], hub=row["hub"],
            target=row["target"], surface=row["surface"], created=row["created"],
            expires=row["expires"], decided=row["decided"], plan=plan,
            plan_hash=row["plan_hash"], summary=self.summary(plan),
            result=row["result"] if row["status"] in ("confirmed", "failed") else None,
        )
        try:
            view["labels"] = {p["permission"]: p for p in self.catalog(row["hub"])}
        except Denied:
            view["labels"] = {}
        view["hub_name"] = next(
            (h.get("name") or h["key"] for h in self._hubs() if h["key"] == row["hub"]),
            row["hub"])
        if plan["kind"] == "access":
            view["current"] = sorted(
                p for (s, h, p) in self.store.list_grants(row["hub"]) if s == plan["subject"])
        elif self.links_mode():
            # Default mode: confirming needs no password; the result is a link.
            view["sign_in_link"] = True
        view["problem"] = None
        if row["status"] == "pending":
            try:
                scope = self._require_scope(actor)
                self._canonical_plan(actor, scope, plan)
            except Denied as exc:
                view["problem"] = exc.message
        return view

    def confirm(self, actor: Actor, request_id: str, *, plan_hash: str,
                password: str | None = None) -> dict:
        """Apply a pending request exactly as proposed. Only its proposer, with
        a verified web session, the unchanged plan hash and before it expires;
        claimed atomically so it applies at most once; re-checked now."""
        if actor.via != "session":
            raise Denied(403, "session_required",
                         "Confirm changes in Settings while signed in.")
        row = self._own_row(actor, request_id)
        now = time.time()
        if row["status"] == "pending" and row["expires"] < now:
            self._expire(now, request_id=row["id"])
            raise Denied(410, "expired", "This request expired. Ask again for a new one.")
        if row["status"] != "pending":
            raise Denied(409, "not_pending", f"This request was already {row['status']}.")
        if not isinstance(plan_hash, str) or not hmac.compare_digest(plan_hash, row["plan_hash"]):
            raise Denied(409, "plan_changed",
                         "This request doesn't match what you reviewed. Reload it and review again.")
        plan = json.loads(row["plan"])
        if plan["kind"] == "account":
            if not self.links_mode():
                check_password(password)
            elif password:
                # Default mode: the confirming administrator may set the
                # password; without one the result carries a sign-in link.
                check_hubzoid_password(password)
        gs = self.store
        with gs.engine.begin() as conn:
            claimed = conn.execute(
                text("UPDATE hz_change_requests SET status='applying' "
                     "WHERE id=:id AND status='pending' AND expires >= :now"),
                {"id": row["id"], "now": now},
            ).rowcount
        if claimed != 1:
            raise Denied(409, "not_pending", "This request was already used.")
        # Grants carry the surface the change was proposed from, and the request id.
        applier = Actor(subject=normalize(actor.subject), surface=row["surface"] or actor.surface,
                        via=actor.via)
        link: dict = {}
        try:
            if plan["kind"] == "account":
                outcome = self.create_account(
                    applier, email=plan["email"], name=plan["name"], password=password,
                    grants=[(plan["hub"], p) for p in plan["grant"]], request_id=row["id"])
                result = dict(subject=outcome["subject"], grants=outcome["grants"])
                # Shown once to the confirming administrator; never stored.
                link = {k: outcome[k] for k in ("link", "expires_at", "link_error") if k in outcome}
            else:
                revision = self.apply_access_change(
                    applier, plan["subject"], plan["hub"],
                    _ops_from(plan["grant"], plan["revoke"]), request_id=row["id"])
                result = dict(subject=plan["subject"], revision=revision)
        except Exception as exc:  # noqa: BLE001
            message = exc.message if isinstance(exc, Denied) else "The change could not be applied."
            if isinstance(exc, Denied) and exc.code in _RETRYABLE:
                # The chat app refused the password before creating anything:
                # nothing was applied, so the request stays usable.
                self._unclaim(row)
                raise
            if not isinstance(exc, Denied):
                log.exception("change request %s failed", row["id"])
            self._finish(row, "failed", actor, message, "change_failed")
            if isinstance(exc, Denied):
                raise
            raise Denied(503, "failed", message)
        self._finish(row, "confirmed", actor, _canonical(result), "change_confirmed")
        return dict(id=row["id"], status="confirmed", result=result, **link)

    def _unclaim(self, row: dict) -> None:
        with self.store.engine.begin() as conn:
            conn.execute(
                text("UPDATE hz_change_requests SET status='pending' "
                     "WHERE id=:id AND status='applying'"),
                {"id": row["id"]},
            )

    def _finish(self, row: dict, status: str, actor: Actor, result: str, action: str) -> None:
        gs = self.store
        now = time.time()
        with gs.engine.begin() as conn:
            conn.execute(
                text("UPDATE hz_change_requests SET status=:st, decided=:now, decided_by=:by, "
                     "result=:r WHERE id=:id"),
                {"st": status, "now": now, "by": normalize(actor.subject), "r": result[:1000],
                 "id": row["id"]},
            )
            gs.write_audit(conn, normalize(actor.subject), action, subject=row["target"],
                           hub=row["hub"], surface=actor.surface, request_id=row["id"])

    def reject(self, actor: Actor, request_id: str) -> None:
        row = self._own_row(actor, request_id)
        now = time.time()
        if row["status"] == "pending" and row["expires"] < now:
            self._expire(now, request_id=row["id"])
            raise Denied(410, "expired", "This request already expired.")
        gs = self.store
        with gs.engine.begin() as conn:
            done = conn.execute(
                text("UPDATE hz_change_requests SET status='rejected', decided=:now, "
                     "decided_by=:by WHERE id=:id AND status='pending'"),
                {"id": row["id"], "now": now, "by": normalize(actor.subject)},
            ).rowcount
            if done != 1:
                raise Denied(409, "not_pending", f"This request was already {row['status']}.")
            gs.write_audit(conn, normalize(actor.subject), "change_rejected",
                           subject=row["target"], hub=row["hub"], surface=actor.surface,
                           request_id=row["id"])


def _grantable(entry: dict) -> bool:
    """A catalogue entry that can be granted: current and not included."""
    return not entry.get("obsolete") and entry.get("default", "grant") != "included"


def _role_view(console: bool, chat_role: str | None) -> dict:
    """Both halves of the Administrator role and what they add up to."""
    chat = chat_role == "admin"
    if chat_role == "pending":
        administrator = "pending"
    elif console and chat:
        administrator = "admin"
    elif console:
        administrator = "console_only"
    elif chat:
        administrator = "chat_only"
    else:
        administrator = "user"
    return dict(console_admin=console, chat_admin=chat, administrator=administrator)


def deleted_by_console(gs, subject: str, owui_id: str | None) -> bool:
    """Whether the Console deleted this person's (current) chat account."""
    if not owui_id:
        return False
    try:
        return gs.metadata(DELETED_PREFIX + normalize(subject)) == owui_id
    except Exception:  # noqa: BLE001 — unknown: keep listing them
        return False


# ---- account state ----------------------------------------------------------
#
# The store keeps two independent block markers per subject and `is_suspended`
# ORs them: `suspended:<subject>` (an admin's explicit block, or an
# account_replaced safeguard) and `account_unavailable:<subject>` (derived from
# the account directory: the account is pending approval, or vanished). Only
# the first is cleared by "reactivate"; the second only clears when the
# directory reports the account as approved/present again. They are exposed apart so the
# Console can tell "blocked by an admin" from "blocked by the chat app".

def _account_flags(gs, subject: str) -> dict:
    """The store's two block markers, read separately (read-only). `blocked`
    is their OR and always equals `gs.is_suspended(subject)`."""
    subject = normalize(subject)
    with gs.engine.connect() as conn:
        suspended = gs._meta_get(conn, "suspended:" + subject) == "1"  # noqa: SLF001
        unavailable = gs._meta_get(conn, "account_unavailable:" + subject) == "1"  # noqa: SLF001
    return dict(suspended=suspended, account_unavailable=unavailable,
                blocked=suspended or unavailable,
                directory_disabled=directory_disabled(gs.engine, subject))


def directory_disabled(engine, subject: str) -> bool:
    """Whether a company directory (SCIM) turned this person's account off:
    their Hubzoid account is ``disabled`` (``auth.directory.store``)."""
    import sqlalchemy as sa

    try:
        with engine.connect() as conn:
            row = conn.execute(sa.text("SELECT status FROM hz_users WHERE email = :e"),
                               {"e": normalize(subject)}).first()
    except Exception:  # noqa: BLE001 - no account table (an older store): not disabled
        return False
    return bool(row) and row[0] == "disabled"


def _refuse_unavailable(gs, subject: str, org_admin: bool) -> None:
    """Refuse a change for an account the chat app can't use: `pending` (with
    who approves it) for a sign-up awaiting approval, else `unavailable`."""
    identity = gs.identity(subject) or {}
    if identity.get("owui_id") and identity.get("pending"):
        raise Denied(409, "pending", PENDING_ADMIN_MSG if org_admin else PENDING_MSG,
                     extra=dict(subject=normalize(subject)))
    raise Denied(409, "unavailable", UNAVAILABLE_MSG)


def _account_status(subject: str, identity: dict, flags: dict) -> str:
    """One display status per subject. Precedence: an admin block beats
    everything; then the structural kinds; then signup/approval progress; an
    OWUI-side unavailable account that is *not* pending (deleted/missing) is
    reported as `blocked` with `account_unavailable=true` alongside."""
    if flags["suspended"]:
        return "blocked"
    if flags.get("directory_disabled"):
        return "disabled"
    if subject == EVERYONE:
        return "everyone"
    if subject.startswith("workflow:"):
        return "service"
    if not identity.get("owui_id"):
        return "awaiting-signup"
    if identity.get("pending"):
        return "pending-approval"
    if flags["account_unavailable"]:
        return "blocked"
    return "active"


def _account_state(gs, subject: str, identity: dict | None = None) -> dict:
    """The account flags plus their display `status`."""
    identity = identity if identity is not None else (gs.identity(subject) or {})
    flags = _account_flags(gs, subject)
    return dict(flags, status=_account_status(normalize(subject), identity, flags))


class PeopleSnapshot:
    """Everything the People list reads about every person, in a few queries:
    every grant, the block, reader and Console-deleted markers, and the accounts
    a company directory turned off. Rows are then worked out in memory with the
    store's own rules, so the list costs the same for 10 people or 1,000
    (hubzoid/hubzoid#183: one page took about 13,000 queries on Postgres).

    Parity, per person: ``permissions(subject, hub)`` equals
    ``GrantStore.permissions_for``, ``can(subject, hub, permission)`` equals
    ``GrantStore.can``, ``state(...)`` equals ``_account_state`` and
    ``deleted(...)`` equals ``deleted_by_console``. A request-local snapshot:
    never kept between requests."""

    _PREFIXES = ("suspended:", "account_unavailable:", "reader_only:", DELETED_PREFIX)

    def __init__(self, gs, grants=None):
        self.grants = gs.list_grants() if grants is None else list(grants)
        self.suspended: set[str] = set()
        self.unavailable: set[str] = set()
        self.readers: set[str] = set()
        self.deleted: dict[str, object] = {}
        with gs.engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT k, v FROM hz_meta WHERE k LIKE 'suspended:%' OR k LIKE 'account_unavailable:%' "
                "OR k LIKE 'reader_only:%' OR k LIKE :d"), {"d": DELETED_PREFIX + "%"}).fetchall()
        for k, v in rows:
            if k.startswith("suspended:"):
                if v == "1":
                    self.suspended.add(k[len("suspended:"):])
            elif k.startswith("account_unavailable:"):
                if v == "1":
                    self.unavailable.add(k[len("account_unavailable:"):])
            elif k.startswith("reader_only:"):
                if v == "1":
                    self.readers.add(k[len("reader_only:"):])
            elif k.startswith(DELETED_PREFIX):
                try:
                    self.deleted[k[len(DELETED_PREFIX):]] = json.loads(v) if v else None
                except ValueError:
                    continue
        try:
            with gs.engine.connect() as conn:
                self.disabled = {r[0] for r in conn.execute(
                    text("SELECT email FROM hz_users WHERE status = 'disabled'")).fetchall() if r[0]}
        except Exception:  # noqa: BLE001 - no account table (an older store): nobody disabled
            self.disabled = set()
        self.by_subject: dict[str, list[tuple[str, str]]] = {}
        for s, h, p in self.grants:
            self.by_subject.setdefault(s, []).append((h, p))

    def blocked(self, subject: str) -> bool:
        subject = normalize(subject)
        return subject in self.suspended or subject in self.unavailable

    def permissions(self, subject: str, hub: str) -> set[str]:
        """``GrantStore.permissions_for``: direct, organization-wide and, for
        anyone but a reader, everyone signed in. A blocked subject holds nothing."""
        subject, hub = normalize(subject), normalize(hub)
        if self.blocked(subject):
            return set()
        rows = list(self.by_subject.get(subject, ()))
        if subject not in self.readers:
            rows += self.by_subject.get(EVERYONE, ())
        return {p for h, p in rows if h in (hub, "*")}

    def can(self, subject: str, hub: str, action: str) -> bool:
        """``GrantStore.can``, the enforcer's matcher: subject or ``*``, hub or
        ``*``, permission or ``*``. A reader counts only grants made to them by name."""
        subject, hub, action = normalize(subject), normalize(hub), normalize(action)
        if not subject or self.blocked(subject):
            return False
        mine = self.by_subject.get(subject, ())
        everyone = self.by_subject.get(EVERYONE, ())
        if not any(h in (hub, "*") and p in (action, "*") for h, p in (*mine, *everyone)):
            return False
        if subject in self.readers:
            return any(h in (hub, "*") and p == action for h, p in mine)
        return True

    def state(self, subject: str, identity: dict) -> dict:
        """``_account_state``."""
        subject = normalize(subject)
        suspended, unavailable = subject in self.suspended, subject in self.unavailable
        flags = dict(suspended=suspended, account_unavailable=unavailable, blocked=suspended or unavailable,
                     directory_disabled=subject in self.disabled)
        return dict(flags, status=_account_status(subject, identity, flags))

    def is_reader(self, subject: str) -> bool:
        return normalize(subject) in self.readers

    def deleted_by_console(self, subject: str, owui_id: str | None) -> bool:
        """``deleted_by_console``."""
        return bool(owui_id) and self.deleted.get(normalize(subject)) == owui_id


# ---- reading access over one snapshot ----------------------------------------

#: Where an effective capability comes from, in display order: a grant to the
#: subject in that agent, the grant to everyone signed in, or an
#: organization-wide grant (organization administration).
SOURCES = ("direct", "everyone", "organization")


def _effective(grants, subject: str, hub: str) -> list[str]:
    """What `subject` holds in `hub` over one grant snapshot, as the enforcer
    matches it (`GrantStore.permissions_for`): direct, organization-wide and
    everyone signed in. A blocked subject holds nothing; callers check that."""
    return sorted({p for (s, h, p) in grants if s in (subject, EVERYONE) and h in (hub, ORG)})


def _sources(grants, subject: str, hub: str) -> dict[str, list[str]]:
    """{permission: [source]} for the same set as `_effective`, sources in
    `SOURCES` order."""
    out: dict[str, set[str]] = {}
    for s, h, p in grants:
        if s == subject and h == hub:
            source = "direct"
        elif s == EVERYONE and h in (hub, ORG):
            source = "everyone"
        elif s == subject and h == ORG:
            source = "organization"
        else:
            continue
        out.setdefault(p, set()).add(source)
    return {p: sorted(out[p], key=SOURCES.index) for p in sorted(out)}
