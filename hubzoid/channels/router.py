"""Routing: from an accepted delivery to work, and from finished work back to
the thread.

Runs in the bridge, after admission committed. Each accepted delivery is
claimed (``accepted`` to ``routing``), checked and handed to exactly one place:

* **Agent connections** go to the native chat engine. Each person in a thread
  has their own conversation (owned by their linked account, so every run uses
  their own access), and the engine's queue and idempotency keys give one reply
  at a time and absorb repeats. A thread has one active person at a time: while
  someone else's reply is running, a delivery waits.
* **Workflow connections** start a durable work item keyed by the triggering
  event, or pass a follow-up to the thread's active item.

Finished work comes back the same way, driven by the deliveries themselves:
a routed delivery stays "owed a reply" until the run or work item it started
has finished and its answer is posted. Only runs a channel delivery started
are posted, so a person's own branch in the chat app stays private. Each
post is a recorded outside write (``replies``) under a key derived from the
run or work item, so the pass can repeat after a crash or a rate limit and
posts each part once. It stops at a part whose outcome is unknown.

One person's request is active in a thread at a time, across workers: a
claim on the thread row, taken in one statement and released when their
request finishes.

The identity rules: a person must have an account link set by an
administrator, an active account with access to this hub, and, when the
connection lists groups, one of them. Anyone else gets one neutral notice and
no model call.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import text

from . import admission, open_mode, replies, store
from . import config as config_lib
from .errors import ChannelError
from .models import InboundEvent

log = logging.getLogger("hubzoid.channels.router")

#: a claimed delivery older than this is taken to be from a worker that died
STALE_ROUTING_SECONDS = 120
#: how often the loop wakes without a kick
TICK_SECONDS = 5.0

NOTICES = {
    "identity_unmapped": ("I can't act for you here yet. Ask an administrator to link your {provider} account"
                          "{who}."),
    "account_inactive": "I can't act for you: your account is not active. Ask an administrator.",
    "blocked": "Your access to this agent is blocked. Ask an administrator.",
    "hub_access_denied": "I can't act for you: your account does not have access to this hub.",
    "group_not_allowed": ("I can't act for you here yet. An administrator gives you \"Start work from\" this "
                          "channel in Settings, under the agent's Access."),
    "terms_required": "Please open the web app and accept the current terms of use first, then ask again.",
    "empty_request": "Tell me what you want done, or attach a file.",
    "queue_full": "There are too many requests waiting in this thread. Try again once they finish.",
    "workflow_denied": "I can't start this work for you: you do not have permission to run it.",
    "files_off": "Files are turned off for me here. Tell me in words what you want done.",
    "channel_not_allowed": "I don't answer in this channel. Message me directly, or ask an administrator to add "
                           "this channel.",
    "channel_not_allowed_no_dm": "I don't answer in this channel. Ask an administrator to add this channel.",
    "direct_messages_off": "Direct messages to me are turned off. Mention me in a channel where I answer.",
    "backlog_full": "I have too many requests waiting right now. Try again later.",
    "guest_cap": ("You've reached today's limit for guests ({cap} requests). Ask an administrator for an "
                  "account to ask more."),
    "guest_workflow": "Guests can ask questions here, but can't start work. Ask an administrator for an account.",
}

#: how long a refusal notice is still worth posting (a late "no" is worse than none)
NOTICE_WINDOW_SECONDS = 3600
#: how often the loop checks that each enabled connection's transport runs
TRANSPORT_CHECK_SECONDS = 30.0


# -- the loop -------------------------------------------------------------------------

class _Loop:
    def __init__(self):
        self.event: asyncio.Event | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.task: asyncio.Task | None = None
        self.app = None
        self.hub_dir: Path | None = None
        self.transports: dict[str, object] = {}
        self.results: list[dict] = []
        self.lock = threading.Lock()
        #: transport name -> (next attempt, current delay) after a failed start
        self.backoff: dict[str, tuple[float, float]] = {}
        #: transport name -> when it was first seen disconnected
        self.unhealthy: dict[str, float] = {}
        self.reload_lock: asyncio.Lock | None = None


_state = _Loop()


def kick(hub_dir=None) -> None:
    """Wake the router (thread-safe). A no-op where no router runs (the CLI)."""
    loop, event = _state.loop, _state.event
    if loop is None or event is None:
        return
    try:
        loop.call_soon_threadsafe(event.set)
    except RuntimeError:
        pass


async def start(app, hub_dir) -> None:
    """Start routing for this bridge: the loop and each enabled connection's
    long-lived transport. Called from the bridge lifespan."""
    _state.app, _state.hub_dir = app, Path(hub_dir)
    _state.loop = asyncio.get_running_loop()
    _state.event = asyncio.Event()
    chat = getattr(app.state, "chat", None)
    if chat is not None:
        previous = chat.engine.on_terminal

        def on_terminal(**kw):
            if previous is not None:
                try:
                    previous(**kw)
                except Exception:  # noqa: BLE001 - another feature's hook never blocks ours
                    log.warning("channels: an earlier run-end hook failed", exc_info=True)
            kick()

        chat.engine.on_terminal = on_terminal
    await reload_transports()
    _state.task = asyncio.create_task(_run())
    _state.event.set()


async def stop() -> None:
    task, _state.task = _state.task, None
    if task is not None:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
    for name, handle in list(_state.transports.items()):
        try:
            await asyncio.to_thread(handle.stop)
        except Exception:  # noqa: BLE001
            log.warning("channels: could not stop %s cleanly", name, exc_info=True)
    _state.transports.clear()
    _state.backoff.clear()
    _state.unhealthy.clear()
    _state.reload_lock = None
    _state.loop = _state.event = None


#: the first wait after a failed transport start, doubled up to the maximum
BACKOFF_MIN, BACKOFF_MAX = 30.0, 300.0


def _fingerprint(conn) -> str:
    """A short digest of the connection's resolved secrets, so a new token
    value (same reference) restarts its transport."""
    import hashlib

    values = []
    for key in getattr(conn.adapter, "secret_keys", ()):
        if not getattr(conn.settings, key, None):
            continue
        try:
            values.append(conn.secret(key))
        except Exception:  # noqa: BLE001 - a missing secret is part of the state
            values.append("missing")
    return hashlib.sha256("\0".join(values).encode()).hexdigest()[:12]


async def _stop_handle(name: str, handle) -> None:
    try:
        await asyncio.to_thread(handle.stop)
    except Exception:  # noqa: BLE001
        log.warning("channels: could not stop %s", name, exc_info=True)


async def reload_transports() -> None:
    """Start transports for enabled connections and stop those no longer
    enabled (after an apply). One pass at a time: the loop and an apply can
    both call it, and two passes must never start the same transport twice."""
    if _state.reload_lock is None:
        _state.reload_lock = asyncio.Lock()
    async with _state.reload_lock:
        await _reload_transports()


async def _reload_transports() -> None:
    hub_dir = _state.hub_dir
    if hub_dir is None:
        return
    try:
        conns = await asyncio.to_thread(config_lib.active_all, hub_dir)
    except Exception:  # noqa: BLE001
        log.warning("channels: could not read connections", exc_info=True)
        return
    want = {}
    for c in conns:
        if c.enabled:
            fp = await asyncio.to_thread(_fingerprint, c)
            want[f"{c.id}@{c.revision}@{fp}"] = c
    now = time.monotonic()
    for name in list(_state.transports):
        handle = _state.transports[name]
        healthy = True
        check = getattr(handle, "healthy", None)
        if name in want and check is not None:
            try:
                healthy = bool(await asyncio.to_thread(check))
            except Exception:  # noqa: BLE001
                healthy = False
        if healthy:
            _state.unhealthy.pop(name, None)
        elif now - _state.unhealthy.setdefault(name, now) < BACKOFF_MIN:
            continue          # give its own reconnect a moment
        if name not in want or not healthy:
            if not healthy:
                log.warning("channels: %s is disconnected; starting it again", name)
            _state.transports.pop(name)
            _state.unhealthy.pop(name, None)
            await _stop_handle(name, handle)
    for name in list(_state.backoff):
        if name not in want:
            _state.backoff.pop(name)
    for name, conn in want.items():
        if name in _state.transports:
            continue
        next_try, delay = _state.backoff.get(name, (0.0, 0.0))
        if now < next_try:
            continue
        try:
            handle = await asyncio.to_thread(conn.adapter.start, conn, hub_dir)
        except Exception:  # noqa: BLE001 - one broken transport never stops the rest
            delay = min(BACKOFF_MAX, delay * 2) if delay else BACKOFF_MIN
            _state.backoff[name] = (now + delay, delay)
            log.exception("channels: could not start %s; trying again in %.0f s", name, delay)
            continue
        _state.backoff.pop(name, None)
        if handle is not None:
            _state.transports[name] = handle


async def _run() -> None:
    last_transports = time.monotonic()
    while True:
        try:
            await asyncio.wait_for(_state.event.wait(), timeout=TICK_SECONDS)
        except asyncio.TimeoutError:
            pass
        _state.event.clear()
        try:
            if time.monotonic() - last_transports >= TRANSPORT_CHECK_SECONDS:
                # A connection enabled from the CLI, a start that failed, a
                # new token or a dropped socket: picked up without a restart.
                last_transports = time.monotonic()
                await reload_transports()
            await asyncio.to_thread(_recover_stale, _state.hub_dir)
            await route_pending(_state.hub_dir, _state.app)
            await asyncio.to_thread(post_owed_notices, _state.hub_dir)
            if await deliver_results(_state.hub_dir, _state.app):
                kick()    # a finished request may free a waiting thread
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the loop keeps going
            log.exception("channels: routing pass failed")


# -- routing ---------------------------------------------------------------------------

async def route_pending(hub_dir, app=None) -> int:
    """Route what is accepted or waiting, oldest first, in thread order. Returns
    how many deliveries moved on."""
    from .. import drain

    if drain.active():  # restarting: deliveries stay saved and are routed after the start
        return 0
    hub_dir = Path(hub_dir)
    hub = config_lib.hub_of(hub_dir)
    rows = await asyncio.to_thread(store.open_deliveries, hub_dir, hub)
    blocked_threads: set[str] = set()
    moved = 0
    for row in rows:
        if row["thread_id"] in blocked_threads:
            continue
        outcome, plan = await asyncio.to_thread(_route_one, hub_dir, row, app)
        if plan is not None and app is not None:
            await app.state.chat.orchestrator.launch(plan)
        if outcome == "waiting":
            blocked_threads.add(row["thread_id"])
        else:
            moved += 1
    return moved


def _claim(hub_dir, row: dict) -> dict | None:
    return store.update_delivery(hub_dir, row["id"], expect_status=("accepted", "waiting"), status="routing")


def _finish(hub_dir, did: str, status: str, reason: str | None = None, **route) -> None:
    fields = {"status": status, "reason": reason}
    if route:
        current = store.get_delivery(hub_dir, did) or {}
        fields["route_json"] = {**(current.get("route_json") or {}), **route}
    store.update_delivery(hub_dir, did, **fields)


def _route_one(hub_dir: Path, row: dict, app) -> tuple[str, object]:
    claimed = _claim(hub_dir, row)
    if claimed is None:
        return "skipped", None
    try:
        conn = config_lib.active(hub_dir, row["connection_id"])
        thread = store.get_thread(hub_dir, row["thread_id"])
        event = admission.event_of(hub_dir, row)
        if not conn.enabled:
            _finish(hub_dir, row["id"], "disabled", "connection_disabled")
            return "disabled", None
        if event.data.get("signal") == "stop":     # a control signal, before any text check
            return _stop(hub_dir, conn, row, thread, event, app)
        if event.kind == "learning_decision":      # Approve or Reject on a learning, from Slack
            from ..learnings import slack_notices

            return slack_notices.route(hub_dir, conn, row, event)
        if event.kind == "feedback":               # a rating of a delivered reply, never new work
            from . import feedback

            taken = feedback.route(hub_dir, conn, row, thread, event, app)
            if taken is not None:
                return taken
            event.kind = "message"                 # not about one of our replies: an ordinary message
        if event.trigger and not event.text.strip() and not event.files:
            reason = "files_off" if event.data.get("files_dropped") else "empty_request"
            _refuse(hub_dir, conn, row, thread, event, "ignored", reason)
            return "ignored", None
        taken = conn.adapter.route(hub_dir, conn, row, thread, event)
        if taken is not NotImplemented:
            return taken
        refusal = conn.adapter.authorize(conn, event)
        if refusal:
            _finish(hub_dir, row["id"], "denied", refusal)    # silently: nothing private is disclosed
            return "denied", None
        if conn.config.agent and not event.data.get("hook_workflow"):
            return _route_chat(hub_dir, conn, row, thread, event, app)
        return _route_workflow(hub_dir, conn, row, thread, event)
    except ChannelError as exc:
        if exc.status >= 500:     # a provider or store outage: try again on a later pass
            log.warning("channel %s: delivery %s waits: %s", row["connection_id"], row["id"], exc.code)
            store.update_delivery(hub_dir, row["id"], expect_status="routing", status="accepted")
            return "waiting", None
        log.warning("channel %s: delivery %s not routed: %s", row["connection_id"], row["id"], exc.code)
        _finish(hub_dir, row["id"], "failed", exc.code)
        return "failed", None
    except Exception:  # noqa: BLE001 - back to accepted for the next pass
        log.exception("channel %s: routing delivery %s failed", row["connection_id"], row["id"])
        store.update_delivery(hub_dir, row["id"], expect_status="routing", status="accepted")
        return "error", None


# -- identity ----------------------------------------------------------------------------

def person_for(conn: config_lib.Connection, event: InboundEvent):
    """The linked, active hub account behind an event, or (None, reason)."""
    from ..auth import users

    if event.actor is None:
        return None, "identity_unmapped"
    link = store.resolve_link(conn.hub_dir, conn.hub, conn.provider, event.origin.workspace_id,
                              event.actor.external_id)
    if link is None:
        return None, "identity_unmapped"
    user = users.get(conn.hub_dir, link["account_id"])
    return _account_person(conn, user, link["account_email"])


def _account_person(conn: config_lib.Connection, user: dict | None, fallback_email: str = ""):
    """(person, None) for an active, unblocked account, else (None, reason)."""
    if user is None or (user.get("status") or "active") != "active":
        return None, "account_inactive"
    email = (user.get("email") or fallback_email).lower()
    if _blocked(conn.hub_dir, email):
        return None, "blocked"
    return SimpleNamespace(id=user["id"], email=email, name=user.get("name") or ""), None


def _blocked(hub_dir: Path, email: str) -> bool:
    from ..access import store_for

    try:
        return bool(email) and store_for(hub_dir).is_suspended(email)
    except Exception:  # noqa: BLE001 - the agent check that follows fails closed on its own
        return False


def _groups_ok(conn: config_lib.Connection, email: str) -> bool | None:
    """Whether this person may start work from this connection: a grant in
    Settings (``channel_<id>``), checked with access to the agent. Access
    lives in the database, never in a file; a connection with nobody granted
    lets nobody start work, as an empty ``allowed_groups`` did. None when the
    access store could not answer: the delivery waits and is tried again
    (never refused over a hiccup, never allowed either)."""
    from ..access import store_for
    from ..capabilities import channel_permission

    try:
        return bool(email) and store_for(conn.hub_dir).can(email, conn.hub_dir.name,
                                                           channel_permission(conn.id))
    except Exception:  # noqa: BLE001 - fail closed: wait
        log.warning("channel %s: the access store could not check the channel grant", conn.id, exc_info=True)
        return None


def _hub_access(hub_dir: Path, email: str) -> str | None:
    from fastapi import HTTPException

    from ..chat.common import check_use_hub

    try:
        check_use_hub(hub_dir, email)
    except HTTPException as exc:
        return "hub_access_denied" if exc.status_code == 403 else "unavailable"
    return None


def _hub_decision(hub_dir: Path, email: str) -> str:
    """Why a person may or may not use this hub, read once: ``allowed``,
    ``missing_grant`` (an account in good standing with no grant here, the
    one case open mode serves as a guest), ``blocked``, ``inactive``,
    ``unavailable`` (the access store did not answer) or ``denied``. The same
    check as ``check_use_hub``; a 403 alone can't tell a missing grant from a
    block, so open mode reads the reason itself."""
    from ..access.evaluator import authorize
    from ..access.identity import normalize
    from ..access.store import USE_HUB

    try:
        reason = authorize(hub_dir, normalize(email), USE_HUB, hub=hub_dir.name).reason
    except Exception:  # noqa: BLE001 - fail closed: wait
        log.warning("channels: the access store could not check hub access", exc_info=True)
        return "unavailable"
    return {"allowed": "allowed", "missing_grant": "missing_grant", "blocked": "blocked",
            "account_inactive": "inactive", "credentials_revoked": "inactive",
            "store_error": "unavailable"}.get(reason, "denied")


#: the notice for a refusal from ``_hub_decision``
DECISION_NOTICE = {"blocked": "blocked", "inactive": "account_inactive", "denied": "hub_access_denied",
                   "missing_grant": "hub_access_denied"}


def _notice_text(conn, event: InboundEvent, reason: str, **extra) -> str | None:
    if reason == "channel_not_allowed" and not getattr(conn.settings, "allow_direct_messages", True):
        reason = "channel_not_allowed_no_dm"
    template = NOTICES.get(reason)
    if not template:
        return None
    actor = event.actor.external_id if event.actor else ""
    return template.format(provider=conn.adapter.title or conn.provider,
                           who=f" (your {conn.adapter.title or conn.provider} id is {actor})" if actor else "",
                           **{"cap": "", **extra})


def _notice(conn, thread: dict, event: InboundEvent, reason: str, **extra) -> str:
    """Post the notice for ``reason`` to the person who asked: "posted",
    "failed" (settled, never tried again) or "retry" (a rate limit or another
    refusal before sending; tried again on a later pass). Once per person,
    reason and thread: the key stays the same across retries. Slack sends it
    to that person only (``Outbound.private_to``)."""
    text_out = _notice_text(conn, event, reason, **extra)
    if not text_out or thread is None or conn.adapter.customer_facing:
        return "failed"
    who = event.actor.external_id if event.actor else "unknown"
    private = conn.adapter.private_notices and event.actor is not None and bool(event.actor.external_id)
    try:
        results = replies.post(conn, thread, kind="notice", text=text_out, key=f"notice:{reason}:{who}",
                               private_to=who if private else None,
                               private_thread=bool(event.data.get("in_thread")))
    except Exception:  # noqa: BLE001 - a notice that cannot be posted is only logged
        log.warning("channel %s: could not post a %s notice", conn.id, reason, exc_info=True)
        return "retry"
    outcome = _outcome(results)
    if outcome is None:
        return "retry"
    return "posted" if outcome == "posted" else "failed"


def _refuse(hub_dir, conn, row, thread, event, status: str, reason: str, **extra) -> None:
    """Finish a delivery as refused and, when the person asked directly,
    tell them. A notice that meets a rate limit stays owed for
    ``post_owed_notices``. A passing remark gets nothing."""
    owed = bool(event.trigger) and bool(_notice_text(conn, event, reason, **extra)) \
        and not conn.adapter.customer_facing
    route = {"notice": reason, **({"notice_args": extra} if extra else {})} if owed else {}
    _finish(hub_dir, row["id"], status, reason, **route)
    if owed:
        outcome = _notice(conn, thread, event, reason, **extra)
        if outcome != "retry":
            _finish(hub_dir, row["id"], status, reason, noticed=outcome)


def _deny(hub_dir, conn, row, thread, event, reason: str, **extra) -> tuple[str, None]:
    _refuse(hub_dir, conn, row, thread, event, "denied", reason, **extra)
    return "denied", None


def post_owed_notices(hub_dir) -> int:
    """Post refusal notices still owed: refusals decided at intake (which
    never calls the provider) and notices a rate limit held back. Each is
    posted once; a notice older than an hour is dropped."""
    hub_dir = Path(hub_dir)
    rows = store.owed_notices(hub_dir, config_lib.hub_of(hub_dir), since=time.time() - NOTICE_WINDOW_SECONDS)
    done = 0
    for row in rows:
        route = row.get("route_json") or {}
        try:
            conn = config_lib.active(hub_dir, row["connection_id"])
            thread = store.get_thread(hub_dir, row["thread_id"]) if row.get("thread_id") else None
            if not conn.enabled or thread is None or not row.get("event_enc"):
                outcome = "failed"
            else:
                event = admission.event_of(hub_dir, row)
                outcome = _notice(conn, thread, event, route["notice"], **(route.get("notice_args") or {}))
        except ChannelError:
            outcome = "failed"
        except Exception:  # noqa: BLE001 - tried again on the next pass
            log.warning("channels: owed notice for delivery %s failed", row["id"], exc_info=True)
            continue
        if outcome == "retry":
            continue
        store.update_delivery(hub_dir, row["id"], route_json={**route, "noticed": outcome})
        done += 1
    return done


# -- stopping --------------------------------------------------------------------------------

def _stop(hub_dir: Path, conn, row: dict, thread: dict, event: InboundEvent, app):
    """The provider's stop signal (Linear's Stop): stop what this person has
    running in the thread. Effects already made are reported, never undone."""
    person, reason = person_for(conn, event)
    if person is None:
        _finish(hub_dir, row["id"], "denied", reason)
        return "denied", None
    stopped = []
    chat = getattr(getattr(app, "state", None), "chat", None) if app is not None else None
    cid = (thread.get("conversations_json") or {}).get(person.id)
    if chat is not None and cid:
        import sqlalchemy as sa

        from ..chat import graph as g

        with chat.engine.engine.connect() as c:
            runs = [r[0] for r in c.execute(sa.select(g.runs.c.id).where(
                g.runs.c.conversation_id == cid, g.runs.c.status.in_(("queued", "streaming", "running", "admitted"))))]
        actor = chat.engine.actor(person)
        for run_id in runs:
            try:
                chat.engine.request_cancel(run_id, actor)
                stopped.append(run_id)
            except Exception:  # noqa: BLE001 - already finished
                pass
    if thread.get("work_item_id"):
        from ..work_items import service as wi
        from ..work_items import store as wstore

        item = wstore.get_item(hub_dir, thread["work_item_id"])
        if item is not None and item["state"] not in wstore.TERMINAL and item.get("requester") == person.email:
            wi.cancel(hub_dir, item["id"], person.email, reason="stopped from the channel", surface="channel")
            stopped.append(item["id"])
    replies.post(conn, thread, kind="notice", key=f"stop:{row['id']}",
                 text="Stopped. Anything already done stays done; see the web app for details." if stopped
                 else "Nothing was running to stop.")
    _finish(hub_dir, row["id"], "routed", None, target="stop", stopped=stopped, replied="stop")
    return "routed", None


# -- agent connections ----------------------------------------------------------------------

def _route_chat(hub_dir: Path, conn, row: dict, thread: dict, event: InboundEvent, app):
    person, reason = person_for(conn, event)
    if person is None and reason == "identity_unmapped":
        person, reason = open_mode.resolve(conn, event, row)
    if person is None:
        if reason == "wait":
            store.update_delivery(hub_dir, row["id"], expect_status="routing", status="accepted")
            return "waiting", None
        return _deny(hub_dir, conn, row, thread, event, reason)
    if getattr(person, "guest", False):
        return _route_guest(hub_dir, conn, row, thread, event, person, app)
    grant = True if getattr(person, "open", False) else _groups_ok(conn, person.email)
    if grant is None:
        store.update_delivery(hub_dir, row["id"], expect_status="routing", status="accepted")
        return "waiting", None
    denied = _hub_access(hub_dir, person.email) if grant else None
    if (not grant or denied == "hub_access_denied") and not getattr(person, "open", False) \
            and open_mode.active(conn) is not None:
        # A linked account under open mode: served like any workspace member,
        # as itself without the channel grant, or as a guest without this hub.
        person, reason = open_mode.linked(conn, event, person,
                                          "group_not_allowed" if not grant else "hub_access_denied")
        if person is None:
            if reason == "wait":
                store.update_delivery(hub_dir, row["id"], expect_status="routing", status="accepted")
                return "waiting", None
            return _deny(hub_dir, conn, row, thread, event, reason)
        if getattr(person, "guest", False):
            return _route_guest(hub_dir, conn, row, thread, event, person, app)
        grant, denied = True, _hub_access(hub_dir, person.email)
    if not grant:
        return _deny(hub_dir, conn, row, thread, event, "group_not_allowed")
    if denied == "hub_access_denied":
        return _deny(hub_dir, conn, row, thread, event, denied)
    if denied or app is None or getattr(app.state, "chat", None) is None:
        # No chat engine in this process (or the access check is down): keep it for the bridge.
        store.update_delivery(hub_dir, row["id"], expect_status="routing", status="accepted")
        return "waiting", None
    chat = app.state.chat
    engine = chat.engine
    # The run carries where it came from (usage "By channel") and which surface
    # the access gate uses: an administrator's link keeps today's ``web``; an
    # account recognised by open mode never had a link, so it gets
    # ``slack-channel`` or ``slack-dm`` (restricted tools stay off by default).
    person.credential = CHANNEL_CREDENTIAL
    person.credential_id = channel_credential_id(conn, getattr(person, "gate", None) or "web")
    actor = engine.actor(person)
    try:
        if engine.admission is not None:
            engine.admission(actor)
    except Exception as exc:  # noqa: BLE001 - GraphError from the engine's own check
        status = getattr(exc, "status", None) or getattr(exc, "status_code", None) or 403
        if int(status) >= 500:
            # The access store could not answer: wait and try again, never refuse over a hiccup.
            store.update_delivery(hub_dir, row["id"], expect_status="routing", status="accepted")
            return "waiting", None
        code = getattr(exc, "code", "hub_access_denied")
        return _deny(hub_dir, conn, row, thread, event,
                     "terms_required" if code == "terms_required" else
                     "blocked" if code == "suspended" else "hub_access_denied")
    convs = dict(thread.get("conversations_json") or {})
    mine = convs.get(person.id)
    others_busy = any(account != person.id and conversation_busy(engine, cid) for account, cid in convs.items())
    if others_busy or not store.claim_thread(hub_dir, thread["id"], person.email):
        store.update_delivery(hub_dir, row["id"], expect_status="routing", status="waiting", reason="thread_busy")
        return "waiting", None
    first = mine is None
    if first:
        mine = _open_conversation(hub_dir, conn, thread, actor, chat)
    key = f"channel:{row['id']}"
    # Already queued on an earlier pass (whose bookkeeping then failed): the
    # same message, never a second one, and its files aren't fetched again.
    done = engine.queued_by_key(mine, actor, key) if not first else None
    if done is not None:
        out, plan = done, None
    else:
        content = _content(conn, event, person, chat, mine, first=first)
        branch = thread_branch(engine, mine, actor.id)
        out, plan = _enqueue(conn, engine, mine, actor, content, branch, key=key)
    if not out.replayed:  # a replay added no message: the latest one's origin stays
        _record_origin(hub_dir, conn, event, mine, person.email, first=first)
    body = out.body if isinstance(out.body, dict) else {}
    _finish(hub_dir, row["id"], "routed", None, target="chat", conversation_id=mine, account=person.email,
            dispatched=bool(body.get("dispatched")), run_id=body.get("run_id"),
            queue_item=(body.get("item") or {}).get("id"))
    if event.trigger and conn.config.subscriptions == "on_accept" and not thread.get("subscribed"):
        store.update_thread(hub_dir, thread["id"], subscribed=1, requester=thread.get("requester") or person.email)
    if not out.replayed:
        _acknowledge(conn, thread, event, row)
    return "routed", (plan if not out.replayed else None)


#: the credential kind of a run a channel delivery started (``chat.runs``)
CHANNEL_CREDENTIAL = "channel"


def channel_credential_id(conn, gate: str) -> str:
    """``<provider>|<gate surface>|<connection id>``: what ``chat.runs`` reads
    to record the run under its channel and to pick the access gate's surface."""
    return f"{conn.provider}|{gate}|{conn.id}"[:64]


