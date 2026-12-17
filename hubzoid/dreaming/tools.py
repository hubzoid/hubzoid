"""MCP and chat tools for Dreaming: run_dreaming (a dry run first), dreaming_status
and explain_dreaming. Only for someone who reviews learnings or manages the agent.
The improve-hub skill uses them."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from agents import FunctionTool


def make(hub_dir) -> list[FunctionTool]:
    hub_dir = Path(hub_dir)

    def _who() -> str | None:
        from ..hitl.gate import caller
        from ..learnings import service as ls

        c = caller()
        email = (getattr(c, "email", "") or "").lower() if c is not None else ""
        return email if email and ls.can_review_any(hub_dir, email) else None

    async def run_invoke(_ctx, input_str: str) -> str:
        from . import service

        args = json.loads(input_str or "{}") or {}
        email = await asyncio.to_thread(_who)
        if not email:
            return "[not available: only reviewers and managers can use Dreaming]"
        try:
            out = await asyncio.to_thread(service.run_now, hub_dir, requested_by=email,
                                          dry_run=bool(args.get("dry_run", True)), focus=args.get("focus"),
                                          since_days=args.get("since_days"))
        except service.DreamError as exc:
            return f"[not started: {exc.message}]"
        return json.dumps(out, default=str)

    async def status_invoke(_ctx, input_str: str) -> str:
        from . import service

        if not await asyncio.to_thread(_who):
            return "[not available: only reviewers and managers can use Dreaming]"
        return json.dumps(await asyncio.to_thread(service.status, hub_dir), default=str)

    async def explain_invoke(_ctx, input_str: str) -> str:
        from . import service

        args = json.loads(input_str or "{}") or {}
        email = await asyncio.to_thread(_who)
        if not email:
            return "[not available: only reviewers and managers can use Dreaming]"
        return json.dumps(await asyncio.to_thread(service.explain, hub_dir, str(args.get("topic") or ""),
                                                  viewer=email), default=str)

    obj = {"type": "object", "additionalProperties": False}
    return [
        FunctionTool(name="run_dreaming",
                     description=("Review how this agent was used (corrections, ratings, recent chats) and propose "
                                  "improvements as learnings for a person to approve. Nothing is applied. Run with "
                                  "dry_run true first: it counts what would be read and how many model calls a "
                                  "real run makes, without making any."),
                     params_json_schema={**obj, "properties": {
                         "dry_run": {"type": "boolean", "description": "true (the default) only counts what a "
                                     "run would read and cost. false runs it."},
                         "focus": {"type": "string", "description": "Optional: one topic to look at, e.g. "
                                   "'refunds'."},
                         "since_days": {"type": "integer", "description": "Optional: read chats from the last "
                                        "this many days. Left out, it reads the chats since the last run."}},
                         "required": []},
                     on_invoke_tool=run_invoke, strict_json_schema=False),
        FunctionTool(name="dreaming_status",
                     description="Dreaming: on or off, its schedule, the last run's report and the next run.",
                     params_json_schema={**obj, "properties": {}, "required": []},
                     on_invoke_tool=status_invoke, strict_json_schema=False),
        FunctionTool(name="explain_dreaming",
                     description=("Why Dreaming did or did not propose something on a topic: the incidents, how "
                                  "many people, what was left out and why."),
                     params_json_schema={**obj, "properties": {"topic": {"type": "string", "description":
                                                                        "The topic, e.g. 'refunds'."}},
                                         "required": ["topic"]},
                     on_invoke_tool=explain_invoke, strict_json_schema=False),
    ]
