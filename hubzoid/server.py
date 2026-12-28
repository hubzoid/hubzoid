"""FastAPI bridge — exposes an OpenAI-compatible HTTP API in front of a Runtime.

Endpoints:
  GET  /healthz                          liveness probe
  GET  /v1/models                        [{ id, object, created, owned_by }]
  POST /v1/chat/completions              streaming SSE (OpenAI shape) + non-stream
  GET  /artifacts/{chat_id}/{filename}   download a file the agent wrote
  POST /v1/files                         a channel's upload (bridge key): one file, its id

The bridge is built around a single Runtime per process (one hub). The
Runtime is selected based on `MODEL` in <hub>/.env — see `hubzoid/runtime.py`.

Per-chat scoping. Each `/v1/chat/completions` request derives a chat id
(from `body.chat_id`, `body.metadata.chat_id`, the `X-Hubzoid-Chat-Id`
header, the OpenAI `body.user` field, or a hash fallback) and stores it
in a ContextVar so `write_artifact` and `read_upload` resolve their
directory per chat instead of per process. A message's files are file parts
naming a file id from `POST /api/chat/files` (`hubzoid.attachments`): each is
attached to the chat's uploads dir, its note joins that message, and its
images go to the runtime as a list. Base64 data URLs are refused.
"""
from __future__ import annotations

import asyncio

import hashlib
import json
import logging
import mimetypes
import os
import time
import uuid
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import quote, unquote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from . import _request_ctx, attachments
from . import _signing
from . import access
from . import browser as browser_lib
from . import memory as memlib
from . import runtime as runtime_lib
from . import settings as settingslib

log = logging.getLogger("hubzoid.server")


def _hub_dir() -> Path:
    p = os.environ.get("HUBZOID_HUB_DIR")
    if not p:
        raise RuntimeError("HUBZOID_HUB_DIR is not set. The bridge needs to know which hub to serve.")
    return Path(p).resolve()


def _readiness(hub_dir: Path) -> dict[str, str]:
    """The database, its schema and this process's workflow role. Never raises."""
    from sqlalchemy import text as _text

    from . import db as _db
    from . import migrations as _migrations

    out: dict[str, str] = {}
    try:
        engine = _db.operational_engine(hub_dir)
        with engine.connect() as conn:
            conn.execute(_text("SELECT 1"))
        out["database"] = "ok"
    except Exception:  # noqa: BLE001 - not ready, said plainly
        log.warning("readyz: the database does not answer", exc_info=True)
        return {"database": "unreachable", "schema": "unknown"}
    try:
        # Both stores this bridge upgraded at start: the shared operational one
        # and the hub's own. "newer": a newer Hubzoid migrated it during a
        # rolling upgrade and says this version keeps working on it, which is
        # ready like "ok". The worse of the two is reported.
        states = [_migrations.state(engine, "operational"),
                  _migrations.state(_db.engine_for(hub_dir), "hub")]
        worst = next((s for s in ("incompatible", "behind", "newer") if s in states), "current")
        out["schema"] = "ok" if worst == "current" else worst
    except Exception:  # noqa: BLE001
        out["schema"] = "unknown"
    try:
        from .workflows import boot as _boot
        from .workflows import runtime as _wf

        # Standby: another process owns this hub's workflows; this one serves chat.
        out["workflows"] = ("owner" if _wf._OWNER is not None
                            else "standby" if _boot.schedules_enabled() else "off")
    except Exception:  # noqa: BLE001
        out["workflows"] = "unknown"
    return out