def parse_channel_credential(value: str) -> tuple[str, str, str]:
    """(provider, gate surface, connection id) from ``channel_credential_id``."""
    provider, _, rest = (value or "").partition("|")
    gate, _, cid = rest.partition("|")
    return provider, gate or "web", cid


def _route_guest(hub_dir: Path, conn, row: dict, thread: dict, event: InboundEvent, guest, app):
    """A Slack guest under open mode (``open_mode``): no account, the guest
    scope, today's cap. Their own conversation in the thread, like anyone."""
    if app is None or getattr(app.state, "chat", None) is None:
        store.update_delivery(hub_dir, row["id"], expect_status="routing", status="accepted")
        return "waiting", None
    if not open_mode.reserve(conn, guest.id, row["id"], guest.cap):
        return _deny(hub_dir, conn, row, thread, event, "guest_cap", cap=guest.cap)
    chat = app.state.chat
    engine = chat.engine
    from ..chat.engine import Actor

    actor = Actor(id=guest.id, email=guest.id, name=guest.name, credential=open_mode.GUEST_CREDENTIAL,
                  credential_id=open_mode.guest_credential(conn.id, getattr(guest, "account_id", None)))
    convs = dict(thread.get("conversations_json") or {})
    mine = convs.get(guest.id)
    others_busy = any(account != guest.id and conversation_busy(engine, cid) for account, cid in convs.items())
    if others_busy or not store.claim_thread(hub_dir, thread["id"], guest.id):
        store.update_delivery(hub_dir, row["id"], expect_status="routing", status="waiting", reason="thread_busy")
        return "waiting", None
    first = mine is None
    if first:
        mine = _open_conversation(hub_dir, conn, thread, actor, chat)
    if event.files:
        # A guest's files are not taken in: storing them is a write a guest may not make.
        event.text = (event.text + "\n\n(Files from guests are not added.)").strip()
        event.files = []
    content = _content(conn, event, guest, chat, mine, first=first)
    branch = thread_branch(engine, mine, actor.id)
    out, plan = engine.enqueue(mine, actor, {"content": content, "lane": "queue", "branch_id": branch},
                               key=f"channel:{row['id']}")
    _record_origin(hub_dir, conn, event, mine, guest.id, first=first)
    body = out.body if isinstance(out.body, dict) else {}
    _finish(hub_dir, row["id"], "routed", None, target="chat", conversation_id=mine, account=guest.id,
            guest=guest.id, dispatched=bool(body.get("dispatched")), run_id=body.get("run_id"),
            queue_item=(body.get("item") or {}).get("id"))
    if event.trigger and conn.config.subscriptions == "on_accept" and not thread.get("subscribed"):
        store.update_thread(hub_dir, thread["id"], subscribed=1, requester=thread.get("requester") or guest.id)
    if not out.replayed:
        _acknowledge(conn, thread, event, row)
    return "routed", (plan if not out.replayed else None)


