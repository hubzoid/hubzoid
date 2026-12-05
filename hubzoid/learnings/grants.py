"""The two permissions this feature adds, registered where they are enforced.

* Review learnings: approve or reject learnings about the agent's knowledge.
  Someone who manages the agent can always review everything, including
  skills, sub-agents and the main instructions.
* Review conversations: read other people's chats with this agent, read only,
  announced in every chat, each read logged before it is shown. Only an
  organization administrator grants it, and the holder can't pass it on.
"""
from __future__ import annotations

from ..capabilities import Capability, register

REVIEW_LEARNINGS = register(Capability(
    permission="review_learnings", label="Review learnings", group="tools", section="chat",
    description="Approve or reject learnings about this agent's knowledge. Managers review everything.",
    surfaces=("chat", "mcp"),
))

REVIEW_CONVERSATIONS = register(Capability(
    permission="review_conversations", label="Review conversations", group="admin",
    description="Read other people's chats with this agent, read only. People see a notice, and every read is "
                "logged before it is shown. Only an admin can give it.",
    surfaces=("chat", "mcp"), sensitive=True, delegate_grantable=False,
))
