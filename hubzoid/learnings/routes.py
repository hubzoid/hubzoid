"""HTTP routes for learnings, the six switches, publishing, history and Memory.

  GET  /api/learning/settings                 the switches, where learnings publish, the Dreaming nudge
  PUT  /api/learning/settings                 {key, on}: the owner only, a person's own session
  GET  /api/learnings?status=&source=         learnings (reviewers see all, others their own and approved)
  GET  /api/learnings/inbox                   what waits for me: learnings and hub changes in one list
  GET  /api/learnings/people?who=a,b          full names for the people these pages name
  GET  /api/learnings/{id}                    one, with its diff, status lines and revisions
  POST /api/learnings                         suggest {file, kind, title, replace, text, why}
  POST /api/learnings/{id}/decision           {decision, revision, digest, note}: a person, never a key
  POST /api/learnings/{id}/change             {action: edit|retire|withdraw, text, why}
  POST /api/learnings/{id}/try                {question}: one preview turn, no tools, nothing saved
  GET  /api/learnings/publish                 publishing status and recent attempts
  POST /api/learnings/publish                 {dry_run}: run the publisher now (managers)
  GET  /api/learnings/history[/export]        the activity log (reviewers and managers)

  GET    /api/memories                        my entries on this agent
  POST   /api/memories                        {text, replaces}
  PATCH  /api/memories/{id}                   {text, expected_revision}
  DELETE /api/memories/{id}                   forget one
  DELETE /api/memories                        forget everything
  GET    /api/memories/export                 one Markdown file
  POST   /api/memories/tidy                   {apply}: duplicates first, with a preview
"""
from __future__ import annotations

import logging
import time

from fastapi import FastAPI, Query, Request
from fastapi.responses import PlainTextResponse

from .. import memories
from ..budgets import BudgetError
from ..chat.common import db
from ..chat.engine_routes import read_json
from ..control.http import error
from . import log as activity, publisher, service, settings as switches
from .checks import clip

logger = logging.getLogger(__name__)


def _first_line(text) -> str:
    """A title when none was given: the text's first heading or line, in plain words."""
    from .checks import title_from

    return title_from(text)


def _err(exc):
    return error(exc.status, exc.code, exc.message, **getattr(exc, "extra", {}))


def _cred(user) -> str:
    kind = getattr(user, "credential", "") or "session"
    ref = (getattr(user, "credential_id", "") or "")[:12]
    return f"{kind}:{ref}" if ref else kind


def _human(request: Request, user) -> bool:
    auth = (request.headers.get("authorization") or "").lower()
    return not (auth.startswith("bearer ") or getattr(user, "via_key", False))


def _owner(user) -> bool:
    return bool(getattr(user, "is_admin", False) or getattr(user, "credential", "") == "local")


