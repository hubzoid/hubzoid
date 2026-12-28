# Hubzoid workflows. Apache-2.0 licensed like the rest of the repository.
"""The per-run `hub` proxy: what a workflow author writes against.

`hub` reads like a global but is a `contextvars`-backed proxy bound per run, so
concurrent workflow runs never see each other's state. Everything it exposes is
resolved from the active run's context:

    hub.name                     the current hub
    hub.setting("repo")          admin-settable config value  (read)
    hub.secret("github_token")   a secret, from hub env, never logged
    hub.state["k"]               durable memory, dict-like, per person:
                                 (hub, workflow, run's account, key)
    hub.shared_state["k"]        durable memory shared by everyone who runs it
    hub.run_dir                  a private scratch folder for this run
    hub.publish_artifact(path, title=...)  publish a generated file as a
                                 private artifact owned by the run's account
    hub.send_email(subject, body, artifacts=[...])  email the run's account
    hub.call_llm(prompt, ...)    one tool-free model call (text, JSON or a
                                 Pydantic model), checkpointed as a step
    hub.call_agent(task, ...)    the full agent loop with tools, checkpointed
    hub.call_jev(state, questions) typed decisions with probabilities (Jev via
                                 OpenRouter; provider endpoint alpha), checkpointed
    hub.user.id / .email / .attrs / .can("perm")   the account the run acts as

Secrets are read INSIDE the run (from env) and never passed as workflow/step
arguments, so DBOS never checkpoints them.

Every run acts as an ordinary account (`workflows.identity`): its permissions,
connections, state, reports and email are that person's. The account is
re-checked before each model or agent call, publish and email, so a blocked
account stops at the next one. Personal connections (Open WebUI native MCP) are
used through `hub.call_agent`, whose agent acts as the run's account: it gets
that person's connections, never the author's or an administrator's.
"""
from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from .state import WorkflowState

log = logging.getLogger(__name__)

# Injectable seams so the façade stays model-free and testable. server.py/cli.py
# wire the real hub runtime; tests set fakes. Signature mirrors the POC.
_LLM: Callable[..., Any] | None = None     # (spec: dict, hub_dir, subject) -> dict
_AGENT: Callable[..., Any] | None = None   # (task: str, hub_dir, subject) -> str
_JEV: Callable[..., Any] | None = None     # (spec: dict, hub_dir, subject) -> dict
# DBOS-step-wrapped versions of the seams (set by runtime.launch()). When present
# a workflow's call goes through a checkpointed step, so recovery skips a
# completed model call instead of re-invoking it (durability).
_LLM_STEP: Callable[..., Any] | None = None
_AGENT_STEP: Callable[..., Any] | None = None
_JEV_STEP: Callable[..., Any] | None = None
# Approvals and questions (hubzoid.hitl): creating and reading a request are
# checkpointed steps, and the wait between them is a durable DBOS receive.
_HITL_CREATE_STEP: Callable[..., Any] | None = None
_HITL_READ_STEP: Callable[..., Any] | None = None
HITL_POLL_SECONDS = 600


def configure(*, llm: Callable[..., Any] | None = None,
              agent: Callable[..., Any] | None = None,
              jev: Callable[..., Any] | None = None) -> None:
    """Wire the model / agent / Jev implementations (called once at boot).
    Kept a seam so runtime-specific construction stays in runtime/server/cli."""
    global _LLM, _AGENT, _JEV
    if llm is not None:
        _LLM = llm
    if agent is not None:
        _AGENT = agent
    if jev is not None:
        _JEV = jev


@dataclass(frozen=True)
class RunCtx:
    hub: str
    workflow: str
    hub_dir: Path
    engine: Any                       # SQLAlchemy Engine for the one hub DB
    settings: dict = field(default_factory=dict)
    subject: str = ""                 # the Casbin subject this run acts as
    identity: dict | None = None      # RunIdentity.to_dict() captured at run start
    run_id: str = ""                  # the DBOS workflow id, when there is one
    event: dict | None = None
    owner: Any = None
    inputs: Any = None                # the validated `hub.input`, or None
    run: dict = field(default_factory=dict)        # how this run started (its envelope)
    published: list = field(default_factory=list)  # report links this run touched
    work: dict = field(default_factory=dict)       # the work item this run executes, and its stage


# Checkpointed publish/email steps (set by runtime.launch()), so a recovered run
# returns the recorded artifact or delivery instead of repeating it.
_PUBLISH_STEP: Callable[..., Any] | None = None
_EMAIL_STEP: Callable[..., Any] | None = None

_run: ContextVar[RunCtx | None] = ContextVar("hubzoid_workflow_run", default=None)


