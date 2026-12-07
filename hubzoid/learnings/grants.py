"""The permissions this feature adds, registered where they are enforced. They
sit together in the Console's Learning group.

* Suggest learnings: suggest a change to the agent's knowledge, for a reviewer
  to approve. Reviewers and managers have it without a grant.
  A hub can open suggesting to everyone who uses it (``learning.suggest:
  everyone`` in hubzoid.yaml).
* Review learnings: approve or reject learnings about the agent's knowledge.
  Someone who manages the agent can always review everything, including
  skills, sub-agents and the main instructions.
* Review conversations: read other people's chats with this agent, read only,
  announced in every chat, each read logged before it is shown. Only an
  organization administrator grants it, and the holder can't pass it on.
"""
from __future__ import annotations

from ..capabilities import Capability, register

SUGGEST_LEARNINGS = register(Capability(
    permission="suggest_learnings", label="Suggest learnings", group="learning",
    description="Suggest a change to this agent's knowledge from chat. A reviewer approves it before it is used.",
    surfaces=("chat", "mcp"),
))

REVIEW_LEARNINGS = register(Capability(
    permission="review_learnings", label="Review learnings", group="learning",
    description="Approve or reject learnings about this agent's knowledge. Managers review everything.",
    surfaces=("chat", "mcp"),
))

REVIEW_CONVERSATIONS = register(Capability(
    permission="review_conversations", label="Read other people's chats", group="learning",
    description="Read other people's chats with this agent, read only. People see a notice, and every read is "
                "logged before it is shown. Only an admin can give it.",
    surfaces=("chat", "mcp"), sensitive=True, delegate_grantable=False,
))