def conversation_busy(engine, conversation_id: str) -> bool:
    """A reply is running, or a message is queued to run, in this
    conversation. A paused or blocked queue does not hold the thread."""
    import sqlalchemy as sa

    from ..chat import graph as g

    with engine.engine.connect() as c:
        branch_ids = sa.select(g.branches.c.id).where(g.branches.c.conversation_id == conversation_id)
        lease = c.execute(sa.select(sa.func.count()).select_from(g.leases).where(
            g.leases.c.branch_id.in_(branch_ids), g.leases.c.expires_at > time.time())).scalar() or 0
        live = c.execute(sa.select(sa.func.count()).select_from(g.queue).where(
            g.queue.c.conversation_id == conversation_id,
            g.queue.c.state.in_(("queued", "dispatching")))).scalar() or 0
    return bool(lease or live)


def thread_branch(engine, conversation_id: str, actor_id: str) -> str:
    """The person's first line of work in the conversation: the thread's own
    branch. A branch they make later in the chat app stays theirs alone."""
    import sqlalchemy as sa

    from ..chat import graph as g

    with engine.engine.connect() as c:
        bid = c.execute(sa.select(g.branches.c.id).where(
            g.branches.c.conversation_id == conversation_id, g.branches.c.writer_actor_id == actor_id)
            .order_by(g.branches.c.created_at).limit(1)).scalar()
    if bid is None:
        raise ChannelError("unavailable", "The thread's conversation has no branch for this person.", status=503)
    return bid