def _identity(ctx: RunCtx):
    from .identity import RunIdentity

    if ctx.identity:
        return RunIdentity.from_dict(ctx.identity)
    # A bare run_scope (tests, the legacy path): the old service subject.
    return RunIdentity(ctx.subject or f"workflow:{ctx.workflow}", None, "legacy-service")


def _owned(ctx: RunCtx) -> None:
    """A process that lost the hub's engine stops before a side effect
    (ownership.OwnershipLost, which leaves the run recoverable)."""
    from . import runtime
    owner = ctx.owner or runtime._OWNER
    if owner is not None:
        owner.assert_owned()


_UNSET = object()


def _recheck(ctx: RunCtx, what: str) -> None:
    """Before a protected operation: the run's account must still be usable."""
    from .identity import recheck

    from . import deadlines
    deadlines.remaining()
    _owned(ctx)
    recheck(ctx.hub_dir, ctx.hub, _identity(ctx), what=what)


def publish_now(hub_dir: str, hub: str, identity: dict, workflow: str, run_id: str,
                request: dict, idem_key: str | None = None) -> dict:
    """The publish itself: plain data in and out, so DBOS can checkpoint it."""
    from .. import artifacts
    from .identity import RunIdentity, recheck, require_person

    ident = RunIdentity.from_dict(identity)
    require_person(ident, "Publishing an artifact")
    recheck(Path(hub_dir), hub, ident, what="Publishing")
    return artifacts.publish(
        Path(hub_dir), hub=hub, owner=ident.subject, owner_account=ident.account_id,
        source=Path(request["path"]), title=request.get("title"), workflow=workflow,
        run_id=run_id or None, idem_key=idem_key, audience=request.get("audience") or "owner",
        share_with=request.get("share_with") or (), key=request.get("key"),
        digest=request.get("digest"), series=request.get("series"))


def email_now(hub_dir: str, hub: str, identity: dict, workflow: str, run_id: str,
              request: dict, idem_key: str | None = None) -> dict:
    """The send itself: plain data in and out, so DBOS can checkpoint it."""
    from .. import email_delivery
    from .identity import IdentityError, RunIdentity, recheck

    ident = RunIdentity.from_dict(identity)
    try:
        recheck(Path(hub_dir), hub, ident, what="Sending email")
    except IdentityError as exc:
        return dict(status="refused", sent=False, delivery_id=None, recipient=None,
                    message=str(exc))
    if request.get("email_list"):
        return email_delivery.send_to_list(
            Path(hub_dir), hub=hub, identity=ident, list_name=request["email_list"],
            subject=request["subject"], body=request.get("body") or "",
            artifact_ids=request.get("artifacts") or (), workflow=workflow,
            run_id=run_id or None, idem_key=idem_key, body_format=request.get("body_format", "text"))
    return email_delivery.send_to_owner(
        Path(hub_dir), hub=hub, identity=ident, subject=request["subject"],
        body=request.get("body") or "", artifact_ids=request.get("artifacts") or (),
        workflow=workflow, run_id=run_id or None, idem_key=idem_key,
        body_format=request.get("body_format", "text"))


def _ctx() -> RunCtx:
    ctx = _run.get()
    if ctx is None:
        raise RuntimeError(
            "hub is only usable inside a running workflow (no active run context)"
        )
    return ctx


class HubUser:
    """The account the run acts as (see `workflows.identity`)."""

    def __init__(self, ctx: RunCtx):
        self._ctx = ctx

    @property
    def id(self) -> str:
        return _identity(self._ctx).subject

    @property
    def email(self) -> str | None:
        return _identity(self._ctx).email

    @property
    def attrs(self) -> dict:
        """Per-(hub, person) attributes from the access store (e.g. a center),
        for scoping the data a run reads to its person."""
        ident = _identity(self._ctx)
        if not ident.is_person:
            return {}
        from ..access import store_for  # lazy: avoids import cycle

        return store_for(self._ctx.hub_dir).attrs_for(self._ctx.hub, ident.subject)

    def can(self, permission: str, hub: str | None = None) -> bool:
        """Whether this account holds `permission` in `hub` (default: the
        current hub), now. Consults the one access store."""
        from ..access import store_for  # lazy: avoids import cycle
        gs = store_for(self._ctx.hub_dir)
        return gs.can(self.id, hub or self._ctx.hub, permission)


