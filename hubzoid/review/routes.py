"""HTTP routes for reviewing conversations.

  GET /api/review/notice                      {active, text}: shown in every chat while anyone holds the permission
  GET /api/review/conversations?filter=&q=&before=   a page of chats (holders of Review conversations)
  GET /api/review/conversations/{id}          one chat, read only
  GET /api/review/log[/export]                the read log (the owner)
  GET /api/review/my-reads                    when my own chats were opened
  GET /api/review/holders                     who holds the permission (the owner)
"""
from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse

from ..chat.common import db
from ..control.http import error
from . import service


def _cred(user) -> str:
    kind = getattr(user, "credential", "") or "session"
    ref = (getattr(user, "credential_id", "") or "")[:12]
    return f"{kind}:{ref}" if ref else kind


def _via(request: Request, user) -> str:
    auth = (request.headers.get("authorization") or "").lower()
    return "api" if auth.startswith("bearer ") or getattr(user, "via_key", False) else "app"


def _owner(user) -> bool:
    return bool(getattr(user, "is_admin", False) or getattr(user, "credential", "") == "local")


def mount(app: FastAPI, ctx) -> None:
    hub_dir = ctx.hub_dir

    @app.get("/api/review/notice")
    async def notice(request: Request):
        user = await ctx.user(request)
        await ctx.may_use_hub(user)
        out = await db(service.notice, hub_dir)
        # Whether this person may read others' chats and see the read log, so the
        # app can show the page without a refused (and logged) attempt.
        email = (getattr(user, "email", "") or "").lower()
        out["can_review"] = bool(email) and await db(service.may_review, hub_dir, email)
        out["owner"] = _owner(user)
        # An administrator's reads go only in the owner's log, so the page tells them so.
        out["admin"] = bool(email) and await db(service.is_admin, hub_dir, email)
        return out

    @app.get("/api/review/conversations")
    async def list_chats(request: Request, q: str | None = None, before: float | None = None, limit: int = 25):
        user = await ctx.user(request)
        await ctx.may_use_hub(user)
        flt = request.query_params.get("filter") or None
        try:
            return await db(service.list_chats, hub_dir, reviewer=getattr(user, "email", ""), via=_via(request, user),
                            credential=_cred(user), flt=flt, query=q, before=before, limit=limit)
        except service.ReviewError as exc:
            raise error(exc.status, exc.code, exc.message)

    @app.get("/api/review/conversations/{cid}")
    async def read_chat(cid: str, request: Request):
        user = await ctx.user(request)
        await ctx.may_use_hub(user)
        try:
            return await db(service.read_chat, hub_dir, cid, reviewer=getattr(user, "email", ""),
                            via=_via(request, user), credential=_cred(user))
        except service.ReviewError as exc:
            raise error(exc.status, exc.code, exc.message)

    @app.get("/api/review/log")
    async def read_log(request: Request, limit: int = 200):
        user = await ctx.user(request)
        await ctx.may_use_hub(user)
        if not _owner(user):
            raise error(403, "owner_only", "Only the owner can see this. You can see who opened your own chats in Settings, Memory.")
        return {"items": await db(service.read_log, hub_dir, viewer=user.email, owner_only=True, limit=limit)}

    @app.get("/api/review/log/export")
    async def export_log(request: Request):
        user = await ctx.user(request)
        await ctx.may_use_hub(user)
        if not _owner(user):
            raise error(403, "owner_only", "Only the owner can download this.")
        text = await db(service.export_log, hub_dir)
        return PlainTextResponse(text, media_type="text/csv",
                                 headers={"content-disposition": 'attachment; filename="review-log.csv"'})

    @app.get("/api/review/my-reads")
    async def my_reads(request: Request):
        user = await ctx.user(request)
        await ctx.may_use_hub(user)
        return {"items": await db(service.my_reads, hub_dir, user.id)}

    @app.get("/api/review/holders")
    async def holders(request: Request):
        user = await ctx.user(request)
        await ctx.may_use_hub(user)
        if not _owner(user):
            raise error(403, "owner_only", "Only the owner can see who can read chats.")
        return {"holders": await db(service.holders, hub_dir), "notice": await db(service.notice, hub_dir)}
