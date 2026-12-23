"""Hubzoid accounts: the people who can sign in (``hz_users``).

One row per person in the deployment's shared operational store, so every
bridge of a gateway sees the same accounts. ``id`` keeps the id a person had
in Open WebUI when they were migrated, which keeps ``hz_identities.owui_id``,
workflow ``run_as`` bindings and report shares valid. New people get a random
UUID, the same shape.

Rules held here:
  * Emails are stored normalized (trimmed, lowercase) and are unique.
  * ``role`` is ``admin`` or ``user``; ``status`` is ``active`` or ``pending``.
    Suspension is not a status: it stays in the access store (``hz_meta``).
  * Password hashes never leave this module except through ``password_hash``
    (used to verify a sign-in). Public views never include them.
  * Changing a password, the role or the status to pending ends the person's
    sessions. Deleting a person keeps the account as a tombstone (status
    ``deleted``, its email released) so their conversations and run history
    stay attached to the id; their sessions, external sign-in identities,
    one-time links, share links, MFA, API keys (and personal connection tokens, when
    ``hubzoid.connectors.tokens`` is installed) go.
  * ``auth_epoch`` is the account's credential counter. A password set or
    reset, leaving ``active``, a block, a deletion and "revoke all
    credentials" move it in the same transaction that ends the sessions, so
    personal API keys and MCP grants issued before stop working everywhere.
  * ``updated_at`` moves on every change to the account row (not on sign-in
    activity, ``last_login_at``) and when the person is blocked
    (``end_sessions_in``): it is the account's version. A change that ends
    sessions moves it first, then revokes them, in one transaction. A session
    only starts if it hasn't moved since the credential was read
    (``sessions.create_session``), and a person's own password change only
    applies if it hasn't moved since their current password was read
    (``set_password(expect_updated_at=...)``).
  * External identities migrated from Open WebUI, which recorded the provider
    but not the issuer, carry the placeholder issuer
    ``openwebui-migrated:<provider>`` until that provider next signs the person
    in (``adopt_migrated_identity``).

SQL is SQLAlchemy Core over the tables in ``auth.schema``, portable between
SQLite and PostgreSQL. Database errors propagate: callers deny (fail closed).
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Mapping

import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from . import LOCAL_OWNER_EMAIL, passwords
from .schema import engine_for, identities, links, lock_account, ready, sessions, users

log = logging.getLogger("hubzoid.auth")

ROLES = ("admin", "user")
MIGRATED_ISSUER_PREFIX = "openwebui-migrated:"
STATUSES = ("active", "pending")
DELETED = "deleted"
# How an account came to exist (hz_users.source).
SOURCES = ("local", "admin", "signup", "bootstrap", "migrated", "oidc")
LOCAL_OWNER_NAME = "Local owner"

_EMAIL = re.compile(r"^[^\s@]+@[^\s@]+$")
# What people may register or be invited with (a dotted domain), as the Console checks.
EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_ID = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")


class AccountExists(Exception):
    """Another account already uses this email (or id)."""


class AccountChanged(Exception):
    """The account changed (a reset, a role or status change, a block, a
    deletion) since it was read, or the session making a change has ended, so
    the change was not made."""


class InvalidAccount(ValueError):
    """A value outside the account rules. ``message`` is safe to show."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def normalize_email(email: str | None) -> str:
    return (email or "").strip().lower()


def link_is_foreign(linked_email: str | None, account_email: str | None) -> bool:
    """Whether a linked sign-in carries another email than its account's: it
    may be someone else's (linked before links had to match), or the account
    was renamed since. Without a stored email nothing says so."""
    linked = normalize_email(linked_email)
    return bool(linked) and linked != normalize_email(account_email)


def _public(row) -> dict | None:
    if row is None:
        return None
    m = row._mapping
    return {
        "id": m["id"],
        "email": m["email"],
        "name": m["name"] or "",
        "role": m["role"],
        "status": m["status"],
        "password_enabled": bool(m["password_enabled"]),
        "has_password": bool(m["password_hash"]),
        "source": m["source"],
        "created_at": m["created_at"],
        "updated_at": m["updated_at"],
        "last_login_at": m["last_login_at"],
        "auth_epoch": int(m["auth_epoch"] or 0),
        "deleted_at": m["deleted_at"],
        "managed_by": m["managed_by"],
    }


def is_local_address(email: str | None) -> bool:
    """``admin@localhost`` and other ``localhost`` addresses: the local owner's
    kind, which no password or external provider signs in to."""
    domain = normalize_email(email).rpartition("@")[2]
    return domain == "localhost" or domain.endswith(".localhost")


def sign_in_of(user: Mapping) -> str:
    """How the person signs in, for people reading it: "directory" (a
    company directory manages the account), "google" (an external provider
    only), otherwise "password"."""
    if user.get("managed_by"):
        return "directory"
    return "password" if user.get("password_enabled") else "google"


