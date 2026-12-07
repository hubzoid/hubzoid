# Hubzoid workflows. Apache-2.0 licensed like the rest of the repository.
"""Who a scheduled run acts as: an ordinary Hubzoid account, never a service type.

Precedence, first match wins:

  1. `run_as` on the declaration (`@workflow(run_as=...)`, or `run_as:` in a
     `schedule/*.md` frontmatter);
  2. HUBZOID_WORKFLOW_USER from the hub (a hub secret over `<hub>/.env`);
  3. HUBZOID_WORKFLOW_USER from the deployment (the deployment secret, or the
     gateway's environment, which the gateway also records in the deployment
     manifest for CLI commands);
  4. the setup default: the configured initial owner, recorded once when
     Hubzoid provisions that owner (`GrantStore.provision_owner`). Local
     quickstart (authentication off, no deployment) is `admin@localhost`.

The email must resolve to a usable account: a bound identity row (an Open WebUI
account id), not pending, not blocked or replaced, and holding `use_hub`. Anything else raises `IdentityError` with the fix. There is
no fallback to another person, ever.

`run_as` selects an identity; it grants nothing. It is read only from files and
operator configuration, never from an API, a tool or a model argument.

Runs recorded before workflows ran as people may still carry their old service
identity (`workflow:<name>`, `workflow:md:<task>`, source `legacy-service`).
Features that need a person (publishing, email, personal connections) refuse it.

A run resolves its identity once, as a checkpointed step, and re-checks the
account before every protected operation (`recheck`), so a configuration change
never switches the person mid-run and a blocked account stops at the next call.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
from dataclasses import asdict, dataclass
from pathlib import Path

log = logging.getLogger("hubzoid.workflows")

WORKFLOW_USER_ENV = "HUBZOID_WORKFLOW_USER"
LEGACY_SOURCE = "legacy-service"
_EMAIL = re.compile(r"^[^\s@]+@[^\s@]+$")


class IdentityError(RuntimeError):
    """The run has no usable account. The message says what to change.

    ``unavailable``: the account could not be checked (a secret or the access
    data could not be read), as opposed to an account that is wrong. A listing
    shows that as "Status not available"; a run still stops."""

    def __init__(self, message: str, *, unavailable: bool = False):
        super().__init__(message)
        self.unavailable = unavailable


@dataclass(frozen=True)
class RunIdentity:
    """The account a run acts as, captured when the run starts.

    `subject` is the normalized email (or, for a run recorded before workflows
    ran as people, the old service subject). `account_id` is the Open WebUI
    account id at resolution time, so a later account replacement is caught.
    `source` says which rule chose it."""

    subject: str
    account_id: str | None
    source: str
    email: str | None = None
    legacy_permissions: tuple[str, ...] = ()

    @property
    def is_person(self) -> bool:
        return self.source != LEGACY_SOURCE

    def to_dict(self) -> dict:
        d = asdict(self)
        d["legacy_permissions"] = list(self.legacy_permissions)
        return d

    @staticmethod
    def from_dict(data: dict) -> "RunIdentity":
        return RunIdentity(
            subject=data["subject"], account_id=data.get("account_id"),
            source=data.get("source", "run_as"), email=data.get("email"),
            legacy_permissions=tuple(data.get("legacy_permissions") or ()),
        )


def validate_run_as(value) -> str:
    """Syntax check at declaration time (the account is checked per run)."""
    if not isinstance(value, str) or not _EMAIL.match(value.strip()):
        raise ValueError(f"run_as must be an account email, got {value!r}")
    return value.strip().lower()


def _truthy(v: str | None) -> bool:
    return (v or "").strip().lower() in ("1", "true", "yes", "on")


def local_quickstart(hub_dir: Path) -> bool:
    """Authentication off and no deployment: the single-account local mode."""
    from .. import appmode, deployment

    try:
        registered = bool(deployment.read(Path(hub_dir)))
    except Exception:  # noqa: BLE001 — an unreadable manifest is not local mode
        registered = True
    return not appmode.auth_enabled(Path(hub_dir)) and not registered


def configured(hub_dir: Path, *, hub: str | None = None,
               run_as: str | None = None) -> tuple[str | None, str]:
    """(email, source) chosen by configuration, before any account check."""
    from ..access import normalize, store_for
    from ..access.session import LOCAL_OWNER

    if run_as:
        return normalize(run_as), "run_as"
    hub_dir = Path(hub_dir)
    # One resolution for every caller (the bridge that executes, `schedule
    # list`, the Console): the hub's files and secrets with the same precedence
    # as settings.load, whether or not this process loaded them. A named secret
    # that cannot be read is an error, never a silent fall back to the file.
    from .. import config_secrets as cs

    try:
        value, layer = cs.resolve_key(hub_dir, WORKFLOW_USER_ENV)
    except cs.SecretFetchError as exc:
        raise IdentityError(
            f"{WORKFLOW_USER_ENV} could not be read: {exc}. Fix access to that secret; "
            "Hubzoid does not guess which account to run as.", unavailable=True) from exc
    if value:
        return normalize(value), {cs.L_HUB_SECRET: "hub-secret",
                                  cs.L_DEPLOYMENT_SECRET: "deployment-secret"}.get(layer, "hub")
    env_value = (os.environ.get(WORKFLOW_USER_ENV) or "").strip()
    if env_value:
        return normalize(env_value), "deployment"
    try:
        from .. import deployment

        recorded = (deployment.read(hub_dir).get("workflow_user") or "").strip()
    except Exception:  # noqa: BLE001 — no readable manifest: nothing recorded
        recorded = ""
    if recorded:
        return normalize(recorded), "deployment"
    gs = store_for(hub_dir)
    default = gs.workflow_default(hub or hub_dir.name)
    if default:
        default = normalize(default)
        if default == LOCAL_OWNER and local_quickstart(hub_dir):
            # Another hub sharing this store recorded the local owner first:
            # this hub is the local owner's too, before its bridge starts.
            from ..access.store import USE_HUB

            if not gs.can(LOCAL_OWNER, hub or hub_dir.name, USE_HUB):
                _provision_local_owner(hub_dir)
        return default, "setup"
    if local_quickstart(hub_dir):
        # Sign-in off: the local owner owns the hub from the first start. A run
        # started before any bridge did (`hubzoid schedule run` on a new hub)
        # gives it that access first, as the bridge's start would; every tool
        # call is checked against it.
        _provision_local_owner(hub_dir)
        return LOCAL_OWNER, "local"
    return None, "none"


_local_owner_lock = threading.Lock()


def _provision_local_owner(hub_dir: Path) -> None:
    from ..access.session import LOCAL_OWNER
    from ..auth.users import ensure_local_owner, provision_owner

    # One at a time: two runs starting together on a new hub would otherwise
    # race, and the one whose write met the other's lock would check access
    # before the first had given it.
    with _local_owner_lock:
        try:
            ensure_local_owner(hub_dir)  # the account its answers are delivered to
            provision_owner(hub_dir, LOCAL_OWNER)
        except Exception:  # noqa: BLE001 — access checks still fail closed
            log.warning("workflows: the local owner could not be provisioned yet", exc_info=True)


def _missing_default_message(hub_dir: Path, hub: str, what: str) -> str:
    from ..access.session import configured_owner

    owner = configured_owner(hub_dir)
    setup = (f"sign in once as the configured owner ({owner}) so setup records it"
             if owner else "set HUBZOID_GATEWAY_ADMIN_EMAIL to the owner account and sign in once")
    return (f"{what} in hub {hub!r} has no account to run as. Add run_as to its "
            f"declaration, set {WORKFLOW_USER_ENV}=<account email> in the hub or "
            f"deployment configuration, or {setup}.")


def check(hub_dir: Path, hub: str, email: str, source: str, *,
          account_id: str | None = None, what: str = "This workflow") -> RunIdentity:
    """The usable account for `email`, or IdentityError naming the fix."""
    from ..access import normalize, store_for
    from ..access.session import LOCAL_OWNER
    from ..access.store import USE_HUB

    email = normalize(email)
    if not _EMAIL.match(email):
        raise IdentityError(f"{what} is configured to run as {email!r}, which is not an account email.")
    gs = store_for(hub_dir)
    where = describe_source(source)
    ident = gs.identity(email) or {}
    with gs._engine.connect() as conn:  # noqa: SLF001 — read-only marker lookup
        suspended = gs._meta_get(conn, "suspended:" + email) == "1"
        unavailable = gs._meta_get(conn, "account_unavailable:" + email) == "1"
    if suspended:
        raise IdentityError(
            f"{what} runs as {email} ({where}), and that account is blocked or was "
            "replaced. Reactivate it in Settings, or change the configured account. "
            "Hubzoid never falls back to another person.")
    from ..access.service import directory_disabled

    if directory_disabled(gs.engine, email):
        # Checked here, so a run stops before its first model turn, not only
        # when a tool call is refused.
        raise IdentityError(
            f"{what} runs as {email} ({where}), and the company directory turned that "
            "account off. Turn it back on in the directory, or change the configured "
            "account. Hubzoid never falls back to another person.")
    local = email == LOCAL_OWNER and local_quickstart(hub_dir)
    if not ident.get("owui_id"):
        if local:
            return RunIdentity(email, None, source, email)
        raise IdentityError(
            f"{what} runs as {email} ({where}), but no signed-in account exists for "
            "that email in this deployment. Create the account (or have that person "
            "sign in once), or change the configured account.")
    if ident.get("pending") or unavailable:
        raise IdentityError(
            f"{what} runs as {email} ({where}), but that account is awaiting approval "
            "or was removed from the chat app. Approve or restore it, then refresh "
            "accounts in Settings.")
    if account_id and ident["owui_id"] != account_id:
        raise IdentityError(
            f"The account behind {email} changed while this run was in progress. The "
            "run stops rather than continue as a different account.")
    try:
        allowed = gs.can(email, hub, USE_HUB)
    except Exception as exc:  # noqa: BLE001 — fail closed
        raise IdentityError(f"Access data is unavailable, so {what.lower()} did not run.",
                            unavailable=True) from exc
    if not allowed:
        raise IdentityError(
            f"{what} runs as {email} ({where}), but that account has no access to "
            f"hub {hub!r}. Grant 'Use this agent' in Settings, or change the "
            "configured account.")
    return RunIdentity(email, ident["owui_id"], source, ident.get("email") or email)


def resolve(hub_dir: Path, *, hub: str | None = None, run_as: str | None = None,
            legacy_subject: str | None = None, what: str = "This workflow",
            quiet: bool = False) -> RunIdentity:
    """Resolve the account a new run acts as (see module docstring). `quiet`
    skips the operator warnings, for listings that resolve on every refresh."""
    hub_dir = Path(hub_dir)
    hub = (hub or hub_dir.name).lower()
    email, source = configured(hub_dir, hub=hub, run_as=run_as)
    if not email:
        raise IdentityError(_missing_default_message(hub_dir, hub, what))
    ident = check(hub_dir, hub, email, source, what=what)
    if legacy_subject and not quiet:
        missing = legacy_permissions_not_held(hub_dir, hub, legacy_subject, ident.subject)
        if missing:
            log.warning(
                "%s held %s before workflows ran as people; it now runs as %s, who does "
                "not. Grant those to %s in Settings (or set run_as to an account that "
                "holds them). Legacy grants are not carried over.",
                legacy_subject, ", ".join(missing), ident.subject, ident.subject)
            ident = RunIdentity(ident.subject, ident.account_id, ident.source, ident.email,
                                tuple(missing))
    return ident


def check_person_run(hub_dir: Path, hub: str, email: str, workflow: str, *,
                     source: str = "caller", what: str = "This workflow",
                     account_id: str | None = None) -> RunIdentity:
    """The account a Run for me or personal schedule run acts as: the person
    themselves, active, able to use the hub and still holding the report's
    grant, and the same account that asked (`account_id`), not a later one
    with that email. Raises IdentityError naming the cause."""
    from ..access import store_for
    from .runtime import tool_permission

    ident = check(hub_dir, hub, email, source, account_id=account_id, what=what)
    try:
        from .access import authorize

        allowed = authorize(hub_dir, ident.subject, workflow, "run").allowed
    except Exception as exc:  # noqa: BLE001 — fail closed
        raise IdentityError(f"Access data is unavailable, so {what.lower()} did not run.",
                            unavailable=True) from exc
    if not allowed:
        raise IdentityError(f"{ident.subject} no longer has access to this report.")
    return ident


def recheck(hub_dir: Path, hub: str, ident: RunIdentity, *, what: str = "This workflow") -> None:
    """Before a protected operation: is the run's account still usable?"""
    if not ident.is_person:
        return
    check(hub_dir, hub, ident.subject, ident.source, account_id=ident.account_id, what=what)


