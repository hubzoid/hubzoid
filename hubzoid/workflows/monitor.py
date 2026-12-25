"""Workflow health observed by the edge, independently of DBOS executors.

Every edge observes every hub, for its ``/healthz/workflows``. One edge at a
time records and sends a hub's engine alerts: the one that holds that hub's
advisory lock on a PostgreSQL connection of its own. So two edges running
together during a deploy, or two versions that judge health differently,
never record one outage twice or take turns saying stale and recovered.

A change of the hub's outage marker and its alert rows are one transaction on
that same connection: an edge whose connection (and so its lock) is gone can't
write, and a crash can't leave a marker without its alert. On SQLite a
deployment has one edge, which records for every hub.

Delivery runs apart from the checks, for the hubs this edge owns, so a slow
alert destination never delays them, and a failed send never makes a hub look
unhealthy. One alert is recorded per outage and destination; a webhook may be
sent again, with the same ``Idempotency-Key``, if an edge stopped in the middle
of sending it; an email that may have gone is not sent again."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
import time
from pathlib import Path

from sqlalchemy import exc as sa_exc
from sqlalchemy import text

from . import alerts, events

log = logging.getLogger(__name__)
# The hz_workflow_kv row that holds a hub's current outage: the occurrence id
# of the engine_stale alert (JSON), or JSON null / no row when there is none.
OBSERVER = '__edge_monitor__'
MARKER = 'outage'
POLL_SECONDS = 15


def observe(hub_dir) -> bool:
    """Whether the hub's workflow engine is healthy. Reads only."""
    from ..access import store_for
    directory = Path(hub_dir)
    hub = directory.name
    engine = events._engine(directory)
    health = store_for(directory).runtime_health(hub)
    with engine.connect() as conn:
        row = conn.execute(text('SELECT boot,expires,ready FROM hz_workflow_owner WHERE hub=:h'), {'h': hub}).mappings().first()
    expected = health.get('enabled', False)
    return bool(not health.get('error') and (not expected or bool(row and row['expires'] > time.time() and row['ready'] != '{}')))


class _Moved(Exception):
    """The marker changed after it was read: nothing is recorded."""


def _occurrence(raw) -> str | None:
    value = json.loads(raw) if raw is not None else None
    return str(value) if value else None


def transition(conn, hub_dir, healthy: bool) -> str | None:
    """Record a change of one hub's engine health on ``conn``, in one
    transaction: the outage marker moves only if it is still what was read
    (no row, JSON null, or an occurrence), and the alert rows are written with
    it. Returns the kind recorded, or None."""
    directory = Path(hub_dir)
    hub = directory.name
    key = {'h': hub, 'w': OBSERVER, 'o': '', 'k': MARKER}
    try:
        with conn.begin():
            row = conn.execute(text('SELECT v FROM hz_workflow_kv WHERE hub=:h AND workflow=:w AND owner=:o AND k=:k'),
                               key).first()
            raw = row[0] if row is not None else None
            previous = _occurrence(raw)
            if not healthy and not previous:
                kind = 'engine_stale'
                source = str(time.time_ns())
                new = json.dumps(source)
            elif healthy and previous:
                kind, source, new = 'engine_recovered', previous, 'null'
            else:
                return None
            if row is None:
                moved = conn.execute(text('INSERT INTO hz_workflow_kv (hub, workflow, owner, k, v) '
                                          'VALUES (:h, :w, :o, :k, :v) ON CONFLICT (hub, workflow, owner, k) DO NOTHING'),
                                     {**key, 'v': new}).rowcount
            elif raw is None:
                moved = conn.execute(text('UPDATE hz_workflow_kv SET v=:v WHERE hub=:h AND workflow=:w AND owner=:o '
                                          'AND k=:k AND v IS NULL'), {**key, 'v': new}).rowcount
            else:
                moved = conn.execute(text('UPDATE hz_workflow_kv SET v=:v WHERE hub=:h AND workflow=:w AND owner=:o '
                                          'AND k=:k AND v=:old'), {**key, 'v': new, 'old': raw}).rowcount
            if moved != 1:
                raise _Moved()
            alerts.record(directory, hub, kind, source, {}, conn=conn)
            return kind
    except _Moved:
        return None


def inspect(hub_dir) -> bool:
    """Observe one hub and record a change, on a connection of its own and
    without taking the hub's alert lock: for one edge alone, and for tests.
    The edge's monitor uses `Alerts`."""
    healthy = observe(hub_dir)
    with events._engine(hub_dir).connect() as conn:
        transition(conn, hub_dir, healthy)
    return healthy


def _lock_key(hub: str) -> int:
    """A signed 64-bit advisory lock key for the hub's engine alerts."""
    return int.from_bytes(hashlib.sha256(('hubzoid-edge-alerts:' + hub.lower()).encode()).digest()[:8],
                          'big', signed=True)


