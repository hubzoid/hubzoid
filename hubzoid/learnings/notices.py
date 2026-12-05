"""Notices: a reviewer hears about a new suggestion, the person who suggested
hears the outcome. The web app's inbox is always the record; Slack, when the
hub has a Slack connection, carries the daily digest and the outcome."""
from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)


def new_suggestion(hub_dir: Path, ch: dict) -> None:
    from . import slack_notices

    slack_notices.new_suggestion(hub_dir, ch)


def outcome(hub_dir: Path, ch: dict) -> None:
    from . import slack_notices

    slack_notices.outcome(hub_dir, ch)