def _open_conversation(hub_dir: Path, conn, thread: dict, actor, chat) -> str:
    made = chat.engine.create_conversation(actor, agent=chat.model_label,
                                           key=f"channel-thread:{thread['id']}:{actor.id}")
    cid = made["conversation_id"]
    title = conn.adapter.thread_title(thread) if hasattr(conn.adapter, "thread_title") else None
    import sqlalchemy as sa

    from ..chat.store import conversations

    with chat.engine.engine.begin() as c:
        c.execute(sa.update(conversations).where(conversations.c.id == cid, conversations.c.title.is_(None))
                  .values(title=title or f"{conn.adapter.title or conn.provider} thread", title_source="user"))
        c.execute(sa.update(conversations).where(conversations.c.id == cid).values(source="channel"))
    for _ in range(5):
        current = store.get_thread(hub_dir, thread["id"])
        convs = dict(current.get("conversations_json") or {})
        if actor.id in convs:
            return convs[actor.id]
        convs[actor.id] = cid
        try:
            store.update_thread(hub_dir, thread["id"], expected_revision=current["revision"],
                                conversations_json=convs)
            return cid
        except ChannelError:
            continue
    raise ChannelError("unavailable", "Could not bind the thread to a conversation.", status=503)


def _record_origin(hub_dir: Path, conn, event: InboundEvent, conversation_id: str, author: str, *,
                   first: bool) -> None:
    """Where the message came from (``hubzoid.learnings.origin``): thread history a
    channel merged in makes it context, not the person's own words; a file makes
    it outside; a shared channel keeps Memory out of the run."""
    try:
        from ..learnings import origin

        context = bool(conn.adapter.context(conn, event, first=first))
        origin.record_latest_user(hub_dir, conversation_id, author=author, via=conn.provider,
                                  own_words=not context, outside=bool(event.files),
                                  shared=origin.is_shared_event(event))
    except Exception:  # noqa: BLE001 - unknown origin is the safe default
        log.warning("channels: could not record the message origin", exc_info=True)


