"""The web app's usage-telemetry notice (docs/telemetry.md).

  GET   /api/telemetry/notice           the notice for me, or {"show": false}
  POST  /api/telemetry/notice/dismiss   hide it for me

Shown to the people who run the deployment (organization administrators and
agent managers) while usage counts are on, until each of them dismisses it.
Teammates who only chat never see it. Nothing here sends an event.
"""
from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

from fastapi import FastAPI, Request

from ..control import authz


def _key(person: str) -> str:
    # Settings keys are short: a hash of the person's id, never the id itself.
    return "notice:" + hashlib.sha256(person.encode()).hexdigest()[:24]


def mount(app: FastAPI, hub_dir: Path, **_ctx) -> None:
    hub_dir = Path(hub_dir)

    def _notice(person: str) -> dict:
        from . import DOCS_URL, state, status

        current = status(hub_dir, store=True)
        if not current.on or state.StoreState(hub_dir).seen(_key(person)):
            return {"show": False}
        return {"show": True, "docs": DOCS_URL,
                "text": "Hubzoid sends anonymous usage counts (runs, versions, errors by type) so its makers "
                        "can see what works. Never prompts, replies, files, names or keys.",
                "turn_off": "Run `hubzoid telemetry off`, or set HUBZOID_TELEMETRY=0 in the hub's settings."}

    @app.get("/api/telemetry/notice")
    async def notice(request: Request):
        p = await authz.principal(request, hub_dir)
        if not (p.org_admin or p.hubs):
            return {"show": False}
        try:
            return await asyncio.to_thread(_notice, p.id)
        except Exception:  # noqa: BLE001 - a notice never breaks the app
            return {"show": False}

    @app.post("/api/telemetry/notice/dismiss")
    async def dismiss(request: Request):
        authz.same_origin(request)
        p = await authz.principal(request, hub_dir)
        from . import state

        def _save() -> None:
            state.StoreState(hub_dir).claim(_key(p.id))

        try:
            await asyncio.to_thread(_save)
        except Exception:  # noqa: BLE001
            pass
        return {"show": False}