class Alerts:
    """The hubs this edge records and sends engine alerts for.

    On PostgreSQL: one connection per database, opened for this and never
    reconnected behind its back, holding a session advisory lock per hub. A
    clean stop unlocks; a killed edge's locks end with its connection (the
    database is told to notice a vanished peer within about a minute), and the
    next edge takes them on its next pass."""

    def __init__(self):
        self._mutex = threading.Lock()
        self._conns: dict[str, object] = {}
        self._engines: dict[str, object] = {}
        self._owned: dict[str, set[str]] = {}

    @staticmethod
    def _key(engine) -> str:
        return engine.url.render_as_string(hide_password=False)

    def owns(self, hub_dir) -> bool:
        engine = events._engine(hub_dir)
        if engine.dialect.name != 'postgresql':
            return True
        key = self._key(engine)
        conn = self._conns.get(key)
        return conn is not None and not conn.invalidated and Path(hub_dir).name in self._owned.get(key, ())

    def transition(self, hub_dir, healthy: bool, *, again=None) -> str | None:
        """`transition` for a hub this edge owns (taking it when free);
        None, recording nothing, when another edge owns it.

        ``again`` observes the hub afresh. An edge that has just taken the
        hub over looks again before it records: what it saw before it held
        the lock may be older than what the previous owner recorded since
        (an outage that has already ended)."""
        engine = events._engine(hub_dir)
        if engine.dialect.name != 'postgresql':
            with engine.connect() as conn:
                return transition(conn, hub_dir, healthy)
        with self._mutex:
            key = self._key(engine)
            hub = Path(hub_dir).name
            had = hub in self._owned.get(key, ()) and key in self._conns
            try:
                conn = self._claim(engine, key, hub)
                if conn is None:
                    return None
                if again is not None and not had:
                    healthy = again(hub_dir)
                return transition(conn, hub_dir, healthy)
            except Exception:
                # Any error on the lock connection, also one that leaves it
                # open in an aborted transaction (a cancelled statement, a
                # timeout): never use it again, or every hub on it stays
                # owned by this edge and silent until a restart. Its locks
                # end with it; the next pass connects afresh and takes them
                # again, or another edge does.
                self._drop(key)
                raise

    def _claim(self, engine, key: str, hub: str):
        conn = self._conns.get(key)
        if conn is not None and (conn.invalidated or conn.closed):
            log.warning('workflow alerts: the lock connection was lost; this edge takes no more alerts on it')
            self._drop(key)
            conn = None
        if conn is None:
            from sqlalchemy import create_engine
            from sqlalchemy.pool import NullPool

            dedicated = create_engine(engine.url, poolclass=NullPool)
            conn = dedicated.connect()
            try:
                for name, value in (('tcp_keepalives_idle', 30), ('tcp_keepalives_interval', 10),
                                    ('tcp_keepalives_count', 3)):
                    conn.execute(text(f'SET {name} = {value}'))
                conn.commit()
            except sa_exc.DBAPIError:
                conn.rollback()  # a server that won't: its own keepalive settings apply
            self._engines[key], self._conns[key], self._owned[key] = dedicated, conn, set()
        owned = self._owned[key]
        if hub not in owned:
            got = conn.execute(text('SELECT pg_try_advisory_lock(:k)'), {'k': _lock_key(hub)}).scalar()
            conn.commit()
            if not got:
                return None
            owned.add(hub)
            log.info('workflow alerts: this edge records and sends the engine alerts of %s', hub)
        return conn

    def _drop(self, key: str) -> None:
        conn = self._conns.pop(key, None)
        self._owned.pop(key, None)
        engine = self._engines.pop(key, None)
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - it is gone either way
                pass
        if engine is not None:
            engine.dispose()

    def release(self) -> None:
        """Give every hub back at once (a clean stop): the next edge takes
        them on its next pass."""
        with self._mutex:
            for key in list(self._conns):
                conn = self._conns[key]
                try:
                    if not conn.invalidated:
                        conn.execute(text('SELECT pg_advisory_unlock_all()'))
                        conn.commit()
                except Exception:  # noqa: BLE001 - closing the connection ends the locks anyway
                    pass
                self._drop(key)


def _due_health_alerts(hub_dir):
    with events._engine(hub_dir).connect() as conn:
        return conn.execute(text("SELECT id FROM hz_workflow_alerts WHERE hub=:h AND kind IN ('engine_stale','engine_recovered') AND state='pending' AND due<=:n ORDER BY due LIMIT 10"), {'h': Path(hub_dir).name, 'n': time.time()}).scalars().all()


async def _deliver(hubs, owner: Alerts | None = None) -> None:
    """Send what is due for the hubs this edge owns, and stop sending a hub's
    alerts as soon as it no longer owns it (another edge then sends them)."""
    for hub_dir in hubs:
        try:
            if owner is not None and not owner.owns(hub_dir):
                continue
            await asyncio.to_thread(alerts.recover_deliveries, hub_dir, hub=Path(hub_dir).name,
                                    kinds=alerts.ENGINE_KINDS)
            for aid in await asyncio.to_thread(_due_health_alerts, hub_dir):
                if owner is not None and not owner.owns(hub_dir):
                    break
                await alerts.deliver(hub_dir, aid)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception('Workflow alert delivery failed for %s; will retry', Path(hub_dir).name)


async def poll(hubs, status, *, interval: float = POLL_SECONDS):
    """An edge restart resumes the same outbox; no workflow owner is started.
    Every database call runs in a thread, off the edge's event loop."""
    owner = Alerts()
    delivery: asyncio.Task | None = None
    try:
        while True:
            for hub_dir in hubs:
                try:
                    healthy = await asyncio.to_thread(observe, hub_dir)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    status[str(hub_dir)] = False
                    log.exception('Workflow health monitor failed for %s; will retry', Path(hub_dir).name)
                    continue
                status[str(hub_dir)] = healthy
                try:
                    await asyncio.to_thread(owner.transition, hub_dir, healthy, again=observe)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception('Workflow alerts for %s could not be recorded; will retry', Path(hub_dir).name)
            if delivery is None or delivery.done():
                owned = []
                for hub_dir in hubs:
                    try:
                        if await asyncio.to_thread(owner.owns, hub_dir):
                            owned.append(hub_dir)
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 - this hub's database: not this pass
                        continue
                if owned:
                    delivery = asyncio.create_task(_deliver(owned, owner))
            await asyncio.sleep(interval)
    finally:
        if delivery is not None:
            delivery.cancel()
        await asyncio.to_thread(owner.release)