def _content(conn, event: InboundEvent, person, chat, conversation_id: str, *, first: bool = False) -> list[dict]:
    context = conn.adapter.context(conn, event, first=first)
    body = event.text.strip()
    parts: list[dict] = [{"type": "text", "text": f"{context}\n\n{body}".strip() if context else body}]
    notes = []
    for ref in event.files:
        try:
            file_id = _ingest_file(conn, event, ref, person, chat, conversation_id)
            parts.append({"type": "file", "file_id": file_id})
        except ChannelError as exc:
            notes.append(f"(The attachment {ref.get('name') or ''} was not added: {exc.message})")
        except Exception:  # noqa: BLE001 - a broken attachment never holds the message back
            log.exception("channel %s: could not bring in the attachment %s", conn.id, ref.get("name") or "")
            notes.append(f"(The attachment {ref.get('name') or ''} was not added: it could not be stored)")
    if notes:
        parts[0]["text"] += "\n\n" + "\n".join(notes)
    return parts


def _error_status(exc: Exception) -> int | None:
    status = getattr(exc, "status", None) or getattr(exc, "status_code", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _error_message(exc: Exception) -> str:
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict) and detail.get("message"):
        return str(detail["message"])
    return str(getattr(exc, "message", "") or "it was refused")


def _enqueue(conn, engine, conversation_id: str, actor, content: list[dict], branch, *, key: str):
    """Queue the channel message. When the chat refuses its files for good (a
    storage allowance, too many files, a type it can't take), the message goes
    on without them and with a note, instead of the delivery being routed again
    and the files downloaded again without end. A refusal that can pass (busy,
    queue full, storage down) still sends the delivery back for the next pass."""
    body = {"content": content, "lane": "queue", "branch_id": branch}
    try:
        return engine.enqueue(conversation_id, actor, body, key=key)
    except Exception as exc:
        status = _error_status(exc)
        files = [p for p in content if p.get("type") == "file"]
        if not files or status is None or not 400 <= status < 500 or status in (408, 409, 425, 429):
            raise
        log.warning("channel %s: the chat refused this message's attachments (%s): sending it without them",
                    conn.id, status)
        kept = [dict(p) for p in content if p.get("type") != "file"]
        if not kept or kept[0].get("type") != "text":
            kept.insert(0, {"type": "text", "text": ""})
        note = f"({len(files)} attachment{'s' if len(files) != 1 else ''} not added: {_error_message(exc)})"
        kept[0]["text"] = (kept[0]["text"] + "\n\n" + note).strip()
        # The same key: the refused form stored nothing, so at most one of the
        # two forms is ever queued for this delivery.
        return engine.enqueue(conversation_id, actor, {**body, "content": kept}, key=key)


