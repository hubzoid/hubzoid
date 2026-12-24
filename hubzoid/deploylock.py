"""Who runs a deployment, decided before anything changes.

The edge of a deployment holds ``<state>/supervisor.lock`` for its lifetime.
Before this release that lock was exclusive and taken late, after the database
was migrated and the manifest rewritten, so a second edge changed both and only
then stopped.

Now `hubzoid run` decides first, under ``<state>/publish.lock`` (which only
serializes start-ups):

* exclusive: this edge is **alone**, as before;
* else, when the deployment allows two edges at once (`overlap_allowed`), shared:
  this edge is **overlapping** another for the minutes of a deploy;
* else it stops, having changed nothing.

An edge that is alone and allows overlap turns its lock into a shared one once
it has written the manifest, so the next deploy's edge can start beside it.
`hubzoid upgrade` still needs the lock exclusive: it waits for every edge.

On Windows there is no lock (as before)."""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

ALONE = "alone"
OVERLAPPING = "overlapping"
PUBLISH_WAIT_SECONDS = 120.0


class Refused(RuntimeError):
    """Another process holds the deployment in a way this one can't join."""


def overlap_allowed(*, all_external: bool, operational_url: str, env=None) -> str | None:
    """None when two edges of this deployment may run at once, else why not.

    Two edges share only what is safe to share when every hub runs as its own
    service (the edge runs no hub), the operational database is PostgreSQL
    (advisory locks pick one edge to record alerts), and the deployment key
    comes from HUBZOID_SECRET_KEY (no key file to race on)."""
    env = os.environ if env is None else env
    if os.name == "nt":
        return "Windows has no deployment lock"
    if not all_external:
        return "this edge runs agents itself"
    if not str(operational_url).startswith(("postgresql", "postgres:")):
        return "the operational database is not PostgreSQL"
    if not (env.get("HUBZOID_SECRET_KEY") or "").strip():
        return "HUBZOID_SECRET_KEY is not set"
    return None


@dataclass
class Hold:
    """The deployment's lock as this process holds it."""
    state_dir: Path
    mode: str = ALONE
    fh: object | None = None
    shared: bool = False
    may_overlap: bool = False
    # The shared lock was taken away (only an older Hubzoid, which takes no
    # publish.lock, can do that): `regain` takes it back when it can.
    lost: bool = False
    _publish: object | None = field(default=None, repr=False)

    @property
    def overlapping(self) -> bool:
        return self.mode == OVERLAPPING

    def share(self) -> None:
        """Alone and allowed to overlap: let the next deploy's edge in.

        Linux makes a conversion two steps (release, then take). Every edge of
        this release converts and starts under publish.lock, so none of them
        can take the lock in between."""
        if self.fh is None or self.shared:
            return
        import fcntl

        fcntl.flock(self.fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
        self.shared = True

    def alone_now(self) -> bool:
        """For an overlapping edge: whether every other edge has gone. Checked
        only while no edge is starting (publish.lock free); the lock goes back
        to shared either way.

        Linux turns a shared lock into an exclusive one in two steps: it lets
        the shared lock go, then tries for the exclusive one. When that fails
        this edge holds nothing, so it takes the shared lock back at once.
        Nothing can take the deployment in between: edges start, and
        `hubzoid upgrade` takes it, under publish.lock, which this holds."""
        if self.fh is None:
            return True
        import fcntl

        with _publishing(self.state_dir, wait=0.0) as got:
            if not got:
                return False
            try:
                fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                self.regain()
                return False
            if not self.regain():
                return False
            self.mode = ALONE
            return True

    def regain(self) -> bool:
        """Hold the shared lock again (after an exclusive attempt, or once it
        was lost). False, and ``lost``, when another process holds the
        deployment exclusively: only an older Hubzoid can."""
        if self.fh is None:
            return True
        import fcntl

        try:
            fcntl.flock(self.fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            self.lost = True
            return False
        self.lost, self.shared = False, True
        return True

    def release_publish(self) -> None:
        fh, self._publish = self._publish, None
        if fh is not None:
            fh.close()  # closing the file releases its lock

    def close(self) -> None:
        self.release_publish()
        fh, self.fh = self.fh, None
        if fh is not None:
            fh.close()


@contextmanager
def _publishing(state_dir: Path, *, wait: float):
    """publish.lock, waited for up to ``wait`` seconds. Yields whether it was
    taken."""
    fh = _take_publish(state_dir, wait=wait)
    try:
        yield fh is not None
    finally:
        if fh is not None:
            fh.close()


def _take_publish(state_dir: Path, *, wait: float):
    import fcntl

    fh = open(Path(state_dir) / "publish.lock", "a+")
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except OSError:
            if time.monotonic() >= deadline:
                fh.close()
                return None
            time.sleep(0.2)


def exclusive(state_dir: Path, *, wait: float = 5.0):
    """supervisor.lock, exclusive and kept (the open file), or None when
    another process holds the deployment. Taken under publish.lock, so it
    never lands in the moment an overlapping edge checks whether it is alone
    (`Hold.alone_now`)."""
    import fcntl

    state_dir = Path(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    with _publishing(state_dir, wait=wait) as got:
        if not got:
            return None
        fh = open(state_dir / "supervisor.lock", "a+")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return None
        return fh


def take(state_dir: Path, *, may_overlap: bool, wait: float = PUBLISH_WAIT_SECONDS) -> Hold:
    """Decide how this process holds the deployment, before it changes
    anything. Raises Refused when it can't. The returned Hold keeps
    publish.lock until `release_publish` (once the manifest is written)."""
    state_dir = Path(state_dir)
    if os.name == "nt":
        return Hold(state_dir)
    import fcntl

    state_dir.mkdir(parents=True, exist_ok=True)
    publish = _take_publish(state_dir, wait=wait)
    if publish is None:
        raise Refused(f"Another `hubzoid run` has been starting this deployment ({state_dir}) for over "
                      f"{wait:.0f} s. Try again when it has started, or stop it.")
    fh = open(state_dir / "supervisor.lock", "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        if not may_overlap:
            fh.close()
            publish.close()
            raise Refused(f"Another `hubzoid run` is already running this deployment ({state_dir}). "
                          "Use `hubzoid status`.")
        try:
            fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            publish.close()
            raise Refused(f"Another `hubzoid run` holds this deployment ({state_dir}): an older Hubzoid, or "
                          "one that runs agents itself. Stop it first.") from None
        return Hold(state_dir, OVERLAPPING, fh, shared=True, may_overlap=True, _publish=publish)
    return Hold(state_dir, ALONE, fh, may_overlap=may_overlap, _publish=publish)
