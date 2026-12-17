"""The background sender: never blocks, never raises, never keeps a process alive.

One sender per process (Agno's design, agno/api/api.py): a bounded queue that
drops when full, a daemon thread that posts batches with one reused httpx
client and a short timeout, no retry, and a bounded wait at exit (0.5 s for a
CLI command, 1.5 s when a post is already under way, 2 s for a server). A process that was forked or copied starts its
own sender on first use (PID check).

Everything that could be slow (reading the state file or the operational
store, resolving model names) happens on the sender thread, not in the caller.
"""
from __future__ import annotations

import atexit
import logging
import os
import queue
import threading
import time

log = logging.getLogger("hubzoid.telemetry")

QUEUE_SIZE = 1000
BATCH = 50
TIMEOUT = 3.0
EXIT_WAIT = {"cli": 0.5, "server": 2.0}
# A CLI command whose last events are already being posted waits this long in
# all: a command that sent one event earlier (an eval run's result) otherwise
# loses its own count behind that post on a slow link.
EXIT_WAIT_POSTING = 1.5


class Sender:
    def __init__(self, process: str = "cli"):
        self.process = process
        self.pid = os.getpid()
        self.queue: queue.Queue = queue.Queue(maxsize=QUEUE_SIZE)
        self.thread: threading.Thread | None = None
        self.client = None
        self.busy = 0
        self.posting = False  # an HTTP post is in flight
        self.lock = threading.Lock()
        self.dropped = 0

    def put(self, item) -> None:
        try:
            self.queue.put_nowait(item)
        except queue.Full:
            self.dropped += 1
            return
        if self.thread is None:
            with self.lock:
                if self.thread is None:
                    self.thread = threading.Thread(target=self._run, name="hubzoid-telemetry", daemon=True)
                    self.thread.start()

    def flush(self, wait: float | None = None) -> None:
        """Wait at most ``wait`` seconds for queued events to go out. At exit
        (no ``wait``), a sender that is mid-post gets up to EXIT_WAIT_POSTING."""
        start = time.monotonic()
        limit = EXIT_WAIT.get(self.process, 0.5) if wait is None else wait
        while self.queue.unfinished_tasks:
            if time.monotonic() - start >= limit:
                if wait is None and self.posting and limit < EXIT_WAIT_POSTING:
                    limit = EXIT_WAIT_POSTING  # the post under way, then what waits behind it
                    continue
                return
            time.sleep(0.01)

    # -- thread -----------------------------------------------------------------
    def _run(self) -> None:
        from . import _delivered, _process

        while True:
            try:
                first = self.queue.get()
            except Exception:  # noqa: BLE001 - interpreter shutting down
                return
            self.busy = 1
            items = [first]
            try:
                while len(items) < BATCH:
                    items.append(self.queue.get_nowait())
            except queue.Empty:
                pass
            try:
                batches: dict[tuple[str, str], list[dict]] = {}
                for item in items:
                    try:
                        dest, events = _process(item)
                        if dest and events:
                            batches.setdefault(dest, []).extend(events)
                    except Exception as exc:  # noqa: BLE001
                        log.debug("telemetry: event skipped (%s)", type(exc).__name__)
                for (url, key), batch in batches.items():
                    self.posting = True
                    ok = False
                    try:
                        ok = self._post(url, key, batch)
                    except Exception as exc:  # noqa: BLE001 - a lost event stays lost
                        log.debug("telemetry: send failed (%s)", type(exc).__name__)
                    finally:
                        self.posting = False
                        _delivered(batch, ok)
            except Exception as exc:  # noqa: BLE001
                log.debug("telemetry: batch skipped (%s)", type(exc).__name__)
            finally:
                for _ in items:
                    try:
                        self.queue.task_done()
                    except ValueError:
                        pass
                self.busy = 0

    def _post(self, url: str, key: str, batch: list[dict]) -> bool:
        """True when the destination accepted the batch."""
        from .. import __version__

        if self.client is None:
            import httpx

            self.client = httpx.Client(timeout=TIMEOUT, follow_redirects=False,
                                       headers={"User-Agent": f"hubzoid/{__version__}"})
        response = self.client.post(f"{url}/batch/", json={"api_key": key, "batch": batch})
        # Only a 2xx is acceptance: redirects are not followed, so a 3xx
        # never reached the collector.
        if not 200 <= response.status_code < 300:
            log.debug("telemetry: destination answered %s", response.status_code)
            return False
        return True


_sender: Sender | None = None
_sender_lock = threading.Lock()
_process_kind = "cli"
_atexit_done = False


def set_process(kind: str) -> None:
    """``cli`` (0.5 s exit wait) or ``server`` (2 s)."""
    global _process_kind
    _process_kind = kind if kind in EXIT_WAIT else "cli"
    if _sender is not None:
        _sender.process = _process_kind


def get() -> Sender:
    global _sender, _atexit_done
    current = _sender
    if current is not None and current.pid == os.getpid():
        return current
    with _sender_lock:
        if _sender is None or _sender.pid != os.getpid():
            _sender = Sender(_process_kind)
            if not _atexit_done:
                atexit.register(_at_exit)
                _atexit_done = True
        return _sender


def _at_exit() -> None:
    try:
        if _sender is not None and _sender.pid == os.getpid():
            _sender.flush()
    except Exception:  # noqa: BLE001
        pass


def reset() -> None:
    """Tests: forget the sender and the process kind (its thread ends with the process)."""
    global _sender, _process_kind
    _sender = None
    _process_kind = "cli"