class Hub:
    """The per-run proxy. One module-level instance (`hub`); state is per-run."""

    @property
    def event(self):
        """The verified webhook delivery, or None for manual/scheduled runs."""
        from types import SimpleNamespace
        value = _ctx().event
        return SimpleNamespace(**value) if value else None

    @property
    def name(self) -> str:
        return _ctx().hub

    @property
    def input(self):
        """This run's inputs (an instance of the workflow's `inputs=` model),
        or None when the workflow declares none."""
        return _ctx().inputs

    @property
    def trigger(self) -> str:
        """How this run started: schedule, personal_schedule, tool, operator,
        cli, webhook or update."""
        return _ctx().run.get("trigger") or "schedule"

    @property
    def started_by(self) -> str | None:
        """The account that started this run, or None for a declared schedule
        or a webhook."""
        return _ctx().run.get("started_by")

    @property
    def team_run(self) -> bool:
        """True for a team run (declared schedule, Run now, CLI, webhook): it
        acts as the workflow's own account and writes the team's report links.
        False for Run for me and personal schedules, which act as a person."""
        return _ctx().run.get("scope", "team") == "team"

    @property
    def data_dir(self) -> Path:
        """A private folder for this workflow's own data files, under
        `.hubzoid/data/` (agent file tools can't reach it; backups include it).
        The same folder as `hubzoid.data_dir()` in hub tools."""
        return data_dir(_ctx().hub_dir)

    def setting(self, key: str, default=None):
        """A workflow setting (workflows/settings.yaml), else a hub setting the
        hub declares in settings.yaml (hubzoid.hubs.settings), else `default`.
        A secret setting is never returned here: use `hub.secret`."""
        ctx = _ctx()
        if key in ctx.settings:
            return ctx.settings[key]
        from ..hubs import settings as hub_settings

        return hub_settings.effective(ctx.hub_dir).get(key, default)

    def secret(self, key: str, default=None):
        """A secret, resolved at call time inside whatever step calls it. A
        secret setting the hub declares follows its reference (secret:... or
        env:...). Anything else comes from the hub's environment."""
        ctx = _ctx()
        from ..hubs import settings as hub_settings

        ref = hub_settings.secret_ref(ctx.hub_dir, key.upper())
        if ref is not None:
            from ..secretstore import SecretError, resolve

            try:
                return resolve(ref, ctx.hub_dir)
            except SecretError:
                return default
        return os.environ.get(key.upper(), default)

    @property
    def state(self) -> WorkflowState:
        """Durable memory belonging to the run's account: the same workflow run
        for another person never sees it."""
        ctx = _ctx()
        ident = _identity(ctx)
        return WorkflowState(ctx.engine, ctx.hub, ctx.workflow,
                             owner=ident.subject if ident.is_person else "")

    @property
    def shared_state(self) -> WorkflowState:
        """Durable memory shared by every account that runs this workflow. Keep
        personal data out of it."""
        from .state import SHARED

        ctx = _ctx()
        return WorkflowState(ctx.engine, ctx.hub, ctx.workflow, owner=SHARED)

    @property
    def work_item(self):
        """The durable work item this run executes (`hubzoid.work_items`):
        `checkpoint`, `allows`, `narrow`, `messages` and `reserve`."""
        from ..work_items.facade import WorkItem

        return WorkItem()

    @property
    def thread(self):
        """The channel thread this work came from (`hubzoid.channels`):
        `post(text, key=...)` replies in that thread and nowhere else."""
        from ..channels.thread import for_current_run

        return for_current_run()

    @property
    def operation(self):
        """`hub.operation.run(...)`: one recorded, recoverable external write
        with its write mode and exact approval (`hubzoid.work_items`)."""
        from ..work_items.facade import Operation

        return Operation()

    @property
    def user(self) -> HubUser:
        return HubUser(_ctx())

    @property
    def run_dir(self) -> Path:
        """A private scratch folder for this run (under `.hubzoid/`, which agent
        file tools and the legacy artifact route cannot reach). Write generated
        files here, then publish them."""
        import re

        ctx = _ctx()
        run = re.sub(r"[^A-Za-z0-9._-]+", "-", ctx.run_id or "local").strip("-.") or "local"
        from ..datadir import state

        path = state(ctx.hub_dir) / "runs" / ctx.workflow / run
        path.mkdir(parents=True, exist_ok=True)
        return path

    def publish_artifact(self, path, *, title: str | None = None,
                         audience: str = "owner", share_with=(), key: str | None = None,
                         digest: str | None = None) -> dict:
        """Publish an existing file as an artifact owned by the run's account and
        return {"id", "url", "title", "filename", "content_type", "size"}.

        `key` (lowercase letters, digits, '-' or '_') makes the artifact a copy in
        a report series and adds "latest_url", one link that always shows the
        newest copy. A team run (`hub.team_run`) writes the team's series, which
        belongs to the agent; Run for me and personal schedules write that
        person's own series. A key belongs to one workflow in the agent. A
        publish whose file (or `digest`, a hash of the data behind it) matches
        the newest copy stores nothing new and returns that copy with
        "unchanged": true. Team copies also require the same sharing policy.

        Private to the owner by default. `audience="hub"` (everyone who can use
        this agent), `audience="people"` with `share_with=["a@x.com"]`, or
        `audience="domain"` (anyone at the company's allowed domains who has the
        series' company link, returned as "share_url") shares it explicitly.
        A personal run's copy stays private to its person whatever the audience;
        they share it from the viewer.
        Public links are never made here: the owner creates them in the viewer,
        with permission. Checkpointed as a step."""
        ctx = _ctx()
        source = Path(path)
        if not source.is_absolute():
            from ..datadir import resolve

            source = resolve(ctx.hub_dir, source)
        from . import inputs as inputs_lib

        request = {"path": str(source.resolve()), "title": title, "audience": audience,
                   "share_with": [p if isinstance(p, str) else dict(p) for p in share_with],
                   "key": key, "digest": digest,
                   "series": {"scope": ctx.run.get("scope", "team"),
                              "schedule_id": ctx.run.get("schedule_id"),
                              "inputs": inputs_lib.dump(ctx.inputs)}}
        args = (str(ctx.hub_dir), ctx.hub, _identity(ctx).to_dict(), ctx.workflow,
                ctx.run_id, request)
        _owned(ctx)
        if _PUBLISH_STEP is not None:
            out = _PUBLISH_STEP(*args)
        else:
            out = publish_now(*args)
        if key:
            ctx.published.append({"key": key, "title": out.get("title"),
                                  "url": out.get("share_url") or out.get("latest_url") or out.get("url"),
                                  "series_id": out.get("series_id"),
                                  "changed": not out.get("unchanged")})
        return out

    def send_email(self, subject: str, body: str = "", *, artifacts=(),
                   email_list: str | None = None, raise_on_failure: bool = True,
                   body_format: str = "text") -> dict:
        """Email the run's own account with optional links to artifacts it
        published. `email_list="leads"` instead emails each address of that list
        in workflows/settings.yaml, from a team run only. Returns the delivery result;
        by default raises `EmailError` unless the mail service accepted it or it
        was written to the preview outbox. Checkpointed as a step: a recovered
        run never sends an accepted message twice, and an interrupted send is
        reported as ambiguous rather than repeated. ``body_format="markdown"``
        opts into headings, lists and emphasis with fixed email styles. Raw HTML is escaped;
        images and unsafe links are stripped; a plain-text MIME part is retained.
        ``body_format="html"`` sends the workflow's own email-safe layout: an
        allowlist of tags and inline styles, HTTP(S) links, no images or scripts;
        the plain-text part is derived from it."""
        from ..email_delivery import EmailError

        ctx = _ctx()
        ids = [a["id"] if isinstance(a, dict) else str(a) for a in artifacts]
        if body_format not in {"text", "markdown", "html"}:
            raise ValueError("Email body_format must be text, markdown or html.")
        request = {"subject": subject, "body": body, "artifacts": ids}
        if body_format != "text":
            request["body_format"] = body_format
        if email_list and ctx.run.get("scope") == "personal":
            result = dict(status="refused", sent=False, delivery_id=None, recipient=None,
                          message="Email lists are for team runs. A run for one person emails only them.")
            if raise_on_failure:
                raise EmailError(result)
            return result
        if email_list:
            request["email_list"] = str(email_list)
        args = (str(ctx.hub_dir), ctx.hub, _identity(ctx).to_dict(), ctx.workflow,
                ctx.run_id, request)
        _owned(ctx)
        result = _EMAIL_STEP(*args) if _EMAIL_STEP is not None else email_now(*args)
        if raise_on_failure and result["status"] not in ("accepted", "previewed"):
            raise EmailError(result)
        return result

    def call_llm(self, prompt: str, *, response_format: str = "text",
                 response_model=None, model: str | None = None,
                 system: str | None = None, timeout: float | str = 120,
                 effort: str | None = None):
        """One model call with no tools.

        response_format="text" (default) returns a string; "json" returns the
        parsed JSON object as a dict (anything else raises ModelOutputError).
        Passing a Pydantic model class as `response_model` asks for JSON
        matching its schema and returns a validated instance.
        `model` overrides the hub's model (any LiteLLM id, or claude-local).
        `effort` ("low", "medium", "high", "xhigh" or "max") sets this call's
        reasoning effort, mapped per engine as for agent turns; unset, the
        model's own default. A model without the level falls back (Claude) or
        refuses the call (some OpenAI models).
        Side-effect free, so a failed call may be retried."""
        if _LLM is None:
            raise RuntimeError(
                "hub.call_llm is not configured; call workflows.configure(llm=...) "
                "at boot (server/cli wires the hub runtime)"
            )
        if response_format not in ("text", "json"):
            raise ValueError('response_format must be "text" or "json"')
        if effort is not None:
            from .. import reasoning

            level = reasoning.normalize(effort) if isinstance(effort, str) else None
            if level is None:   # a ValueError, as before
                raise reasoning.InvalidEffort(reasoning.invalid_message(str(effort), "effort"))
            effort = level
        schema = None
        if response_model is not None:
            response_format = "json"
            schema = response_model.model_json_schema()
        from .deadlines import remaining
        spec = {"timeout": remaining(timeout), "prompt": prompt, "system": system, "model": model,
                "response_format": response_format, "schema": schema}
        if effort is not None:
            spec["effort"] = effort   # only when set, so earlier checkpointed specs match
        ctx = _ctx()
        _recheck(ctx, "A model call")
        from .deadlines import scope
        with scope(timeout=spec["timeout"]):
            if _LLM_STEP is not None:   # checkpointed inside a DBOS workflow
                result = _LLM_STEP(spec, str(ctx.hub_dir), ctx.subject)
            else:
                result = _LLM(spec, hub_dir=ctx.hub_dir, subject=ctx.subject)
        if response_format == "text":
            return result["text"]
        return _validated(result["json"], response_model, result["text"])

    def call_agent(self, task: str, *, response_model=None, timeout: float | str | None = _UNSET,
                   agent: str | None = None, stage: str | None = None, revision: int = 1,
                   checkout: dict | None = None):
        """The hub's full agent, with its tools. Not retried unless the hub sets
        `agent_max_attempts` (a retry could repeat a write). With a Pydantic
        `response_model`, the agent ends with JSON and a validated instance is
        returned; otherwise its reply text.

        With `agent=`, calls that isolated agent (a station) for this work
        item's `stage` instead: its own instructions and tools only, a result
        checked against its schema, saved so it never runs twice. A failed or
        malformed result raises `hubzoid.stations.StationOutputError` (or
        `StationError`) carrying the `call_id` for `hub.retry_station`. For a
        station with a sandbox, `checkout={"url": ..., "ref": ...}` copies a
        repository into it first, without any credential."""
        if agent is not None:
            from ..stations import service as station_service

            if stage is None:
                raise ValueError("A station call needs stage=, the work item stage it runs in.")
            return station_service.call(agent, task, stage=stage, revision=revision,
                                        response_model=response_model,
                                        timeout=None if timeout is _UNSET else timeout, checkout=checkout)
        if timeout is _UNSET:
            timeout = 600
        if _AGENT is None:
            raise RuntimeError(
                "hub.call_agent is not configured; call workflows.configure(agent=...) "
                "at boot (server/cli wires the hub runtime)"
            )
        if response_model is not None:
            from ..structured import json_instruction

            task = task + json_instruction(response_model.model_json_schema()).replace(
                "Respond with only", "Finish your reply with")
        ctx = _ctx()
        _recheck(ctx, "An agent call")
        from .deadlines import scope
        with scope(timeout):
            if _AGENT_STEP is not None:
                text = _AGENT_STEP(task, str(ctx.hub_dir), ctx.subject)
            else:
                text = _AGENT(task, hub_dir=ctx.hub_dir, subject=ctx.subject)
        if response_model is None:
            return text
        from ..structured import extract_json

        return _validated(extract_json(text), response_model, text)

    def retry_station(self, call_id: str, clarification: str, *, response_model=None):
        """The one retry of a failed or malformed station call, with a
        clarification for the agent. A second retry is refused."""
        from ..stations import service as station_service

        return station_service.retry(call_id, clarification, response_model=response_model)

    def save_handoff(self, kind: str, title: str, markdown: str) -> dict:
        """Save a document for the stations of this work item. Returns its id."""
        from ..stations import service as station_service

        return station_service.save_handoff_here(kind, title, markdown)

    def read_handoff(self, handoff_id: str) -> dict:
        """A document of this work item, by id."""
        from ..stations import service as station_service

        return station_service.read_handoff_here(handoff_id)

    # -- a person in the loop -------------------------------------------------------
    def approve(self, action: str, *, details=None, approvers=None) -> dict:
        """Stop until a person approves ``action`` (shown with ``details``,
        exactly). Waits durably: the run holds no process while it waits and
        continues after a restart. The person who asks is the account this run
        acts as, unless ``approvers`` names people (emails or account ids).
        Returns ``{"approved": bool, "note": str | None, "by": email}``."""
        req = self._wait_for(kind="approval", title=action, arguments=details, approvers=approvers)
        return {"approved": req["status"] == "approved", "note": req.get("note"),
                "by": req.get("decided_by_email")}

    def ask(self, question: str, *, options=None, approvers=None) -> str:
        """Ask a person one question and wait durably for the answer. ``options``
        is a list of 2 or 3 labels; the person may also type their own answer."""
        opts = [o if isinstance(o, dict) else {"label": str(o)} for o in (options or [])] or None
        req = self._wait_for(kind="question", title=question[:200], question=question, options=opts,
                             approvers=approvers)
        return req.get("answer") or ""

    def review_plan(self, path, *, title: str | None = None, approvers=None) -> dict:
        """Ask a person to approve one exact plan document (a file this run
        wrote, published as an artifact version). Editing the plan makes a new
        version, which needs its own approval. Returns ``{"approved": bool,
        "note": str | None, "by": email}``; a request for changes is not approved."""
        import hashlib

        from ..datadir import resolve

        source = Path(path) if Path(path).is_absolute() else resolve(_ctx().hub_dir, path)
        data = source.read_bytes()
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        # Publish a copy named by its digest, so the approved bytes are exactly
        # the published ones even if the source changes meanwhile.
        import re as _re

        slug = _re.sub(r"[^a-z0-9]+", "-", (title or source.stem).lower()).strip("-")[:60] or "plan"
        snap = self.data_dir / "plans" / digest[7:23] / f"{slug}{source.suffix}"  # named for people
        snap.parent.mkdir(parents=True, exist_ok=True)
        if not snap.exists():
            snap.write_bytes(data)
        people = [a for a in (approvers or []) if isinstance(a, str) and "@" in a]
        art = self.publish_artifact(snap, title=title or source.name,
                                    **({"audience": "people", "share_with": people} if people else {}))
        # The version number is assigned when the request is created (a
        # durable step): 1 + the earlier plans this run asked about.
        subject = {"name": title or source.name, "url": art.get("share_url") or art.get("url"),
                   "digest": digest, "plan": True}
        req = self._wait_for(kind="approval", title=subject["name"], subject=subject, approvers=approvers)
        return {"approved": req["status"] == "approved", "note": req.get("note"),
                "by": req.get("decided_by_email")}

    def _wait_for(self, **spec) -> dict:
        ctx = _ctx()
        _recheck(ctx, "Asking a person")
        ident = _identity(ctx)
        spec["approvers"] = list(spec.get("approvers") or ["requester"])
        payload = {"hub_dir": str(ctx.hub_dir), "hub": ctx.hub, "workflow_id": ctx.run_id or "",
                   "requester": ident.email or ident.subject, "account_id": ident.account_id or "", **spec}
        create = _HITL_CREATE_STEP or _hitl_create
        read = _HITL_READ_STEP or _hitl_read
        req = create(payload)
        if req["status"] == "pending":
            from .chat_link import post_request

            post_request(ctx.hub_dir, ctx.run or {}, ctx.workflow, req)  # the card, in the chat that started the run
        if req["status"] == "pending" and spec["approvers"] == ["requester"]:
            # Nobody watches a scheduled run: email the person a link to answer.
            from ..hitl.service import requests_url
            from .runtime import title_for

            what = spec.get("question") or spec["title"]
            who = f"{title_for(ctx.workflow)} on {ctx.hub}"
            self.send_email(f"Waiting for you: {spec['title'][:150]}",
                            f"{who} is waiting for your answer:\n\n{what}\n\n"
                            f"Answer it here: {requests_url()}\n", raise_on_failure=False)
        while req["status"] == "pending":
            if not _hitl_receive(req["id"]):
                import time

                time.sleep(1.0)
            req = read(str(ctx.hub_dir), ctx.hub, req["id"])
        _wait_out_hold(ctx.hub_dir, ctx.run_id or "")
        # Whoever decided, the run carries on only while its own account may
        # still use the hub: access may have ended while it waited.
        from .identity import recheck

        recheck(ctx.hub_dir, ctx.hub, _identity(ctx), what="Continuing after a person's decision")
        return req

    def call_jev(self, state, questions: dict, *, model: str = "typesafe/jev-1.13", timeout: float | str = 90) -> dict:
        """Typed decisions from TypeSafe's Jev through OpenRouter.
        Each question is a "noul" (does it hold?), "choice" (which label?) or
        "score" (where on an ordered scale?), with instructions and criteria;
        one request may mix them. Returns {question name: answer}, every answer
        checked against its question. Checkpointed as a step. Needs
        JEV_OPENROUTER_API_KEY; raises `hubzoid.jev.JevError` on any failure."""
        if _JEV is None:
            raise RuntimeError(
                "hub.call_jev is not configured; call workflows.configure(jev=...) at boot"
            )
        from .deadlines import remaining
        spec = {"model": model, "state": state, "questions": questions, "timeout": remaining(timeout)}
        ctx = _ctx()
        _recheck(ctx, "A Jev call")
        if _JEV_STEP is not None:
            data = _JEV_STEP(spec, str(ctx.hub_dir), ctx.subject)
        else:
            data = _JEV(spec, hub_dir=ctx.hub_dir, subject=ctx.subject)
        return data["answers"]