def _ingest_file(conn, event: InboundEvent, ref: dict, person, chat, conversation_id: str) -> str:
    fetch = getattr(conn.adapter, "fetch_file", None)
    files = getattr(chat, "files", None)
    if fetch is None or files is None:
        raise ChannelError("attachment_unsupported", "this channel does not bring files in", status=422)
    name, mime, data = fetch(conn, event, ref)
    # The stored file's record (``FileService.describe``) names it ``file_id``.
    # The chat engine attaches it to the conversation when it saves the message
    # (the part validator, ``attachments.attach``), so nothing is attached here.
    rec = files.register_bytes(person.id, name, mime, data, origin="channel")
    return rec["file_id"] if isinstance(rec, dict) else rec


def _acknowledge(conn, thread: dict, event: InboundEvent, row: dict) -> None:
    if conn.adapter.customer_facing:
        return
    ack = getattr(conn.adapter, "acknowledge", None)
    try:
        if ack is not None:
            ack(conn, thread, event, row)
        elif event.trigger:
            replies.post(conn, thread, kind="ack", text="Accepted. Working on it.", key=f"ack:{row['id']}")
    except Exception:  # noqa: BLE001 - work goes on without the acknowledgement
        log.warning("channel %s: acknowledgement failed", conn.id, exc_info=True)


# -- workflow connections -------------------------------------------------------------------