def require_person(ident: RunIdentity, feature: str) -> None:
    if not ident.is_person:
        raise IdentityError(
            f"{feature} needs the run to act as a person. Set run_as on the declaration "
            f"or {WORKFLOW_USER_ENV} in the hub or deployment configuration.")


def legacy_permissions_not_held(hub_dir: Path, hub: str, legacy_subject: str,
                                subject: str) -> list[str]:
    """Permissions the old `workflow:*` subject holds in `hub` that `subject`
    does not. Reported, never granted."""
    from ..access import store_for
    from ..access.store import USE_HUB

    try:
        gs = store_for(hub_dir)
        before = gs.permissions_for(legacy_subject, hub) - {USE_HUB, "*"}
        return sorted(before - gs.permissions_for(subject, hub))
    except Exception:  # noqa: BLE001 — a report, never a gate
        log.exception("workflows: could not compare legacy grants for %s", legacy_subject)
        return []


_SOURCES = {
    "run_as": "its run_as",
    "hub": f"{WORKFLOW_USER_ENV} in the hub's .env",
    "hub-secret": f"{WORKFLOW_USER_ENV} in the hub secret",
    "deployment": f"{WORKFLOW_USER_ENV} in the deployment environment",
    "deployment-secret": f"{WORKFLOW_USER_ENV} in the deployment secret",
    "setup": "the setup default (the initial owner)",
    "local": "the local quickstart account",
    "caller": "the person who asked",
    "schedule": "the schedule's owner",
    LEGACY_SOURCE: "the legacy service identity",
}


