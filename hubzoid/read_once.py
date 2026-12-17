"""Read once per request: the default for every API endpoint (hubzoid#207).

A page that checks many things (every workflow, every person, every action)
used to read the same grants, account markers, settings and files again for
each check. On a hosted database every read is a round trip, so the Workflow
permissions page took 0.4 to 1.4 s and timed out. The cure is to read each
thing once per request, and this module makes that the default:

* ``ReadOnce``, the ASGI middleware ``server.build_app`` installs, opens one
  scope per HTTP request. Every endpoint gets it, new ones included.
* ``@per_request`` marks a read. Inside a scope it answers the same arguments
  from the first call; outside one (the CLI, workers, the scheduler, a chat
  answer still streaming) it is a plain call. So a shared read is marked once,
  where it is defined, and every endpoint that reaches it benefits.
* Any statement that writes (anything but SELECT), and any commit, empties
  the scope, so a request that changes something and reads it back sees its
  own change.
* The scope closes when the response starts. A streamed body, a background
  task or a long poll reads fresh every time.
* An answer is kept at most ``MAX_AGE`` seconds. A long request (a chat
  answer that is not streamed runs the whole agent before it responds) still
  sees an administrator's block, a suspension or a new grant made meanwhile.
* ``@per_file`` marks a parse of one file: it is parsed again only when the
  file changes, so listing many workflows or definitions reads only the
  changed ones.
* A slow or chatty request is logged with its time and number of SQL
  statements (``HUBZOID_SLOW_REQUEST_MS``, default 1000;
  ``HUBZOID_CHATTY_REQUEST_SQL``, default 100). ``HUBZOID_SERVER_TIMING=1``
  also sends both in a ``Server-Timing`` header, for measuring.

What to mark: a read with hashable arguments whose answer the caller does not
change (or hand each caller a shallow copy with ``copy=True``). Do not mark anything that
must see another process's write made during the same request, a stream's
reads, or a function with side effects.

``tests/test_api_read_once.py`` runs every GET endpoint on a small and a large
hub and fails when one's statements or file reads grow with the number of
people, workflows or conversations: an N+1 in a new endpoint fails the suite.
"""
from __future__ import annotations

import copy as _copy
import functools
import logging
import os
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Iterator, TypeVar

log = logging.getLogger(__name__)

F = TypeVar("F", bound=Callable[..., Any])

_MISS = object()

#: Seconds an answer is reused within one request. A page reads everything it
#: needs well within this; a long request reads again after it.
MAX_AGE = 2.0


class Scope:
    """One request's answers. Shared by the request's threads (the
    contextvar holds the same object in every copied context)."""

    __slots__ = ("answers", "lock", "open", "queries", "started", "writes")

    def __init__(self) -> None:
        self.answers: dict = {}
        self.lock = threading.RLock()
        self.open = True
        self.queries = 0
        self.writes = 0
        self.started = time.perf_counter()

    def clear(self) -> None:
        with self.lock:
            self.answers.clear()


_scope: ContextVar[Scope | None] = ContextVar("hubzoid_read_once", default=None)


def current() -> Scope | None:
    """The open scope of the request being served, or None."""
    s = _scope.get()
    return s if s is not None and s.open else None


@contextmanager
def scope() -> Iterator[Scope]:
    """Open a scope by hand (a CLI command or a batch job that wants the same
    reuse). Nested scopes reuse the outer one."""
    outer = _scope.get()
    if outer is not None and outer.open:
        yield outer
        return
    install_sql_hook()
    s = Scope()
    token = _scope.set(s)
    try:
        yield s
    finally:
        s.open = False
        _scope.reset(token)


def forget() -> None:
    """Empty the current scope: after a change made outside SQLAlchemy (a
    file written, a setting saved) that a later read in the same request must
    see."""
    s = current()
    if s is not None:
        s.clear()


def _key(fn: Callable, args: tuple, kwargs: dict):
    try:
        key = (fn, args, tuple(sorted(kwargs.items())) if kwargs else ())
        hash(key)
        return key
    except TypeError:
        return None


def per_request(fn: F | None = None, *, copy: bool = False) -> F:
    """Answer repeated calls with the same arguments once per request.

    ``copy=True`` hands each caller a shallow copy, for a list, set or dict
    a caller may change. Exceptions are not remembered."""

    def wrap(f: F) -> F:
        @functools.wraps(f)
        def wrapper(*args, **kwargs):
            s = current()
            if s is None:
                return f(*args, **kwargs)
            key = _key(f, args, kwargs)
            if key is None:
                return f(*args, **kwargs)
            now = time.monotonic()
            with s.lock:
                kept = s.answers.get(key, _MISS)
            if kept is not _MISS and now - kept[0] <= MAX_AGE:
                hit = kept[1]
            else:
                writes = s.writes
                hit = f(*args, **kwargs)
                with s.lock:
                    # A write while it ran may have made this answer stale.
                    if s.open and s.writes == writes:
                        s.answers[key] = (now, hit)
            return _copy.copy(hit) if copy else hit

        wrapper.__wrapped_read__ = f  # type: ignore[attr-defined]
        return wrapper  # type: ignore[return-value]

    return wrap(fn) if fn is not None else wrap  # type: ignore[return-value]