class UserStore:
    """Accounts in one operational database. Cheap; holds no per-person state."""

    def __init__(self, engine: Engine):
        self.engine = ready(engine)

    # ---- reads ------------------------------------------------------------------

    def get(self, user_id: str | None) -> dict | None:
        if not user_id:
            return None
        with self.engine.connect() as conn:
            row = conn.execute(sa.select(users).where(users.c.id == str(user_id))).first()
        return _public(row)

    def find_by_email(self, email: str | None) -> dict | None:
        email = normalize_email(email)
        if not email:
            return None
        with self.engine.connect() as conn:
            row = conn.execute(sa.select(users).where(users.c.email == email)).first()
        return _public(row)

    def list(self, *, include_deleted: bool = False) -> list[dict]:
        q = sa.select(users).order_by(users.c.email)
        if not include_deleted:
            q = q.where(users.c.status != DELETED)
        with self.engine.connect() as conn:
            rows = conn.execute(q).fetchall()
        return [_public(r) for r in rows]

    def _managed(self, user_id: str) -> str | None:
        with self.engine.connect() as conn:
            row = conn.execute(sa.select(users.c.managed_by).where(users.c.id == str(user_id))).first()
        return row[0] if row else None

    def epoch(self, user_id: str) -> int | None:
        """The account's credential counter, or None when it is gone."""
        with self.engine.connect() as conn:
            row = conn.execute(sa.select(users.c.auth_epoch).where(
                users.c.id == str(user_id))).first()
        return None if row is None else int(row[0] or 0)

    def count(self, *, exclude_local: bool = False) -> int:
        q = sa.select(sa.func.count()).select_from(users).where(users.c.status != DELETED)
        if exclude_local:
            q = q.where(users.c.source != "local")
        with self.engine.connect() as conn:
            return int(conn.execute(q).scalar() or 0)

    def admins(self, *, exclude_local: bool = False) -> list[dict]:
        """Active administrators. ``exclude_local`` leaves out the local owner,
        which cannot sign in once sign-in is on."""
        q = sa.select(users).where(users.c.role == "admin", users.c.status == "active")
        if exclude_local:
            q = q.where(users.c.source != "local")
        with self.engine.connect() as conn:
            rows = conn.execute(q.order_by(users.c.email)).fetchall()
        return [_public(r) for r in rows]

    def credentials(self, email: str | None) -> tuple[dict | None, str | None]:
        """(account, password hash) for a sign-in, in one query whatever the
        outcome, so an unknown email costs the same database work. The hash is
        None without a password or when password sign-in is off."""
        email = normalize_email(email)
        with self.engine.connect() as conn:
            row = conn.execute(sa.select(users).where(users.c.email == email)).first()
        if row is None:
            return None, None
        m = row._mapping
        return _public(row), (m["password_hash"] or None) if m["password_enabled"] else None

    def password_state(self, user_id: str) -> tuple[str | None, float | None]:
        """(stored hash, ``updated_at``) read together, for a person changing
        their own password: the change applies only while the account is still
        at that version (``set_password(expect_updated_at=...)``). The hash is
        None as for ``password_hash``; both are None when the account is gone."""
        with self.engine.connect() as conn:
            row = conn.execute(
                sa.select(users.c.password_hash, users.c.password_enabled, users.c.updated_at)
                .where(users.c.id == str(user_id))
            ).first()
        if row is None:
            return None, None
        return (row[0] or None) if row[1] else None, row[2]

    def password_hash(self, user_id: str) -> str | None:
        """The stored hash, for verifying a sign-in only. None when the person
        has no password or signs in with an external provider only."""
        with self.engine.connect() as conn:
            row = conn.execute(
                sa.select(users.c.password_hash, users.c.password_enabled)
                .where(users.c.id == str(user_id))
            ).first()
        if row is None or not row[1]:
            return None
        return row[0] or None

    # ---- writes -----------------------------------------------------------------

    def create(self, *, email: str, name: str | None = "", role: str = "user",
               status: str = "active", password: str | None = None,
               password_hash: str | None = None, password_enabled: bool = True,
               source: str = "admin", id: str | None = None,  # noqa: A002
               now: float | None = None) -> dict:
        """Create an account. ``password`` is hashed here (Argon2id);
        ``password_hash`` stores an existing hash as is (migration). Raises
        AccountExists or InvalidAccount."""
        email = normalize_email(email)
        if not _EMAIL.match(email) or len(email) > 320:
            raise InvalidAccount("Enter a valid email address.")
        if role not in ROLES:
            raise InvalidAccount("The role must be admin or user.")
        if status not in STATUSES:
            raise InvalidAccount("The status must be active or pending.")
        if source not in SOURCES:
            raise InvalidAccount("Unknown account source.")
        user_id = str(id) if id else str(uuid.uuid4())
        if not _ID.match(user_id):
            raise InvalidAccount("Invalid account id.")
        name = (name or "").strip()
        if len(name) > 200:
            raise InvalidAccount("Use a name of at most 200 characters.")
        if password is not None and password_hash is not None:
            raise ValueError("pass a password or a hash, not both")
        stored = passwords.hash_password(password) if password is not None else password_hash
        if stored and not password_enabled:
            raise ValueError("an account without password sign-in has no password")
        ts = time.time() if now is None else now
        try:
            with self.engine.begin() as conn:
                conn.execute(users.insert().values(
                    id=user_id, email=email, name=name or None, role=role, status=status,
                    password_hash=stored or None, password_enabled=1 if password_enabled else 0,
                    source=source, created_at=ts, updated_at=ts, last_login_at=None,
                ))
        except IntegrityError as exc:
            raise AccountExists("An account with this email already exists.") from exc
        created = self.get(user_id)
        assert created is not None
        return created

    def _update(self, conn, user_id: str, *where, **values) -> int:
        values["updated_at"] = time.time()
        return conn.execute(users.update().where(users.c.id == str(user_id), *where)
                            .values(**values)).rowcount

    def set_password(self, user_id: str, password: str | None = None, *,
                     password_hash: str | None = None,
                     except_token_hash: str | None = None,
                     expect_updated_at: float | None = None) -> None:
        """Set (or, with neither argument, clear) the password. Ends every
        session except ``except_token_hash`` and cancels unused one-time links.

        ``expect_updated_at`` is for a person changing their own password: the
        account's ``updated_at`` read with the password they just confirmed
        (``password_state``). In the same transaction as the write, the account
        must still be at that version and the session ``except_token_hash``
        must still be live; otherwise nothing changes and AccountChanged is
        raised. A reset, role change or block landing meanwhile is never undone."""
        stored = passwords.hash_password(password) if password is not None else password_hash
        now = time.time()
        if stored and self._managed(user_id):
            raise InvalidAccount("This account signs in through the company directory, so it "
                                 "has no Hubzoid password.")
        with self.engine.begin() as conn:
            where = () if expect_updated_at is None else (users.c.updated_at == expect_updated_at,)
            done = self._update(conn, user_id, *where, password_hash=stored or None,
                                **({"password_enabled": 1} if stored else {}))
            if not done:
                if expect_updated_at is not None:
                    raise AccountChanged()
                raise KeyError(user_id)
            if expect_updated_at is not None and except_token_hash:
                live = conn.execute(sa.select(sessions.c.revoked_at).where(
                    sessions.c.token_hash == except_token_hash,
                    sessions.c.user_id == str(user_id))).first()
                if live is None or live[0] is not None:
                    raise AccountChanged()  # rolls the password back
            self._revoke(conn, user_id, now, except_token_hash, credentials=True)
            conn.execute(links.delete().where(links.c.user_id == str(user_id),
                                              links.c.used_at.is_(None)))

    def rehash(self, user_id: str, new_hash: str, old_hash: str) -> float | None:
        """Replace a migrated or outdated hash after a successful sign-in,
        only if it is still the one that was verified. Sessions are kept.
        Returns the account's new ``updated_at``, or None when the hash had
        already changed (then the sign-in must not go ahead on the old one)."""
        now = time.time()
        with self.engine.begin() as conn:
            done = conn.execute(users.update().where(
                users.c.id == str(user_id), users.c.password_hash == old_hash,
            ).values(password_hash=new_hash, updated_at=now)).rowcount
        return now if done else None

    def set_name(self, user_id: str, name: str) -> dict:
        name = (name or "").strip()
        if not name or len(name) > 200:
            raise InvalidAccount("Enter a name of at most 200 characters.")
        with self.engine.begin() as conn:
            if not self._update(conn, user_id, name=name):
                raise KeyError(user_id)
        return self.get(user_id)  # type: ignore[return-value]

    def set_role(self, user_id: str, role: str) -> bool:
        """Returns whether it changed. A change ends the person's sessions."""
        if role not in ROLES:
            raise InvalidAccount("The role must be admin or user.")
        now = time.time()
        with self.engine.begin() as conn:
            row = conn.execute(sa.select(users.c.role).where(users.c.id == str(user_id))).first()
            if row is None:
                raise KeyError(user_id)
            if row[0] == role:
                return False
            self._update(conn, user_id, role=role)
            self._revoke(conn, user_id, now)
        return True

    def set_status(self, user_id: str, status: str) -> bool:
        """Returns whether it changed. Leaving ``active`` ends the sessions."""
        if status not in STATUSES:
            raise InvalidAccount("The status must be active or pending.")
        now = time.time()
        with self.engine.begin() as conn:
            row = conn.execute(sa.select(users.c.status).where(users.c.id == str(user_id))).first()
            if row is None:
                raise KeyError(user_id)
            if row[0] == status:
                return False
            if row[0] == "disabled":
                # Turned off by a company directory: only the directory turns
                # it back on (``directory.store``), never a role or approval.
                return False
            self._update(conn, user_id, status=status)
            if status != "active":
                self._revoke(conn, user_id, now, credentials=True)
        return True

    def set_password_enabled(self, user_id: str, enabled: bool, *, end_sessions: bool = True) -> None:
        """Turn password sign-in on or off. Off also clears the password, ends
        every session, moves the credential counter (API keys and MCP grants
        stop working) and cancels unused one-time links, as a reset does. On
        sets no password: a one-time link does (``links``).

        ``end_sessions=False`` only undoes an "on" that set no password yet
        (``AccountDirectory.set_sign_in`` when its link fails): the person's
        sessions, keys and links stay, since nothing they sign in with changed."""
        if self._managed(user_id):
            raise InvalidAccount("This account signs in through the company directory, so "
                                 "the directory decides how it signs in.")
        with self.engine.begin() as conn:
            values = {"password_enabled": 1 if enabled else 0}
            if not enabled:
                values["password_hash"] = None
            if not self._update(conn, user_id, **values):
                raise KeyError(user_id)
            if not enabled and end_sessions:
                self._revoke(conn, user_id, time.time(), credentials=True)
                conn.execute(links.delete().where(links.c.user_id == str(user_id),
                                                  links.c.used_at.is_(None)))

    def touch_login(self, user_id: str, now: float | None = None) -> None:
        with self.engine.begin() as conn:
            conn.execute(users.update().where(users.c.id == str(user_id))
                         .values(last_login_at=time.time() if now is None else now))

    def delete(self, user_id: str) -> bool:
        """Delete the account, keeping a tombstone: the row stays with status
        ``deleted`` and a released email (``deleted-<id>@deleted.invalid``), so
        the person's conversations and run history keep their owner id and the
        email can be used for a new account. Sign-in data, MFA, API keys and
        one-time links go, their snapshot links are revoked, and the credential
        counter moves, in one transaction."""
        from ..chat.sharing import manifests
        from ..chat.store import shares
        from .schema import api_keys, mfa_factors, mfa_recovery

        user_id = str(user_id)
        now = time.time()
        with self.engine.begin() as conn:
            lock_account(conn, user_id)
            row = conn.execute(sa.select(users.c.status).where(users.c.id == user_id)).first()
            if row is None or row[0] == DELETED:
                return False
            self._revoke(conn, user_id, now, credentials=True)
            conn.execute(sessions.delete().where(sessions.c.user_id == user_id))
            conn.execute(identities.delete().where(identities.c.user_id == user_id))
            conn.execute(links.delete().where(links.c.user_id == user_id))
            conn.execute(mfa_factors.delete().where(mfa_factors.c.user_id == user_id))
            conn.execute(mfa_recovery.delete().where(mfa_recovery.c.user_id == user_id))
            # Their share links stop working; the conversations themselves stay.
            conn.execute(shares.delete().where(shares.c.owner_id == user_id))
            conn.execute(manifests.update().where(manifests.c.owner_id == user_id,
                                                  manifests.c.status == "active")
                         .values(status="revoked", revoked_at=now))
            conn.execute(api_keys.update().where(api_keys.c.user_id == user_id,
                                                 api_keys.c.revoked_at.is_(None))
                         .values(revoked_at=now))
            self._update(conn, user_id, status=DELETED, deleted_at=now,
                         email=f"deleted-{user_id}@deleted.invalid", password_hash=None,
                         password_enabled=0)
        return True

    def purge(self, user_id: str) -> bool:
        """Remove an account created moments ago that never got used (a lost
        sign-up race, an account whose grants could not be written). Unlike
        ``delete`` nothing is kept; refused (False) once it owns a conversation."""
        from ..chat.store import conversations

        user_id = str(user_id)
        with self.engine.begin() as conn:
            lock_account(conn, user_id)
            if conn.execute(sa.select(conversations.c.id).where(
                    conversations.c.owner_id == user_id).limit(1)).first():
                return False
            conn.execute(sessions.delete().where(sessions.c.user_id == user_id))
            conn.execute(identities.delete().where(identities.c.user_id == user_id))
            conn.execute(links.delete().where(links.c.user_id == user_id))
            return bool(conn.execute(users.delete().where(users.c.id == user_id)).rowcount)

    # ---- sessions (revocation lives here so every account change can use it) ----

    @staticmethod
    def _revoke(conn, user_id: str, now: float, except_token_hash: str | None = None,
                *, credentials: bool = False) -> int:
        """End the account's sessions (except ``except_token_hash``). With
        ``credentials``, also move ``auth_epoch`` and drop pending sign-in
        challenges, so API keys and MCP grants issued before stop working."""
        q = sessions.update().where(sessions.c.user_id == str(user_id),
                                    sessions.c.revoked_at.is_(None))
        if except_token_hash:
            q = q.where(sessions.c.token_hash != except_token_hash)
        ended = conn.execute(q.values(revoked_at=now)).rowcount
        if credentials:
            from .schema import challenges

            conn.execute(users.update().where(users.c.id == str(user_id))
                         .values(auth_epoch=users.c.auth_epoch + 1))
            conn.execute(challenges.delete().where(challenges.c.user_id == str(user_id)))
        return ended

    def revoke_credentials(self, user_id: str, *, except_token_hash: str | None = None) -> int:
        """End every session (except ``except_token_hash``) and move the
        credential counter: every API key and MCP grant stops working."""
        with self.engine.begin() as conn:
            if not conn.execute(sa.select(users.c.id).where(users.c.id == str(user_id))).first():
                raise KeyError(user_id)
            return self._revoke(conn, user_id, time.time(), except_token_hash, credentials=True)

    def revoke_sessions(self, user_id: str, *, except_token_hash: str | None = None) -> int:
        with self.engine.begin() as conn:
            return self._revoke(conn, user_id, time.time(), except_token_hash)

    def end_sessions_in(self, conn, email: str) -> int:
        """For a block written in ``conn``'s transaction (``access.service``):
        move the account's ``updated_at``, then end all its sessions, in that
        same transaction. A sign-in racing the block either sees the account
        changed and starts no session (``sessions.create_session``), or started
        one before, which this revokes; lifting the block brings neither back.
        Returns the sessions ended (0 when no account has this email)."""
        now = time.time()
        row = conn.execute(sa.select(users.c.id).where(
            users.c.email == normalize_email(email))).first()
        if row is None:
            return 0
        conn.execute(users.update().where(users.c.id == row[0]).values(updated_at=now))
        return self._revoke(conn, row[0], now, credentials=True)

    # ---- external sign-in identities --------------------------------------------

    def find_identity(self, issuer: str, subject: str) -> dict | None:
        with self.engine.connect() as conn:
            row = conn.execute(sa.select(identities).where(
                identities.c.issuer == issuer, identities.c.subject == subject)).first()
        return dict(row._mapping) if row else None

    def link_identity(self, *, provider: str, issuer: str, subject: str, user_id: str,
                      email: str | None) -> None:
        """Attach an external sign-in (issuer, subject) to an account. Raises
        AccountExists when that sign-in already belongs to someone."""
        try:
            with self.engine.begin() as conn:
                conn.execute(identities.insert().values(
                    provider=provider, issuer=issuer, subject=subject, user_id=str(user_id),
                    email=normalize_email(email) or None, created_at=time.time(),
                    last_login_at=None,
                ))
        except IntegrityError as exc:
            raise AccountExists("This sign-in is already linked to an account.") from exc

    def connect_provider(self, user_id: str, *, provider: str, issuer: str, subject: str,
                         email: str, only_unused: bool = False) -> dict | None:
        """Make this external sign-in the account's way in, in one transaction:
        linked, password off, and every session, key and unused link ended.
        None, changing nothing, when the account is gone, managed by a company
        directory, has another email now or already has an external sign-in,
        or, with ``only_unused``, was signed in to or given a password.
        Raises AccountExists when the sign-in belongs to someone."""
        try:
            with self.engine.begin() as conn:
                lock_account(conn, user_id)
                row = conn.execute(sa.select(users).where(users.c.id == str(user_id))).first()
                m = row._mapping if row else None
                if (m is None or m["status"] == DELETED or m["managed_by"]
                        or m["email"] != normalize_email(email)
                        or (only_unused and (m["last_login_at"] is not None or m["password_hash"]))
                        or conn.execute(sa.select(identities.c.user_id).where(
                            identities.c.user_id == str(user_id))).first()):
                    if m is not None and conn.execute(sa.select(identities.c.user_id).where(
                            identities.c.issuer == issuer, identities.c.subject == subject)).first():
                        raise AccountExists("This sign-in is already linked to an account.")
                    return None
                now = time.time()
                conn.execute(identities.insert().values(
                    provider=provider, issuer=issuer, subject=subject, user_id=str(user_id),
                    email=normalize_email(email), created_at=now, last_login_at=now))
                self._end_password(conn, user_id, now)
        except IntegrityError as exc:
            raise AccountExists("This sign-in is already linked to an account.") from exc
        return self.get(user_id)

    def _end_password(self, conn, user_id: str, now: float) -> None:
        """Password off, and every session, key and unused link ended."""
        self._update(conn, user_id, password_hash=None, password_enabled=0)
        self._revoke(conn, user_id, now, credentials=True)
        conn.execute(links.delete().where(links.c.user_id == str(user_id),
                                          links.c.used_at.is_(None)))

    def end_password_sign_in(self, user_id: str) -> dict | None:
        """The same for an account that already has its external sign-in. Does
        nothing once its password is off, so later sign-ins end no session."""
        with self.engine.begin() as conn:
            lock_account(conn, user_id)
            row = conn.execute(sa.select(users.c.password_hash, users.c.password_enabled)
                               .where(users.c.id == str(user_id))).first()
            if row is not None and (row[0] or row[1]):
                self._end_password(conn, user_id, time.time())
        return self.get(user_id)

    def google_administrators(self) -> list[str]:
        """The emails of active administrators who have signed in with their
        own Google (a link under another email is someone else's way in)."""
        with self.engine.connect() as conn:
            return list(conn.execute(sa.select(users.c.email).where(
                users.c.role == "admin", users.c.status == "active",
                identities.c.user_id == users.c.id, identities.c.provider == "google",
                sa.func.lower(identities.c.email) == sa.func.lower(users.c.email),
                identities.c.last_login_at.is_not(None)).distinct()).scalars())

    def touch_identity(self, issuer: str, subject: str, email: str | None) -> None:
        with self.engine.begin() as conn:
            conn.execute(identities.update().where(
                identities.c.issuer == issuer, identities.c.subject == subject,
            ).values(last_login_at=time.time(), email=normalize_email(email) or None))

    def find_migrated_identity(self, provider: str, subject: str) -> dict | None:
        """An identity migrated from Open WebUI for this provider and subject,
        still under its placeholder issuer."""
        return self.find_identity(MIGRATED_ISSUER_PREFIX + provider, subject)

    def adopt_migrated_identity(self, provider: str, issuer: str, subject: str) -> dict | None:
        """Give a migrated identity its real issuer, now that the provider has
        signed this subject in. Idempotent and safe when two sign-ins race.
        Returns the identity under the real issuer, or None."""
        placeholder = MIGRATED_ISSUER_PREFIX + provider
        with self.engine.begin() as conn:
            row = conn.execute(sa.select(identities.c.user_id).where(
                identities.c.issuer == placeholder, identities.c.subject == subject,
            ).with_for_update()).first()
            if row is not None:
                taken = conn.execute(sa.select(identities.c.user_id).where(
                    identities.c.issuer == issuer, identities.c.subject == subject)).first()
                if taken is None:
                    conn.execute(identities.update().where(
                        identities.c.issuer == placeholder, identities.c.subject == subject,
                    ).values(issuer=issuer, provider=provider))
                else:
                    conn.execute(identities.delete().where(
                        identities.c.issuer == placeholder, identities.c.subject == subject))
        return self.find_identity(issuer, subject)

    def unlink_identity(self, issuer: str, subject: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(identities.delete().where(
                identities.c.issuer == issuer, identities.c.subject == subject))

    def unlink_provider(self, user_id: str, provider: str, *,
                        keep_token_hash: str | None = None, allow_last: bool = False,
                        password_usable: bool = True, usable=None) -> dict:
        """Take a provider's sign-in off an account, in one transaction, and
        end the sessions that signed in with it (except ``keep_token_hash``,
        the session making the change, which has just confirmed it's the
        account's owner). Returns ``{"sessions_ended", "credentials_ended"}``. Raises KeyError
        when the account has no sign-in from this provider, and
        InvalidAccount when it is the account's only way in (no password
        sign-in and no other provider), unless ``allow_last`` (an administrator
        who was told). Only ways that work now count: ``password_usable`` is
        False while password sign-in is off here, and ``usable(provider)`` says
        whether another linked provider can still sign in.

        A sign-in linked under another email (``link_is_foreign``) may have
        belonged to someone else, who was this account whenever they used it,
        so every API key and MCP grant made meanwhile stops too
        (``auth_epoch``, as Sign out everywhere: work queued under the old
        counter stops as well): nothing tells theirs from the owner's. A
        renamed account's own link looks the same and is treated the same."""
        with self.engine.begin() as conn:
            lock_account(conn, user_id)
            row = conn.execute(sa.select(users.c.password_hash, users.c.password_enabled, users.c.email)
                               .where(users.c.id == str(user_id))).first()
            if row is None:
                raise KeyError(user_id)
            links_ = conn.execute(sa.select(identities.c.provider, identities.c.email).where(
                identities.c.user_id == str(user_id))).all()
            mine = [p for p, _e in links_]
            if provider not in mine:
                raise KeyError(provider)
            others = [p for p in mine if p != provider and (usable is None or usable(p))]
            foreign = any(p == provider and link_is_foreign(e, row[2]) for p, e in links_)
            if not others and not (row[0] and row[1] and password_usable) and not allow_last:
                raise InvalidAccount("This is your only way to sign in. Set a password "
                                     "first, or ask an administrator.")
            conn.execute(identities.delete().where(identities.c.user_id == str(user_id),
                                                   identities.c.provider == provider))
            q = sessions.update().where(sessions.c.user_id == str(user_id),
                                        sessions.c.method == provider,
                                        sessions.c.revoked_at.is_(None))
            if keep_token_hash:
                q = q.where(sessions.c.token_hash != keep_token_hash)
            ended = conn.execute(q.values(revoked_at=time.time())).rowcount
            if foreign:
                conn.execute(users.update().where(users.c.id == str(user_id))
                             .values(auth_epoch=users.c.auth_epoch + 1))
            return {"sessions_ended": ended, "credentials_ended": foreign}

    def mismatched_links(self) -> list[dict]:
        """Sign-ins linked to a live account under another email (made before
        links had to match, or the provider's email changed since):
        ``{"user_id", "email", "provider", "linked_email"}``, by account email."""
        with self.engine.connect() as conn:
            rows = conn.execute(sa.select(users.c.id, users.c.email, identities.c.provider,
                                          identities.c.email)
                                .where(identities.c.user_id == users.c.id,
                                       users.c.status != DELETED)).fetchall()
        out = [{"user_id": r[0], "email": r[1], "provider": r[2], "linked_email": r[3]}
               for r in rows if link_is_foreign(r[3], r[1])]
        return sorted(out, key=lambda m: (m["email"], m["provider"]))

    def identities_for(self, user_id: str) -> list[dict]:
        with self.engine.connect() as conn:
            rows = conn.execute(sa.select(identities).where(
                identities.c.user_id == str(user_id))).fetchall()
        return [dict(r._mapping) for r in rows]


# ---- per-deployment access ------------------------------------------------------

_stores: dict[int, UserStore] = {}
_stores_lock = threading.Lock()


def store(hub_dir: Path) -> UserStore:
    """The account store for this deployment's operational database (cached)."""
    engine = engine_for(Path(hub_dir))
    key = id(engine)
    found = _stores.get(key)
    if found is None:
        with _stores_lock:
            found = _stores.get(key)
            if found is None:
                found = UserStore(engine)
                _stores[key] = found
    return found


def create(hub_dir: Path, **fields) -> dict:
    return store(hub_dir).create(**fields)


def get(hub_dir: Path, user_id: str | None) -> dict | None:
    return store(hub_dir).get(user_id)


def find_by_email(hub_dir: Path, email: str | None) -> dict | None:
    return store(hub_dir).find_by_email(email)


def list_users(hub_dir: Path) -> list[dict]:
    return store(hub_dir).list()


def set_password(hub_dir: Path, user_id: str, password: str | None = None, **kw) -> None:
    store(hub_dir).set_password(user_id, password, **kw)


def set_name(hub_dir: Path, user_id: str, name: str) -> dict:
    return store(hub_dir).set_name(user_id, name)


def set_role(hub_dir: Path, user_id: str, role: str) -> bool:
    return store(hub_dir).set_role(user_id, role)


def set_status(hub_dir: Path, user_id: str, status: str) -> bool:
    return store(hub_dir).set_status(user_id, status)


def delete(hub_dir: Path, user_id: str) -> bool:
    """Delete an account (``UserStore.delete``: a tombstone that keeps their
    conversations) and its personal connection tokens when the connections
    part is installed."""
    st = store(hub_dir)
    email = (st.get(user_id) or {}).get("email")
    done = st.delete(user_id)
    if done:
        _drop_connector_tokens(Path(hub_dir), str(user_id))
        if email:
            _forget_sign_in(Path(hub_dir), email)
    return done


def _forget_sign_in(hub_dir: Path, email: str) -> None:
    """Drop what People showed for a deleted account (``sign_in:<email>``), so
    a new account with the email isn't shown as Google only. (Enforcement is
    per account id and never carries over.)"""
    try:
        from ..access import store_for
        from ..access.service import SIGN_IN_PREFIX
        from ..access.store import normalize

        store_for(hub_dir).clear_metadata(SIGN_IN_PREFIX + normalize(email))
    except Exception:  # noqa: BLE001 - display only
        log.warning("account delete: how the account signed in could not be cleared")


def revoke_credentials(hub_dir: Path, user_id: str, *, except_token: str | None = None) -> int:
    from .sessions import digest

    return store(hub_dir).revoke_credentials(
        user_id, except_token_hash=digest(except_token) if except_token else None)


def epoch(hub_dir: Path, user_id: str) -> int | None:
    return store(hub_dir).epoch(user_id)


def _drop_connector_tokens(hub_dir: Path, user_id: str) -> None:
    """``hubzoid.connectors.tokens.drop_user(hub_dir, user_id)``, when present.
    The account is already gone; a failure here is logged, never raised."""
    try:
        from ..connectors import tokens
    except ImportError as exc:
        if getattr(exc, "name", None) not in ("hubzoid.connectors.tokens", "hubzoid.connectors"):
            log.warning("auth: personal connection tokens of a deleted account were not removed "
                        "(the connections module did not load)")
        return
    drop = getattr(tokens, "drop_user", None)
    if not callable(drop):
        return
    try:
        drop(hub_dir, user_id)
    except Exception:  # noqa: BLE001
        log.warning("auth: personal connection tokens of a deleted account could not be removed",
                    exc_info=True)


def touch_login(hub_dir: Path, user_id: str) -> None:
    store(hub_dir).touch_login(user_id)


def admins(hub_dir: Path) -> list[dict]:
    """Active administrators who can sign in. With sign-in on, the local owner
    (which has no way to sign in) is not counted."""
    from .. import appmode

    return store(hub_dir).admins(exclude_local=appmode.auth_enabled(hub_dir))


def sync_identity(hub_dir: Path, user: Mapping) -> None:
    """Record the account on its access identity (``hz_identities``), the way
    Open WebUI accounts were recorded at sign-in: the People list shows it, and
    a pending account is unavailable until approved.

    An identity bound to a different account id is the email-reuse case: the
    access store removes that earlier account's grants and blocks the identity
    until an administrator reviews it (``upsert_identity``)."""
    from ..access import store_for

    store_for(Path(hub_dir)).upsert_identity(
        email=user["email"], owui_id=user["id"], display=user.get("name") or None,
        pending=user.get("status") == "pending",
    )


def on_sign_in(hub_dir: Path, user: Mapping) -> None:
    """What every verified sign-in records, as 1.0.x did at each verified Open
    WebUI session: the access identity (``sync_identity``), and for the
    deployment's configured owner, signing in as an administrator, the owner's
    grants on every hub, once (``provision_owner``). An arbitrary administrator
    never provisions itself."""
    from ..access.identity import normalize
    from ..access.session import configured_owner

    sync_identity(hub_dir, user)
    if user.get("role") == "admin" and normalize(user["email"]) == configured_owner(Path(hub_dir)):
        provision_owner(hub_dir, normalize(user["email"]))


def _identity_account_id(hub_dir: Path, email: str) -> str | None:
    """The account id recorded on the access identity for ``email``, if any."""
    from ..access import store_for

    return (store_for(Path(hub_dir)).identity(email) or {}).get("owui_id") or None


def _reusable_id(st: UserStore, hub_dir: Path, email: str) -> str | None:
    """The identity's recorded account id when no other account holds it."""
    recorded = _identity_account_id(hub_dir, email)
    if recorded and _ID.match(str(recorded)) and st.get(recorded) is None:
        return str(recorded)
    return None


def ensure_local_owner(hub_dir: Path) -> dict:
    """The local owner account (``admin@localhost``), created on first use.

    An existing account with that email (for example one migrated from Open
    WebUI) is the local owner, never a second one, so its id is stable across
    restarts. A new one takes the id already recorded for that email in
    ``hz_identities`` (an install that ran Open WebUI keeps its bindings), else
    a fresh one. In local mode it is always an active administrator."""
    from .. import appmode

    hub_dir = Path(hub_dir)
    st = store(hub_dir)
    user = st.find_by_email(LOCAL_OWNER_EMAIL)
    created = False
    if user is None:
        try:
            user = st.create(email=LOCAL_OWNER_EMAIL, name=LOCAL_OWNER_NAME, role="admin",
                             status="active", password_enabled=True, source="local",
                             id=_reusable_id(st, hub_dir, LOCAL_OWNER_EMAIL))
            created = True
        except AccountExists:
            user = st.find_by_email(LOCAL_OWNER_EMAIL)
            if user is None:  # the id was taken concurrently: take a fresh one
                user = st.create(email=LOCAL_OWNER_EMAIL, name=LOCAL_OWNER_NAME, role="admin",
                                 status="active", source="local")
                created = True
    if not appmode.auth_enabled(hub_dir) and (user["role"] != "admin" or user["status"] != "active"):
        st.set_role(user["id"], "admin")
        st.set_status(user["id"], "active")
        user = st.get(user["id"]) or user
    recorded = _identity_account_id(hub_dir, LOCAL_OWNER_EMAIL)
    if created or recorded != user["id"]:
        if recorded and recorded != user["id"]:
            # Binding would count as a replaced account and block the owner.
            log.warning("auth: the local owner's access identity is bound to another account id; "
                        "left as it is")
        else:
            sync_identity(hub_dir, user)
    return user


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def convert_local_owner(hub_dir: Path, *, email: str, password: str, name: str | None = None) -> dict:
    """Turn the laptop's local owner into a sign-in account, keeping its id:
    its conversations, run history and settings stay attached. The local
    owner's grants are given to the new email, and its access identity is
    bound to the same account id. Refused when another active administrator
    can already sign in (one bootstrap only), or the email is taken."""
    from ..access import store_for

    hub_dir = Path(hub_dir)
    email = normalize_email(email)
    if not EMAIL_PATTERN.match(email) or is_local_address(email):
        raise InvalidAccount("Enter a real email address for the owner.")
    passwords.check(password)
    st = store(hub_dir)
    if st.admins(exclude_local=True):
        raise InvalidAccount("An administrator who can sign in already exists. Ask them to add you.")
    if st.find_by_email(email) is not None:
        raise AccountExists("An account with this email already exists.")
    owner = ensure_local_owner(hub_dir)
    gs = store_for(hub_dir)
    held = [(h, p) for (subj, h, p) in gs.list_grants() if subj == LOCAL_OWNER_EMAIL]
    with st.engine.begin() as conn:
        done = st._update(conn, owner["id"], email=email,  # noqa: SLF001
                          name=(name or "").strip() or email.split("@", 1)[0],
                          password_hash=passwords.hash_password(password), password_enabled=1,
                          source="bootstrap", role="admin", status="active")
        if not done:
            raise KeyError(owner["id"])
        # Keys and MCP grants anyone made as the local owner, with no sign-in,
        # do not carry over to the account a person now signs in to.
        st._revoke(conn, owner["id"], time.time(), credentials=True)  # noqa: SLF001
    gs.upsert_identity(email=email, owui_id=owner["id"], display=name or None)
    for hub, permission in held:
        gs.grant(email, hub, permission, actor="cli:bootstrap")
    provision_owner(hub_dir, email)
    from .sessions import reset_cache

    reset_cache()
    converted = st.get(owner["id"])
    assert converted is not None
    return converted


def bootstrap_admin_from_env(hub_dir: Path, env: Mapping[str, str] | None = None) -> dict | None:
    """Create the first administrator from ``HUBZOID_ADMIN_EMAIL`` and
    ``HUBZOID_ADMIN_PASSWORD`` when sign-in is on and no account exists yet
    (the local owner does not count). The new administrator gets the owner's
    grants on every hub of the deployment, once, like the configured owner at
    first sign-in. Returns the account, or None when nothing was created.

    Safe to call from every bridge at start: only one of them creates it."""
    from .. import appmode

    env = os.environ if env is None else env
    hub_dir = Path(hub_dir)
    email = normalize_email(env.get("HUBZOID_ADMIN_EMAIL"))
    password = env.get("HUBZOID_ADMIN_PASSWORD") or ""
    if not email or not password or not appmode.auth_enabled(hub_dir, env):
        return None
    st = store(hub_dir)
    if st.count(exclude_local=True):
        if st.find_by_email(email) is None:
            # Only the first administrator comes from settings: a later change
            # (or a deleted owner) never mints one at start. Say so, though.
            log.warning("auth: HUBZOID_ADMIN_EMAIL has no account, and other accounts exist, so it "
                        "was not created. Create it once with `hubzoid admin create %s --owner --password`, or "
                        "sign in as an existing administrator.", email)
        return None
    return create_configured_owner(hub_dir, env)


def create_configured_owner(hub_dir: Path, env: Mapping[str, str] | None = None) -> dict | None:
    """Create the administrator named by ``HUBZOID_ADMIN_EMAIL`` and
    ``HUBZOID_ADMIN_PASSWORD`` when no account has that email, with the owner's
    grants. For explicit operator steps (the first start, ``hubzoid migrate
    openwebui --apply``); returns None when nothing was created."""
    env = os.environ if env is None else env
    hub_dir = Path(hub_dir)
    email = normalize_email(env.get("HUBZOID_ADMIN_EMAIL"))
    password = env.get("HUBZOID_ADMIN_PASSWORD") or ""
    if not email or not password:
        return None
    st = store(hub_dir)
    if st.find_by_email(email) is not None:
        return None
    from ..access import store_for
    from ..access.service import DELETED_PREFIX

    if store_for(hub_dir).metadata(DELETED_PREFIX + email):
        log.warning("auth: HUBZOID_ADMIN_EMAIL names an account that was deleted; not creating it again")
        return None
    try:
        passwords.check(password)
    except passwords.PasswordRejected:
        log.error("auth: the first administrator was not created: HUBZOID_ADMIN_PASSWORD must "
                  "be %d to %d characters", passwords.MIN_LENGTH, passwords.MAX_LENGTH)
        return None
    if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
        log.error("auth: the first administrator was not created: HUBZOID_ADMIN_EMAIL is not "
                  "an email address")
        return None
    name = (env.get("HUBZOID_ADMIN_NAME") or "").strip() or email.split("@", 1)[0]
    try:
        user = st.create(email=email, name=name, role="admin", status="active",
                         password=password, source="bootstrap",
                         id=_reusable_id(st, hub_dir, email))
    except AccountExists:
        return None  # another bridge created it first, or the email is taken
    sync_identity(hub_dir, user)
    provision_owner(hub_dir, email)
    log.info("auth: created the first administrator %s", email)
    return user


def provision_owner(hub_dir: Path, email: str) -> list[str]:
    """Give ``email`` the configured owner's grants on every hub of the
    deployment (once per hub; ``GrantStore.provision_owner``). Returns the hubs
    provisioned now."""
    from .. import deployment
    from ..access import store_for

    done: list[str] = []
    try:
        hubs = deployment.hubs(Path(hub_dir))
    except Exception:  # noqa: BLE001 — provisioning also runs at the owner's sign-in
        log.warning("auth: deployment hubs unreadable; owner grants not provisioned yet")
        return done
    for h in hubs:
        path = Path(h["path"])
        gs = store_for(path)
        # Cheap read first: provisioning takes the store's write lock, and it
        # runs at every verified request of the owner, as in 1.0.x.
        with gs.engine.connect() as conn:
            if gs._meta_get(conn, "initial_owner:" + str(h["key"]).strip().lower()):  # noqa: SLF001
                continue
        if gs.provision_owner(email, h["key"]):
            done.append(h["key"])
    return done


def mcp_account(hub_dir: Path, *, email: str | None = None,
                account_id: str | None = None) -> dict | None:
    """The account behind an MCP OAuth grant: ``{"account_id", "email"}`` for
    an existing, active, unblocked account whose access identity is bound to
    it, else None."""
    from ..access import store_for

    try:
        st = store(hub_dir)
        user = st.get(account_id) if account_id else st.find_by_email(email)
        if user is None or user["status"] != "active":
            return None
        gs = store_for(Path(hub_dir))
        known = gs.identity(user["email"])
        if known and known.get("owui_id") and known["owui_id"] != user["id"]:
            return None
        if gs.is_suspended(user["email"]):
            return None
        return {"account_id": user["id"], "email": user["email"],
                "auth_epoch": int(user.get("auth_epoch") or 0)}
    except Exception:  # noqa: BLE001 — fail closed
        log.warning("auth: MCP account lookup failed")
        return None
