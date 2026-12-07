"""Core-shipped hub change tools, gated by ``curator``.

Every hub has them, but the caller needs the ``curator`` grant (shown in the
Console as Save shared knowledge), or manages the hub, on an allowed surface.
Installing the tools grants nothing.

* ``remember`` is no longer here: it is the old name for ``save_learning``
  (``hubzoid.learnings.tools``), which needs Suggest learnings and is reviewed.
* ``read_hub_file``, ``propose_hub_change`` and ``hub_change_status`` let a
  person change the hub's instructions and knowledge from chat.

All of them go through ``hubzoid.hub_changes``: a hub manager's change to
knowledge/ applies at once; anyone else's is a proposal reviewed in Settings,
Hub changes, then written and committed exactly. Knowledge reads are
disk-live, so an applied change is used by the very next call.
"""
from __future__ import annotations

from ..capabilities import Capability, register

# The capability a caller needs, registered here where it is enforced so the
# Console row and the guard share one id.
CURATOR = register(Capability(
    permission="curator", label="Edit this agent from chat", group="tools", section="from_chat",
    description="Propose and apply direct changes to this agent's instructions and knowledge from chat or an "
                "assistant. A manager approves each change.",
    surfaces=("chat", "mcp", "workflow"),
))
CURATOR_PERMISSION = CURATOR.permission


def make(ctx) -> list:
    from ..hub_changes.tools import make as make_tools

    return make_tools(ctx.hub_dir)