def _hitl_create(payload: dict) -> dict:
    from ..hitl import service

    hub_dir, hub_id = Path(payload["hub_dir"]), Path(payload["hub_dir"]).name.lower()
    if payload.get("workflow_id"):
        # A replay after a crash (the request was saved, the step was not)
        # finds the same pending request instead of asking twice.
        same = service.pending_for_workflow(hub_dir, hub_id, payload["workflow_id"], payload["kind"],
                                            payload["title"], (payload.get("subject") or {}).get("digest"))
        if same is not None:
            return same
    subject = payload.get("subject")
    if subject and subject.get("plan") and payload.get("workflow_id"):
        earlier = service.count_for_workflow(hub_dir, hub_id, payload["workflow_id"], payload["title"])
        payload["subject"] = {**subject, "version": earlier + 1}

    caller = service.Caller(account_id=payload.get("account_id") or payload["requester"],
                            email=payload["requester"], present=True, origin="workflow")
    return service.create(Path(payload["hub_dir"]), Path(payload["hub_dir"]).name.lower(), caller, kind=payload["kind"],
                          title=payload["title"], arguments=payload.get("arguments"),
                          question=payload.get("question"), options=payload.get("options"),
                          subject=payload.get("subject"), approvers=tuple(payload["approvers"]),
                          workflow_id=payload.get("workflow_id") or None)


