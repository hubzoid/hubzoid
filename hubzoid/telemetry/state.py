"""Where telemetry keeps its few facts: the install id, a saved off, whether
the notice was shown, and which milestones were already sent.

* On a laptop: ``telemetry.json`` in the user's Hubzoid config folder
  (``$XDG_CONFIG_HOME/hubzoid``, else ``~/.config/hubzoid``), next to
  ``credentials.json``. Delete it for a new install id.
* On a hosted hub (``HUBZOID_DATA_DIR`` set), or wherever that folder cannot be
  written: the hub's operational store (``hz_auth_settings``), so a container
  redeploy keeps the same install and a saved off.

Nothing here raises: a failure reads as "nothing stored".
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from pathlib import Path

log = logging.getLogger("hubzoid.telemetry")

FILE = "telemetry.json"
FOLDS_FILE = "telemetry-folds.json"  # counts of repeated events (fold.py)
_PREFIX = "telemetry_"


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    if not base:
        try:
            base = str(Path.home() / ".config")
        except (RuntimeError, KeyError, OSError):
            # No home folder (a container user with no passwd entry and no
            # HOME): a folder nothing can be read from or written to, so
            # every read is "nothing stored" and every write fails quietly.
            return Path(os.devnull) / "hubzoid"
    return Path(base) / "hubzoid"


def hosted(env: dict | None = None) -> bool:
    """Runs as a hosted hub: a data folder, or sign-in on."""
    env = os.environ if env is None else env
    if (env.get("HUBZOID_DATA_DIR") or "").strip():
        return True
    return (env.get("HUBZOID_AUTH") or "").strip().lower() in ("1", "true", "yes", "on")


class FileState:
    """The user config file. Writes are atomic and locked."""

    def __init__(self, folder: Path | None = None):
        self.folder = Path(folder) if folder else config_dir()
        self.path = self.folder / FILE

    def read(self, path: Path | None = None) -> dict:
        try:
            data = json.loads((path or self.path).read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def writable(self) -> bool:
        try:
            if self.path.exists():
                return os.access(self.path, os.W_OK)
            probe = self.folder
            while not probe.exists() and probe != probe.parent:
                probe = probe.parent
            return probe.is_dir() and os.access(probe, os.W_OK)
        except (OSError, ValueError):  # a folder on the way that cannot be read
            return False

    def update(self, change, *, blocking: bool = True, path: Path | None = None) -> dict | None:
        """Apply ``change(data) -> data`` under a lock; the new data, or None.
        ``blocking=False``: give up at once when another process holds the lock."""
        from .._file_lock import lock, unlock

        path = path or self.path
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            with open(self.folder / "telemetry.lock", "a+") as fh:
                lock(fh, blocking=blocking)
                try:
                    data = change(self.read(path))
                    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
                    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
                    os.chmod(tmp, 0o600)
                    tmp.replace(path)
                    return data
                finally:
                    unlock(fh)
        except Exception:  # noqa: BLE001
            log.debug("telemetry: could not write %s", path, exc_info=True)
            return None

    def update_folds(self, change) -> dict | None:
        """The counts of repeated events (fold.py), in their own file."""
        return self.update(change, path=self.folder / FOLDS_FILE)

    # -- facts ------------------------------------------------------------------
    def install_id(self, *, create: bool) -> tuple[str | None, bool]:
        """(id, created now)."""
        found = _uuid(self.read().get("install_id"))
        if found or not create:
            return found, False
        made = {}

        def change(data):
            if _uuid(data.get("install_id")):
                return data
            made["id"] = str(uuid.uuid4())
            return {**data, "install_id": made["id"], "created_at": int(time.time())}

        data = self.update(change)
        if data is None:
            return None, False
        return _uuid(data.get("install_id")), bool(made)

    def disabled(self) -> bool:
        return self.read().get("disabled") is True

    def set_disabled(self, off: bool) -> bool:
        return self.update(lambda d: {**d, "disabled": bool(off)}) is not None

    def notice_shown(self) -> bool:
        return bool(self.read().get("notice_shown"))

    def mark_notice(self) -> bool:
        """Saved without waiting (a command never waits on the notice)."""
        return self.update(lambda d: {**d, "notice_shown": int(time.time())}, blocking=False) is not None

    def claim(self, name: str) -> bool:
        """True once per name: the first caller wins, across processes."""
        won = {}

        def change(data):
            done = list(data.get("milestones") or [])
            if name in done:
                return data
            won["yes"] = True
            return {**data, "milestones": done + [name]}

        return self.update(change) is not None and bool(won)

    def seen(self, name: str) -> bool:
        """Whether ``claim(name)`` was already won."""
        return name in (self.read().get("milestones") or [])

    def owe(self, name: str) -> None:
        """A milestone that happened and is not yet accepted: the next event
        carries it, in this process or a later one (``owed``)."""
        def change(data):
            owed = list(data.get("owed") or [])
            return data if name in owed else {**data, "owed": owed + [name]}

        if name not in self.owed():
            self.update(change)

    def owed(self) -> list[str]:
        return [n for n in (self.read().get("owed") or []) if isinstance(n, str)]


class StoreState:
    """The hub's operational store: shared by every process of a deployment."""

    def __init__(self, hub_dir: Path):
        self.hub_dir = Path(hub_dir)

    def _get(self, name: str) -> str | None:
        from ..auth import settings

        return settings.get(self.hub_dir, _PREFIX + name)

    def _setdefault(self, name: str, value: str) -> str:
        from ..auth import settings

        return settings.setdefault(self.hub_dir, _PREFIX + name, value)

    def _put(self, name: str, value: str) -> None:
        from ..auth import settings

        settings.put(self.hub_dir, _PREFIX + name, value, actor="telemetry")

    def install_id(self, *, create: bool, seed: str | None = None) -> tuple[str | None, bool]:
        try:
            found = _uuid(self._get("install_id"))
            if found or not create:
                return found, False
            mine = seed or str(uuid.uuid4())
            got = _uuid(self._setdefault("install_id", mine))
            return got, got == mine and not seed
        except Exception:  # noqa: BLE001
            log.debug("telemetry: store unreadable for the install id", exc_info=True)
            return None, False

    def project_id(self, hub_name: str) -> str | None:
        """A random id per hub, stored under a hash of its folder name (the
        name itself is never sent, and keys stay short)."""
        import hashlib

        key = "project:" + hashlib.sha256(hub_name.encode("utf-8")).hexdigest()[:16]
        try:
            return _uuid(self._setdefault(key, str(uuid.uuid4())))
        except Exception:  # noqa: BLE001
            log.debug("telemetry: store unreadable for the project id", exc_info=True)
            return None

    def disabled(self) -> bool:
        """Read straight from the store, past the settings cache, so an off
        saved by another process counts at once."""
        try:
            import sqlalchemy as sa

            from .. import db
            from ..auth.schema import settings

            url = db.operational_url(self.hub_dir)
            if url.startswith("sqlite") and not Path(url.split("///", 1)[-1]).is_file():
                return False  # no store yet: nothing saved, and none is made here
            # The plain engine: reading a switch never migrates the store.
            with db.operational_engine(self.hub_dir).connect() as conn:
                row = conn.execute(sa.select(settings.c.value).where(
                    settings.c.key == _PREFIX + "disabled")).first()
            return bool(row) and row[0] == "1"
        except Exception:  # noqa: BLE001
            # Unreadable is not "on": the caller drops the event (fail closed).
            raise

    def set_disabled(self, off: bool) -> bool:
        try:
            self._put("disabled", "1" if off else "0")
            return True
        except Exception:  # noqa: BLE001
            log.debug("telemetry: could not save the switch in the store", exc_info=True)
            return False

    def claim(self, name: str) -> bool:
        """True for exactly one caller per name, across every process that
        shares the store (the insert that wins)."""
        try:
            token = f"{os.getpid()}:{uuid.uuid4().hex}"
            return self._setdefault(name, token) == token
        except Exception:  # noqa: BLE001
            log.debug("telemetry: claim %s failed", name, exc_info=True)
            return False

    def update_folds(self, change) -> dict | None:
        """The counts of repeated events (fold.py), shared by the deployment's
        processes. Read past the settings cache. Two processes writing at the
        same moment can lose a count."""
        try:
            from ..auth import settings

            settings._cache.pop(settings._key(self.hub_dir, _PREFIX + "folds"), None)
            data = json.loads(self._get("folds") or "{}")
            data = change(data if isinstance(data, dict) else {})
            self._put("folds", json.dumps(data, separators=(",", ":"), sort_keys=True))
            return data
        except Exception:  # noqa: BLE001
            log.debug("telemetry: could not keep counts in the store", exc_info=True)
            return None

    def seen(self, name: str) -> bool:
        try:
            return self._get(name) is not None
        except Exception:  # noqa: BLE001
            return False

    def owe(self, name: str) -> None:
        """As ``FileState.owe``, shared by the deployment's processes."""
        try:
            owed = self.owed()
            if name not in owed:
                self._put("owed", json.dumps(owed + [name]))
        except Exception:  # noqa: BLE001
            log.debug("telemetry: could not keep an owed milestone", exc_info=True)

    def owed(self) -> list[str]:
        try:
            found = json.loads(self._get("owed") or "[]")
            return [n for n in found if isinstance(n, str)] if isinstance(found, list) else []
        except Exception:  # noqa: BLE001
            return []


def _uuid(value) -> str | None:
    try:
        return str(uuid.UUID(str(value))) if value else None
    except (ValueError, TypeError):
        return None


def for_install(hub_dir: Path | None) -> FileState | StoreState:
    """Where this process keeps the install id and milestone claims: the
    store for a hosted hub (or when the config folder cannot be written),
    else the user's config file."""
    file_state = FileState()
    if hub_dir is not None and (hosted() or not file_state.writable()):
        return StoreState(Path(hub_dir))
    return file_state


def saved_off(hub_dir: Path | None, *, store: bool = False) -> str | None:
    """Where a saved off was found, or None. ``store``: also read the hub's
    operational store (hub processes and the sender thread of a hosted hub;
    never the caller of a CLI command, which must not wait on a database)."""
    try:
        if FileState().disabled():
            return "this computer"
    except Exception:  # noqa: BLE001
        pass
    if hub_dir is not None and store:
        try:
            if StoreState(Path(hub_dir)).disabled():
                return "this hub"
        except Exception:  # noqa: BLE001 - fail closed: nothing is sent while it can't be read
            return "this hub (its setting could not be read)"
    return None
