"""Whether usage telemetry is on, off or in log mode, and why.

Any one off wins (docs/telemetry.md):

1. ``DO_NOT_TRACK`` is 1, true or yes.
2. ``HUBZOID_TELEMETRY`` is 0, false, off or no. ``log`` prints each event and
   sends nothing.
3. ``hubzoid telemetry off`` saved it (user config file, or the operational
   store of a hosted hub).
4. ``CI`` or ``GITHUB_ACTIONS`` is set, unless ``HUBZOID_TELEMETRY_URL``
   points somewhere else.

Checked again right before every send, so an off takes effect at once. A bad
value never raises: it falls back to the default.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

DEFAULT_URL = "https://telemetry.hubzoid.com"
# PostHog project key of the "Hubzoid SDK" project. Write only: it can send
# events and read nothing, so it is safe in the code (Mastra does the same).
DEFAULT_KEY = "phc_rkVsy945rj7vADQnRgg6k6FrT9EehdVp9L7KLVrSFNJf"

ENV = "HUBZOID_TELEMETRY"
URL_ENV = "HUBZOID_TELEMETRY_URL"
KEY_ENV = "HUBZOID_TELEMETRY_KEY"
TAG_ENV = "HUBZOID_TELEMETRY_TAG"
OFF_VALUES = frozenset({"0", "false", "off", "no", "disabled", "disable"})
TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
CI_KEYS = ("CI", "GITHUB_ACTIONS")
_KEYS = ("DO_NOT_TRACK", ENV, URL_ENV, KEY_ENV, TAG_ENV, *CI_KEYS)


@dataclass(frozen=True)
class Status:
    mode: str  # "on", "off" or "log"
    reason: str

    @property
    def on(self) -> bool:
        return self.mode == "on"

    @property
    def active(self) -> bool:
        """On or log: events are built (sent or printed)."""
        return self.mode in ("on", "log")


def _clean(value) -> str:
    return str(value or "").strip().lower()


def env(extra: dict | None = None) -> dict:
    """The telemetry settings: the process environment, with a hub's .env
    values for keys the process does not set (CLI commands run in a hub)."""
    out = {k: os.environ[k] for k in _KEYS if k in os.environ}
    for k, v in (extra or {}).items():
        if k not in _KEYS or v is None:
            continue
        if k not in out:
            out[k] = v
        elif k == "DO_NOT_TRACK" and _clean(v) in TRUE_VALUES:
            out[k] = v  # any one off wins
        elif k == ENV and _clean(v) in OFF_VALUES | {"log"} and _clean(out[k]) not in OFF_VALUES:
            out[k] = v
    return out


def hub_env(hub_dir: Path | None) -> dict:
    """The telemetry keys from ``<hub>/.env``, or {} (never raises)."""
    if hub_dir is None:
        return {}
    try:
        path = Path(hub_dir) / ".env"
        if not path.is_file():
            return {}
        from dotenv import dotenv_values

        values = dotenv_values(path)
        return {k: v for k, v in values.items() if k in _KEYS and v is not None}
    except Exception:  # noqa: BLE001 - a broken .env never breaks a command
        return {}


def destination(values: dict | None = None) -> tuple[str, str, bool]:
    """(base URL, project key, is ours)."""
    values = env() if values is None else values
    url = (values.get(URL_ENV) or "").strip().rstrip("/")
    if not url or not url.startswith(("http://", "https://")):
        return DEFAULT_URL, DEFAULT_KEY, True
    key = (values.get(KEY_ENV) or "").strip() or DEFAULT_KEY
    return url, key, url == DEFAULT_URL


def internal(values: dict | None = None) -> bool:
    values = env() if values is None else values
    return _clean(values.get(TAG_ENV)) == "internal"


def status(values: dict | None = None, *, saved_off: str | None = None) -> Status:
    """The mode and what decided it. ``saved_off`` names where a saved off
    was found ("this computer", "this hub"), or None."""
    values = env() if values is None else values
    if _clean(values.get("DO_NOT_TRACK")) in TRUE_VALUES:
        return Status("off", "DO_NOT_TRACK is set")
    raw = _clean(values.get(ENV))
    if raw in OFF_VALUES:
        return Status("off", f"{ENV}={values.get(ENV)}")
    if raw == "log":
        return Status("log", f"{ENV}=log (printed, never sent)")
    if saved_off:
        return Status("off", f"turned off with `hubzoid telemetry off` on {saved_off}")
    found = ci(values)
    if found and destination(values)[2]:
        return Status("off", f"{found} is set")
    if _under_pytest() and not _local(destination(values)[0]):
        return Status("off", "running under Hubzoid's tests")
    return Status("on", "on by default")


def ci(values: dict | None = None) -> str | None:
    """The CI variable that is set (``CI``, else ``GITHUB_ACTIONS``), or None.
    ``CI=false`` counts as not set."""
    values = env() if values is None else values
    for key in CI_KEYS:
        if (values.get(key) or "").strip() and _clean(values.get(key)) not in OFF_VALUES:
            return key
    return None


def _local(url: str) -> bool:
    from urllib.parse import urlsplit

    return (urlsplit(url).hostname or "") in ("127.0.0.1", "localhost", "::1")


def _under_pytest() -> bool:
    """Hubzoid's own test runs never reach our destination, even when a test
    forgets to switch telemetry off. A test that wants to send points
    HUBZOID_TELEMETRY_URL at a local collector."""
    return "PYTEST_CURRENT_TEST" in os.environ or "pytest" in sys.modules