def _hitl_read(hub_dir: str, hub: str, request_id: str) -> dict:
    from ..hitl import service

    return service.get(Path(hub_dir), Path(hub_dir).name.lower(), request_id)


# The hz_meta key a run waiting out a backup's hold leaves, so the backup
# does not wait for it in turn (``backup._waiting_for_people``).
HOLD_WAITING = "hold-waiting:"
HOLD_WAIT_LIMIT = 1800


def _wait_out_hold(hub_dir, run_id: str = "") -> None:
    """A backup copies the hub's state without waiting for runs parked on a
    person (``backup.running_runs``): one woken by a decision meanwhile waits
    until the backup's hold ends (a hold expires on its own), marked so the
    backup knows it is waiting too. A hold it cannot read is looked at again,
    for at most ``HOLD_WAIT_LIMIT`` seconds without an answer. The mark is
    always cleared on the way out, also when a recovered run replays this."""
    import time

    from ..access import store_for

    key = f"{HOLD_WAITING}{run_id}" if run_id else None
    marked = False
    unreadable_since = None
    try:
        while True:
            try:
                st = store_for(Path(hub_dir))
                if not st.schedule_hold():
                    return
                unreadable_since = None
                if key and not marked:
                    st.set_metadata(key, {"at": time.time()})
                    marked = True
            except Exception:  # noqa: BLE001 - cannot tell: look again shortly
                unreadable_since = unreadable_since or time.monotonic()
                if time.monotonic() - unreadable_since > HOLD_WAIT_LIMIT:
                    log.warning("workflows: the backup hold for %s could not be read for %d s; carrying on",
                                run_id or "a run", HOLD_WAIT_LIMIT)
                    return
                log.warning("workflows: could not read the backup hold; waiting", exc_info=True)
            time.sleep(5.0)
    finally:
        if key:
            try:
                store_for(Path(hub_dir)).clear_metadata(key)
            except Exception:  # noqa: BLE001 - the backup ignores an old mark
                log.warning("workflows: could not clear %s", key, exc_info=True)


