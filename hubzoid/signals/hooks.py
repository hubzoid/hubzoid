"""Where signals come from, called by the code that already handles each event.
Every hook is best effort: a signal never stops a rating, a regenerate or an
approval."""
from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger(__name__)


def _email(hub_dir: Path, account_id: str | None) -> str | None:
    if not account_id:
        return None
    try:
        from ..auth import users

        u = users.get(Path(hub_dir), account_id)
        return (u or {}).get("email")
    except Exception:  # noqa: BLE001
        return None


def rating(hub_dir: Path, *, account_id: str, conversation_id: str | None, message_id: str, rating: str | None,
           surface: str = "chat", note: str | None = None, channel: str | None = None) -> None:
    """A thumbs up or down (or its removal) on an answer."""
    try:
        from . import service

        email = _email(hub_dir, account_id)
        if email:
            for kind in ("rating_up", "rating_down"):
                service.remove_for_message(hub_dir, message_id, actor=email, kind=kind)
        if rating in ("positive", "negative"):
            service.record(hub_dir, "rating_up" if rating == "positive" else "rating_down", account_id=account_id,
                           email=email, conversation_id=conversation_id, message_id=message_id, surface=surface,
                           note=note, channel=channel)
    except Exception:  # noqa: BLE001
        log.warning("signals: could not record a rating", exc_info=True)


def event(hub_dir: Path, kind: str, *, account_id: str | None, email: str | None = None,
          conversation_id: str | None, message_id: str | None, run_id: str | None = None,
          surface: str = "chat", note: str | None = None) -> None:
    """A regenerate, an undo or a rejected action."""
    try:
        from . import service

        service.record(hub_dir, kind, account_id=account_id, email=email or _email(hub_dir, account_id),
                       conversation_id=conversation_id, message_id=message_id, run_id=run_id, surface=surface,
                       note=note)
    except Exception:  # noqa: BLE001
        log.warning("signals: could not record a %s", kind, exc_info=True)