def describe_source(source: str) -> str:
    """Where a run's account came from, in words (CLI, Console, errors)."""
    return _SOURCES.get(source, source)


def summary(hub_dir: Path, *, hub: str | None = None, run_as: str | None = None,
            legacy_subject: str | None = None) -> dict:
    """Who a workflow runs as, for listings: {"account", "source", "via", "error"}.
    Uses exactly the resolution a run uses."""
    try:
        ident = resolve(hub_dir, hub=hub, run_as=run_as, legacy_subject=legacy_subject,
                        quiet=True)
    except IdentityError as exc:
        if exc.unavailable:   # could not be checked: not the same as a wrong account
            return {**UNAVAILABLE, "detail": str(exc)}
        return {"account": None, "source": None, "via": None, "error": str(exc)}
    return {"account": ident.subject, "source": ident.source,
            "via": describe_source(ident.source), "error": None}


#: Shown for a workflow of another agent whose own process has not said who it runs as.
UNAVAILABLE = {"account": None, "source": None, "via": None, "error": None, "unavailable": True}
#: How often the hub's own process refreshes its record (the heartbeat calls more often).
RECORD_EVERY = 300
# A recorded "runs as" older than this is shown as "Status not available": the
# hub's own process has not reported for a day. (A running bridge records every
# RECORD_EVERY seconds; one without the workflow engine records at start.)
RECORD_STALE = 24 * 3600
_recorded_at: dict[str, float] = {}


