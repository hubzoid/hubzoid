# Hubzoid access management. Apache-2.0 licensed like the rest of the repository.
"""The one access store: per-hub permissions on Casbin, direct grants only.

This is the single authority every surface consults through `can(subject, hub,
action)`. It replaces the old "permission in identity.groups" union with one
store (`hz_grants`), so there is exactly one place that answers "what can this
person do in this hub?".

Model (RBAC-with-domains, but direct grants — no role bundles):
  * a grant is a policy row  `p, subject, hub, permission`
  * subject `*`   = everyone who can log in (public `use_hub`)
  * hub `*`       = the reserved ORG domain (org-level `manage_access`)
  * permission `*`= all permissions in that scope (unused today, kept for the
                    matcher's symmetry)

Two permissions matter to every hub:
  * `use_hub`        — may open/use the hub at all (hub entry)
  * `manage_access`  — may grant/revoke within a scope (delegated admin)
plus the restricted-function stems (`crm_read`, `billing_write`, ...).

Writes go through `GrantStore` methods only (never straight SQL from callers),
so every write is one transaction that also bumps `hz_policy_revision`. `can()`
reloads the in-memory enforcer when the revision changes, which is how many
bridge processes over one shared DB stay fresh.

The surface gate (`policy.py`) still runs in FRONT of this: a grant is
necessary, not sufficient.
"""

from __future__ import annotations

import threading
import time
from typing import Iterable

import casbin
from casbin.persist import Adapter
from sqlalchemy import bindparam, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

_UNSET = object()  # clear_metadata: no expected value

from ..read_once import per_request
from . import db_tables
from .identity import normalize

# Reserved scopes / permissions.
ORG = "*"  # the org domain: a grant here applies to every hub
EVERYONE = "*"  # the wildcard subject: everyone who can log in
USE_HUB = "use_hub"
MANAGE_ACCESS = "manage_access"
# hz_meta key holding the account scheduled workflows run as by default.
WORKFLOW_DEFAULT_KEY = "workflow_default_user"
# Set (to the account's chat id) when the Console deletes an account;
# ``access.service.DELETED_PREFIX`` is the same key.
# A manager's number counts only while the person has no confirmed one: an
# older process during an upgrade sets the confirmed column without knowing
# about hz_manager_phones, and the confirmed number then wins.
_MANAGER_PHONE_LIVE = (
    "NOT EXISTS (SELECT 1 FROM hz_identities i WHERE i.subject=m.subject "
    "AND i.phone IS NOT NULL)"
)
DELETED_MARKER = "account_deleted:"


# Direct-grants model: a request (sub, dom, act) is allowed if any policy row
# matches, where subject/domain/permission each match exactly or via `*`.
_MODEL_CONF = """\
[request_definition]
r = sub, dom, act

[policy_definition]
p = sub, dom, act

[policy_effect]
e = some(where (p.eft == allow))

[matchers]
m = (r.sub == p.sub || p.sub == "*") && (r.dom == p.dom || p.dom == "*") && (r.act == p.act || p.act == "*")
"""


def _validate_grant(subject: str, hub: str, permission: str) -> None:
    if not subject or not permission:
        raise ValueError("subject and permission are required")
    if not hub:
        raise ValueError("hub is required")
    if hub == ORG and permission != MANAGE_ACCESS:
        raise ValueError("the organization domain only supports manage_access")
    if subject == EVERYONE and (permission != USE_HUB or hub == ORG):
        raise ValueError("public grants only support use_hub in a named hub")
    if permission == "*":
        # A '*' permission would match every action in the matcher, incl.
        # manage_access — never a grantable value.
        raise ValueError("the wildcard permission '*' is not grantable")


class _Adapter(Adapter):
    """Loads `hz_grants` into the Casbin model. Writes are done by GrantStore
    directly against the table (transactionally), so the save-side methods are
    no-ops; the enforcer is used read-only and reloaded after each write."""

    def __init__(self, engine: Engine):
        self._engine = engine

    def load_policy(self, model) -> None:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT subject, hub, permission FROM hz_grants")
            ).fetchall()
        for sub, dom, act in rows:
            model.add_policy("p", "p", [sub, dom, act])

    # Casbin's Adapter interface — unused because GrantStore owns writes.
    def save_policy(self, model) -> bool:  # pragma: no cover - never called
        return True

    def add_policy(self, sec, ptype, rule) -> None:  # pragma: no cover
        pass

    def remove_policy(self, sec, ptype, rule) -> None:  # pragma: no cover
        pass

    def remove_filtered_policy(
        self, sec, ptype, field_index, *field_values
    ) -> None:  # pragma: no cover
        pass


class LastAdminError(Exception):
    """Raised when a write would remove the final org admin."""


class RevisionConflict(Exception):
    """Raised when a guarded write finds the policy revision has moved since the
    caller loaded it (another admin edited access first)."""


NO_NEW_EVERYONE = (
    "New access for everyone signed in can't be created. Grant named people or "
    "workflow identities instead."
)


def _phone_conflict(exc: IntegrityError) -> bool:
    """Recognize only the phone constraint; preserve unrelated integrity errors."""
    return (getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
            == "hz_identities_phone_unique"
            or "UNIQUE constraint failed: hz_identities.phone" in str(exc.orig)
            or getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
            == "hz_manager_phones_phone_unique"
            or "UNIQUE constraint failed: hz_manager_phones.phone" in str(exc.orig))


class PhoneTaken(ValueError):
    """The phone number already belongs to someone else (the message is safe
    to show)."""


def phone_digits(phone: str | None) -> str:
    """A phone number as the channels send it: digits only, country code first.
    Empty for none; ValueError when it cannot be a phone number."""
    from ..inbound.normalize import normalize_phone

    digits = normalize_phone(phone)
    if str(phone or "").strip() and not 6 <= len(digits) <= 15:
        raise ValueError("Enter the full number with its country code, for example +91 98000 00001.")
    return digits


class BroadAccessRefused(ValueError):
    """A write would create a new 'everyone signed in' (`*`) grant. Existing ones
    keep working and can be revoked; only a caller recreating an existing row
    (tests seeding one) may write one (`carry_over_public=True`)."""


def _refuse_new_everyone(subject: str, carry_over_public: bool = False) -> None:
    if subject == EVERYONE and not carry_over_public:
        raise BroadAccessRefused(NO_NEW_EVERYONE)


