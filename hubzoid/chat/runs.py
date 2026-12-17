"""Runs: each assistant reply is a server task that outlives the HTTP request.

``RunManager.start`` begins a reply as an asyncio task on the bridge's event
loop. The task:

  * counts in the bridge's in-flight gauge (the scheduler's idle gate),
  * binds the conversation's per-chat folder (``store.chat_key``) as the chat
    scope (``_request_ctx.chat_scope``), so its tools read its uploads and write
    its artifacts, and the signed-in person as the caller
    (``access.identity_scope``, surface ``web``),
  * iterates ``runtime.stream_events(prompt)`` through a ``MessageBuilder``,
    handing every UI stream chunk to the subscribers (the SSE response that
    started it; a subscriber that goes away never stops the run),
  * keeps the assistant message current in the store: 'running' from the
    start, content written at most about once a second and at every tool
    event, then 'complete', 'cancelled' or 'error',
  * records one usage row like the bridge's own chat turns (surface ``web``).

``cancel(message_id)`` stops a reply; the partial content is kept. When the
bridge starts, replies of its hub still marked 'running' belong to a process
that is gone: ``sweep`` marks them failed.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator

from .. import _request_ctx, access, run_events
from ..access import run_identity
from ..run_events import Notice, ToolCall, ToolResult
from .stream import DONE, KEEPALIVE, MessageBuilder, encode

log = logging.getLogger("hubzoid.chat.runs")

INTERRUPTED = "Interrupted when the server restarted."
PERSIST_INTERVAL = 1.0
KEEPALIVE_SECONDS = 15.0
_END = object()


def _error_info(error: BaseException | None) -> dict:
    """For usage telemetry: the failing exception's class name (or "other")
    and where in Hubzoid's code it surfaced. Never its message, and the
    exception itself is not kept."""
    if error is None:
        return {}
    from ..telemetry import schema

    where, line = schema.error_location(error)
    return {"error_class": schema.error_type(error), "error_where": where, "error_line": line}


@dataclass
class Run:
    message_id: str
    conversation_id: str
    chat_key: str
    owner_id: str
    email: str
    builder: MessageBuilder
    loop: asyncio.AbstractEventLoop
    started: float
    task: asyncio.Task | None = None
    status: str = "running"
    history: list = field(default_factory=list)
    subscribers: set = field(default_factory=set)
    last_persist: float = 0.0
    # True once the stream has ended for subscribers ('finish' sent).
    closed: bool = False
    done: asyncio.Event = field(default_factory=asyncio.Event)
    # The engine's run record (``hubzoid.chat.engine``): its id, branch and lease fence.
    run_id: str | None = None
    branch_id: str | None = None
    fence: int = 0
    on_update: Any = None     # (run) -> None after each published chunk
    on_finish: Any = None     # async (run, status, error) after the reply is saved
    session_slot: Any = None  # _request_ctx.SessionSlot: the runtime's own session
    guard: Any = None         # () -> "ok" | "cancel" | "lost" (engine.run_state), checked at checkpoints
    fenced_out: bool = False  # the branch lease is gone: nothing more is written for this run
    error_info: dict = field(default_factory=dict)  # why the reply failed, for usage telemetry
    tool_calls: int = 0  # tool calls the reply made, for usage telemetry
    # What signed the request in: "session", "api_key" or "local", and a key's agent limit.
    credential: str = "session"
    credential_id: str = ""
    key_hubs: tuple | None = None

    @property
    def finished(self) -> bool:
        return self.status != "running"


def web_identity(hub_dir, email: str):
    """The caller of a web app turn: the signed-in person, their groups."""
    try:
        groups = access.effective_groups(hub_dir, email=email, surface="web", header_groups=None)
    except Exception:  # noqa: BLE001 — no groups is the fail-closed default
        log.warning("chat: group lookup failed for a web turn", exc_info=True)
        groups = set()
    return access.Identity.make(user=email, groups=groups, surface="web")


def _admit(hub_dir, run) -> dict | None:
    """The reply's run identity (``access.run_identity``): the signed-in person
    in the chat window, the owner of the API key that sent it, or a person an
    embedding app vouched for (no account: ``acts_as`` is their app subject)."""
    if run.credential == "app":
        return run_identity.admit_or_refuse(
            hub_dir, run_kind="chat", run_id=run.message_id, acts_as_email=run.email,
            requested_by=run.email, requested_by_kind="app", started_from="app",
            origin_id=run.conversation_id, person_present=True,
            credential_kind="app", credential_id=run.credential_id)
    from ..channels import open_mode, router as channel_router

    if run.credential == open_mode.GUEST_CREDENTIAL:
        # A Slack guest under open mode: no account (``acts_as`` stays empty).
        # A guest made from an account records it in ``scope``; the credential
        # id stored is the connection alone (the column holds 64 characters).
        cid, account_id = open_mode.parse_guest_credential(run.credential_id)
        return run_identity.admit_or_refuse(
            hub_dir, run_kind="chat", run_id=run.message_id, acts_as_email=None,
            requested_by=run.email, requested_by_kind="slack_guest", started_from=open_mode.GUEST_SURFACE,
            origin_id=run.conversation_id, person_present=False,
            credential_kind=run.credential, credential_id=cid,
            scope={"guest_of_account": account_id} if account_id else None)
    if run.credential == channel_router.CHANNEL_CREDENTIAL:
        provider = channel_router.parse_channel_credential(run.credential_id)[0]
        return run_identity.admit_or_refuse(
            hub_dir, run_kind="chat", run_id=run.message_id, acts_as_id=run.owner_id, acts_as_email=run.email,
            started_from=provider or "channel", origin_id=run.conversation_id, person_present=False,
            credential_kind=run.credential, credential_id=run.credential_id)
    from ..auth import automated

    via_key = automated(run.credential)
    return run_identity.admit_or_refuse(
        hub_dir, run_kind="api" if via_key else "chat", run_id=run.message_id,
        acts_as_id=run.owner_id, acts_as_email=run.email, started_from="api" if via_key else "chat",
        origin_id=run.conversation_id, person_present=not via_key,
        credential_kind=run.credential, credential_id=run.credential_id,
        scope={"hubs": list(run.key_hubs)} if run.key_hubs is not None else None)


def _count_message(hub_dir, run, attached: bool) -> None:
    """The anonymous ``message_sent`` count (docs/telemetry.md), before any
    answer. Only where it came from and whether it carried a file; never the
    message. Returns at once and never raises."""
    if hub_dir is None:
        return
    try:
        import os

        from .. import telemetry
        from ..auth import automated
        from ..channels import open_mode, router as channel_router

        surface = "web"
        if run.credential == channel_router.CHANNEL_CREDENTIAL:
            surface = channel_router.parse_channel_credential(run.credential_id)[0] or "web"
        elif run.credential == open_mode.GUEST_CREDENTIAL:
            surface = "slack"
        elif run.credential == "app" or automated(run.credential):
            surface = "api"
        telemetry.message_sent(Path(hub_dir), surface=surface, model=os.environ.get("MODEL"),
                               attachments=attached)
    except Exception:  # noqa: BLE001 - usage counts never stop a reply
        pass


class RunManager:
    """The replies this bridge is writing."""

    def __init__(self, ctx):
        self.ctx = ctx
        self._runs: dict[str, Run] = {}
        self._claimed: set[str] = set()

    # -- lookup ------------------------------------------------------------------
    def active(self, message_id: str) -> Run | None:
        run = self._runs.get(message_id)
        return run if run is not None and not run.finished else None

    def active_in(self, conversation_id: str) -> Run | None:
        return next((r for r in list(self._runs.values())
                     if r.conversation_id == conversation_id and not r.finished), None)

    def claim(self, conversation_id: str) -> bool:
        """Reserve the conversation for one new reply (no await between the
        check and the reservation). False when a reply is already being written."""
        if conversation_id in self._claimed or self.active_in(conversation_id) is not None:
            return False
        self._claimed.add(conversation_id)
        return True

    def release(self, conversation_id: str) -> None:
        self._claimed.discard(conversation_id)

    # -- start -------------------------------------------------------------------
    def active_runs(self) -> list[Run]:
        return [r for r in list(self._runs.values()) if not r.finished]

    def busy(self) -> bool:
        """A reply is being written, or is done and still saving its end."""
        return any(not r.closed for r in list(self._runs.values()))

    def start(self, *, conversation_id: str, chat_key: str, message_id: str, prompt: str, user,
              title: str | None = None, run_id: str | None = None, branch_id: str | None = None,
              fence: int = 0, prefix: list | None = None, on_update=None, on_finish=None,
              session_slot=None, guard=None, attached: bool = False, new_message: bool = True) -> Run:
        """Begin writing ``message_id`` (already stored as 'running'). Must be
        called on the event loop, with the conversation claimed. ``chat_key``
        is the conversation's ``store.chat_key``, the run's chat scope.
        ``new_message``: the reply answers a message the person just sent or
        edited (counted as ``message_sent``), not a regenerate, continue or
        comparison of one already counted."""
        builder = MessageBuilder(message_id, conversation_id,
                                 show_tools=getattr(self.ctx.settings, "show_tools", "compact") != "off")
        if prefix:
            builder.seed(prefix)
        run = Run(message_id=message_id, conversation_id=conversation_id, chat_key=chat_key,
                  owner_id=user.id, email=user.email, builder=builder,
                  credential=getattr(user, "credential", "session") or "session",
                  credential_id=getattr(user, "credential_id", "") or "",
                  key_hubs=getattr(user, "hubs", None),
                  loop=asyncio.get_running_loop(), started=time.monotonic(), run_id=run_id,
                  branch_id=branch_id, fence=fence, on_update=on_update, on_finish=on_finish,
                  session_slot=session_slot, guard=guard)
        self._runs[message_id] = run
        if new_message:
            _count_message(self.ctx.hub_dir, run, attached)
        self._publish(run, builder.start())
        if title:
            self._publish(run, builder.title(title))
        run.task = asyncio.create_task(self._execute(run, prompt), name=f"hubzoid-reply-{message_id}")
        return run

    # -- subscribers -------------------------------------------------------------
    def subscribe(self, run: Run) -> asyncio.Queue:
        """A queue of every chunk of the run so far and to come, then an end mark."""
        queue: asyncio.Queue = asyncio.Queue()
        for chunk in run.history:
            queue.put_nowait(chunk)
        # Closed, not finished: a run is finished while its end is being saved,
        # and its 'finish' chunk goes out only after that.
        if run.closed:
            queue.put_nowait(_END)
        else:
            run.subscribers.add(queue)
        return queue

    def unsubscribe(self, run: Run, queue: asyncio.Queue) -> None:
        run.subscribers.discard(queue)

    async def sse(self, run: Run, queue: asyncio.Queue | None = None) -> AsyncIterator[bytes]:
        """The run as an SSE body: its chunks, keep-alive comments while idle,
        then ``data: [DONE]``. Closing it only unsubscribes."""
        queue = queue if queue is not None else self.subscribe(run)
        try:
            while True:
                try:
                    chunk = await asyncio.wait_for(queue.get(), timeout=KEEPALIVE_SECONDS)
                except asyncio.TimeoutError:
                    yield KEEPALIVE
                    continue
                if chunk is _END:
                    break
                yield encode(chunk)
            yield DONE
        finally:
            self.unsubscribe(run, queue)

    def _publish(self, run: Run, chunks: list[dict]) -> None:
        for chunk in chunks:
            run.history.append(chunk)
            for queue in list(run.subscribers):
                queue.put_nowait(chunk)
        if chunks and run.on_update is not None:
            try:
                run.on_update(run)
            except Exception:  # noqa: BLE001 - observers never break the reply
                log.warning("chat: live update for %s failed", run.message_id, exc_info=True)

    def title_ready(self, conversation_id: str, title: str) -> None:
        """A generated title (called from any thread): tell the live reply's
        subscribers, if the reply is still being written."""
        for run in list(self._runs.values()):
            if run.conversation_id != conversation_id or run.closed:
                continue
            try:
                run.loop.call_soon_threadsafe(self._publish_title, run, title)
            except RuntimeError:  # the loop is closed; nobody is listening
                pass

    def _publish_title(self, run: Run, title: str) -> None:
        # Until 'finish' goes out (a reply being saved still takes a title).
        if not run.closed:
            self._publish(run, run.builder.title(title))

    # -- cancel ------------------------------------------------------------------
    async def cancel(self, message_id: str) -> bool:
        """Stop a reply being written here. False when there is none."""
        run = self.active(message_id)
        if run is None or run.task is None:
            return False
        try:
            same_loop = asyncio.get_running_loop() is run.loop
        except RuntimeError:
            same_loop = False
        if same_loop:
            run.task.cancel()
        else:
            run.loop.call_soon_threadsafe(run.task.cancel)
        return True

    async def shutdown(self, timeout: float = 10.0) -> None:
        """Stop every reply (the bridge is stopping) and wait for them to be saved,
        a reply already done too: until its end is recorded, its run stays open
        and is recorded as interrupted after the restart."""
        pending = [r for r in self._runs.values() if r.task is not None and not r.task.done()]
        for run in pending:
            if not run.finished:
                run.task.cancel()
        if pending:
            await asyncio.wait([r.task for r in pending], timeout=timeout)

    # -- the run -----------------------------------------------------------------
    async def _execute(self, run: Run, prompt: str) -> None:
        ctx = self.ctx
        status = "complete"
        usage: dict = {}
        identity = None
        if ctx.inflight is not None:
            ctx.inflight.enter()
        try:
            from ..embed import scope as app_scope

            from ..channels import open_mode, router as channel_router

            caller = None
            if run.credential == open_mode.GUEST_CREDENTIAL:
                # Access from open mode alone, decided now from the current
                # setting. Turned off, or the account the guest came from
                # blocked or turned off since: the reply doesn't run at all
                # (an answer without tools would still use the conversation).
                try:
                    limit = await asyncio.to_thread(open_mode.guest_access, ctx.hub_dir, run.credential_id)
                    why = open_mode.GUEST_ENDED
                except open_mode.GuestCheckUnavailable:
                    limit, why = None, open_mode.GUEST_UNAVAILABLE
                if limit is None:
                    status = "error"
                    self._publish(run, run.builder.fail(why))
                    return
                record = await asyncio.to_thread(_admit, ctx.hub_dir, run)
                identity = await asyncio.to_thread(open_mode.guest_identity, ctx.hub_dir, run.credential_id,
                                                   run.owner_id, record_id=record.get("id"))
            elif run.credential == "app":
                # A person an embedding app vouched for: access from the app's
                # limit and their token, held only for this reply.
                caller = app_scope.take(run.conversation_id, run.owner_id)
                record = await asyncio.to_thread(_admit, ctx.hub_dir, run)
                identity = app_scope.run_identity(caller, run.email, record_id=record.get("id"))
            else:
                identity = await asyncio.to_thread(web_identity, ctx.hub_dir, run.email)
                record = await asyncio.to_thread(_admit, ctx.hub_dir, run)
                gate = "web"
                if run.credential == channel_router.CHANNEL_CREDENTIAL:
                    gate = channel_router.parse_channel_credential(run.credential_id)[1]
                identity = run_identity.identity(record, gate, identity.groups)
            with _request_ctx.chat_scope(run.chat_key), access.identity_scope(identity), \
                    app_scope.token_scope(ctx.hub_dir, caller), \
                    _request_ctx.native_session_scope(run.session_slot):
                stream = run_events.stream_items(ctx.runtime, prompt)
                first_text = None  # when the answer itself started, not a tool or thinking event
                try:
                    async for item in stream:
                        if first_text is None and isinstance(item, str) and item.strip():
                            first_text = time.monotonic()
                        chunks = run.builder.feed(item)
                        if chunks:
                            self._publish(run, chunks)
                        if isinstance(item, Notice) and item.kind == "error":
                            status = "error"
                            run.error_info = _error_info(getattr(ctx.runtime, "last_error", None))
                        if isinstance(item, ToolCall):
                            run.tool_calls += 1
                        await self._checkpoint(run, force=isinstance(item, (ToolCall, ToolResult)))
                finally:
                    await run_events.aclose(stream)
                    usage = _request_ctx.drain_usage()
                    if first_text is not None:
                        usage["first_token_ms"] = int((first_text - run.started) * 1000)
        except asyncio.CancelledError:
            status = "cancelled"
            task = asyncio.current_task()
            if task is not None and hasattr(task, "uncancel"):
                task.uncancel()
        except Exception as exc:  # noqa: BLE001 — the reply fails, the bridge does not
            log.exception("chat: reply %s failed", run.message_id)
            status = "error"
            run.error_info = _error_info(exc)
            self._publish(run, run.builder.fail(f"{type(exc).__name__}: {exc}"))
        finally:
            if ctx.inflight is not None:
                ctx.inflight.leave()
            await self._finish(run, status, usage, identity)

    async def _checkpoint(self, run: Run, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - run.last_persist < PERSIST_INTERVAL:
            return
        run.last_persist = now
        if run.guard is not None:
            try:
                state = await asyncio.to_thread(run.guard)
            except Exception:  # noqa: BLE001 - an unknown state is checked again next time
                log.warning("chat: could not check the lease of %s", run.message_id, exc_info=True)
                state = "ok"
            if state == "lost":
                # Another worker owns the branch now: write nothing more, stop.
                run.fenced_out = True
                raise asyncio.CancelledError
            if state == "cancel":
                raise asyncio.CancelledError
        try:
            await asyncio.to_thread(self.ctx.store.update_message, run.message_id,
                                    content=run.builder.snapshot(), text=run.builder.plain_text())
        except Exception:  # noqa: BLE001 — the final save retries; the reply goes on
            log.warning("chat: could not save progress of %s", run.message_id, exc_info=True)

    async def _finish(self, run: Run, status: str, usage: dict, identity) -> None:
        chunks = run.builder.finish(status)
        run.status = status
        duration_ms = int((time.monotonic() - run.started) * 1000)
        error = run.builder.error if status == "error" else None
        summary = {k: usage.get(k) for k in ("input_tokens", "output_tokens", "cost_usd", "model")
                   if usage.get(k) is not None}
        summary["duration_ms"] = duration_ms
        if error is not None and run.builder.error_kind:
            summary["error_kind"] = run.builder.error_kind  # returned as the message's error_kind
        try:
            # Save (and count) before the stream ends, so a client that reloads
            # on 'finish' reads the final message.
            try:
                await asyncio.to_thread(self._save_final, run, status, error,
                                        usage.get("model"), summary)
            except Exception:  # noqa: BLE001
                log.exception("chat: could not save the end of %s", run.message_id)
            await self._record_usage(run, status, usage, identity)
            # The engine records the end and frees the branch before 'finish'
            # goes out, so a client that sends again at once finds it free.
            if run.on_finish is not None:
                try:
                    await run.on_finish(run, status, error)
                except Exception:  # noqa: BLE001 - the reply is saved; its end is recovered later
                    log.exception("chat: could not finish run %s", run.run_id or run.message_id)
        finally:
            self._publish(run, chunks)
            run.closed = True
            for queue in list(run.subscribers):
                queue.put_nowait(_END)
            run.subscribers.clear()
            self._runs.pop(run.message_id, None)
            self._claimed.discard(run.conversation_id)
            run.done.set()

    def _save_final(self, run: Run, status: str, error: str | None, model: str | None,
                    summary: dict) -> None:
        if not run.fenced_out and run.guard is not None and run.guard() == "lost":
            run.fenced_out = True
        if run.fenced_out:
            log.warning("chat: %s lost its branch lease; its end is not saved", run.message_id)
            return
        store = self.ctx.store
        store.update_message(run.message_id, content=run.builder.snapshot(),
                             text=run.builder.plain_text(), status=status, error=error,
                             model=model, usage=summary)
        store.touch(run.conversation_id)

    async def _record_usage(self, run: Run, status: str, usage: dict, identity) -> None:
        from .. import server

        raw = dict(usage)
        raw["tool_calls"] = run.tool_calls
        if status == "cancelled":
            raw["status"] = "cancelled"
        elif status == "error":
            raw["status"] = "error"
            if run.builder.error_kind:
                raw["error_kind"] = run.builder.error_kind  # a fixed name, for usage telemetry
            elif run.error_info.get("error_class"):
                raw["error_class"] = run.error_info["error_class"]
            for key in ("error_where", "error_line"):
                if run.error_info.get(key) is not None:
                    raw[key] = run.error_info[key]
        if identity is None:
            identity = access.Identity.make(user=run.email, surface="web")
        from ..channels import router as channel_router

        if run.credential == channel_router.CHANNEL_CREDENTIAL:
            # Usage counts it under its channel ("By channel"); the access gate
            # kept its own surface for the run itself.
            import dataclasses

            provider = channel_router.parse_channel_credential(run.credential_id)[0]
            if provider:
                identity = dataclasses.replace(identity, surface=provider)
        try:
            await server._record_turn(self.ctx.hub_dir, identity, run.conversation_id, raw, run.started)
        except Exception:  # noqa: BLE001 — usage is telemetry
            log.warning("chat: usage row for %s not recorded", run.message_id, exc_info=True)

    # -- restart -----------------------------------------------------------------
    def sweep(self) -> int:
        """Mark this hub's replies left 'running' by a previous process as failed."""
        try:
            count = self.ctx.store.sweep_running(self.ctx.hub, error=INTERRUPTED)
        except Exception:  # noqa: BLE001 — never block the bridge start
            log.warning("chat: could not check for interrupted replies", exc_info=True)
            return 0
        if count:
            log.info("chat: %d interrupted repl%s marked failed", count, "y" if count == 1 else "ies")
        return count