def _route_workflow(hub_dir: Path, conn, row: dict, thread: dict, event: InboundEvent):
    from ..work_items import service as wi
    from ..work_items import store as wstore
    from ..work_items.errors import WorkItemError

    person, reason = person_for(conn, event)
    if person is None and reason == "identity_unmapped" and not event.data.get("unattended"):
        person, reason = open_mode.resolve(conn, event, row)
        if person is None and reason == "wait":
            store.update_delivery(hub_dir, row["id"], expect_status="routing", status="accepted")
            return "waiting", None
        if getattr(person, "guest", False):
            return _deny(hub_dir, conn, row, thread, event, "guest_workflow")
    # An unattended trigger (a label by a verified collaborator, a new PR) or a
    # direct request by an actor the provider itself vouches for (a repository
    # member's mention) runs under the workflow's own identity, with the
    # verified actor recorded as who asked. A passing remark never starts work.
    unattended = bool(event.data.get("unattended")) or (
        person is None and event.trigger and bool(event.data.get("provider_trusted")))
    if person is None and not unattended:
        return _deny(hub_dir, conn, row, thread, event, reason)
    if person is not None and not unattended and not getattr(person, "open", False):
        grant = _groups_ok(conn, person.email)
        if grant is None:
            store.update_delivery(hub_dir, row["id"], expect_status="routing", status="accepted")
            return "waiting", None
        if not grant:
            return _deny(hub_dir, conn, row, thread, event, "group_not_allowed")
    if person is not None and not unattended:
        denied = _hub_access(hub_dir, person.email)
        if denied == "hub_access_denied":
            return _deny(hub_dir, conn, row, thread, event, denied)
        if denied:
            store.update_delivery(hub_dir, row["id"], expect_status="routing", status="accepted")
            return "waiting", None
    requester = person.email if person is not None and not unattended else f"workflow:{conn.config.workflow}"
    if person is not None and not unattended and _answered_before(hub_dir, conn, row, person, event):
        # This reply already answered a question before a crash: never new work,
        # even if the work it answered has finished since.
        _finish(hub_dir, row["id"], "routed", None, target="work_item", work_item_id=thread.get("work_item_id"),
                follow_up=True, replied="answered")
        return "routed", None
    active = thread.get("work_item_id")
    if active:
        item = wstore.get_item(hub_dir, active)
        if item is not None and item["state"] not in wstore.TERMINAL:
            if person is not None and item.get("requester") == person.email:
                if _answer_waiting_question(hub_dir, conn, row, item, person, event):
                    _finish(hub_dir, row["id"], "routed", None, target="work_item", work_item_id=active,
                            follow_up=True, replied="answered")
                    return "routed", None
                wi.message(hub_dir, active, person.email, event.text or "(no text)",
                           client_message_id=row["id"])
                _finish(hub_dir, row["id"], "routed", None, target="work_item", work_item_id=active,
                        follow_up=True, replied="follow_up")
                return "routed", None
            store.update_delivery(hub_dir, row["id"], expect_status="routing", status="waiting",
                                  reason="thread_busy")
            return "waiting", None
    if not store.claim_thread(hub_dir, thread["id"], requester):
        store.update_delivery(hub_dir, row["id"], expect_status="routing", status="waiting", reason="thread_busy")
        return "waiting", None
    origin = {"surface": "channel", "channel": conn.id, "provider": conn.provider, "thread_id": thread["id"],
              "acts_as": requester,
              "requested_by": event.actor.to_json() if event.actor else None}
    payload = {"channel": conn.id, "thread_id": thread["id"], "delivery_id": row["id"], "kind": event.kind,
               "text": event.text, "files": event.files, "data": event.data,
               "actor": event.actor.to_json() if event.actor else None, "origin": event.origin.to_json()}
    workflow = event.data.get("hook_workflow") or conn.config.workflow
    route = event.data.get("route")
    if route:
        try:
            if route not in wi._definition(hub_dir, workflow)[1]:
                route = None      # the workflow does not declare this route: its first route applies
        except WorkItemError:
            route = None
    try:
        item, created = wi.admit_and_start(
            hub_dir, workflow=workflow, key=f"channel:{conn.id}:{event.semantic_key}",
            route=route, input=payload, requester=requester, origin=origin,
            actor=person.email if (person is not None and not unattended) else None)
    except WorkItemError as exc:
        if exc.status == 403:
            return _deny(hub_dir, conn, row, thread, event, "workflow_denied")
        if exc.code in ("backlog_full", "admission_paused"):
            store.update_delivery(hub_dir, row["id"], expect_status="routing", status="accepted")
            return "waiting", None
        raise ChannelError(exc.code, exc.message, status=exc.status) from exc
    # Follow-ups without a mention continue a person's request; work nobody
    # asked for in words (a new PR, a label) leaves the thread as it was.
    subscribe = conn.config.subscriptions == "on_accept" and not unattended
    store.update_thread(hub_dir, thread["id"], work_item_id=item["id"],
                        subscribed=1 if subscribe else thread.get("subscribed", 0),
                        requester=thread.get("requester") or requester)
    _finish(hub_dir, row["id"], "routed", None, target="work_item", work_item_id=item["id"], account=requester)
    if created:
        _acknowledge(conn, thread, event, row)
    return "routed", None