# ---- files: parse each file once until it changes ---------------------------

def per_file(fn: F | None = None, *, maxsize: int = 4096) -> F:
    """Remember ``fn(path, *args)`` for as long as the file at ``path`` is
    unchanged (same modification time and size), across requests. For a
    parse of one file (a workflow, a markdown definition, a YAML setting):
    a page that lists many files then reads only the ones that changed.
    A missing file is not remembered. The answer is shared: callers must not
    change it."""

    def wrap(f: F) -> F:
        lock = threading.Lock()
        answers: dict = {}

        @functools.wraps(f)
        def wrapper(path, *args, **kwargs):
            try:
                st = os.stat(path)
            except OSError:
                return f(path, *args, **kwargs)
            key = _key(f, (str(path), *args), kwargs)
            if key is None:
                return f(path, *args, **kwargs)
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
            with lock:
                hit = answers.get(key)
            if hit is not None and hit[0] == stamp:
                return hit[1]
            value = f(path, *args, **kwargs)
            with lock:
                if len(answers) >= maxsize:
                    answers.pop(next(iter(answers)))
                answers[key] = (stamp, value)
            return value

        wrapper.cache_clear = answers.clear  # type: ignore[attr-defined]
        return wrapper  # type: ignore[return-value]

    return wrap(fn) if fn is not None else wrap  # type: ignore[return-value]


# ---- SQL: count every statement, empty the scope on every write -------------

_READS = ("select", "with", "pragma", "show", "explain", "savepoint", "release", "begin",
          "rollback")


def _on_statement(conn, cursor, statement, parameters, context, executemany) -> None:
    s = current()
    if s is None:
        return
    s.queries += 1
    head = statement.lstrip()[:12].lower()
    if not head.startswith(_READS) or (head.startswith("with") and _writes(statement)):
        with s.lock:
            s.writes += 1
            s.answers.clear()


def _on_commit(conn) -> None:
    # A read made while the transaction was open did not see its writes.
    s = current()
    if s is not None:
        with s.lock:
            s.writes += 1
            s.answers.clear()


def _writes(statement: str) -> bool:
    low = statement.lower()
    return any(w in low for w in (" insert ", " update ", " delete ", "\ninsert", "\nupdate", "\ndelete"))


_installed = False
_install_lock = threading.Lock()


def install_sql_hook() -> None:
    """Listen to every SQLAlchemy engine (once per process)."""
    global _installed
    if _installed:
        return
    with _install_lock:
        if _installed:
            return
        import sqlalchemy as sa

        sa.event.listen(sa.engine.Engine, "before_cursor_execute", _on_statement)
        sa.event.listen(sa.engine.Engine, "commit", _on_commit)
        _installed = True


# ---- the middleware ----------------------------------------------------------

def _limit(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


class ReadOnce:
    """Pure ASGI middleware: one read-once scope per HTTP request, closed when
    the response starts; ``Server-Timing`` with the time and statements; a log
    line for a slow or chatty request."""

    def __init__(self, app) -> None:
        self.app = app
        install_sql_hook()

    async def __call__(self, scope_, receive, send):
        if scope_.get("type") != "http":
            return await self.app(scope_, receive, send)
        s = Scope()
        token = _scope.set(s)
        path = scope_.get("path", "")
        method = scope_.get("method", "")

        async def sending(message):
            if message.get("type") == "http.response.start" and s.open:
                s.open = False
                s.answers.clear()
                ms = (time.perf_counter() - s.started) * 1000
                if os.environ.get("HUBZOID_SERVER_TIMING", "").strip().lower() in ("1", "true", "yes", "on"):
                    headers = list(message.get("headers") or [])
                    headers.append((b"server-timing",
                                    f'app;dur={ms:.1f}, db;desc="{s.queries} statements"'.encode()))
                    message = dict(message, headers=headers)
                if ms >= _limit("HUBZOID_SLOW_REQUEST_MS", 1000) or \
                        s.queries >= _limit("HUBZOID_CHATTY_REQUEST_SQL", 100):
                    from .redaction import redact_url_credentials

                    # A sign-in link carries its one-time token in the path.
                    log.warning("slow request: %s %s took %.0f ms with %d SQL statements",
                                method, redact_url_credentials(path), ms, s.queries)
            await send(message)

        try:
            return await self.app(scope_, receive, sending)
        finally:
            s.open = False
            s.answers.clear()
            _scope.reset(token)