class _ClientAddress:
    """Remember each request's client address for audit records
    (``_request_ctx.get_client``). Pure ASGI, so streamed answers keep it."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        from . import _request_ctx

        client = scope.get("client")
        token = _request_ctx.set_client(str(client[0])[:64] if client else None)
        try:
            return await self.app(scope, receive, send)
        finally:
            _request_ctx._current_client.reset(token)


def _is_loopback_peer(host: str) -> bool:
    """A loopback peer, also as an IPv4-mapped IPv6 address (a bridge bound to
    ``::``); ``testclient`` is Starlette's test client."""
    import ipaddress

    if host in ("localhost", "testclient"):
        return True
    try:
        ip = ipaddress.ip_address((host or "").split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    return ip.is_loopback or bool(mapped and mapped.is_loopback)


def build_app() -> FastAPI:
    from . import supervisor as _supervisor

    _supervisor.watch_parent()  # no orphan holding the port if `hubzoid run` is killed
    hub_dir = _hub_dir()
    settings = settingslib.load(hub_dir)
    from . import logs

    logs.configure()  # HUBZOID_LOG_FORMAT, and audit lines on the output (HUBZOID_AUDIT)
    logging.getLogger("alembic").setLevel(
        logging.DEBUG if settings.log_level.lower() == "debug" else logging.WARNING)
    # A hub in a gateway's deployment serves only in the mode and sign-in the
    # gateway recorded; settings that disagree stop the bridge before it serves.
    from . import appmode

    conflicts = appmode.deployment_conflicts(hub_dir)
    if conflicts:
        raise RuntimeError(" ".join(conflicts))
    # The rest of the retired Open WebUI settings change nothing; name them, as
    # `hubzoid run` and `hubzoid doctor` do, for a bridge started on its own.
    for retired in appmode.retired_settings(hub_dir):
        if not retired.fatal:
            # Named with the hub: behind a gateway every bridge logs to one place.
            log.warning("%s: %s is an Open WebUI setting Hubzoid 2.0 no longer uses. %s",
                        Path(hub_dir).name, retired.name, retired.advice)
    # Bring Hubzoid's own tables to the current schema before serving anything;
    # a schema this version can't use stops the bridge here, loudly.
    from . import db as dblib
    from . import migrations

    migrations.upgrade(dblib.operational_engine(hub_dir), "operational")
    migrations.upgrade(dblib.engine_for(hub_dir), "hub")
    # Second phase: secrets stored in the Console fill the keys no operator
    # source sets, read once now and never changed while serving.
    from .secretstore import layer as secret_layer

    secret_layer.enable(hub_dir)
    settings = settingslib.load(hub_dir)
    rt = runtime_lib.build(hub_dir)

    # Model label shown in /v1/models. Falls back to the runtime's name
    # (which itself defaults to the main agent's name).
    model_label = settings.model_label or _slugify(rt.name)
    api_keys = set(settings.bridge_api_keys)
    if "dev" in api_keys and os.environ.get("HUBZOID_GATEWAY") != "1":  # a gateway says it once, for all hubs
        log.warning(
            "BRIDGE_API_KEYS includes the public default key 'dev'. Set a random "
            "key in the hub's .env for any shared or deployed install."
        )

    # In-flight chat counter: the scheduler's idle gate. Scheduled tasks only
    # start when no chat request is being served (they then run concurrently
    # with whatever arrives next — the gate is at start, not for the duration).
    inflight = _InFlight()

    # Hosted MCP surface (MCP_SERVER=true): external clients bring their own
    # model and use this hub's tools/knowledge, authenticated per-user. Mounted as a root sub-app below; its lifespan (the
    # Streamable HTTP session manager) is composed into ours.
    mcp_app = None
    if settings.mcp_server:
        from . import mcp_server as mcp_server_lib
        mcp_app = mcp_server_lib.build_mcp_app(hub_dir, settings=settings)

    from contextlib import asynccontextmanager

    from . import scheduler as scheduler_lib

    # Shared browser sidecar (HUBZOID_BROWSER=true). Inert otherwise. Started
    # BEFORE rt.aopen() so the auto-injected `playwright` MCP server has a live
    # endpoint to connect to; stopped after rt.aclose().
    browser_mgr = browser_lib.build(settings)

    @asynccontextmanager
    async def _lifespan(app: FastAPI):
        # Connect MCP servers here, in the long-lived lifespan task, so the
        # connection is opened and closed in the SAME task (request handlers
        # run in their own tasks and only *use* the servers). Connecting per
        # request instead raises ClosedResourceError / cancel-scope errors.
        await browser_mgr.start()
        await rt.aopen()
        # All scheduled work runs on the hub's DBOS engine: markdown
        # schedule/*.md tasks and scheduled evals (whenever their files exist)
        # and code workflows (when the box is marked: HUBZOID_SCHEDULES /
        # gateway). The engine starts first; the markdown scheduler then decides
        # when each task is due and queues it there. hub.call_llm/call_agent/
        # call_jev reach this hub's runtime through the seams below.
        from . import runtime as _agent_rt
        from .workflows import boot as wf_boot
        from .workflows import context as wf_ctx
        wf_ctx.configure(
            llm=lambda spec, hub_dir=None, subject=None: _agent_rt.complete_once(hub_dir, spec, subject=subject),
            agent=lambda task, hub_dir=None, subject=None: _agent_rt.run_once(hub_dir, task, subject=subject),
            jev=lambda spec, hub_dir=None, subject=None: _agent_rt.jev_once(hub_dir, spec, subject=subject),
        )
        wf_dispatcher = await wf_boot.start(hub_dir)
        app.state.workflows = wf_dispatcher
        from .workflows import runtime as _wf_runtime
        from . import drain as _drain
        sched = scheduler_lib.Scheduler(hub_dir, is_busy=lambda: inflight.busy() or _drain.active())
        if _wf_runtime._LAUNCHED or wf_dispatcher is not None:
            # Also while the engine waits for ownership: a slot that cannot be
            # queued yet is not stamped, so it fires once the engine is back.
            sched.start()   # no-op when <hub>/schedule/ is empty or disabled
        elif wf_boot.markdown_work(hub_dir):
            log.error("scheduled markdown tasks are not running: the workflow engine "
                      "did not start (see the error above)")
        app.state.scheduler = sched
        chat_ctx = getattr(app.state, "chat", None)
        from .hitl import routes as hitl_routes
        hitl_task = asyncio.create_task(hitl_routes.recovery_loop(chat_ctx)) if chat_ctx is not None else None
        from . import backup_schedule

        backup_task = asyncio.create_task(backup_schedule.loop(hub_dir))  # weekly by default
        try:  # people erased before a restore stay erased: before the hub serves anyone
            from .signals import erase as _erase

            await asyncio.to_thread(_erase.apply_ledger, hub_dir)
        except Exception:
            # Serving now could bring back data an erasure removed: stop instead.
            log.exception("erase: could not apply the erasure list; the hub will not start until it can")
            raise
        if chat_ctx is not None:
            from .hub_changes import service as hub_changes

            try:  # a hub change a crash left half applied: finish it, one commit
                await asyncio.to_thread(hub_changes.recover, hub_dir)
            except Exception:  # noqa: BLE001
                log.exception("hub changes: recovery failed")
        from .learnings import maintenance as learning_maintenance
        # Publish recovery, runtime refresh after approved instruction learnings, expiry, Dreaming schedule.
        learning_task = asyncio.create_task(learning_maintenance.loop(hub_dir, chat_ctx))
        from .sandbox import service as sandbox_service
        reaper_task = asyncio.create_task(sandbox_service.reaper_loop(hub_dir))  # idle when sandboxes are off
        reload_task = None
        if chat_ctx is not None:
            # Published instructions rebuild the chat's runtime here, in this
            # long-lived task (open and close in one task), not in a request.
            from .chat.authoring_routes import runtime_reloader
            reload_task = asyncio.create_task(runtime_reloader(chat_ctx, hub_dir, rt, inflight.busy))
        # Channels: route provider deliveries saved before a restart, post
        # replies that were due, and start Socket Mode or mailbox transports.
        from .channels import router as channel_router
        try:
            await channel_router.start(app, hub_dir)
        except Exception:  # noqa: BLE001 - channels never stop the bridge from serving
            log.exception("channels: could not start routing")
        # Anonymous usage counts (docs/telemetry.md): its own daemon thread,
        # so it never touches a request or holds up a shutdown.
        from .telemetry import hub as _telemetry_hub
        telemetry_loop = _telemetry_hub.HubLoop(hub_dir)
        telemetry_loop.start()
        _count_stop_on_signal(telemetry_loop)
        try:
            if mcp_app is not None:
                # Without this the MCP session manager never starts and
                # every /mcp request 500s (the documented FastMCP mounting
                # pitfall).
                async with mcp_app.lifespan(mcp_app):
                    yield
            else:
                yield
        finally:
            telemetry_loop.stop()
            backup_task.cancel()
            learning_task.cancel()
            reaper_task.cancel()
            try:
                await reaper_task
            except asyncio.CancelledError:
                pass
            if reload_task is not None:
                reload_task.cancel()
                try:
                    await reload_task
                except asyncio.CancelledError:
                    pass
            if hitl_task is not None:
                hitl_task.cancel()
            await channel_router.stop()
            if wf_dispatcher is not None:
                await wf_dispatcher.stop()
            await sched.stop()
            await rt.aclose()
            await browser_mgr.stop()
            # hub_stopped was queued first; give it up to two seconds to go
            # out, off the event loop. The exit hook alone can be cut short
            # when the server process is stopped from outside.
            await asyncio.to_thread(telemetry_loop.drain)

    from . import __version__

    app = FastAPI(title="Hubzoid API", version=__version__, lifespan=_lifespan)
    app.state.runtime = rt
    from .read_once import ReadOnce

    # Every request reads each shared thing once (hubzoid#207): see read_once.
    # Added first, so it is the innermost layer: its scope closes when the
    # endpoint itself starts the response, before a streamed body runs.
    app.add_middleware(ReadOnce)
    app.add_middleware(_ClientAddress)
    from . import openapi_doc

    openapi_doc.install(app)   # only the public API, on every schema address

    # In-bridge OTLP normalize intercept (opt-in, claude-local only). When on,
    # the `claude` subprocess exports OTel to this loopback route instead of
    # straight to the backend; we rename Claude Code's non-standard token attrs
    # to the gen_ai.usage.* names Langfuse maps and promote the user to
    # span user.id, then forward. This makes cost + per-user work on claude-local
    # with NO separate collector process. See hubzoid.otel / docs/OBSERVABILITY.md.
    from . import otel as otellib
    from .factory_claude import ClaudeRuntime
    if settings.otel_normalize and settings.otel_endpoint and isinstance(rt, ClaudeRuntime):
        import httpx
        from fastapi import Response

        _otel_forward_url = settings.otel_endpoint.rstrip("/") + "/v1/traces"
        _otel_headers = otellib.with_langfuse_headers(
            otellib.parse_otlp_headers(os.environ.get("OTEL_EXPORTER_OTLP_HEADERS")),
            settings.otel_endpoint)

        @app.post("/otel/v1/traces")
        async def _otel_intercept(request: Request):
            # Only the claude subprocess on this machine sends here (the
            # edge never routes it): anyone else reaching the bridge port
            # gets a 404, and a batch is bounded in size.
            if not _is_loopback_peer(request.client.host if request.client else ""):
                raise HTTPException(status_code=404, detail="not found")
            raw = bytearray()
            async for chunk in request.stream():
                raw += chunk
                if len(raw) > otellib.MAX_OTLP_BYTES:
                    return Response(status_code=413)
            raw = bytes(raw)
            gzipped = request.headers.get("content-encoding", "").lower() == "gzip"
            try:
                async with httpx.AsyncClient(timeout=10.0) as http:
                    status = await otellib.forward_otlp(
                        raw, forward_url=_otel_forward_url, headers=_otel_headers,
                        client=http, gzipped=gzipped,
                    )
                # The upstream (Langfuse) rejecting the batch is silent otherwise
                # — surface it, since it means traces/cost won't appear.
                if status >= 300:
                    log.warning("otel forward -> %s rejected batch: HTTP %s",
                                _otel_forward_url, status)
            except Exception as exc:  # noqa: BLE001 — telemetry is best-effort
                log.warning("otel normalize/forward dropped a batch: %s", exc)
            # Always 200: an OTLP exporter retries non-2xx, and telemetry must
            # never back-pressure or crash the turn that produced it.
            return Response(status_code=200)

    def _auth(request: Request, *, personal: bool = False) -> None:
        """The bridge's own keys, or (``personal``: the chat API only) a
        person's API key. Files, uploads and artifacts take bridge keys only:
        a person's key reaches them through the chat API's own checks."""
        auth = request.headers.get("authorization", "")
        token = auth.removeprefix("Bearer ").strip() if auth.lower().startswith("bearer ") else ""
        machine = token.count(".") == 2 and token not in api_keys
        if machine and hub_dir is not None:
            from .auth.sessions import app_bearer

            if not app_bearer(request, hub_dir):
                raise HTTPException(status_code=401, detail="invalid api key")
        if (token.startswith("hzp_") or machine) and not personal:
            raise HTTPException(status_code=401, detail="invalid api key")
        if (token.startswith("hzp_") or machine) and hub_dir is not None:
            # A person's own API key: the call runs as them, within the key's
            # limits (``hubzoid.auth.api_keys``), not as the trusted front.
            from .auth import sessions as sessionlib

            user = sessionlib.resolve(request, hub_dir)
            if user is None:
                raise HTTPException(status_code=401, detail="invalid api key")
            request.state.hz_key_user = user
            return
        if token not in api_keys:
            raise HTTPException(status_code=401, detail="invalid api key")

    # Route dependencies: the key checks the handlers made first. Async, so
    # they run on the event loop just as the inline calls did.
    async def bridge_key(request: Request) -> None:
        _auth(request)

    async def chat_key(request: Request) -> None:
        _auth(request, personal=True)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "hub": hub_dir.name, "agent": rt.name, "model": model_label}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        """Readiness, for a load balancer's target group: the database answers
        and its schema is one this version can use: current, or newer and
        still compatible (a rolling upgrade). A schema that is behind or that a
        newer Hubzoid made incompatible is not ready. /healthz stays the
        liveness check (a container health check)."""
        checks = await asyncio.to_thread(_readiness, hub_dir)
        ok = checks.get("database") == "ok" and checks.get("schema") in ("ok", "newer")
        return JSONResponse({"status": "ok" if ok else "not_ready", "hub": hub_dir.name, **checks},
                            status_code=200 if ok else 503)

    def _loopback_key(request: Request) -> None:
        """The supervisor's own calls: from this machine, with a bridge key."""
        host = (request.client.host if request.client else "") or ""
        if host not in ("127.0.0.1", "::1", "localhost", "testclient"):
            raise HTTPException(status_code=404, detail="not found")
        auth = request.headers.get("authorization", "")
        token = auth.removeprefix("Bearer ").strip() if auth.lower().startswith("bearer ") else ""
        if not token or token.startswith("hzp_") or token not in api_keys:
            raise HTTPException(status_code=401, detail="invalid api key")

    async def loopback_key(request: Request) -> None:
        _loopback_key(request)

    def _busy(request: Request) -> bool:
        if inflight.busy():
            return True
        runs = getattr(getattr(request.app.state, "chat", None), "runs", None)
        try:
            return bool(runs is not None and runs.busy())
        except Exception:  # noqa: BLE001 - when in doubt, still busy
            return True

    @app.post("/internal/drain")
    async def drain_start(request: Request, _key: None = Depends(loopback_key)) -> dict:
        """Stop taking new work (``hubzoid.drain``); the supervisor stops the
        process once ``busy`` is false or its grace period ends."""
        from . import drain as drain_lib

        return {"draining": True, "since": drain_lib.start(), "busy": _busy(request)}

    @app.get("/internal/drain")
    async def drain_state(request: Request, _key: None = Depends(loopback_key)) -> dict:
        from . import drain as drain_lib

        return {"draining": drain_lib.active(), "since": drain_lib.since(), "busy": _busy(request)}

    @app.get("/v1/models")
    async def list_models(request: Request, _key: None = Depends(chat_key)) -> JSONResponse:
        return JSONResponse(
            {
                "object": "list",
                "data": [
                    {"id": model_label, "name": rt.name, "object": "model", "created": int(time.time()), "owned_by": "hubzoid"}
                ],
            }
        )

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request, _key: None = Depends(chat_key)):
        from . import drain as drain_lib

        if drain_lib.active():
            return JSONResponse({"error": {"message": drain_lib.MESSAGE, "type": "unavailable"}},
                                status_code=503, headers={"Retry-After": "5"})
        from .chat import engine_routes

        # The same 8 MiB cap as /api/chat (#6): an uncapped body could fill the
        # bridge's memory before any check ran.
        body = await engine_routes.read_json(request, engine_routes.MESSAGE_BODY_LIMIT)

        messages = body.get("messages") or []
        if not isinstance(messages, list) or not messages:
            raise HTTPException(status_code=400, detail="messages[] required")

        # Resolve a stable chat id for this request. Falls back to a hash
        # of the first user message so multi-turn chats from clients that
        # don't send an id still get a consistent directory.
        chat_id = _derive_chat_id(body, request, messages)
        key_user = getattr(request.state, "hz_key_user", None)
        if key_user is not None:
            asked = str(body.get("model") or "").strip()
            if asked and asked not in (model_label, hub_dir.name if hub_dir else ""):
                # Behind a gateway each agent has its own API base; a model
                # name for another agent is never answered by this one.
                raise HTTPException(status_code=404, detail={
                    "code": "model_not_found",
                    "message": f"This API base serves {model_label!r}. For another agent use "
                               "/b/<agent>/v1 (see /b/<agent>/v1/models)."})
            # The client's chat id is only a label within the key owner's own
            # space: it can't select another person's (or chat's) files.
            chat_id = _personal_chat_id(key_user.id, chat_id)
            identity = await asyncio.to_thread(_key_identity, hub_dir, key_user, chat_id)
        else:
            identity = _derive_identity(body, request, hub_dir)
            # Hub-entry gate: a caller must hold `use_hub` (verified identity) to
            # chat at all — read knowledge, use even unrestricted tools. Fail-closed.
            _enforce_use_hub(request, hub_dir)
            if identity.user and hub_dir is not None:
                identity = await asyncio.to_thread(_channel_identity, hub_dir, identity, chat_id)

        # File parts name stored files (POST /api/chat/files): attached to this
        # chat, a note in their own message, images to the runtime as a list.
        owner = key_user.id if key_user is not None else attachments.BRIDGE_OWNER
        messages, images = await asyncio.to_thread(_attach_parts, hub_dir, chat_id, messages, owner)

        prompt = _flatten_messages(messages)
        if not prompt:
            raise HTTPException(status_code=400, detail="empty prompt after flattening messages")
        if not request.headers.get("x-hubzoid-task", "").strip():
            _count_message(hub_dir, identity, attached=_has_file_parts(body))

        if bool(body.get("stream", False)):
            return StreamingResponse(
                _stream(rt, prompt, model_label, chat_id, inflight, identity, hub_dir,
                        plain=key_user is not None, images=images),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        inflight.enter()
        started = time.monotonic()
        try:
            with _request_ctx.chat_scope(chat_id), _request_ctx.image_scope(images):
                with access.identity_scope(identity):
                    text = await rt.run(prompt)
                    raw_usage = _request_ctx.drain_usage()
        except asyncio.CancelledError:
            _count_turn(hub_dir, identity, None, started, outcome="cancelled")
            raise
        except Exception as exc:
            _count_turn(hub_dir, identity, None, started, outcome="error", error=exc)
            raise
        finally:
            inflight.leave()
        if request.headers.get("x-hubzoid-task", "").strip():
            raw_usage = {**raw_usage, "kind": "background"}
        await _record_turn(hub_dir, identity, chat_id, raw_usage, started)
        if key_user is not None:
            # An API client gets the answer, not the chat app's tool markup.
            from .tool_events import answer_text

            text = answer_text(text)
        return JSONResponse(_blocking_envelope(text, model_label, _usage_envelope(raw_usage)))

    # ------------------------------------------------------------------
    # Per-chat artifact + upload routes.
    # ------------------------------------------------------------------
    from . import appmode

    if not appmode.auth_enabled(hub_dir):
        # Sign-in off: the local owner is the only person, and owns every hub
        # from the first start, before any page is opened. Best effort: a store
        # problem never stops the bridge, whose access checks fail closed.
        from .access.session import LOCAL_OWNER
        from .auth.users import provision_owner

        try:
            provision_owner(hub_dir, LOCAL_OWNER)
        except Exception:  # noqa: BLE001
            log.warning("access: the local owner could not be provisioned yet", exc_info=True)

    @app.get("/artifacts/{chat_id}/{filename:path}")
    async def get_artifact(chat_id: str, filename: str, request: Request):
        # Browsers click links without a Bearer header. We accept either:
        #   * a signed token in `?t=<hex>` (the link Hubzoid writes into
        #     chat by default — see hubzoid._signing), OR
        #   * in the web app, the signed-in owner of that conversation (their
        #     session cookie), so an expired link still works for them, OR
        #   * a real Bearer api key (for curl / SDK callers). This route is
        #     public behind the edge, so the default "dev" key is not accepted.
        safe_chat = _require_safe_chat_id(chat_id)
        safe_name = _safe_path_component(filename)
        token = request.query_params.get("t")
        expires = request.query_params.get("e")
        if not _signing.verify_artifact_token(
            safe_chat, safe_name, token, expires, hub_dir=hub_dir
        ) and not (await asyncio.to_thread(
            _owns_conversation, request, hub_dir, safe_chat
        )):
            auth = request.headers.get("authorization", "")
            if auth[7:].strip() == "dev" and auth.lower().startswith("bearer "):
                raise HTTPException(status_code=401, detail="invalid or expired link")
            if token and not auth:
                # A person's browser with a link that expired (or isn't theirs):
                # say how to get the file, not "invalid api key".
                raise HTTPException(status_code=401, detail=(
                    "This download link has expired. Open the conversation and download the file "
                    "from Documents."))
            _auth(request)
        return _serve_chat_file(
            base=memlib.chat_artifact_dir(hub_dir, safe_chat),
            filename=filename,
            inline=True,
        )

    @app.post("/v1/files", status_code=201)
    async def upload_file(request: Request, _key: None = Depends(bridge_key)):
        """A channel's upload (Slack, Telegram, WhatsApp), with a bridge key, on
        the bridge only: the edge keeps /v1 internal. The same ``save`` as
        ``POST /api/chat/files``; the file id then goes in a /v1 file part."""
        from .chat.files import receive_one

        name, mime, payload = await receive_one(request, settings.max_upload_bytes)
        try:
            desc = await asyncio.to_thread(attachments.save, hub_dir, payload, name, mime, attachments.BRIDGE_OWNER)
        except Exception as exc:  # noqa: BLE001 - the store's refusal (too large, type) as its own status
            status = getattr(exc, "status", None)
            if status is None:
                raise
            raise HTTPException(status_code=status, detail={"code": exc.code, "message": exc.message})
        return JSONResponse({**desc, "id": desc["file_id"], "mime": desc["mime_type"], "size": desc["size_bytes"],
                             "kind": attachments.kind_of(desc["mime_type"])}, status_code=201)

    @app.post("/uploads/{chat_id}/{filename:path}")
    async def post_upload_gone(chat_id: str, filename: str, request: Request,
                               _key: None = Depends(bridge_key)):
        raise HTTPException(status_code=410, detail={
            "code": "upload_route_gone",
            "message": "Upload each file to POST /v1/files (multipart field 'file'), then send "
                       "{\"type\": \"file\", \"file\": {\"file_id\": ...}} in the message."})

    # Published artifacts (viewer, sharing, public links) under /portal, so any
    # bridge serves them through the edge's /portal route. Before the portal's
    # static mount, which would otherwise answer these paths.
    from .artifacts import web as artifacts_web

    app.include_router(artifacts_web.build_router(hub_dir))
    from .workflows.webhooks import build_router as workflow_webhooks
    app.include_router(workflow_webhooks(hub_dir))

    # The Hubzoid web app: sign-in, conversations, personal connections,
    # agents and the page shell. Registered before the portal's static mount so
    # /portal/api/... routes it adds are not shadowed.
    from . import webapp

    webapp.mount(app, hub_dir, runtime=rt, inflight=inflight, settings=settings,
                 model_label=model_label)

    # Admin portal: JSON API under /portal/api + the static SPA at /portal.
    # Registered before the root MCP mount so /portal is not swallowed.
    try:
        from . import portal as portal_lib

        portal_lib.mount_portal(app, hub_dir)
    except Exception:  # noqa: BLE001 — the portal is optional; never block the bridge
        logging.getLogger("hubzoid.portal").exception("portal mount failed")

    if mcp_app is not None:
        # Root-mount, registered last: the sub-app's only route is /mcp, so
        # every real bridge route above matches first and unmatched paths get
        # the sub-app's 404 instead of FastAPI's (cosmetic difference only).
        # Mounting at "/mcp" instead would serve the endpoint at /mcp/ and
        # 307-redirect POST /mcp, which not every MCP client follows.
        app.mount("/", _CountCalls(mcp_app, inflight))

    return app


# ---------------------------------------------------------------------------
# In-flight tracking (the scheduler's idle gate)
# ---------------------------------------------------------------------------
class _InFlight:
    def __init__(self) -> None:
        self.n = 0

    def enter(self) -> None:
        self.n += 1

    def leave(self) -> None:
        self.n = max(0, self.n - 1)

    def busy(self) -> bool:
        return self.n > 0


class _CountCalls:
    """Hosted MCP's requests count as running work (`_InFlight`), so a drain
    waits for a tool call as it does for a chat answer and the scheduler's
    idle gate sees it. Only POSTs: a client's GET holds a notification stream
    open for as long as it is connected, which is no work."""

    def __init__(self, app, inflight: _InFlight) -> None:
        self.app = app
        self.inflight = inflight

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        self.inflight.enter()
        try:
            await self.app(scope, receive, send)
        finally:
            self.inflight.leave()


# ---------------------------------------------------------------------------
# Streaming response (text/event-stream)
# ---------------------------------------------------------------------------
async def _stream(rt, prompt: str, model: str, chat_id: str,
                  inflight: _InFlight | None = None,
                  identity=None, hub_dir: Path | None = None, *, plain: bool = False,
                  images: list[str] | None = None) -> AsyncIterator[bytes]:
    """The OpenAI-compatible stream. Every chunk of one answer carries the same
    id and created time. ``plain`` (an API client): the answer without the
    chat app's tool and thinking markup."""
    if inflight:
        inflight.enter()
    started = time.monotonic()
    counted = False  # this turn's usage count queued
    shown = None  # the status line on screen ("Working on it…", "Running X…"), or None
    envelope = {"id": f"chatcmpl-{uuid.uuid4().hex[:24]}", "created": int(time.time())}
    from .tool_events import AnswerText

    answer = AnswerText() if plain else None

    def _chunk(content_delta, *, finish_reason=None, model):
        return {**_chunk_body(content_delta, finish_reason=finish_reason, model=model), **envelope}

    def _status_event(model, description):
        return _status_event_body(model, description, envelope)

    try:
        # Role chunk first (OpenAI convention).
        first = _chunk("", model=model)
        first["choices"][0]["delta"] = {"role": "assistant", "content": ""}
        yield f"data: {json.dumps(first)}\n\n".encode()
        # The first words can take seconds (runtime start-up, first token), and
        # the chat app's own cue for that is faint. Show its status line until
        # the first content arrives, then hide it. Status is message metadata,
        # never message content.
        shown = _WAITING
        yield _status_event(model, shown)

        # Set chat scope so tools resolve to this chat's dirs, and bind the
        # caller's identity so the access guard sees who is running each tool.
        usage: dict = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        from .tool_events import THINKING, Status

        with _request_ctx.chat_scope(chat_id), access.identity_scope(identity), _request_ctx.image_scope(images):
            async for delta in rt.stream(prompt):
                if isinstance(delta, Status):
                    # A running tool's line ("Running X…"), or None to clear it.
                    if delta.description != shown:
                        shown = delta.description
                        yield _status_event(model, shown)
                    continue
                if delta and answer is not None:
                    delta = answer.feed(delta)
                if delta:
                    if shown in (_WAITING, THINKING):  # the answer has started
                        shown = None
                        yield _status_event(model, None)
                    yield f"data: {json.dumps(_chunk(delta, model=model))}\n\n".encode()
            if answer is not None:
                rest = answer.flush()
                if rest:
                    yield f"data: {json.dumps(_chunk(rest, model=model))}\n\n".encode()
            # Drain usage while still inside chat_scope (the runtime set it
            # there); build the OpenAI usage envelope for the final chunk.
            raw_usage = _request_ctx.drain_usage()
            usage = _usage_envelope(raw_usage)
        await _record_turn(hub_dir, identity, chat_id, raw_usage, started)
        counted = True  # _record_turn counted the finished turn

        if shown is not None:
            shown = None
            yield _status_event(model, None)
        yield f"data: {json.dumps(_chunk(None, finish_reason='stop', model=model))}\n\n".encode()
        # Final usage chunk (OpenAI `stream_options.include_usage` convention):
        # empty choices + top-level usage, for clients that show token counts.
        usage_chunk = {
            **envelope,
            "object": "chat.completion.chunk",
            "model": model,
            "choices": [],
            "usage": usage,
        }
        yield f"data: {json.dumps(usage_chunk)}\n\n".encode()
        yield b"data: [DONE]\n\n"
    except Exception as exc:
        if not counted:
            counted = True
            _count_turn(hub_dir, identity, None, started, outcome="error", error=exc)
        # A failed turn must not leave a status line behind its error.
        if shown is not None:
            yield _status_event(model, None)
        raise
    finally:
        if not counted:  # cancelled, or the client went away
            _count_turn(hub_dir, identity, None, started, outcome="cancelled")
        if inflight:
            inflight.leave()


_WAITING = "Working on it…"


def _waiting_status(model: str, *, done: bool) -> bytes:
    """A status event (top-level `event` on a chunk with no choices) on the
    OpenAI-compatible stream. Clients that know it show a status line; others
    see an empty chunk, like the usage chunk."""
    return _status_event(model, None if done else _WAITING)


def _status_event(model: str, description: str | None) -> bytes:
    """The chat app's status line: `description` while work runs, hidden when
    None (the line disappears; the chat app keeps the history as metadata)."""
    return _status_event_body(model, description, None)


def _status_event_body(model: str, description: str | None, envelope: dict | None) -> bytes:
    data = {"description": description or _WAITING, "done": description is None}
    if description is None:
        data["hidden"] = True
    chunk = {"object": "chat.completion.chunk", "created": int(time.time()), "model": model,
             "choices": [], "event": {"type": "status", "data": data}, **(envelope or {})}
    return f"data: {json.dumps(chunk)}\n\n".encode()


async def _record_turn(hub_dir, identity, chat_id, raw: dict, started: float) -> None:
    """Write this chat turn's usage row (hubzoid.usage), off the event loop."""
    if hub_dir is None:
        return
    from . import usage as usage_lib

    def _int(key):
        try:
            return int(raw.get(key)) if raw.get(key) is not None else None
        except (TypeError, ValueError):
            return None

    await asyncio.to_thread(
        usage_lib.record, hub_dir,
        hub=Path(hub_dir).name,
        surface=getattr(identity, "surface", None) or "api",
        kind=raw.get("kind", "chat"),
        subject=getattr(identity, "user", None),
        chat_id=chat_id,
        model=raw.get("model"),
        input_tokens=_int("input_tokens"),
        output_tokens=_int("output_tokens"),
        cost_usd=raw.get("cost_usd"),
        status=raw.get("status") or "ok",
        duration_ms=int((time.monotonic() - started) * 1000),
        reservation=raw.get("budget_reservation"),
        **usage_lib.usage_details(raw),
    )
    status = str(raw.get("status") or "ok")
    _count_turn(hub_dir, identity, raw, started,
                outcome="ok" if status == "ok" else ("cancelled" if status in ("cancelled", "stopped") else "error"),
                error_type=raw.get("error_kind") or raw.get("error_class"))


def _count_stop_on_signal(loop) -> None:
    """Chain a SIGTERM handler that has hub_stopped queued at once, ahead of
    the server's own (docs/telemetry.md, ``hub_stopped``). Only where signals
    can be set (the main thread); never raises."""
    import signal
    import threading

    try:
        if threading.current_thread() is not threading.main_thread() or not hasattr(signal, "SIGTERM"):
            return
        previous = signal.getsignal(signal.SIGTERM)

        def handler(sig, frame):
            # Off the signal handler: queuing takes locks the interrupted main
            # thread may hold, so a thread does it while the server stops.
            try:
                threading.Thread(target=loop.on_stop_signal, name="hubzoid-telemetry-stop",
                                 daemon=True).start()
            except Exception:  # noqa: BLE001
                pass
            if callable(previous):
                previous(sig, frame)
            elif previous == signal.SIG_DFL:
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
                signal.raise_signal(signal.SIGTERM)

        signal.signal(signal.SIGTERM, handler)
    except Exception:  # noqa: BLE001
        pass


def _has_file_parts(body: dict) -> bool:
    """Whether the newest user message carries a stored file or an image (the
    part types ``_attach_parts`` takes). Earlier messages a client sends again
    don't count."""
    try:
        users = [m for m in body.get("messages") or [] if isinstance(m, dict) and m.get("role") == "user"]
        content = users[-1].get("content") if users else None
        return isinstance(content, list) and any(
            isinstance(p, dict) and p.get("type") in ("file", "input_file", "image") for p in content)
    except Exception:  # noqa: BLE001
        return False


def _count_message(hub_dir, identity, *, attached: bool) -> None:
    """Queue this message's anonymous count before any answer (docs/telemetry.md,
    ``message_sent``), so a message that never got one still shows. Background
    tasks are not messages. Returns at once."""
    if hub_dir is None:
        return
    try:
        from . import telemetry

        telemetry.message_sent(Path(hub_dir), surface=getattr(identity, "surface", None) or "api",
                               model=os.environ.get("MODEL"), attachments=attached)
    except Exception:  # noqa: BLE001
        pass


def _count_turn(hub_dir, identity, raw: dict | None, started: float, *, outcome: str,
                error: BaseException | None = None, error_type: str | None = None) -> None:
    """Queue this turn's anonymous run count (docs/telemetry.md). Returns at once."""
    if hub_dir is None:
        return
    try:
        from . import telemetry

        raw = raw or {}
        telemetry.run_finished(
            Path(hub_dir), kind="task" if raw.get("kind") == "background" else "chat", trigger="chat",
            surface=getattr(identity, "surface", None) or "api",
            model=raw.get("model") or os.environ.get("MODEL"), outcome=outcome,
            seconds=time.monotonic() - started, error=error, error_type=error_type,
            error_where=raw.get("error_where"), error_line=raw.get("error_line"),
            tool_calls=raw.get("tool_calls"))
    except Exception:  # noqa: BLE001
        pass


def _usage_envelope(raw: dict) -> dict:
    """The OpenAI usage envelope (prompt/completion/total tokens) from a turn's
    drained usage; it populates the chat UI's per-message token column. The
    Console's own numbers come from hubzoid.usage rows, not from this."""

    def _n(key: str) -> int:
        # Never raise: a malformed usage value must not 500 the chat response.
        try:
            return int(raw.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    inp, out = _n("input_tokens"), _n("output_tokens")
    return {"prompt_tokens": inp, "completion_tokens": out, "total_tokens": inp + out}


# ---------------------------------------------------------------------------
# Identity derivation
# ---------------------------------------------------------------------------
_UNSET = object()


def _trust(request: Request, hub_dir: Path | None):
    """What a valid `X-Hubzoid-Assertion` vouches for on this request
    (`hubzoid.assertions`), computed once; None for an anonymous request.
    Identity headers count only as far as the assertion covers them."""
    state = getattr(request, "state", None)
    cached = getattr(state, "hubzoid_trust", _UNSET) if state is not None else _UNSET
    if cached is not _UNSET:
        return cached
    from . import assertions

    vouched = assertions.vouched(hub_dir, request.headers)
    if state is not None:
        try:
            state.hubzoid_trust = vouched
        except AttributeError:
            pass
    return vouched


def _enforce_use_hub(request: Request, hub_dir: Path | None):
    """Require `use_hub` to enter the hub at all.

    Uses ONLY the verified identity — never the caller-controlled `body.user` —
    so a hub cannot be entered anonymously or under a spoofed subject: the
    email a valid identity assertion vouches for. Fail-closed: a store error
    denies (503)."""
    if hub_dir is None:
        return
    from .access import store_for
    from .access.store import USE_HUB

    try:
        gs = store_for(hub_dir)
    except Exception:  # noqa: BLE001
        log.exception("access: use_hub check unavailable for %s", hub_dir.name)
        raise HTTPException(status_code=503, detail="access check unavailable")
    vouched = _trust(request, hub_dir)
    verified = vouched.email if vouched is not None else ""
    try:
        blocked = bool(verified and gs.is_suspended(verified))
    except Exception:
        raise HTTPException(503, detail="access check unavailable")
    if blocked:
        raise HTTPException(403, detail="Your agent access is blocked. Contact your administrator.")
    if not verified:
        raise HTTPException(
            status_code=403,
            detail=f"The '{hub_dir.name}' hub requires sign-in.",
        )
    try:
        ok = gs.can(verified, hub_dir.name, USE_HUB)
    except Exception:  # noqa: BLE001
        log.exception("access: use_hub can() failed for %s", hub_dir.name)
        raise HTTPException(status_code=503, detail="access check unavailable")
    if not ok:
        raise HTTPException(
            status_code=403,
            detail=(
                f"You do not have access to the '{hub_dir.name}' hub. "
                f"Signed in as {verified}. "
                + ("Ask an administrator to give you this agent."
                   if gs.can(verified, hub_dir.name, "manage_access") else
                   "Ask your hub administrator for chat access, then start a new chat.")
            ),
        )


def _key_identity(hub_dir: Path, user, chat_id: str):
    """A ``/v1`` call made with a personal API key: the key's owner may use
    this hub (``access.evaluator.authorize``), and the call gets its run
    identity (started from the API, no one watching)."""
    from .access import Identity, run_identity
    from .access.evaluator import authorize
    from .access.store import USE_HUB

    decision = authorize(hub_dir, user, USE_HUB, hub=hub_dir.name)
    if not decision.allowed:
        status = 503 if decision.reason == "store_error" else 403
        raise HTTPException(status_code=status, detail="this API key's owner may not use this agent")
    try:
        record = run_identity.admit_or_refuse(
        hub_dir, run_kind="api", run_id=f"v1:{uuid.uuid4().hex}", acts_as_id=user.id,
        acts_as_email=user.email, started_from="api", origin_id=chat_id, person_present=False,
        credential_kind=user.credential, credential_id=user.credential_id,
        scope={"hubs": list(user.hubs)} if user.hubs is not None else None)
    except run_identity.NotAdmitted as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return run_identity.identity(record, "api")


def _derive_identity(body: dict[str, Any], request: Request, hub_dir: Path | None = None):
    """Resolve the caller's verified identity for this request.

    The user, groups and surface count only when a valid
    ``X-Hubzoid-Assertion`` covers exactly their values
    (``hubzoid.assertions``). Groups are then the hub roster's
    (``identity/access.{csv,py}``) and the asserted ones (``X-Hubzoid-Groups``),
    merged by ``access.effective_groups``. Groups describe the person; they
    authorize nothing: restricted tools need a grant in the access store, and a
    surface that does not verify a person (Slack) is refused them regardless.
    Without an assertion the request is anonymous on the ``api`` surface, and
    ``body["user"]`` (caller-controlled) is never an identity.
    """
    vouched = _trust(request, hub_dir)
    if vouched is None:
        return access.Identity.make(user=None, groups=None, surface="api")
    email = vouched.email or None
    surface = vouched.surface or "api"
    groups = access.effective_groups(
        hub_dir, email=email, surface=surface, header_groups=list(vouched.groups),
    )
    return access.Identity.make(user=email, groups=groups, surface=surface)


# ---------------------------------------------------------------------------
# Chat-id derivation
# ---------------------------------------------------------------------------
def _channel_identity(hub_dir: Path, identity, chat_id: str):
    """A verified person writing from a channel (WhatsApp or Telegram, matched
    to their account by phone; Slack): the run's identity record, so each tool
    call checks that account's state and credential counter."""
    import uuid

    from .access import run_identity

    try:
        record = run_identity.admit_or_refuse(
            Path(hub_dir), run_kind="webhook", run_id=f"{identity.surface}:{uuid.uuid4().hex}",
            acts_as_email=identity.user, started_from="webhook", origin_id=chat_id,
            person_present=True, credential_kind=identity.surface)
    except run_identity.NotAdmitted as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return run_identity.identity(record, identity.surface, identity.groups)


def _personal_chat_id(account_id: str, client_chat_id: str) -> str:
    """A personal API key's chat space: the account plus the client's id."""
    digest = hashlib.sha256(f"{account_id}\0{client_chat_id}".encode("utf-8")).hexdigest()
    return "key-" + digest[:32]


def _derive_chat_id(body: dict[str, Any], request: Request, messages: list) -> str:
    """Pick the most specific chat id available, sanitised.

    Tried in order:
      1. body["chat_id"]
      2. body["metadata"]["chat_id"]
      3. request header X-Hubzoid-Chat-Id
      4. body["user"]                             (OpenAI's user field, sometimes set)
      5. hash of the first user message text      (stable fallback)

    Returns a non-empty string suitable for a path component.
    """
    candidates = []
    chat_id = body.get("chat_id")
    if chat_id:
        candidates.append(chat_id)
    meta = body.get("metadata") or {}
    if isinstance(meta, dict):
        candidates.append(meta.get("chat_id"))
        candidates.append(meta.get("conversation_id"))
    candidates.append(request.headers.get("x-hubzoid-chat-id"))
    candidates.append(body.get("user"))

    for raw in candidates:
        safe = memlib.sanitize_chat_id(raw)
        if safe:
            return safe

    # Fallback: derive from the first user message. Stable across turns
    # because the first message is replayed every turn by OpenAI clients.
    first_user = next((m for m in messages if m.get("role") == "user"), None) or {}
    text = _stringify_content(first_user.get("content") or "")
    h = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    return f"hash-{h}"


def _require_safe_chat_id(raw: str) -> str:
    safe = memlib.sanitize_chat_id(unquote(raw))
    if not safe:
        raise HTTPException(status_code=400, detail="invalid chat_id")
    return safe


def _owns_conversation(request: Request, hub_dir: Path, chat_id: str) -> bool:
    """True when the signed-in person (web app session) owns the conversation
    whose files live under this chat id (its ``chat.store.chat_key``: ``web-<id>``,
    or the Open WebUI id of an imported one). Another surface's chat (Slack,
    Telegram, WhatsApp) is never a conversation's,
    even when a conversation has the same id. Any failure is a no."""
    try:
        from . import auth
        from .chat import store as chat_store

        user = auth.current_user(request, hub_dir)
        if user is None:
            return False
        conv = chat_store.for_hub(hub_dir).conversation_for_chat_key(chat_id)
        return (conv is not None and conv["owner_id"] == user.id
                and conv["hub"] == Path(hub_dir).name.lower())
    except Exception:  # noqa: BLE001 — fall back to the token and key checks
        log.warning("artifacts: session check failed", exc_info=True)
        return False


# ---------------------------------------------------------------------------
# Attachment extraction
# ---------------------------------------------------------------------------
def _file_id_of(block: dict) -> str | None:
    """The stored file a content part names: OpenAI's ``{"type": "file",
    "file": {"file_id": ...}}``, or ``file_id`` on the part itself."""
    inner = block.get("file") if isinstance(block.get("file"), dict) else {}
    fid = inner.get("file_id") or block.get("file_id")
    return fid if isinstance(fid, str) and fid else None


def _is_inline_data(block: dict) -> bool:
    for key in ("image_url", "file", "data", "url", "file_url", "file_data"):
        val = block.get(key)
        if isinstance(val, dict):
            val = val.get("url") or val.get("file_data") or val.get("data")
        if isinstance(val, str) and val.startswith("data:"):
            return True
    return False


def _attach_parts(hub_dir: Path, chat_id: str, messages: list, owner: str) -> tuple[list, list[str]]:
    """Messages with each file part attached to the chat (``attachments.attach``)
    and replaced by its note, and the images, oldest first. Raises
    HTTPException 400 for a base64 data URL or a file the caller can't use."""
    out: list = []
    images: list[str] = []
    for msg in messages:
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            out.append(msg)
            continue
        parts, notes = [], []
        for block in content:
            if not isinstance(block, dict):
                parts.append(block)
                continue
            if _is_inline_data(block):
                raise HTTPException(status_code=400, detail={
                    "code": "upload_first",
                    "message": "Base64 data URLs are not accepted. Upload the file to POST /api/chat/files, "
                               "then send {\"type\": \"file\", \"file\": {\"file_id\": ...}}."})
            fid = _file_id_of(block) if block.get("type") in ("file", "input_file", "image") else None
            if fid is None:
                parts.append(block)
                continue
            try:
                part = attachments.attach(hub_dir, fid, chat_id, owner=owner)
            except attachments.AttachmentError as exc:
                raise HTTPException(status_code=exc.status, detail={"code": exc.code, "message": exc.message})
            n, imgs = attachments.describe_parts(hub_dir, chat_id, [part])
            notes += n
            images += imgs
        if notes:
            text = "\n\n".join(notes)
            parts = [{"type": "text", "text": text + "\n\n"}] + parts
        out.append({**msg, "content": parts})
    return out, images


def _stringify_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for c in content:
            if isinstance(c, dict):
                t = c.get("text")
                if isinstance(t, str):
                    parts.append(t)
        return "".join(parts)
    return str(content)


# ---------------------------------------------------------------------------
# Static file serving
# ---------------------------------------------------------------------------
_DOWNLOAD_ONLY = frozenset({".pdf", ".xlsx", ".docx"})


def _serve_chat_file(*, base: Path, filename: str, inline: bool) -> FileResponse:
    safe_name = _safe_path_component(unquote(filename))
    if not safe_name:
        raise HTTPException(status_code=400, detail="invalid filename")
    target = (base / safe_name).resolve()
    if base.resolve() not in target.parents:
        raise HTTPException(status_code=400, detail="filename escapes directory")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="not found")
    media_type, _ = mimetypes.guess_type(target.name)
    if target.suffix.lower() in _DOWNLOAD_ONLY:
        inline = False               # office files and PDFs: a real download, not a sandboxed page
    disp = "inline" if inline else "attachment"
    ascii_name = safe_name.encode("ascii", "replace").decode().replace('"', "_").replace("?", "_")
    headers = {"Content-Disposition": f"{disp}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(safe_name, safe='')}",
               "X-Content-Type-Options": "nosniff"}
    # Agent-authored artifacts (e.g. a dashboard HTML built by the `dashboard`
    # skill) are served inline and may be on the same origin as the web app
    # behind the edge proxy. Sandbox them: a CSP `sandbox` with NO
    # `allow-same-origin` forces a unique opaque origin, so any script embedded
    # in the artifact cannot read the web app's session or cookies. That opaque
    # origin is the ONLY control that matters here — withholding `allow-forms`
    # etc. adds no security (a script can already exfiltrate via fetch), so we
    # grant the capabilities interactive artifacts legitimately need (charts,
    # forms, in-tab links, downloads) while keeping `allow-same-origin` off.
    if inline:
        headers["Content-Security-Policy"] = (
            "sandbox allow-scripts allow-popups allow-downloads "
            "allow-forms allow-top-navigation-by-user-activation"
        )
    return FileResponse(
        path=str(target),
        media_type=media_type or "application/octet-stream",
        headers=headers,
    )


def _safe_path_component(raw: str | None) -> str:
    if not raw:
        return ""
    name = raw.replace("\\", "/").rsplit("/", 1)[-1].strip()
    name = name.replace("\x00", "")
    if name in ("", ".", ".."):
        return ""
    return name


# ---------------------------------------------------------------------------
# OpenAI envelope helpers
# ---------------------------------------------------------------------------
def _flatten_messages(messages: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for m in messages:
        role = m.get("role", "user")
        content = m.get("content", "")
        if isinstance(content, list):
            content = "".join(
                c.get("text", "") if isinstance(c, dict) else str(c) for c in content
            )
        if not content:
            continue
        if role == "system":
            parts.insert(0, f"[system]\n{content}")
        elif role == "assistant":
            parts.append(f"[assistant]\n{content}")
        else:
            parts.append(f"[user]\n{content}")
    return "\n\n".join(parts).strip()


def _chunk(content_delta: str | None, *, finish_reason: str | None = None, model: str) -> dict[str, Any]:
    return _chunk_body(content_delta, finish_reason=finish_reason, model=model)


def _chunk_body(content_delta: str | None, *, finish_reason: str | None = None, model: str) -> dict[str, Any]:
    delta: dict[str, Any] = {}
    if content_delta is not None:
        delta["content"] = content_delta
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }


def _blocking_envelope(text: str, model: str, usage: dict | None = None) -> dict[str, Any]:
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}
        ],
        "usage": usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def _slugify(text: str) -> str:
    out = "".join(c if c.isalnum() else "-" for c in text.strip().lower())
    while "--" in out:
        out = out.replace("--", "-")
    return out.strip("-") or "agent"


# Uvicorn entry point when launched as a separate process.
def _factory():
    return build_app()


app = None  # populated when run via `uvicorn hubzoid.server:app --factory` not needed; we use _factory pattern in cli.py
