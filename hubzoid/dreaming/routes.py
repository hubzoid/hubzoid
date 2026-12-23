"""HTTP routes for Dreaming.

  GET  /api/dreaming                          status: on, schedule, last run, next due, pause, nudge
  POST /api/dreaming/run                      {dry_run, since_days, focus}: reviewers and managers, a person
  GET  /api/dreaming/runs                     recent runs
  GET  /api/dreaming/runs/{id}                one run and its report
  POST /api/dreaming/runs/{id}/cancel
  GET  /api/dreaming/explain?topic=           why something was or wasn't proposed
  POST /api/dreaming/review-chat              {conversation_id}: review one chat now
  POST /api/dreaming/questions/{topic}        {text}: answer a question; it comes back as a card to approve
"""
from __future__ import annotations

import asyncio

from fastapi import FastAPI, Request

from ..chat.common import db
from ..chat.engine_routes import read_json
from ..control.http import error
from . import service


def _err(exc):
    return error(exc.status, exc.code, exc.message)


def _human(request: Request, user) -> bool:
    auth = (request.headers.get("authorization") or "").lower()
    return not (auth.startswith("bearer ") or getattr(user, "via_key", False))


def mount(app: FastAPI, ctx) -> None:
    hub_dir = ctx.hub_dir

    async def reviewer(request: Request, *, mutation: bool = False):
        from ..learnings import service as ls

        user = await (ctx.mutation(request) if mutation else ctx.user(request))
        await ctx.may_use_hub(user)
        email = (getattr(user, "email", "") or "").lower()
        if not await db(ls.can_review_any, hub_dir, email):
            raise error(403, "permission_denied", "Only reviewers and managers can use Dreaming.")
        return user, email

    async def for_viewer(email: str, *runs: dict | None) -> None:
        """A reviewer who can't read other people's chats sees no chat on a topic,
        nor which chat someone else asked Dreaming to review."""
        from ..learnings import service as ls

        topics = [x for r in runs for x in ((r or {}).get("summary") or {}).get("topics") or []]
        others = [r for r in runs if r and r.get("conversation_id") and r.get("requested_by") != email]
        if (topics or others) and not await db(ls._can, hub_dir, email, "review_conversations"):
            for x in topics:
                x["chat"] = None
            for r in others:
                r["conversation_id"] = None

    @app.get("/api/dreaming")
    async def status(request: Request):
        _user, email = await reviewer(request)
        out = await db(service.status, hub_dir)
        await for_viewer(email, out["running"], out["last_run"])
        return out

    @app.post("/api/dreaming/run")
    async def run(request: Request):
        user, email = await reviewer(request, mutation=True)
        body = await read_json(request)
        dry = bool(body.get("dry_run", False))
        since = body.get("since_days")
        since = max(1, min(int(since), 365)) if since else None
        try:
            rid = await db(service.start, hub_dir, requested_by=email, dry_run=dry, since_days=since,
                           focus=body.get("focus"), scope="since" if since else "team")
        except service.DreamError as exc:
            raise _err(exc)
        if dry:
            out = await db(service.execute, hub_dir, rid, notify=False)
            await for_viewer(email, out)
            return out
        asyncio.get_running_loop().run_in_executor(None, lambda: service.execute(hub_dir, rid))
        return {"id": rid, "state": "queued", "note": "Running. Its report appears under Runs when it finishes."}

    @app.get("/api/dreaming/runs")
    async def runs(request: Request, limit: int = 20):
        _user, email = await reviewer(request)
        out = await db(service.list_runs, hub_dir, limit)
        await for_viewer(email, *out)
        return {"runs": out}

    @app.get("/api/dreaming/runs/{rid}")
    async def one_run(rid: int, request: Request):
        _user, email = await reviewer(request)
        r = await db(service.get_run, hub_dir, rid)
        if r is None:
            raise error(404, "not_found", "Run not found.")
        await for_viewer(email, r)
        return r

    @app.post("/api/dreaming/runs/{rid}/cancel")
    async def cancel(rid: int, request: Request):
        _user, email = await reviewer(request, mutation=True)
        try:
            out = await db(service.cancel, hub_dir, rid, actor=email)
        except service.DreamError as exc:
            raise _err(exc)
        await for_viewer(email, out)
        return out

    @app.get("/api/dreaming/explain")
    async def explain(request: Request, topic: str):
        _user, email = await reviewer(request)
        return await db(service.explain, hub_dir, topic, viewer=email)

    @app.post("/api/dreaming/review-chat")
    async def review_chat(request: Request):
        user = await ctx.mutation(request)
        await ctx.may_use_hub(user)
        email = (getattr(user, "email", "") or "").lower()
        body = await read_json(request)
        cid = str(body.get("conversation_id") or "")
        conv = await db(ctx.store.get_conversation, cid)
        # Only the person's own chat: reading someone else's goes through
        # Reviewing conversations, where every read is logged first.
        own = conv is not None and conv.get("owner_id") == getattr(user, "id", None)
        if conv is None or conv.get("deleted_at") or not own:
            raise error(404, "not_found", "That chat was not found.")
        try:
            return await db(service.review_chat, hub_dir, cid, requested_by=email)
        except service.DreamError as exc:
            raise _err(exc)

    @app.post("/api/dreaming/questions/{topic}")
    async def answer(topic: str, request: Request):
        user, email = await reviewer(request, mutation=True)
        if not _human(request, user):
            raise error(403, "permission_denied", "Sign in to answer. An API key can't.")
        body = await read_json(request)
        try:
            return await db(service.answer_question, hub_dir, topic, str(body.get("text") or ""), actor=email)
        except service.DreamError as exc:
            raise _err(exc)