def _hitl_receive(request_id: str) -> bool:
    """Inside a DBOS workflow: wait for the decision's message (or a periodic
    re-check). Elsewhere (a bare run in tests): False, and the caller polls."""
    try:
        from dbos import DBOS

        if not DBOS.workflow_id:
            return False
        DBOS.recv(topic=f"hitl:{request_id}", timeout_seconds=HITL_POLL_SECONDS)
        return True
    except Exception:  # noqa: BLE001 - outside a workflow
        return False


def _validated(value, response_model, raw_text: str):
    """Return `value` (a JSON object), or a `response_model` instance validated
    from it. Checked here, after the checkpointed call, so the caller gets
    ModelOutputError with the raw reply."""
    from ..structured import ModelOutputError

    if response_model is None:
        if not isinstance(value, dict):
            raise ModelOutputError("the model's JSON is not an object", raw_text)
        return value
    from pydantic import ValidationError

    try:
        return response_model.model_validate(value)
    except ValidationError as exc:
        raise ModelOutputError(f"the model's JSON did not match {response_model.__name__}: {exc}",
                               raw_text) from exc


hub = Hub()


def _hub_dir_here(hub_dir=None) -> Path:
    if hub_dir is not None:
        return Path(hub_dir)
    ctx = _run.get()
    if ctx is not None:
        return Path(ctx.hub_dir)
    env = os.environ.get("HUBZOID_HUB_DIR")
    if not env:
        raise RuntimeError("No hub here: pass hub_dir, or call this inside a workflow or hub tool.")
    return Path(env)