def _epoch(value) -> float:
    """A request time as epoch seconds: the store gives "2026-11-16T20:02:47Z"
    (`hitl.store.row_dict`), older callers a number."""
    if isinstance(value, (int, float)):
        return float(value)
    import calendar

    try:
        return float(calendar.timegm(time.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ")))
    except (TypeError, ValueError):
        return 0.0


def _answered_before(hub_dir: Path, conn, row: dict, person, event: InboundEvent) -> bool:
    """A delivery that pinned a question on an earlier pass: settle that same
    question now (answering it if the crash came first), whatever state its
    work is in."""
    if event.kind not in (getattr(conn.adapter, "answer_kinds", ()) or ()):
        return False
    pinned = ((store.get_delivery(hub_dir, row["id"]) or {}).get("route_json") or {}).get("answers")
    if not pinned:
        return False
    from ..hitl import channels as hitl_channels

    return hitl_channels.answer_in_thread(hub_dir, request_id=pinned, email=person.email, text=event.text,
                                          via=conn.provider,
                                          approvals=conn.adapter.approvals_in_thread(conn)) == "answered"


def _answer_waiting_question(hub_dir: Path, conn, row: dict, item: dict, person, event: InboundEvent) -> bool:
    """A reply in the thread answers the one question the work waits on, when
    the provider allows it for this kind of event (`Adapter.answer_kinds`).

    The question is chosen once and recorded on the delivery before it is
    answered, so a retry after a crash answers that same question, never the
    next one. A reply written before the question was asked (`event.data["at"]`,
    milliseconds) is a follow-up. Anything else (no question, two waiting, one
    settled in the web app meanwhile) leaves it a follow-up."""
    if event.kind not in (getattr(conn.adapter, "answer_kinds", ()) or ()) or not event.text.strip():
        return False
    from ..hitl import channels as hitl_channels

    current = (store.get_delivery(hub_dir, row["id"]) or {}).get("route_json") or {}
    pinned = current.get("answers")
    if not pinned:
        approvals = conn.adapter.approvals_in_thread(conn)
        waiting = hitl_channels.pending_questions_for_run(hub_dir, item.get("workflow_id") or "", person.email,
                                                          approvals=approvals)
        if len(waiting) != 1:
            return False
        req = waiting[0]
        at = str(event.data.get("at") or "")
        if at.isdigit() and float(at) / 1000.0 < float(req.get("created_epoch") or _epoch(req.get("created_at"))):
            return False
        pinned = req["id"]
        store.update_delivery(hub_dir, row["id"], route_json={**current, "answers": pinned})
    outcome = hitl_channels.answer_in_thread(hub_dir, request_id=pinned, email=person.email, text=event.text,
                                             via=conn.provider, approvals=conn.adapter.approvals_in_thread(conn))
    return outcome == "answered"


# -- results back to the origin ---------------------------------------------------------------

#: how long a routed delivery is watched for its reply
REPLY_WINDOW_SECONDS = 7 * 24 * 3600


async def deliver_results(hub_dir, app=None) -> int:
    """Post the replies routed deliveries still owe. Returns how many
    deliveries finished (posted, or settled as failed or uncertain)."""
    hub_dir = Path(hub_dir)
    rows = await asyncio.to_thread(store.unreplied, hub_dir, config_lib.hub_of(hub_dir),
                                   since=time.time() - REPLY_WINDOW_SECONDS)
    done = 0
    for row in rows:
        try:
            if await asyncio.to_thread(_reply_for, hub_dir, app, row):
                done += 1
        except Exception:  # noqa: BLE001 - the next pass tries again
            log.exception("channels: posting the reply for delivery %s failed", row["id"])
    return done


def _settle_reply(hub_dir: Path, row: dict, outcome: str, thread: dict | None, account: str | None) -> bool:
    _finish(hub_dir, row["id"], "routed", None, replied=outcome)
    if thread is not None and account:
        store.release_thread(hub_dir, thread["id"], account)
    return True


def _outcome(results: list[dict]) -> str | None:
    """`posted`, `failed` or `uncertain` once the reply is settled; None to try
    again on the next pass (a rate limit, a refusal before sending)."""
    if not results:
        return "posted"
    last = results[-1]
    if replies.delivered(results):
        return "posted"
    if last["state"] == "ambiguous":
        return "uncertain"
    if last["state"] == "failed" and last.get("code") in ("not_sent", "operation_failed_before_send"):
        return None
    if last["state"] == "waiting":
        return None
    return "failed"


def _run_of(engine_db, row: dict) -> dict | None:
    """The chat run a delivery started: directly, or once its queued message
    was dispatched."""
    import sqlalchemy as sa

    from ..chat import graph as g

    route = row.get("route_json") or {}
    run_id = route.get("run_id")
    with engine_db.connect() as c:
        if not run_id and route.get("queue_item"):
            run_id = c.execute(sa.select(g.queue.c.dispatched_run_id).where(
                g.queue.c.id == route["queue_item"])).scalar()
        if not run_id:
            return None
        r = c.execute(sa.select(g.runs.c.id, g.runs.c.message_id, g.runs.c.status).where(
            g.runs.c.id == run_id)).first()
    return {"id": r[0], "message_id": r[1], "status": r[2]} if r else None


TERMINAL_RUNS = {"complete": "complete", "stopped": "stopped", "interrupted": "error", "failed": "error",
                 "error": "error"}


def _reply_for(hub_dir: Path, app, row: dict) -> bool:
    route = row.get("route_json") or {}
    thread = store.get_thread(hub_dir, row["thread_id"]) if row.get("thread_id") else None
    if thread is None:
        return _settle_reply(hub_dir, row, "no_thread", None, None)
    try:
        conn = config_lib.active(hub_dir, thread["connection_id"])
    except ChannelError:
        return False
    if route.get("target") == "chat":
        return _chat_reply(hub_dir, app, conn, thread, row)
    if route.get("target") == "work_item":
        return _work_item_reply(hub_dir, conn, thread, row)
    return _settle_reply(hub_dir, row, "none", thread, route.get("account"))


def _chat_reply(hub_dir: Path, app, conn, thread: dict, row: dict) -> bool:
    import sqlalchemy as sa

    from ..chat.store import messages

    chat = getattr(getattr(app, "state", None), "chat", None) if app is not None else None
    db = chat.engine.engine if chat is not None else store.engine(hub_dir)
    run = _run_of(db, row)
    if run is None or run["status"] not in TERMINAL_RUNS:
        return False      # queued or still running
    with db.connect() as c:
        msg = c.execute(sa.select(messages.c.text, messages.c.status).where(messages.c.id == run["message_id"])).first()
    text_out = ((msg[0] if msg else "") or "").strip()
    state = TERMINAL_RUNS[run["status"]]
    ref = f"run:{run['id']}"
    if state == "complete" and text_out:
        results = replies.post(conn, thread, kind="result", text=text_out, key=f"result:{run['id']}", ref=ref)
    elif state == "stopped":
        results = replies.post(conn, thread, kind="notice", text="Stopped before finishing.",
                               key=f"result:{run['id']}", ref=ref)
    else:
        results = replies.post(conn, thread, kind="error",
                               text=f"I could not finish this request (reply {run['message_id'][-8:]}). Try again, "
                                    "or ask an administrator to check the run.",
                               key=f"result:{run['id']}", ref=ref)
    outcome = _outcome(results)
    if outcome is None:
        return False
    if outcome == "posted" and state == "complete" and text_out and not (row.get("route_json") or {}).get("guest"):
        from . import feedback

        feedback.post_slack_prompt(conn, thread, run["id"])   # rating buttons under a finished answer only
    account = (row.get("route_json") or {}).get("account")
    convs = thread.get("conversations_json") or {}
    busy = chat is not None and any(conversation_busy(chat.engine, cid) for cid in convs.values())
    return _settle_reply(hub_dir, row, outcome, thread if not busy else None, account)


def _work_item_reply(hub_dir: Path, conn, thread: dict, row: dict) -> bool:
    from ..work_items import store as wstore

    route = row.get("route_json") or {}
    item = wstore.get_item(hub_dir, route.get("work_item_id")) if route.get("work_item_id") else None
    if item is None:
        return _settle_reply(hub_dir, row, "no_item", thread, route.get("account"))
    if item["state"] not in wstore.TERMINAL:
        return False
    if conn.adapter.customer_facing:
        # A customer gets only what a workflow sent under the write mode.
        return _settle_reply(hub_dir, row, "workflow_only", thread, route.get("account"))
    result = (item.get("result_json") or {}).get("result") if isinstance(item.get("result_json"), dict) else None
    body = _final_text(item["state"], result, item.get("error"), item["id"])
    if body is None:
        return _settle_reply(hub_dir, row, "posted_by_workflow", thread, route.get("account"))
    results = replies.post(conn, thread, kind="result" if item["state"] == "completed" else "error", text=body,
                           key=f"final:item:{item['id']}", ref=f"item:{item['id']}")
    outcome = _outcome(results)
    if outcome is None:
        return False
    return _settle_reply(hub_dir, row, outcome, thread, route.get("account"))


def _final_text(state: str, result, error: str | None, item_id: str) -> str | None:
    short = item_id[:8]
    if state == "completed":
        if isinstance(result, dict) and result.get("posted"):
            return None     # the workflow already answered in the thread
        if isinstance(result, str) and result.strip():
            return result.strip()
        if isinstance(result, dict):
            for key in ("reply", "summary", "message", "text"):
                if isinstance(result.get(key), str) and result[key].strip():
                    return result[key].strip()
        return f"Done (work {short})."
    if state == "cancelled":
        return f"Cancelled (work {short}). Anything already done is listed in the web app."
    if state == "stopped":
        return f"Stopped (work {short}). It needs a person to decide in the web app before it can continue."
    return f"This work could not finish (work {short}). An administrator can see why in the web app."


# -- recovery ----------------------------------------------------------------------------------

def _recover_stale(hub_dir: Path) -> int:
    """Deliveries claimed by a worker that died go back to accepted."""
    cutoff = time.time() - STALE_ROUTING_SECONDS
    with store.engine(hub_dir).begin() as c:
        return c.execute(text("UPDATE hz_channel_deliveries SET status='accepted', updated=:t WHERE "
                              "status='routing' AND updated < :c"), {"t": time.time(), "c": cutoff}).rowcount