def own_process(hub_dir: Path) -> bool:
    """This process runs with the hub's own settings: it is the hub's bridge
    (``HUBZOID_HUB_DIR`` is that hub), or a command run for it (no bridge at
    all). A bridge serving another hub's page reads that hub's record instead:
    its environment is not that hub's."""
    mine = (os.environ.get("HUBZOID_HUB_DIR") or "").strip()
    if not mine:
        return True
    try:
        return Path(mine).resolve() == Path(hub_dir).resolve()
    except OSError:
        return False


def record(hub_dir: Path, rows: list[dict] | None = None, *, force: bool = False) -> dict | None:
    """The hub's own process records who each workflow runs as, in the hub's
    runtime health, so a page served by another hub's process shows it right.
    At most every RECORD_EVERY seconds unless ``force``. Never raises."""
    import time

    hub_dir = Path(hub_dir)
    if not own_process(hub_dir) or not (os.environ.get("HUBZOID_HUB_DIR") or "").strip():
        return None          # only a bridge records: a command's environment may differ
    key = str(hub_dir.resolve())
    if not force and time.monotonic() - _recorded_at.get(key, -RECORD_EVERY) < RECORD_EVERY:
        return None
    _recorded_at[key] = time.monotonic()
    try:
        if rows is None:
            from .observe import definitions, markdown_catalog

            rows = [*definitions(hub_dir), *markdown_catalog(hub_dir)]
        out = {r["name"]: r["runs_as"] if "runs_as" in r else summary(
            hub_dir, run_as=r.get("run_as"), legacy_subject=f"workflow:{r['name']}") for r in rows if r.get("name")}
        from ..access import store_for

        store_for(hub_dir).set_runtime_health(hub_dir.name, runs_as=out,
                                              runs_as_at=time.time())
        return out
    except Exception:  # noqa: BLE001 - the page says "Status not available" instead
        log.warning("workflows: could not record who workflows run as", exc_info=True)
        return None