def data_dir(hub_dir=None) -> Path:
    """A private folder for a hub's own data files: `<hub>/.hubzoid/data/`.
    Agent file tools can't read it and backups include it. Workflows reach the
    same folder as `hub.data_dir`."""
    from ..datadir import state

    path = state(_hub_dir_here(hub_dir)) / "data"
    path.mkdir(parents=True, exist_ok=True)
    return path


class RequestUser:
    """The signed-in person a hub tool is answering, with the same shape as
    `hub.user`: id, email, attrs and can()."""

    def __init__(self, hub_dir: Path, hub: str, subject: str):
        self._hub_dir, self._hub, self.id = hub_dir, hub, subject

    @property
    def email(self) -> str:
        return self.id

    @property
    def attrs(self) -> dict:
        from ..access import store_for

        return store_for(self._hub_dir).attrs_for(self._hub, self.id)

    def can(self, permission: str, hub: str | None = None) -> bool:
        from ..access import store_for

        return store_for(self._hub_dir).can(self.id, hub or self._hub, permission)


def current_user(hub_dir=None):
    """Who a hub tool (`tools_local`) or workflow is acting for: inside a run,
    `hub.user`; in chat or MCP, the signed-in caller. None for nobody (an
    anonymous or system call)."""
    ctx = _run.get()
    if ctx is not None:
        return HubUser(ctx)
    from ..access import current_identity, normalize

    ident = current_identity()
    subject = normalize(getattr(ident, "user", "") or "")
    if ident.is_anonymous or not subject or subject.startswith("workflow:"):
        return None
    root = _hub_dir_here(hub_dir)
    return RequestUser(root, root.name.lower(), subject)