class GrantStore:
    """The access store for one deployment's database (one hub, or the shared
    gateway DB). Cheap to construct; holds a Casbin enforcer kept fresh against
    `hz_policy_revision`."""

    def __init__(self, engine: Engine):
        self._engine = engine
        db_tables.ensure_access_tables(engine)
        model = casbin.Model()
        model.load_model_from_text(_MODEL_CONF)
        self._enforcer = casbin.Enforcer(model, _Adapter(engine))
        self._lock = threading.Lock()
        self._rev = (
            -1
        )  # first decision reloads: never pair old policy with a newer revision

    # ---- reads ---------------------------------------------------------------

    @per_request
    def _read_revision(self) -> int:
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT rev FROM hz_policy_revision WHERE id=1")
            ).fetchone()
        return int(row[0]) if row else 0

    def revision(self) -> int:
        """Current policy revision. Every grant/revoke bumps it in the same
        transaction, so callers can use it for optimistic concurrency."""
        return self._read_revision()

    def _read_revision_locked(self, conn) -> int:
        """Read the revision while holding the write lock, so a concurrent commit
        cannot slip in between the check and the writes that follow. On Postgres
        that's SELECT ... FOR UPDATE; on SQLite a no-op UPDATE takes the DB write
        lock before the read."""
        if conn.engine.dialect.name == "sqlite":
            conn.execute(text("UPDATE hz_policy_revision SET rev = rev WHERE id=1"))
            row = conn.execute(
                text("SELECT rev FROM hz_policy_revision WHERE id=1")
            ).fetchone()
        else:
            row = conn.execute(
                text("SELECT rev FROM hz_policy_revision WHERE id=1 FOR UPDATE")
            ).fetchone()
        return int(row[0]) if row else 0

    def require_revision(self, conn, expected: int) -> None:
        """Hold the policy write lock for the rest of ``conn``'s transaction, and
        raise RevisionConflict if access changed since ``expected``: for work
        outside this store that was decided on what someone may do."""
        current = self._read_revision_locked(conn)
        if current != expected:
            raise RevisionConflict("access changed; reload and try again")

    def access_snapshot(self) -> tuple[int, list[tuple[str, str, str]]]:
        """A consistent (revision, every grant) pair, so the portal can hand the
        editor a revision that matches exactly the rows it shows. Reading the two
        separately risks new rows under an old revision (or the reverse), which
        would defeat the concurrency guard.

        Transaction isolation across two statements is not guaranteed the same way
        on SQLite (rollback-journal vs WAL) and PostgreSQL (READ COMMITTED by
        default), so we do a read-verify loop: read revision, read grants, read
        revision again; if a write landed in between the revision moved and we
        retry. This is correct on any engine and isolation level."""
        return self._consistent_read(self._read_grants)

    @staticmethod
    def _read_grants(conn) -> list[tuple[str, str, str]]:
        rows = conn.execute(text("SELECT subject, hub, permission FROM hz_grants")).fetchall()
        return [(s, h, p) for (s, h, p) in rows]

    def _consistent_read(self, read):
        """(revision, read(conn)) where the result describes exactly that
        revision: read-verify on any engine, locked read as a last resort."""
        self._refresh_if_stale()
        last_rev = 0
        for _ in range(8):
            with self._engine.connect() as conn:
                rev1 = int(
                    conn.execute(
                        text("SELECT rev FROM hz_policy_revision WHERE id=1")
                    ).scalar()
                    or 0
                )
                result = read(conn)
                rev2 = int(
                    conn.execute(
                        text("SELECT rev FROM hz_policy_revision WHERE id=1")
                    ).scalar()
                    or 0
                )
            if rev1 == rev2:
                return rev1, result
            last_rev = rev2
        # Extremely unlikely: writes on every attempt. Fall back to a locked read
        # so the pair is at least internally consistent under the write lock.
        with self._engine.begin() as conn:
            rev = self._read_revision_locked(conn)
            result = read(conn)
        return rev or last_rev, result

    def _grant_in_txn(self, conn, subject, hub, permission, actor,
                      surface=None, request_id=None, *, carry_over_public=False) -> None:
        _refuse_new_everyone(subject, carry_over_public)
        rows = [(subject, hub, permission)]
        if hub != ORG and permission != USE_HUB:
            rows.append((subject, hub, USE_HUB))
        for s, h, p in rows:
            self._insert_grant(conn, s, h, p)
            self._audit(conn, actor, "grant", s, h, p, surface, request_id)

    def _revoke_in_txn(self, conn, subject, hub, permission, actor,
                       surface=None, request_id=None) -> None:
        removes_admin = hub == ORG and permission == MANAGE_ACCESS
        if removes_admin:
            admins = self._org_admins_locked(conn)
            if subject in admins and len(admins) <= 1:
                raise LastAdminError(
                    "cannot remove the last org admin; grant another first"
                )
        if hub != ORG and permission == USE_HUB:
            for (removed,) in conn.execute(
                text("SELECT permission FROM hz_grants WHERE subject=:s AND hub=:h"),
                {"s": subject, "h": hub},
            ):
                if removed != USE_HUB:
                    self._audit(conn, actor, "revoke", subject, hub, removed,
                                surface, request_id)
            conn.execute(
                text("DELETE FROM hz_grants WHERE subject=:s AND hub=:h"),
                {"s": subject, "h": hub},
            )
        else:
            conn.execute(
                text(
                    "DELETE FROM hz_grants WHERE subject=:s AND hub=:h AND permission=:p"
                ),
                {"s": subject, "h": hub, "p": permission},
            )
        if removes_admin and not self._org_admins(conn):
            raise LastAdminError(
                "cannot remove the last org admin; grant another first"
            )
        self._audit(conn, actor, "revoke", subject, hub, permission, surface, request_id)

    def apply_changes(
        self,
        subject: str,
        hub: str,
        operations: "Iterable[tuple[str, str]]",
        *,
        expected_revision: int | None = None,
        actor: str | None = None,
        surface: str | None = None,
        request_id: str | None = None,
    ) -> int:
        """Apply one subject's whole change set for a hub in a SINGLE transaction,
        guarded by `expected_revision`. `operations` are (action, permission) with
        action 'grant'|'revoke'. Mirrors grant()/revoke() semantics (use_hub
        implication and cascade, last-admin protection). The revision is checked
        under the write lock and the writes commit together, so a concurrent edit
        cannot slip between the check and the apply. Returns the new revision;
        raises RevisionConflict if the store moved since `expected_revision`."""
        subject = normalize(subject)
        hub = normalize(hub)
        ops = [(a, normalize(p)) for a, p in operations]
        for action, p in ops:
            _validate_grant(subject, hub, p)
            if action != "revoke":
                _refuse_new_everyone(subject)
        with self._engine.begin() as conn:
            current = self._read_revision_locked(conn)
            if expected_revision is not None and current != expected_revision:
                raise RevisionConflict(
                    "Access changed since you loaded it — someone else edited it. "
                    "Reload and review the current access before saving."
                )
            for action, p in ops:
                if action == "revoke":
                    self._revoke_in_txn(conn, subject, hub, p, actor, surface, request_id)
                else:
                    self._grant_in_txn(conn, subject, hub, p, actor, surface, request_id)
            self._bump_revision(conn)
        self._refresh_if_stale()
        return self.revision()

    def _refresh_if_stale(self) -> None:
        current = self._read_revision()
        if current != self._rev:
            with self._lock:
                self._enforcer.load_policy()
                self._rev = current

    def can(self, subject: str, hub: str, action: str) -> bool:
        """The authority. True if `subject` holds `action` in `hub` (or org-wide,
        or via the public wildcard). Reloads if another process wrote."""
        subject = normalize(subject)
        if not subject:
            return False
        if self.is_suspended(subject):
            return False
        self._refresh_if_stale()
        hub, action = normalize(hub), normalize(action)
        with self._lock:
            allowed = bool(self._enforcer.enforce(subject, hub, action))
        if allowed and self.is_reader(subject):
            # A reader came in through a shared report link: only grants made
            # to them by name count, never "everyone signed in".
            return self._direct(subject, hub, action)
        return allowed

    def _direct(self, subject: str, hub: str, action: str) -> bool:
        with self._engine.connect() as conn:
            return conn.execute(
                text("SELECT 1 FROM hz_grants WHERE subject=:s AND (hub=:h OR hub='*') "
                     "AND permission=:p LIMIT 1"), {"s": subject, "h": hub, "p": action}
            ).fetchone() is not None

    @per_request
    def is_reader(self, subject: str) -> bool:
        """Whether `subject` is a reader-only account: created when they first
        opened a report through its company link."""
        return "reader_only:" in self._markers(subject)

    def set_reader(self, subject: str, reader: bool = True) -> None:
        subject = normalize(subject)
        if not subject or subject == EVERYONE or "@" not in subject:
            raise ValueError("a person is required")
        with self._engine.begin() as conn:
            self._flag(conn, "reader_only:" + subject, reader)

    @per_request
    def everyone_can_use(self, hub: str) -> bool:
        """Whether an "everyone signed in" grant (from before 1.1) opens `hub`."""
        with self._engine.connect() as conn:
            return conn.execute(
                text("SELECT 1 FROM hz_grants WHERE subject=:e AND permission=:u "
                     "AND (hub=:h OR hub='*') LIMIT 1"),
                {"e": EVERYONE, "u": USE_HUB, "h": normalize(hub)}).fetchone() is not None

    def mark_reader_if_new(self, subject: str, *, within: float = 900) -> bool:
        """Mark `subject` reader-only when a company link brought them in: no
        grant of their own and an account made in the last `within` seconds (or
        none yet). Anyone older or holding a grant keeps what they had."""
        subject = normalize(subject)
        with self._engine.connect() as conn:
            if conn.execute(text("SELECT 1 FROM hz_grants WHERE subject=:s LIMIT 1"),
                            {"s": subject}).fetchone() is not None:
                return False
            row = conn.execute(text("SELECT created FROM hz_identities WHERE subject=:s"),
                               {"s": subject}).fetchone()
        if row is not None and (row[0] or 0) < time.time() - within:
            return False
        self.set_reader(subject)
        return True

    @per_request(copy=True)
    def permissions_for(self, subject: str, hub: str) -> set[str]:
        """Every permission `subject` effectively holds in `hub` (direct +
        org-wide + wildcard-subject). Used by the portal and
        denied-UX."""
        subject = normalize(subject)
        hub = normalize(hub)
        if self.is_suspended(subject):
            return set()
        self._refresh_if_stale()
        subjects = [subject]
        out: set[str] = set()
        everyone = "" if self.is_reader(subject) else " OR subject='*'"
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT subject, hub, permission FROM hz_grants "
                    f"WHERE (subject IN :subs{everyone}) AND (hub=:h OR hub='*')"
                ).bindparams(bindparam("subs", expanding=True)),
                {"subs": subjects, "h": hub},
            ).fetchall()
        for _sub, _hub, perm in rows:
            out.add(perm)
        return out

    @per_request(copy=True)
    def hubs_for(self, subject: str) -> set[str]:
        """The hubs `subject` may open (`use_hub`), for the visibility mirror.
        Excludes the org domain; a wildcard `use_hub` grant means "all hubs" and
        is returned as the sentinel '*'."""
        subject = normalize(subject)
        self._refresh_if_stale()
        subjects = [subject]
        everyone = "" if self.is_reader(subject) else " OR subject='*'"
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT hub FROM hz_grants "
                    f"WHERE (subject IN :subs{everyone}) AND permission=:u"
                ).bindparams(bindparam("subs", expanding=True)),
                {"subs": subjects, "u": USE_HUB},
            ).fetchall()
        return {h for (h,) in rows}

    @per_request(copy=True)
    def list_grants(self, hub: str | None = None) -> list[tuple[str, str, str]]:
        """All (subject, hub, permission) rows, optionally for one hub."""
        self._refresh_if_stale()
        q = "SELECT subject, hub, permission FROM hz_grants"
        params: dict = {}
        if hub is not None:
            q += " WHERE hub=:h"
            params["h"] = normalize(hub)
        q += " ORDER BY subject, hub, permission"
        with self._engine.connect() as conn:
            return [tuple(r) for r in conn.execute(text(q), params).fetchall()]

    # ---- authority marker + bootstrap ---------------------------------------

    def _meta_get(self, conn, key: str) -> str | None:
        row = conn.execute(
            text("SELECT v FROM hz_meta WHERE k=:k"), {"k": key}
        ).fetchone()
        return row[0] if row else None

    def _meta_set(self, conn, key: str, value: str) -> None:
        dialect = conn.engine.dialect.name
        if dialect == "sqlite":
            conn.execute(
                text(
                    "INSERT INTO hz_meta(k, v) VALUES(:k, :v) "
                    "ON CONFLICT (k) DO UPDATE SET v=excluded.v"
                ),
                {"k": key, "v": value},
            )
        else:
            conn.execute(
                text(
                    "INSERT INTO hz_meta(k, v) VALUES(:k, :v) "
                    "ON CONFLICT (k) DO UPDATE SET v=excluded.v"
                ),
                {"k": key, "v": value},
            )

    def bootstrap(self, admin_subjects: Iterable[str] = ()) -> None:
        """First-boot bootstrap (idempotent): grant org `manage_access` to the
        given admins once, so no deployment can lock itself out of the Console."""
        with self._engine.begin() as conn:
            if self._meta_get(conn, "bootstrapped") == "1":
                return
            granted = 0
            for subj in admin_subjects:
                subj = normalize(subj)
                if subj:
                    self._insert_grant(conn, subj, ORG, MANAGE_ACCESS)
                    self._ensure_identity(conn, subj)
                    self._audit(conn, "bootstrap", "grant", subj, ORG, MANAGE_ACCESS)
                    granted += 1
            # Only consume the one-shot marker once a real admin exists — an
            # empty bootstrap() must NOT block a later legitimate admin list.
            if granted:
                self._meta_set(conn, "bootstrapped", "1")
            self._bump_revision(conn)
        self._refresh_if_stale()

    def provision_owner(self, subject: str, hub: str) -> bool:
        """Provision a configured, verified owner once per hub, never on every login.

        Caller verifies the account and matches it to operator configuration.
        The marker survives grant revocation and prevents login restoring access.
        Existing hubs retain their authority mode until explicitly migrated.
        """
        subject, hub = normalize(subject), normalize(hub)
        _validate_grant(subject, hub, USE_HUB)
        marker = f"initial_owner:{hub}"
        with self._engine.begin() as conn:
            self._read_revision_locked(conn)
            if self._meta_get(conn, marker):
                return False
            if self._meta_get(conn, "suspended:" + subject) == "1":
                return False
            # Organization setup is once per store, not once per hub. Adding
            # another hub to a gateway must not restore a revoked org role or
            # replace the administrators chosen by an earlier bootstrap.
            if not self._meta_get(conn, "bootstrapped"):
                self._grant_in_txn(conn, subject, ORG, MANAGE_ACCESS, "owner-setup")
            self._grant_in_txn(conn, subject, hub, USE_HUB, "owner-setup")
            self._ensure_identity(conn, subject)
            self._meta_set(conn, marker, subject)
            self._meta_set(conn, "bootstrapped", "1")
            # The account scheduled workflows run as when nothing else is
            # configured: recorded once, at setup. Adding people never moves it.
            if not self._meta_get(conn, WORKFLOW_DEFAULT_KEY):
                self._meta_set(conn, WORKFLOW_DEFAULT_KEY, subject)
            self._bump_revision(conn)
        self._refresh_if_stale()
        return True

    def held_since(self, subject: str, hub: str, permission: str) -> float | None:
        """When `subject`'s current hold on `permission` in `hub` began: the
        oldest grant row that gives it now (direct, org-wide, wildcard subject
        or wildcard permission, as `can` matches). Revoking deletes the row and
        granting again writes a new time, so a later time means a break. None
        when no row gives it, or when one predates recorded times (treated as
        held all along)."""
        subject, hub, permission = normalize(subject), normalize(hub), normalize(permission)
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT created FROM hz_grants WHERE (subject=:s OR subject='*') "
                     "AND (hub=:h OR hub='*') AND (permission=:p OR permission='*')"),
                {"s": subject, "h": hub, "p": permission},
            ).fetchall()
            times = [r[0] for r in rows]
        if not times or any(t is None for t in times):
            return None
        return float(min(times))

    @per_request
    def workflow_default(self, hub: str | None = None) -> str | None:
        """The setup default for workflow runs (see provision_owner), or None.
        A store provisioned before this key existed falls back to the hub's
        recorded initial owner, which setup wrote the same way."""
        with self._engine.connect() as conn:
            value = self._meta_get(conn, WORKFLOW_DEFAULT_KEY)
            if not value and hub:
                value = self._meta_get(conn, f"initial_owner:{normalize(hub)}")
            return value or None

    def _org_admins(self, conn) -> set[str]:
        rows = conn.execute(
            text("SELECT subject FROM hz_grants WHERE hub=:o AND permission=:m"),
            {"o": ORG, "m": MANAGE_ACCESS},
        ).fetchall()
        return {s for (s,) in rows}

    def _org_admins_locked(self, conn) -> set[str]:
        """Like _org_admins but takes a row lock on Postgres (FOR UPDATE) so
        concurrent admin revokes serialize. SQLite has no row lock; its
        single-writer transaction plus the check-after-delete covers it."""
        sql = "SELECT subject FROM hz_grants WHERE hub=:o AND permission=:m"
        if conn.engine.dialect.name != "sqlite":
            sql += " FOR UPDATE"
        rows = conn.execute(text(sql), {"o": ORG, "m": MANAGE_ACCESS}).fetchall()
        return {s for (s,) in rows}

    def _audit(self, conn, actor, action, subject, hub, permission,
               surface=None, request_id=None) -> None:
        import time

        conn.execute(
            text(
                "INSERT INTO hz_access_audit "
                "(ts, actor, action, subject, hub, permission, surface, request_id) "
                "VALUES (:t, :a, :ac, :s, :h, :p, :su, :r)"
            ),
            {
                "t": time.time(),
                "a": actor,
                "ac": action,
                "s": subject,
                "h": hub,
                "p": permission,
                "su": surface,
                "r": request_id,
            },
        )
        from .. import audit_log

        audit_log.admin_event(actor, action, subject=subject, target_hub=hub, detail=permission,
                              via=surface, conn=conn)

    def write_audit(self, conn, actor, action, *, subject=None, hub=None,
                    permission=None, surface=None, request_id=None) -> None:
        """Record one access-audit row inside the caller's transaction, so a
        state change and its audit row commit together. Never pass secrets."""
        self._audit(conn, actor, action, subject, hub, permission, surface, request_id)

    def audit_event(self, actor, action, *, subject=None, hub=None,
                    permission=None, surface=None, request_id=None) -> None:
        """Record one access-audit row in its own transaction."""
        with self._engine.begin() as conn:
            self._audit(conn, actor, action, subject, hub, permission, surface, request_id)

    @property
    def engine(self) -> Engine:
        """The operational database engine this store writes to."""
        return self._engine

    def publish_workflows(
        self, hub: str, workflows: Iterable[tuple[str, str | None, str | None]]
    ) -> None:
        """A bridge publishes its hub's workflow catalog to the shared store, so
        the org portal can list every hub's workflows. Replaces this hub's rows."""
        import time

        hub = normalize(hub)
        rows = list(workflows)
        with self._engine.begin() as conn:
            conn.execute(text("DELETE FROM hz_workflows WHERE hub=:h"), {"h": hub})
            for name, schedule, tz in rows:
                conn.execute(
                    text(
                        "INSERT INTO hz_workflows (hub, name, schedule, timezone, updated) "
                        "VALUES (:h, :n, :s, :t, :u)"
                    ),
                    {"h": hub, "n": name, "s": schedule, "t": tz, "u": time.time()},
                )

    def list_workflows(self, hubs: "Iterable[str] | None" = None) -> list[dict]:
        """The workflow catalog, optionally restricted to a set of hubs (for a
        hub admin's scoped view)."""
        q = "SELECT hub, name, schedule, timezone FROM hz_workflows"
        params: dict = {}
        allow = None
        if hubs is not None:
            allow = {normalize(h) for h in hubs}
        with self._engine.connect() as conn:
            rows = conn.execute(text(q + " ORDER BY hub, name"), params).fetchall()
        keys = ("hub", "name", "schedule", "timezone")
        out = [dict(zip(keys, r)) for r in rows]
        return [w for w in out if allow is None or w["hub"] in allow]

    def read_access_audit(
        self,
        limit: int = 100,
        *,
        hubs=None,
        subject=None,
        actor=None,
        action=None,
        since=None,
        until=None,
        offset=0,
        request_id=None,
    ) -> list[dict]:
        """Recent access CHANGE events (grant/revoke), newest first. Filters are
        applied in SQL, so pagination is over the filtered set, not the page."""
        clauses, params = [], {"n": limit, "offset": offset}
        if hubs is not None:
            if not hubs:
                return []
            names = []
            for i, h in enumerate(hubs):
                params[f"h{i}"] = h
                names.append(f":h{i}")
            clauses.append("hub IN (" + ",".join(names) + ")")
        if subject:
            clauses.append("subject = :subject")
            params["subject"] = normalize(subject)
        if actor:
            clauses.append("actor = :actor")
            params["actor"] = normalize(actor)
        if action:
            clauses.append("action = :action")
            params["action"] = action
        if since is not None:
            clauses.append("ts >= :since")
            params["since"] = float(since)
        if until is not None:
            clauses.append("ts <= :until")
            params["until"] = float(until)
        if request_id:
            clauses.append("request_id = :request_id")
            params["request_id"] = request_id
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT ts, actor, action, subject, hub, permission, surface, request_id "
                    "FROM hz_access_audit"
                    + where
                    + " ORDER BY ts DESC LIMIT :n OFFSET :offset"
                ),
                params,
            ).fetchall()
        keys = ("ts", "actor", "action", "subject", "hub", "permission", "surface", "request_id")
        return [dict(zip(keys, r)) for r in rows]

    # ---- writes (the grant_service; every write is one transaction) ----------

    def grant(
        self, subject: str, hub: str, permission: str, *, actor: str | None = None,
        carry_over_public: bool = False,
    ) -> None:
        """Grant one permission. Granting any tool permission auto-grants
        `use_hub` in the same hub (the implication rule), so a grantee can always
        open a hub they have any permission in. Idempotent.

        A grant to everyone signed in (`*`) is refused unless
        `carry_over_public` says it recreates an existing one (tests only)."""
        subject = normalize(subject)
        hub = normalize(hub)
        permission = normalize(permission)
        _validate_grant(subject, hub, permission)
        _refuse_new_everyone(subject, carry_over_public)
        with self._engine.begin() as conn:
            self._grant_in_txn(conn, subject, hub, permission, actor,
                               carry_over_public=carry_over_public)
            self._bump_revision(conn)
        self._refresh_if_stale()

    def revoke(
        self, subject: str, hub: str, permission: str, *, actor: str | None = None
    ) -> None:
        """Revoke one permission. Revoking `use_hub` cascades: it removes every
        permission the subject has in that hub (you can't hold a tool in a hub
        you can't enter). Refuses to remove the last org admin (race-safe)."""
        subject = normalize(subject)
        hub = normalize(hub)
        permission = normalize(permission)
        with self._engine.begin() as conn:
            self._revoke_in_txn(conn, subject, hub, permission, actor)
            self._bump_revision(conn)
        self._refresh_if_stale()

    def revoke_all(self, subject: str, *, actor: str | None = None,
                   surface: str | None = None, request_id: str | None = None) -> None:
        """Remove every grant for a subject across all hubs (portal 'revoke all').
        Refuses if it would remove the last org admin (race-safe)."""
        subject = normalize(subject)
        with self._engine.begin() as conn:
            admins = self._org_admins_locked(conn)
            if subject in admins and len(admins) <= 1:
                raise LastAdminError(
                    "cannot remove the last org admin; grant another first"
                )
            conn.execute(text("DELETE FROM hz_grants WHERE subject=:s"), {"s": subject})
            if not self._org_admins(conn):
                raise LastAdminError(
                    "cannot remove the last org admin; grant another first"
                )
            self._audit(conn, actor, "revoke_all", subject, ORG, None, surface, request_id)
            self._bump_revision(conn)
        self._refresh_if_stale()

    def grant_many(
        self, grants: Iterable[tuple[str, str, str]], *, actor: str = "bulk-import",
        carry_over_public: bool = False,
    ) -> None:
        """Apply many (subject, hub, permission) grants in one transaction — the
        CSV-import / migration path. Applies the same use_hub implication. An
        everyone-signed-in grant needs `carry_over_public` (migration only)."""
        expanded: list[tuple[str, str, str]] = []
        for subject, hub, permission in grants:
            subject = normalize(subject)
            hub = normalize(hub)
            permission = normalize(permission)
            _validate_grant(subject, hub, permission)
            _refuse_new_everyone(subject, carry_over_public)
            expanded.append((subject, hub, permission))
            if hub != ORG and permission != USE_HUB:
                expanded.append((subject, hub, USE_HUB))
        with self._engine.begin() as conn:
            for s, h, p in expanded:
                self._insert_grant(conn, s, h, p)
                self._audit(conn, actor, "grant", s, h, p)
            self._bump_revision(conn)
        self._refresh_if_stale()

    # ---- internals -----------------------------------------------------------

    def _insert_grant(self, conn, subject: str, hub: str, permission: str) -> None:
        self._ensure_identity(conn, subject)
        dialect = conn.engine.dialect.name
        if dialect == "sqlite":
            conn.execute(
                text(
                    "INSERT OR IGNORE INTO hz_grants(subject, hub, permission, created) "
                    "VALUES (:s, :h, :p, :t)"
                ),
                {"s": subject, "h": hub, "p": permission, "t": time.time()},
            )
        else:
            conn.execute(
                text(
                    "INSERT INTO hz_grants(subject, hub, permission, created) VALUES (:s, :h, :p, :t) "
                    "ON CONFLICT (subject, hub, permission) DO NOTHING"
                ),
                {"s": subject, "h": hub, "p": permission, "t": time.time()},
            )

    @staticmethod
    def _lock_hubs(conn, hubs) -> None:
        # PostgreSQL DELETE does not lock an empty hub's key space. Serialize
        # whole-hub replacement so two concurrent cutovers cannot merge plans.
        if conn.engine.dialect.name == "postgresql":
            for hub in sorted(set(hubs)):
                conn.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                    {"key": "hubzoid-access:" + hub},
                )

    def _bump_revision(self, conn) -> None:
        conn.execute(text("UPDATE hz_policy_revision SET rev = rev + 1 WHERE id=1"))

    def _flag(self, conn, key: str, on: bool) -> bool:
        """Set a marker an access decision reads (``reader_only:``,
        ``account_unavailable:``). A change moves the revision, so a decision
        cached before it (``access.evaluator``) is not used again. Returns
        whether it changed; an absent marker counts as off."""
        if (self._meta_get(conn, key) == "1") == bool(on):
            return False
        self._meta_set(conn, key, "1" if on else "0")
        self._bump_revision(conn)
        return True

    # ---- identities (subject rows) ------------------------------------------

    def upsert_identity(
        self,
        *,
        email: str | None = None,
        owui_id: str | None = None,
        phone: str | None = None,
        display: str | None = None,
        pending: bool = False,
    ) -> str:
        """Record/refresh a grantee's identity row and return its subject id.

        The subject is the stable key everything grants to; today it is the
        normalized email (the interim used by migration), with owui_id/phone as
        lookup columns filled at login/resolve for future email-recycling
        hardening. Idempotent."""
        import time

        digits = phone_digits(phone)
        email_n = normalize(email) if email else None
        subject = email_n or normalize(owui_id) or normalize(phone)
        if not subject:
            raise ValueError("need at least one of email/owui_id/phone")
        try:
            with self._engine.begin() as conn:
                row = conn.execute(
                    text("SELECT subject, owui_id, email, phone, display, pending "
                         "FROM hz_identities WHERE subject=:s"),
                    {"s": subject},
                ).fetchone()
                fields = {
                    "s": subject,
                    "e": email_n,
                    "o": (owui_id or None),
                    "p": (digits or None),
                    "d": (display or None),
                    "pend": 1 if pending else 0,
                    "t": time.time(),
                }
                if row and owui_id and row[1] and row[1] != owui_id:
                    # A new account reusing an email must not inherit the old owner's
                    # direct grants, including administrator rights.
                    conn.execute(
                        text("DELETE FROM hz_grants WHERE subject=:s"), {"s": subject}
                    )
                    conn.execute(text("DELETE FROM hz_manager_phones WHERE subject=:s"),
                                 {"s": subject})
                    self._meta_set(conn, "suspended:" + subject, "1")
                    self._audit(
                        conn, "owui-identity", "account_replaced", subject, ORG, None
                    )
                    self._bump_revision(conn)
                if owui_id:
                    self._flag(conn, "account_unavailable:" + subject, pending)
                same = row is not None and all(
                    new is None or new == old
                    for new, old in ((fields["e"], row[2]), (fields["o"], row[1]),
                                     (fields["p"], row[3]), (fields["d"], row[4]))
                ) and int(row[5] or 0) == fields["pend"]
                if same:
                    # Every verified request records the viewer: when nothing
                    # changed, write nothing (a write per page view, and it
                    # emptied the request's read-once answers).
                    pass
                elif row:
                    conn.execute(
                        text(
                            "UPDATE hz_identities SET "
                            "email=COALESCE(:e, email), owui_id=COALESCE(:o, owui_id), "
                            "phone=COALESCE(:p, phone), display=COALESCE(:d, display), "
                            "pending=:pend WHERE subject=:s"
                        ),
                        fields,
                    )
                else:
                    conn.execute(
                        text(
                            "INSERT INTO hz_identities (subject, email, owui_id, phone, "
                            "display, pending, created) VALUES (:s, :e, :o, :p, :d, :pend, :t)"
                        ),
                        fields,
                    )
        except IntegrityError as exc:
            if _phone_conflict(exc):
                raise PhoneTaken("This number already belongs to someone else.") from exc
            raise
        return subject

    def _phone_holders(self, conn, digits: str) -> set[str]:
        """Everyone whose number this is: confirmed (``hz_identities.phone``)
        or set by an agent manager (``hz_manager_phones``)."""
        holders = {r[0] for r in conn.execute(
            text("SELECT subject FROM hz_identities WHERE phone=:p"), {"p": digits})}
        holders |= {r[0] for r in conn.execute(
            text("SELECT m.subject FROM hz_manager_phones m WHERE m.phone=:p AND "
                 + _MANAGER_PHONE_LIVE), {"p": digits})}
        return holders

    @staticmethod
    def _lock_phone(conn, digits: str) -> None:
        """Serialize writers of one number: its two tables each have their own
        unique index, so the check across both must not race. Postgres: an
        advisory lock per number; SQLite: the database write lock."""
        if conn.engine.dialect.name == "postgresql":
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                         {"key": "hubzoid-phone:" + digits})
        else:
            conn.execute(text("UPDATE hz_policy_revision SET rev = rev WHERE id=1"))

    def phone_holders(self, digits: str) -> set[str]:
        """Everyone these digits are recorded for (see `_phone_holders`)."""
        with self._engine.connect() as conn:
            return self._phone_holders(conn, digits)

    def _take_phone(self, conn, digits: str, subject: str, actor: str,
                    surface: str | None, request_id: str | None,
                    release: str | None = None) -> None:
        """Make `digits` free for `subject`, or raise PhoneTaken. A deleted
        account doesn't keep its number: it goes to whoever is given it now
        (numbers recorded before deletions freed them). So does `release`'s,
        someone the caller found has no account any more."""
        self._lock_phone(conn, digits)
        # A manager's number an older process superseded holds nothing.
        conn.execute(text("DELETE FROM hz_manager_phones WHERE phone=:p AND subject IN "
                          "(SELECT subject FROM hz_identities WHERE phone IS NOT NULL)"),
                     {"p": digits})
        others = self._phone_holders(conn, digits) - {subject}
        for holder in others:
            if holder == normalize(release or "") or self._account_removed(conn, holder):
                self._clear_phone(conn, holder, actor, surface, request_id)
        if self._phone_holders(conn, digits) - {subject}:
            raise PhoneTaken("This number already belongs to someone else.")

    def set_phone(self, subject: str, phone: str | None, *, actor: str,
                  set_by: str | None = None,
                  surface: str | None = None, request_id: str | None = None,
                  release: str | None = None) -> str:
        """Record (or with an empty `phone`, clear) the phone number a person's
        WhatsApp and Telegram messages come from. One number belongs to one
        person: PhoneTaken when someone else has it, unless their account is
        gone (`_account_removed`) or they are `release`, someone the caller
        found has no account any more; either gives the number up here.
        Returns the stored digits.

        `set_by` is the account id of the agent manager recording it. Their
        number goes to ``hz_manager_phones``, not the confirmed column, so it
        matches senders only in agents that manager manages
        (`phone_match`) and an older process never sees it. Without `set_by`
        (an organization administrator) the number is confirmed and any
        manager's number for this person is dropped. Clearing removes both."""
        import time

        subject = normalize(subject)
        if not subject or subject == EVERYONE or "@" not in subject:
            raise ValueError("a person is required")
        digits = phone_digits(phone)
        try:
            with self._engine.begin() as conn:
                self._ensure_identity(conn, subject)
                if digits:
                    self._take_phone(conn, digits, subject, actor, surface, request_id, release)
                conn.execute(text("DELETE FROM hz_manager_phones WHERE subject=:s"), {"s": subject})
                if digits and set_by:
                    conn.execute(text("UPDATE hz_identities SET phone=NULL WHERE subject=:s"),
                                 {"s": subject})
                    conn.execute(
                        text("INSERT INTO hz_manager_phones (subject, phone, set_by, created) "
                             "VALUES (:s, :p, :b, :t)"),
                        {"s": subject, "p": digits, "b": str(set_by), "t": time.time()})
                    action = "phone_set_by_manager"
                else:
                    conn.execute(text("UPDATE hz_identities SET phone=:p WHERE subject=:s"),
                                 {"p": digits or None, "s": subject})
                    action = "phone_set" if digits else "phone_clear"
                self._audit(conn, actor, action, subject, ORG, None, surface, request_id)
        except IntegrityError as exc:
            if _phone_conflict(exc):
                raise PhoneTaken("This number already belongs to someone else.") from exc
            raise
        return digits

    def confirm_phone(self, subject: str, *, actor: str, expected: str | None = None,
                      surface: str | None = None, request_id: str | None = None) -> str | None:
        """Make the number an agent manager set a confirmed one, which matches
        in every agent the person can use. Returns its digits, or None when
        there is no manager's number to confirm, or when it is no longer
        `expected` (the number the administrator was shown)."""
        subject = normalize(subject)
        try:
            with self._engine.begin() as conn:
                row = conn.execute(
                    text("SELECT phone FROM hz_manager_phones WHERE subject=:s"), {"s": subject},
                ).fetchone()
                if not row or (expected is not None and row[0] != expected):
                    return None
                digits = row[0]
                self._lock_phone(conn, digits)
                if self._phone_holders(conn, digits) - {subject}:
                    raise PhoneTaken("This number already belongs to someone else.")
                if not conn.execute(
                    text("DELETE FROM hz_manager_phones WHERE subject=:s AND phone=:p"),
                    {"s": subject, "p": digits},
                ).rowcount:
                    return None
                conn.execute(text("UPDATE hz_identities SET phone=:p WHERE subject=:s"),
                             {"p": digits, "s": subject})
                self._audit(conn, actor, "phone_confirmed", subject, ORG, None, surface,
                            request_id)
        except IntegrityError as exc:
            if _phone_conflict(exc):
                raise PhoneTaken("This number already belongs to someone else.") from exc
            raise
        return digits

    def manager_phones(self) -> dict[str, dict]:
        """{subject: {"phone", "set_by"}} for every number an agent manager set."""
        with self._engine.connect() as conn:
            return {r[0]: {"phone": r[1], "set_by": r[2]} for r in conn.execute(
                text("SELECT m.subject, m.phone, m.set_by FROM hz_manager_phones m WHERE "
                     + _MANAGER_PHONE_LIVE))}

    def manager_phone(self, subject: str) -> dict | None:
        """The number an agent manager set for this person, with the manager's
        account id: {"phone", "set_by"}, or None."""
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT m.phone, m.set_by FROM hz_manager_phones m WHERE m.subject=:s AND "
                     + _MANAGER_PHONE_LIVE),
                {"s": normalize(subject)},
            ).fetchone()
        return {"phone": row[0], "set_by": row[1]} if row else None

    def phone_match(self, phone: str | None) -> tuple[str, str | None] | None:
        """Whose number this is: (subject, None) for a confirmed number,
        (subject, manager account id) for one an agent manager set, or None
        when nobody (or, defensively, more than one person) has it."""
        try:
            digits = phone_digits(phone)
        except ValueError:
            return None
        if not digits:
            return None
        with self._engine.connect() as conn:
            rows = [(r[0], None) for r in conn.execute(
                text("SELECT subject FROM hz_identities WHERE phone=:p"), {"p": digits}
            ).fetchmany(2)]
            rows += [(r[0], r[1]) for r in conn.execute(
                text("SELECT m.subject, m.set_by FROM hz_manager_phones m WHERE m.phone=:p AND "
                     + _MANAGER_PHONE_LIVE), {"p": digits}
            ).fetchmany(2)]
        return rows[0] if len(rows) == 1 else None

    def subject_for_account(self, account_id: str | None) -> str | None:
        """The subject bound to a chat account id, or None."""
        if not account_id:
            return None
        with self._engine.connect() as conn:
            rows = conn.execute(text("SELECT subject FROM hz_identities WHERE owui_id=:o"),
                                {"o": str(account_id)}).fetchmany(2)
        return rows[0][0] if len(rows) == 1 else None

    def subject_for_phone(self, phone: str | None) -> str | None:
        """The person whose confirmed phone number this is, or None."""
        match = self.phone_match(phone)
        return match[0] if match and match[1] is None else None

    def account_removed(self, subject: str) -> bool:
        """Whether the subject's account is gone (see `_account_removed`)."""
        with self._engine.connect() as conn:
            return self._account_removed(conn, normalize(subject))

    def _account_removed(self, conn, subject: str) -> bool:
        """Whether the subject's account is gone: deleted from the Console, or
        no longer in the chat app at all. An account awaiting approval or
        blocked by an administrator is not gone."""
        import json

        if self._meta_get(conn, "account_unavailable:" + subject) != "1":
            return False
        row = conn.execute(text("SELECT owui_id, pending FROM hz_identities WHERE subject=:s"),
                           {"s": subject}).fetchone()
        if not row or not row[0]:
            return False
        marker = self._meta_get(conn, DELETED_MARKER + subject)
        try:
            if marker and json.loads(marker) == row[0]:
                return True
        except ValueError:
            pass
        return not int(row[1] or 0)

    def _clear_phone(self, conn, subject, actor, surface=None, request_id=None) -> None:
        """Forget the subject's phone number, if they have one, whether an
        administrator or an agent manager recorded it."""
        cleared = conn.execute(
            text("UPDATE hz_identities SET phone=NULL WHERE subject=:s AND phone IS NOT NULL"),
            {"s": subject},
        ).rowcount
        cleared += conn.execute(text("DELETE FROM hz_manager_phones WHERE subject=:s"),
                                {"s": subject}).rowcount
        if cleared:
            self._audit(conn, actor, "phone_clear", subject, ORG, None, surface, request_id)

    @per_request(copy=True)
    def identity(self, subject: str) -> dict | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT subject, email, owui_id, phone, display, pending "
                    "FROM hz_identities WHERE subject=:s"
                ),
                {"s": normalize(subject)},
            ).fetchone()
        if not row:
            return None
        keys = ("subject", "email", "owui_id", "phone", "display", "pending")
        return dict(zip(keys, row))

    def bind_new_account(
        self,
        subject: str,
        *,
        owui_id: str,
        display: str | None,
        grants: "dict[str, Iterable[tuple[str, str]]]",
        actor: str,
        expected_revision: int | None = None,
        replace: bool = False,
        surface: str | None = None,
        request_id: str | None = None,
        phone: str | None = None,
        phone_set_by: str | None = None,
        phone_release: str | None = None,
    ) -> int:
        """Bind a just-created chat account to its subject and apply its initial
        grants in ONE transaction, audited as `account_create` plus each grant.
        An optional `phone` is recorded in the same transaction (`set_phone`'s
        rules, `phone_set_by` for an agent manager's number, `phone_release`
        for a holder found to have no account); PhoneTaken
        refuses the whole binding.

        `grants` maps hub -> (action, permission) operations. An identity already
        bound to a different chat account is the account-replacement case: it is
        refused unless `replace` (an organization administrator re-creating it),
        which removes the old account's grants first, audited as
        `account_replaced`. A blocked subject is refused. Raises RevisionConflict
        when `expected_revision` no longer matches, so the caller's authority
        check and this write describe the same policy state."""
        import time

        subject = normalize(subject)
        digits = phone_digits(phone)
        planned = {
            normalize(h): [(a, normalize(p)) for a, p in ops] for h, ops in grants.items()
        }
        for hub, ops in planned.items():
            if hub == ORG:
                raise ValueError("initial account grants are per agent")
            for _action, p in ops:
                _validate_grant(subject, hub, p)
        with self._engine.begin() as conn:
            current = self._read_revision_locked(conn)
            if expected_revision is not None and current != expected_revision:
                raise RevisionConflict(
                    "Access changed while the account was being created. Review and try again."
                )
            if self._meta_get(conn, "suspended:" + subject) == "1":
                raise ValueError(
                    "This person is blocked, so they can't be given access."
                )
            row = conn.execute(
                text("SELECT owui_id FROM hz_identities WHERE subject=:s"),
                {"s": subject},
            ).fetchone()
            previous = row[0] if row else None
            if previous and previous != owui_id:
                if not replace:
                    raise ValueError(
                        "This email belonged to an earlier chat account. An organization "
                        "administrator must re-create it."
                    )
                conn.execute(text("DELETE FROM hz_grants WHERE subject=:s"), {"s": subject})
                # A manager recorded that number for the earlier account's person.
                conn.execute(text("DELETE FROM hz_manager_phones WHERE subject=:s"),
                             {"s": subject})
                self._audit(conn, actor, "account_replaced", subject, ORG, None,
                            surface, request_id)
            fields = {"s": subject, "o": owui_id, "d": display or None, "t": time.time()}
            if row:
                conn.execute(
                    text(
                        "UPDATE hz_identities SET email=:s, owui_id=:o, "
                        "display=COALESCE(:d, display), pending=0 WHERE subject=:s"
                    ),
                    fields,
                )
            else:
                conn.execute(
                    text(
                        "INSERT INTO hz_identities (subject, email, owui_id, display, pending, "
                        "created) VALUES (:s, :s, :o, :d, 0, :t)"
                    ),
                    fields,
                )
            self._meta_set(conn, "account_unavailable:" + subject, "0")
            self._audit(conn, actor, "account_create", subject, ORG, None, surface, request_id)
            if digits:
                self._take_phone(conn, digits, subject, actor, surface, request_id, phone_release)
                conn.execute(text("DELETE FROM hz_manager_phones WHERE subject=:s"), {"s": subject})
                if phone_set_by:
                    conn.execute(text("UPDATE hz_identities SET phone=NULL WHERE subject=:s"),
                                 {"s": subject})
                    conn.execute(
                        text("INSERT INTO hz_manager_phones (subject, phone, set_by, created) "
                             "VALUES (:s, :p, :b, :t)"),
                        {"s": subject, "p": digits, "b": str(phone_set_by), "t": time.time()})
                else:
                    conn.execute(text("UPDATE hz_identities SET phone=:p WHERE subject=:s"),
                                 {"p": digits, "s": subject})
                self._audit(conn, actor,
                            "phone_set_by_manager" if phone_set_by else "phone_set",
                            subject, ORG, None, surface, request_id)
            for hub, ops in planned.items():
                for action, p in ops:
                    if action == "revoke":
                        self._revoke_in_txn(conn, subject, hub, p, actor, surface, request_id)
                    else:
                        self._grant_in_txn(conn, subject, hub, p, actor, surface, request_id)
            self._bump_revision(conn)
        self._refresh_if_stale()
        return self.revision()

    def mark_account_removed(self, subject: str, *, actor: str,
                             surface: str | None = None,
                             request_id: str | None = None) -> None:
        """Record that the subject's chat account was deleted: it is unavailable
        until an account is bound to it again. Their phone number is freed, so
        it can be given to someone else (or their next account). Grants are
        removed separately (`revoke_all`) before the account itself is deleted."""
        subject = normalize(subject)
        with self._engine.begin() as conn:
            self._meta_set(conn, "account_unavailable:" + subject, "1")
            self._clear_phone(conn, subject, actor, surface, request_id)
            self._audit(conn, actor, "account_delete", subject, ORG, None, surface, request_id)
            self._bump_revision(conn)
        self._refresh_if_stale()

    # ---- attributes (per hub, subject) --------------------------------------

    def set_attr(self, hub: str, subject: str, key: str, value: str) -> None:
        """Set a per-(hub, subject) attribute (e.g. center). Casbin never reads
        these; tools do, for in-tool data scoping."""
        hub = normalize(hub)
        subject = normalize(subject)
        with self._engine.begin() as conn:
            sql = (
                "INSERT INTO hz_identity_attrs (hub, subject, k, v) "
                "VALUES (:h, :s, :k, :v) "
                "ON CONFLICT (hub, subject, k) DO UPDATE SET v=excluded.v"
            )
            conn.execute(text(sql), {"h": hub, "s": subject, "k": key, "v": value})

    def get_attr(self, hub: str, subject: str, key: str, default=None):
        hub = normalize(hub)
        subject = normalize(subject)
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT v FROM hz_identity_attrs WHERE hub=:h AND subject=:s AND k=:k"
                ),
                {"h": hub, "s": subject, "k": key},
            ).fetchone()
        return row[0] if row else default

    def attr_values(self, hub: str, key: str) -> dict[str, str]:
        """{subject: value} of one attribute for everyone in `hub`, in one read
        (`get_attr` for many people)."""
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT subject, v FROM hz_identity_attrs WHERE hub=:h AND k=:k"),
                {"h": normalize(hub), "k": key},
            ).fetchall()
        return {s: v for s, v in rows}

    def attrs_for(self, hub: str, subject: str) -> dict:
        hub = normalize(hub)
        subject = normalize(subject)
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT k, v FROM hz_identity_attrs WHERE hub=:h AND subject=:s"),
                {"h": hub, "s": subject},
            ).fetchall()
        return {k: v for k, v in rows}

    def _ensure_identity(self, conn, subject):
        import time

        if subject != EVERYONE:
            conn.execute(
                text(
                    "INSERT INTO hz_identities (subject, email, pending, created) "
                    "VALUES (:s, :e, 1, :t) ON CONFLICT (subject) DO NOTHING"
                ),
                {
                    "s": subject,
                    "e": subject if "@" in subject else None,
                    "t": time.time(),
                },
            )

    @per_request
    def is_suspended(self, subject: str) -> bool:
        return bool(self._markers(subject) & {"suspended:", "account_unavailable:"})

    @per_request
    def _markers(self, subject: str) -> frozenset[str]:
        """Which of the subject's account markers are on ("1"), by prefix:
        the admin block, the unavailable account and the reader-only account.
        One statement for is_suspended and is_reader, which every signed-in
        request asks."""
        subject = normalize(subject)
        prefixes = ("suspended:", "account_unavailable:", "reader_only:")
        keys = {p + subject: p for p in prefixes}
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT k, v FROM hz_meta WHERE k IN (:a, :b, :c)"),
                dict(zip("abc", keys)),
            ).fetchall()
        return frozenset(keys[k] for k, v in rows if v == "1" and k in keys)

    def suspend(self, subject: str, *, actor: str, suspended=True,
                surface: str | None = None, request_id: str | None = None,
                in_transaction=None) -> None:
        """Block (or, with ``suspended=False``, reactivate) a subject.
        ``in_transaction(conn)``, when given, runs in the same transaction once
        the marker is written, so work that must commit with the block (ending
        the person's sessions, ``access.service``) commits or fails with it."""
        subject = normalize(subject)
        if not subject or subject == EVERYONE:
            raise ValueError("a person or service is required")
        with self._engine.begin() as conn:
            admins = self._org_admins_locked(conn)
            if suspended and subject in admins and len(admins) <= 1:
                raise LastAdminError("cannot suspend the last org admin")
            if suspended:
                conn.execute(
                    text("DELETE FROM hz_grants WHERE subject=:s"), {"s": subject}
                )
            self._meta_set(conn, "suspended:" + subject, "1" if suspended else "0")
            self._audit(
                conn,
                actor,
                "suspend" if suspended else "reactivate",
                subject,
                ORG,
                None,
                surface,
                request_id,
            )
            self._bump_revision(conn)
            if in_transaction is not None:
                in_transaction(conn)
        self._refresh_if_stale()

    def reconcile_accounts(self, people: list[dict]) -> None:
        """A successful complete OWUI directory read updates account availability.

        Keep pre-granted signup emails; only previously bound, missing accounts
        are unavailable. A failed/partial directory fetch must never call this.
        """
        observed = {normalize(p["email"]) for p in people}
        for person in people:
            self.upsert_identity(
                email=person["email"],
                owui_id=person["id"],
                display=person.get("name"),
                pending=person.get("role") == "pending",
            )
        with self._engine.begin() as conn:
            rows = conn.execute(
                text("SELECT subject FROM hz_identities WHERE owui_id IS NOT NULL")
            ).fetchall()
            for (subject,) in rows:
                if subject not in observed:
                    key = "account_unavailable:" + subject
                    if self._flag(conn, key, True):
                        self._audit(
                            conn,
                            "owui-identity",
                            "account_unavailable",
                            subject,
                            ORG,
                            None,
                        )

    def identities(self) -> list[dict]:
        with self._engine.connect() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    text(
                        "SELECT subject, email, owui_id, display, pending, phone FROM hz_identities "
                        "ORDER BY subject"
                    )
                ).mappings()
            ]

    def runtime_health(self, hub: str) -> dict:
        import json

        with self._engine.connect() as c:
            raw = self._meta_get(c, "workflow_health:" + normalize(hub))
        return json.loads(raw) if raw else {}

    def set_runtime_health(self, hub: str, **values) -> None:
        self.update_runtime_health(hub, lambda health: health.update(values))

    def update_runtime_health(self, hub: str, change) -> dict:
        """Read the hub's runtime health, apply `change(health)` in place and
        write it back, as one serialized transaction. The dispatcher, the
        ownership heartbeat and a bridge waiting for ownership all write this
        record, so a plain read then write lost updates."""
        import json

        key = "workflow_health:" + normalize(hub)
        with self._engine.connect() as c:
            if c.engine.dialect.name == "sqlite":
                c.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                c.execute(text("INSERT INTO hz_meta(k, v) VALUES(:k, '{}') "
                               "ON CONFLICT (k) DO NOTHING"), {"k": key})
                c.execute(text("SELECT v FROM hz_meta WHERE k=:k FOR UPDATE"), {"k": key})
            raw = self._meta_get(c, key)
            health = json.loads(raw) if raw else {}
            change(health)
            self._meta_set(c, key, json.dumps(health))
            c.commit()
        return health

    @per_request(copy=True)
    def paused_workflows(self, hub: str) -> set[str]:
        """Scheduled work the operator paused in `hub` (`md:<task>` for markdown
        tasks, the function name for code workflows). Dispatchers skip these."""
        return set(self.metadata("workflow_paused:" + normalize(hub), []) or [])

    def set_workflow_paused(self, hub: str, name: str, paused: bool, *, actor: str,
                            surface: str | None = None, request_id: str | None = None) -> None:
        """Pause or resume one workflow's schedule, audited in the same transaction."""
        import json

        key = "workflow_paused:" + normalize(hub)
        with self._engine.begin() as c:
            raw = self._meta_get(c, key)
            names = set(json.loads(raw) if raw else [])
            names = (names | {name}) if paused else (names - {name})
            self._meta_set(c, key, json.dumps(sorted(names)))
            self._audit(c, actor, "workflow_pause" if paused else "workflow_resume",
                        None, normalize(hub), name, surface, request_id)

    def audit_run_control(self, hub: str, action: str, target: str, *, actor: str,
                          surface: str | None = None, request_id: str | None = None,
                          subject: str | None = None) -> None:
        """Record a run control (a start or a cancel) in the access audit.
        `target` is what was acted on (the workflow for a start, the run for a
        cancel); `subject` optionally names the run a start created."""
        with self._engine.begin() as c:
            self._audit(c, actor, action, subject, normalize(hub), target, surface, request_id)

    HOLD_KEY = "maintenance:hold"

    def schedule_hold(self) -> dict | None:
        """An active hold on new scheduled runs for every hub on this store
        (set by `hubzoid backup`), or None. A hold expires on its own, so a
        backup that dies cannot stop the schedule for good."""
        import time

        hold = self.metadata(self.HOLD_KEY)
        return hold if hold and float(hold.get("until", 0)) > time.time() else None

    def set_schedule_hold(self, reason: str, seconds: float, *, actor: str) -> None:
        import time

        self.set_metadata(self.HOLD_KEY, {"reason": reason, "by": actor,
                                          "until": time.time() + seconds})

    def clear_schedule_hold(self) -> None:
        self.clear_metadata(self.HOLD_KEY)

    def clear_metadata(self, key: str, *, only_if=_UNSET) -> bool:
        """Delete a metadata value. With ``only_if``, only while it still
        holds that value (compare and delete, in one statement). Returns
        whether a row was deleted."""
        import json

        with self._engine.begin() as c:
            if only_if is _UNSET:
                res = c.execute(text("DELETE FROM hz_meta WHERE k=:k"), {"k": key})
            else:
                res = c.execute(text("DELETE FROM hz_meta WHERE k=:k AND v=:v"),
                                {"k": key, "v": json.dumps(only_if)})
            return bool(res.rowcount)

    def metadata(self, key: str, default=None):
        import json

        with self._engine.connect() as c:
            value = self._meta_get(c, key)
        return json.loads(value) if value else default

    def take_lease(self, key: str, *, seconds: float) -> str | None:
        """Take a named lease shared by every process on this store: one
        holder at a time, taken over once it is ``seconds`` old (a holder
        that died). Returns the handle for `release_lease`, or None while
        another holder has it."""
        import json
        import time
        import uuid

        now = time.time()
        value = json.dumps({"lease": uuid.uuid4().hex, "until": now + seconds})
        with self._engine.begin() as c:
            res = c.execute(text("INSERT INTO hz_meta(k, v) VALUES(:k, :v) ON CONFLICT (k) DO NOTHING"),
                            {"k": key, "v": value})
            if res.rowcount:
                return value
            current = self._meta_get(c, key)
            try:
                until = float(json.loads(current)["until"])
            except (TypeError, ValueError, KeyError):
                until = 0.0
            if until > now:
                return None
            res = c.execute(text("UPDATE hz_meta SET v=:v WHERE k=:k AND v=:old"),
                            {"k": key, "v": value, "old": current})
            return value if res.rowcount else None

    def release_lease(self, key: str, handle: str) -> None:
        with self._engine.begin() as c:
            c.execute(text("DELETE FROM hz_meta WHERE k=:k AND v=:v"), {"k": key, "v": handle})

    def set_metadata(self, key: str, value) -> None:
        import json

        with self._engine.begin() as c:
            self._meta_set(c, key, json.dumps(value))