def mount(app: FastAPI, ctx) -> None:
    hub_dir = ctx.hub_dir

    async def who(request: Request, *, mutation: bool = False):
        user = await (ctx.mutation(request) if mutation else ctx.user(request))
        await ctx.may_use_hub(user)   # the hub entry gate: use_hub, and not suspended
        return user, (getattr(user, "email", "") or "").lower()

    def privacy(viewer: str, ch: dict, out: dict) -> dict:
        """A reviewer who can't open the chat sees no link to it."""
        if out.get("conversation_id") and viewer != ch.get("proposed_by"):
            if not service._can(hub_dir, viewer, "review_conversations"):
                out["conversation_id"] = None
        return out

    # -- switches --------------------------------------------------------------------------
    @app.get("/api/learning/settings")
    async def get_settings(request: Request):
        user, email = await who(request)
        detail = await db(switches.detail, hub_dir)
        pub = await db(publisher.status, hub_dir)
        out = {"switches": detail, "can_change": _owner(user) and _human(request, user),
               "publish": pub, "database": _database(hub_dir)}
        try:
            from ..dreaming import service as dreaming

            out["dreaming_nudge"] = await db(dreaming.nudge, hub_dir)
        except Exception:  # noqa: BLE001
            out["dreaming_nudge"] = None
        return out

    @app.put("/api/learning/settings")
    async def put_settings(request: Request):
        user, email = await who(request, mutation=True)
        body = await read_json(request)
        key = str(body.get("key") or "")
        if not _human(request, user) or not _owner(user):
            await db(activity.refused, hub_dir, actor=email, via="api", action="setting_refused", kind="setting",
                     target=key, credential=_cred(user), reason="owner_only")
            raise error(403, "owner_only", "Only an admin can change these settings.")
        try:
            out = await db(switches.set_, hub_dir, key, bool(body.get("on")), actor=email, via="app",
                           credential=_cred(user))
        except switches.SettingsError as exc:
            raise _err(exc)
        if key == "dreaming":
            try:
                from ..dreaming import scheduler as dream_scheduler

                dream_scheduler.poke(hub_dir)
            except Exception:  # noqa: BLE001
                pass
        return out

    # -- learnings -------------------------------------------------------------------------
    @app.get("/api/learnings")
    async def list_learnings(request: Request, status: str | None = None, source: str | None = None):
        _user, email = await who(request)
        review = await db(service.can_review_any, hub_dir, email)
        items = await db(service.visible, hub_dir, email, status=status or None, source=source or None)
        out = [privacy(email, c, await db(service.public, hub_dir, c, viewer=email, full=False)) for c in items]
        return {"items": out, "can_review": review, "can_suggest": await db(service.can_suggest, hub_dir, email),
                "on": await db(switches.on, hub_dir, "learnings")}

    @app.get("/api/learnings/inbox")
    async def inbox(request: Request):
        _user, email = await who(request)
        items = await db(service.inbox, hub_dir, email)
        return {"items": items}

    @app.get("/api/learnings/people")
    async def people(request: Request, who_: str = Query("", alias="who")):
        """Full names for the people a learning, a run or a read names, so a page
        says "Ana Smith", not "ana". A reviewer, a manager or someone who reviews
        chats gets any name asked for; anyone else only their own and those of
        the people behind the learnings they can see. An unknown name is left out
        and the page falls back to the address."""
        _user, email = await who(request)
        asked = {s.strip().lower() for s in who_.split(",") if "@" in s}
        asked = set(sorted(asked)[:200])
        if not asked:
            return {"names": {}}
        wide = (await db(service.can_review_any, hub_dir, email)
                or await db(service._can, hub_dir, email, "review_conversations"))
        if not wide:
            seen = {email}
            for c in await db(service.visible, hub_dir, email):
                seen.update(str(c.get(k) or "").lower() for k in ("proposed_by", "decided_by"))
            asked &= seen
        return {"names": await db(_names, hub_dir, asked)}

    @app.get("/api/learnings/publish")
    async def publish_status(request: Request):
        _user, email = await who(request)
        if not await db(service.can_review_any, hub_dir, email):
            raise error(403, "permission_denied", "Only reviewers can see this.")
        return {**(await db(publisher.status, hub_dir)), "attempts": await db(publisher.attempts, hub_dir)}

    @app.post("/api/learnings/publish")
    async def publish_now(request: Request):
        user, email = await who(request, mutation=True)
        if not await db(service.is_manager, hub_dir, email):
            raise error(403, "permission_denied", "Only a manager of this agent can do this.")
        body = await read_json(request)
        return await db(publisher.run_now, hub_dir, actor=email, dry_run=bool(body.get("dry_run")))

    @app.get("/api/learnings/history")
    async def history(request: Request, kind: str | None = None, target: str | None = None,
                      before: int | None = None):
        _user, email = await who(request)
        if not await db(service.can_review_any, hub_dir, email):
            raise error(403, "permission_denied", "Only reviewers and managers can see the history.")
        items = await db(activity.history, hub_dir, kind=kind or None, target=target, before_id=before)
        items = await db(service.with_lines, hub_dir, items)
        # Agent changes are named, not shown as a bare "approved".
        ids = [r["target"] for r in items if r.get("kind") == "hub_change" and r.get("target")]
        if ids:
            try:
                from ..hub_changes import service as hc

                named = await db(hc.titles, hub_dir, ids)
                for r in items:
                    if r.get("kind") == "hub_change" and str(r.get("target") or "").isdigit():
                        r["title"] = named.get(int(r["target"]))
            except Exception:  # noqa: BLE001 - history still shows without titles
                logger.warning("learnings: could not name agent changes in the history", exc_info=True)
        # Only a manager may download it: a reviewer isn't offered a button that refuses.
        return {"items": items, "can_export": await db(service.is_manager, hub_dir, email)}

    @app.get("/api/learnings/history/export")
    async def history_export(request: Request):
        _user, email = await who(request)
        if not await db(service.is_manager, hub_dir, email):
            raise error(403, "permission_denied", "Only a manager of this agent can download the history.")
        text = await db(activity.export_csv, hub_dir)
        return PlainTextResponse(text, media_type="text/csv",
                                 headers={"content-disposition": 'attachment; filename="learning-history.csv"'})

    @app.get("/api/learnings/{lid}")
    async def get_learning(lid: int, request: Request):
        _user, email = await who(request)
        ch = await db(service.get, hub_dir, lid)
        review = await db(service.can_review_any, hub_dir, email)
        if ch is not None and not review and ch["proposed_by"] != email:
            # As in the list: someone else's learning only while it is in use, and
            # their edit or stop only while the learning behind it is.
            behind = await db(service.get, hub_dir, ch["undoes"]) if ch.get("undoes") else None
            if ch["status"] != "approved" or (
                    behind is not None and behind["proposed_by"] != email and behind["status"] != "approved"):
                ch = None
        if ch is None:
            raise error(404, "not_found", "There is no such learning.")
        out = privacy(email, ch, await db(service.public, hub_dir, ch, viewer=email))
        out["revisions"] = await db(service.revisions, hub_dir, lid)
        return out

    @app.post("/api/learnings")
    async def suggest(request: Request):
        user, email = await who(request, mutation=True)
        body = await read_json(request)
        path = str(body.get("file") or body.get("path") or "")
        if path:
            # "pricing" names a note: its file, or a new one.
            try:
                path = await db(service.resolve_note, hub_dir, path)
            except service.LearningError as exc:
                raise _err(exc)
        if not path and body.get("topic"):
            from .tools import _slug

            path = f"knowledge/_learned/{_slug(str(body['topic']))}.md"
        try:
            ch = await db(service.suggest, hub_dir, actor=email, via="api" if not _human(request, user) else "app",
                          path=path, kind=str(body.get("kind") or ("correct" if body.get("replace") else "add")),
                          title=clip(str(body.get("title") or body.get("topic") or _first_line(body.get("text")))),
                          find_text=body.get("replace"), new_text=body.get("text"), why=body.get("why"),
                          present=_human(request, user), origin="own_words" if _human(request, user) else "unknown",
                          credential=_cred(user))
        except service.LearningError as exc:
            raise _err(exc)
        return await db(service.public, hub_dir, ch, viewer=email)

    @app.post("/api/learnings/{lid}/decision")
    async def decide(lid: int, request: Request):
        user, email = await who(request, mutation=True)
        body = await read_json(request)
        if str(body.get("decision") or "") == "approve" and (body.get("revision") is None or not body.get("digest")):
            # An approval names exactly what was read: its revision and digest.
            raise error(400, "binding_required", "Open the learning again, then decide.")
        try:
            ch = await db(service.decide, hub_dir, lid, actor=email, decision=str(body.get("decision") or ""),
                          revision=body.get("revision"), digest=body.get("digest"), note=body.get("note"),
                          via="app", credential=_cred(user), human=_human(request, user))
        except service.LearningError as exc:
            raise _err(exc)
        out = await db(service.public, hub_dir, ch, viewer=email)
        if ch["status"] == "approved" and ch["level"] == "manager":
            from ..chat.authoring_routes import _reload_runtime

            out["runtime_reloaded"] = await _reload_runtime(ctx)
        return out

    @app.post("/api/learnings/{lid}/change")
    async def change(lid: int, request: Request):
        user, email = await who(request, mutation=True)
        body = await read_json(request)
        before = await db(service.get, hub_dir, lid)
        if body.get("now") and before is not None and (
                body.get("revision") is None or not body.get("digest")
                or str(body.get("revision")) != str(before.get("revision"))
                or body.get("digest") != before.get("digest")):
            # Stop now applies at once, so it must name exactly the version that was on screen.
            raise error(409, "revision_conflict", "This changed since you opened it. Read it again.")
        try:
            ch = await db(service.change, hub_dir, lid, actor=email, action=str(body.get("action") or ""),
                          new_text=body.get("text"), why=body.get("why"), via="app",
                          present=_human(request, user), credential=_cred(user))
            # Undo, minutes after the person kept it by their own decision: the
            # retire it just filed is theirs to approve, so it is approved now.
            if (body.get("undo") and str(body.get("action")) in ("retire", "reverse") and before is not None
                    and _human(request, user) and before.get("decided_by") == email
                    and before.get("proposed_by") == email and ch.get("status") == "pending"
                    and time.time() - float(before.get("decided_at") or 0) < 600
                    and await db(service.can_review, hub_dir, email, ch["level"])):
                ch = await db(service.decide, hub_dir, ch["id"], actor=email, decision="approve",
                              revision=ch["revision"], digest=ch["digest"], via="app", credential=_cred(user),
                              human=True, note="Undone on the chat card.")
            # Stop using, asked on the Learnings page by a reviewer of this learning
            # who confirmed it there: it stops now, if it is still the version they
            # confirmed (else the stop is taken back). Anyone else's stop waits for review.
            elif (body.get("now") and str(body.get("action")) in ("retire", "reverse") and _human(request, user)
                    and ch.get("status") == "pending" and ch.get("undoes") == lid
                    and await db(service.can_review, hub_dir, email, ch["level"])):
                stop = ch["id"]
                try:
                    ch = await db(service.decide, hub_dir, ch["id"], actor=email, decision="approve",
                                  revision=ch["revision"], digest=ch["digest"], note=body.get("why") or None,
                                  via="app", credential=_cred(user), human=True, target_revision=body.get("revision"))
                except service.LearningError:
                    await db(service.change, hub_dir, stop, actor=email, action="withdraw", via="app",
                             credential=_cred(user))
                    raise
        except service.LearningError as exc:
            raise _err(exc)
        out = await db(service.public, hub_dir, ch, viewer=email)
        if ch["status"] == "approved" and ch["level"] == "manager":
            # Approved here (Undo or Stop now): reload like a normal approval does.
            from ..chat.authoring_routes import _reload_runtime

            out["runtime_reloaded"] = await _reload_runtime(ctx)
        if body.get("undo") and str(body.get("action")) in ("withdraw", "retire", "reverse"):
            # Undo on the chat card right after it was kept: a hint the keep was wrong.
            from ..signals import hooks

            await db(hooks.event, hub_dir, "undo", account_id=user.id, email=email,
                     conversation_id=ch.get("conversation_id"), message_id=ch.get("message_id"),
                     note=f"learning #{lid} undone")
        return out

    @app.post("/api/learnings/{lid}/try")
    async def try_it(lid: int, request: Request):
        user, email = await who(request, mutation=True)
        ch = await db(service.get, hub_dir, lid)
        if ch is None or not await db(service.can_review, hub_dir, email, ch["level"]):
            raise error(403, "permission_denied", "Only a reviewer of this learning can try it.")
        body = await read_json(request)
        from . import try_it as preview

        try:
            return await db(preview.preview, hub_dir, lid, str(body.get("question") or ""), viewer=email)
        except (service.LearningError, BudgetError) as exc:   # a spending limit is said in its own words
            raise _err(exc)

    # -- memory ----------------------------------------------------------------------------
    def _origin(request, user) -> str:
        return "app" if _human(request, user) else "api"

    @app.get("/api/memories")
    async def list_memories(request: Request, status: str = "active"):
        user, email = await who(request)
        items = await db(memories.list_, hub_dir, user.id, status=status, email=email)
        out = await db(memories.tidy, hub_dir, user.id, email)
        return {"items": items, "on": await db(memories.enabled, hub_dir), "budget": out["budget"],
                "used": out["used"], "tidy_suggested": out["suggested"]}

    @app.post("/api/memories")
    async def add_memory(request: Request):
        user, email = await who(request, mutation=True)
        body = await read_json(request)
        try:
            return await db(memories.save, hub_dir, user.id, email, str(body.get("text") or ""),
                            origin=_origin(request, user), replaces=body.get("replaces"))
        except memories.MemoryError_ as exc:
            raise _err(exc)

    @app.get("/api/memories/export")
    async def export_memories(request: Request):
        user, email = await who(request)
        text = await db(memories.export_md, hub_dir, user.id, email)
        return PlainTextResponse(text, media_type="text/markdown",
                                 headers={"content-disposition": 'attachment; filename="memory.md"'})

    @app.post("/api/memories/tidy")
    async def tidy_memories(request: Request):
        user, email = await who(request, mutation=True)
        body = await read_json(request)
        return await db(memories.tidy, hub_dir, user.id, email, apply=bool(body.get("apply")))

    @app.patch("/api/memories/{mid}")
    async def edit_memory(mid: int, request: Request):
        user, email = await who(request, mutation=True)
        body = await read_json(request)
        try:
            return await db(memories.update, hub_dir, user.id, email, mid, str(body.get("text") or ""),
                            via=_origin(request, user), expected_revision=body.get("expected_revision"))
        except memories.MemoryError_ as exc:
            raise _err(exc)

    @app.delete("/api/memories/{mid}")
    async def delete_memory(mid: int, request: Request):
        user, email = await who(request, mutation=True)
        try:
            out = await db(memories.delete, hub_dir, user.id, email, mid, via=_origin(request, user))
        except memories.MemoryError_ as exc:
            raise _err(exc)
        if request.query_params.get("undo") == "1":   # Undo on the chat card: the agent kept the wrong thing
            from ..signals import hooks

            await db(hooks.event, hub_dir, "undo", account_id=user.id, email=email,
                     conversation_id=out.get("conversation_id"), message_id=out.get("message_id"),
                     note=f"memory #{mid} undone")
        return out

    @app.delete("/api/memories")
    async def delete_all_memories(request: Request):
        user, email = await who(request, mutation=True)
        n = await db(memories.delete_all, hub_dir, user.id, email, via=_origin(request, user))
        return {"deleted": n}


def _names(hub_dir, subjects) -> dict[str, str]:
    """Each person's name as the organization knows it, for those it knows."""
    from pathlib import Path

    from ..access import store_for

    try:
        store = store_for(Path(hub_dir))
    except Exception:  # noqa: BLE001 - the page keeps the addresses
        logger.warning("learnings: could not read people's names", exc_info=True)
        return {}
    out = {}
    for s in subjects:
        try:
            row = store.identity(s)
        except Exception:  # noqa: BLE001
            row = None
        name = str((row or {}).get("display") or "").strip()
        if name and name.lower() != s:
            out[s] = name
    return out


def _database(hub_dir) -> str:
    """Which database holds learnings and memory, without secrets."""
    from .. import db as dblib

    url = dblib.operational_url(hub_dir)
    if url.startswith("sqlite"):
        return "SQLite: " + url.split("///", 1)[-1]
    import re

    return re.sub(r"//[^@/]*@", "//", url).split("?")[0]