@contextmanager
def run_scope(*, hub: str, workflow: str, hub_dir, engine,
              settings: dict | None = None, subject: str = "",
              identity: dict | None = None, run_id: str = "", event: dict | None = None, owner=None,
              inputs=None, run: dict | None = None, published: list | None = None,
              work: dict | None = None) -> Iterator[None]:
    """Bind the run context for the duration of a workflow run, then restore.

    With `identity` (a RunIdentity dict) the run acts as that account: it is
    also bound as the request identity (surface `workflow`), so restricted tools,
    personal connections and usage rows all see the same person."""
    if identity:
        subject = identity["subject"]
    ctx = RunCtx(
        hub=hub, workflow=workflow, hub_dir=Path(hub_dir), engine=engine,
        settings=settings or {}, subject=subject or f"workflow:{workflow}",
        identity=identity, run_id=run_id or "", event=event, owner=owner,
        inputs=inputs, run=dict(run or {}), published=published if published is not None else [],
        work=work if work is not None else {},
    )
    token = _run.set(ctx)
    from ..usage import run_tag, run_trigger

    try:
        with run_tag(ctx.run_id, trigger=run_trigger(ctx.run.get("trigger") or "schedule", ctx.run.get("via"))):
            if identity:
                from ..access import Identity, identity_scope

                with identity_scope(_workflow_identity(hub_dir, hub, workflow, run_id, identity,
                                                       ctx.subject, run=ctx.run)):
                    yield
            else:
                yield
    finally:
        _run.reset(token)


def _workflow_identity(hub_dir, hub, workflow, run_id, identity: dict, subject: str, run: dict | None = None):
    """The request identity of a workflow run, with its run identity record
    (``access.run_identity``). Written once per run id: a run recovering after
    a restart gets its first record back, built from the account id stored
    with the run, never by looking the email up again. A run whose stored
    identity is a pre-account service subject is recorded as legacy."""
    from ..access import Identity, run_identity

    base = Identity.make(subject, surface="workflow")
    if not run_id:
        return base
    legacy = identity.get("source") == "legacy-service" or "@" not in (subject or "")
    fields = dict(run_kind="workflow", run_id=f"{hub}:{run_id}",
                  acts_as_id=None if legacy else identity.get("account_id"),
                  acts_as_email=None if legacy else subject, requested_by=subject,
                  started_from="workflow", origin_id=workflow, person_present=False,
                  credential_kind="workflow", legacy=legacy)
    # A "Run for me" report started over the API with a key or a machine
    # token carries that credential, so revoking the key or removing the app
    # stops it, queued or running (``evaluator.credential_live``).
    cred = (run or {}).get("credential") if (run or {}).get("trigger") == "api" else None
    if isinstance(cred, dict) and cred.get("kind") in ("api_key", "app_jwt") and cred.get("id"):
        fields.update(credential_kind=cred["kind"], credential_id=str(cred["id"]))
    if legacy:
        # A legacy run gets no extra trust from its record: it runs on its
        # grants alone whether or not the record is written.
        try:
            run_identity.admit(Path(hub_dir), **fields)
        except Exception:  # noqa: BLE001
            log.warning("workflow: legacy run identity not recorded", exc_info=True)
        return base
    record = run_identity.admit_or_refuse(Path(hub_dir), **fields)
    return run_identity.identity(record, "workflow")
