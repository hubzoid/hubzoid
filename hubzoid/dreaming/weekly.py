"""The weekly message to reviewers and the owner, after a scheduled run.

The record is always the run in Settings, Learnings. A Slack direct message
goes to each linked reviewer and manager when the hub has a Slack connection.
"""
from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger(__name__)


def text(hub_dir: Path, summary: dict) -> str:
    from ..learnings.slack_notices import note_name

    try:
        from ..loaders.agents import display_name

        name = display_name(Path(hub_dir))
    except Exception:  # noqa: BLE001 - the folder name is still a name
        name = Path(hub_dir).name
    lines = []
    p = summary.get("proposed") or []
    if p:
        lines.append(f"*{len(p)} suggested improvement{'s' if len(p) != 1 else ''} for {name}*")
        lines += [f"- {x['title']} ({note_name(x['path'])})" for x in p]
    q = summary.get("questions") or []
    if q:
        lines.append("*Questions for you*")
        lines += [f"- {x['question']}" for x in q]
    themes = summary.get("themes") or {}
    if themes:
        lines.append("*Themes*: " + ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in sorted(themes.items())))
    ba = summary.get("before_after") or []
    if ba:
        lines.append("*Before and after* (counts, not proof)")
        lines += [f"- {x['title']}: {x['before']} incidents before, {x['after']} after" for x in ba]
    learned = summary.get("learned_this_week") or []
    if learned:
        lines.append("*Learned this week*")
        lines += [f"- {x['title']} (from {x['from']})" for x in learned]
    unused = (summary.get("no_recorded_use_30d") or {})
    if unused.get("learnings") or unused.get("notes"):
        lines.append(f"*No recorded use in 30 days*: {len(unused.get('learnings') or [])} learnings, "
                     f"{len(unused.get('notes') or [])} notes. {unused.get('note', '')}")
    if not lines:
        lines.append(f"Dreaming for {name}: {summary.get('result', 'nothing new')}.")
        prog = summary.get("progress") or []
        lines += [f"- {x}" for x in prog[:10]]
    return "\n".join(lines)


def send(hub_dir: Path, summary: dict) -> int:
    from ..channels import store
    from ..learnings import service as ls
    from ..learnings import slack_notices as sn

    conns = sn._connections(hub_dir)
    if not conns:
        return 0
    body = text(hub_dir, summary)
    sent = 0
    for conn in conns:
        emails = {(lk.get("account_email") or "").lower() for lk in store.list_links(hub_dir, conn.hub, "slack")}
        for email in sorted(e for e in emails if e and ls.can_review_any(hub_dir, e)):
            user = sn._slack_user(hub_dir, conn, email)
            if not user:
                continue
            try:
                sn._dm(conn, user, body)
                sent += 1
            except Exception:  # noqa: BLE001
                log.warning("dreaming: weekly message to a reviewer failed", exc_info=True)
    return sent
