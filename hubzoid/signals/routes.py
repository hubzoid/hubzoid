"""HTTP routes for signals, offers, "Based on", eval checks and erasure.

  GET    /api/signals?kind=&conversation_id=&message_id=&mine=   cleaned, limited by access
  DELETE /api/signals/{id}                    take back your own (a manager may remove any)
  GET    /api/signals/opt-out                 my opt-out: {signals, offers}
  PUT    /api/signals/opt-out                 {signals, offers}: stop recording me / mute offers
  GET    /api/messages/{id}/based-on          the files an answer read and the learnings that applied
  POST   /api/offers/{id}/accept              {digest}: one tap, only for the exact text shown
  POST   /api/offers/{id}/decline
  POST   /api/learnings/{id}/check            run the eval check for one learning (reviewers)
  POST   /api/review/erase                    {email}: preview; {email, confirm}: erase (the owner)
"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, Request

from ..chat.common import db
from ..chat.engine_routes import read_json
from ..control.http import error
from . import check, erase, offers, service



def _file_name(path: str) -> str:
    """"knowledge/delivery-times.md" reads as "Delivery times", as the portal names it."""
    stem = Path(path).stem
    if stem.upper() == "AGENTS":
        return "Instructions"
    words = stem.replace("-", " ").replace("_", " ").strip()
    return (words[:1].upper() + words[1:]) or path

def _err(exc):
    return error(exc.status, exc.code, exc.message)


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

    @app.get("/api/signals")
    async def list_signals(request: Request, kind: str | None = None, conversation_id: str | None = None,
                           message_id: str | None = None, mine: bool = False, limit: int = 200):
        from ..learnings import service as ls

        _user, email = await who(request)
        reviewer = await db(ls.can_review_any, hub_dir, email)
        rows = await db(service.list_, hub_dir, viewer_email=email, reviewer=reviewer, kind=kind,
                        conversation_id=conversation_id, message_id=message_id, mine=mine, limit=limit)
        return {"signals": rows, "scope": "everyone's" if reviewer and not mine else "your own",
                "counts": await db(service.counts, hub_dir) if reviewer else None}

    @app.delete("/api/signals/{sid}")
    async def remove_signal(sid: int, request: Request):
        from ..learnings import service as ls

        _user, email = await who(request, mutation=True)
        manager = await db(ls.is_manager, hub_dir, email)
        try:
            return await db(service.remove, hub_dir, sid, actor=email, manager=manager)
        except service.SignalError as exc:
            raise _err(exc)

    @app.get("/api/chat-lines")
    async def chat_lines(request: Request, memories: str = "", signals: str = "", offers: str = ""):
        """The current state of the lines under one answer: your own rows only."""
        user, email = await who(request)

        def ids(v: str) -> list[int]:
            return [int(x) for x in v.split(",") if x.strip().isdigit()][:50]

        return await db(service.line_states, hub_dir, account_id=user.id, email=email, memory_ids=ids(memories),
                        signal_ids=ids(signals), offer_ids=ids(offers))

    @app.get("/api/signals/opt-out")
    async def get_optout(request: Request):
        user, _email = await who(request)
        return await db(service.optout, hub_dir, user.id)

    @app.put("/api/signals/opt-out")
    async def put_optout(request: Request):
        user, email = await who(request, mutation=True)
        body = await read_json(request)
        return await db(service.set_optout, hub_dir, user.id, email,
                        signals_off=body.get("signals") if "signals" in body else None,
                        offers_off=body.get("offers") if "offers" in body else None)

    @app.get("/api/messages/{mid}/based-on")
    async def based_on(mid: str, request: Request):
        user, _email = await who(request)
        # Only someone who may read the answer sees what it read.
        conv_id = await db(_conversation_of, ctx, mid)
        if conv_id is None:
            raise error(404, "not_found", "That message was not found.")
        try:
            await db(_readable, ctx, conv_id, user)
        except Exception:  # noqa: BLE001
            raise error(404, "not_found", "That message was not found.")
        items = await db(service.based_on, hub_dir, mid)
        return {"message_id": mid, "based_on": items,
                "note": "What this answer read, with the learnings that applied. A hint, not proof."}

    @app.post("/api/messages/{mid}/wrong")
    async def wrong_passage(mid: str, request: Request):
        """"This is wrong" on one file under Based on: a correction tied to that passage."""
        user, email = await who(request, mutation=True)
        if not _human(request, user):
            raise error(403, "permission_denied", "Sign in to report an answer. An API key can't.")
        conv_id = await db(_conversation_of, ctx, mid)
        if conv_id is None:
            raise error(404, "not_found", "That message was not found.")
        try:
            await db(_readable, ctx, conv_id, user)
        except Exception:  # noqa: BLE001
            raise error(404, "not_found", "That message was not found.")
        body = await read_json(request)
        path = str(body.get("path") or "")
        parts = [x for x in path.split("/") if x]
        # The topic is the note's name, or the skill's folder.
        topic = (parts[-2] if len(parts) > 1 and parts[-1] == "SKILL.md" else (parts[-1] if parts else "")
                 ).removesuffix(".md") or None
        try:
            s = await db(service.record, hub_dir, "correction", account_id=user.id, email=email,
                         conversation_id=conv_id, message_id=mid, surface="chat",
                         note=str(body.get("note") or f"Reported {_file_name(path)} as wrong")[:500], topic=topic, target_path=path)
        except service.SignalError as exc:
            raise _err(exc)
        if s is None:
            return {"recorded": False, "message": "Not recorded: signals are off, or you opted out."}
        return {"recorded": True, "signal": s}

    @app.post("/api/offers/{oid}/accept")
    async def accept_offer(oid: int, request: Request):
        user, email = await who(request, mutation=True)
        if not _human(request, user):
            raise error(403, "permission_denied", "Sign in to answer. An API key can't.")
        body = await read_json(request)
        try:
            return await db(offers.accept, hub_dir, oid, account_id=user.id, email=email,
                            digest=str(body.get("digest") or ""), credential="session")
        except offers.OfferError as exc:
            raise _err(exc)
        except Exception as exc:  # a learning check refused the text
            if hasattr(exc, "status") and hasattr(exc, "code"):
                raise _err(exc)
            raise

    @app.post("/api/offers/{oid}/decline")
    async def decline_offer(oid: int, request: Request):
        user, email = await who(request, mutation=True)
        try:
            return await db(offers.decline, hub_dir, oid, account_id=user.id, email=email)
        except offers.OfferError as exc:
            raise _err(exc)

    @app.post("/api/learnings/{lid}/check")
    async def run_check(lid: int, request: Request):
        from ..learnings import service as ls

        _user, email = await who(request, mutation=True)
        ch = await db(ls.get, hub_dir, lid)
        if ch is None or not await db(ls.can_review, hub_dir, email, ch["level"]):
            raise error(403, "permission_denied", "Only a reviewer of this learning can test it.")
        body = await read_json(request)
        limit = max(1, min(int(body.get("limit") or check.DEFAULT_LIMIT), 25))
        try:
            return await db(check.run, hub_dir, lid, actor=email, limit=limit)
        except ls.LearningError as exc:
            raise error(exc.status, exc.code, exc.message)

    @app.post("/api/review/erase")
    async def erase_person(request: Request):
        user, email = await who(request, mutation=True)
        if not _owner(user) or not _human(request, user):
            raise error(403, "permission_denied", "Only the owner can erase a person's data.")
        body = await read_json(request)
        try:
            if not body.get("confirm"):
                return {"preview": await db(erase.preview, hub_dir, str(body.get("email") or ""))}
            return await db(erase.erase, hub_dir, str(body.get("email") or ""), actor=email,
                            confirm=str(body.get("confirm")))
        except erase.EraseError as exc:
            raise _err(exc)


def _conversation_of(ctx, message_id: str) -> str | None:
    import sqlalchemy as sa

    from ..chat.store import messages

    with ctx.store.engine.connect() as c:
        return c.execute(sa.select(messages.c.conversation_id).where(messages.c.id == message_id)).scalar()


def _readable(ctx, conversation_id: str, user) -> None:
    actor = ctx.engine.actor(user)
    with ctx.store.engine.connect() as conn:
        ctx.engine._readable(conn, conversation_id, actor)