def describe(hub_dir: Path, *, hub: str | None = None, run_as: str | None = None,
             legacy_subject: str | None = None) -> str:
    """One line for `hubzoid schedule list`: who a workflow runs as, or why not."""
    s = summary(hub_dir, hub=hub, run_as=run_as, legacy_subject=legacy_subject)
    if s["error"]:
        return f"cannot run: {s['error']}"
    if s["source"] == LEGACY_SOURCE:
        return (f"runs as the legacy service identity {s['account']} "
                f"(set run_as or {WORKFLOW_USER_ENV})")
    return f"runs as {s['account']} ({s['via']})"


def person_slug(subject: str) -> str:
    """A filesystem-safe, collision-resistant name for one person's folders."""
    base = re.sub(r"[^a-z0-9._-]+", "-", subject.lower()).strip("-.")[:40] or "person"
    return f"{base}-{hashlib.sha256(subject.encode()).hexdigest()[:8]}"


def markdown_scratch(hub_dir: Path, task_name: str, ident: RunIdentity) -> str:
    """The hub-relative scratch folder a markdown task run may use.

    Each person gets their own folder, `.hubzoid/schedule/<task>@<person>`, a
    sibling of the task's historical folder, so no run can read or write
    another person's state. The historical folder (`.hubzoid/schedule/<task>`)
    is left as it was and belongs to no person."""
    base = f".hubzoid/schedule/{task_name}"
    if not ident.is_person:
        return base
    return f"{base}@{person_slug(ident.subject)}"
