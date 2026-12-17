"""On Postgres, DBOS makes its tables only when the workflow engine first starts.
Until then the Runs pages show no runs instead of "Run history unavailable"."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from hubzoid import db
from hubzoid.workflows import observe

PG = "postgresql+psycopg://hub@db/hub"


class _Missing(Exception):
    def __init__(self, sqlstate):
        self.sqlstate = sqlstate


class _Client:
    """A DBOS client over a database with no DBOS tables (or another failure)."""

    error = "42P01"

    def __init__(self, **_kw):
        pass

    def list_workflows(self, **_kw):
        raise sa.exc.ProgrammingError("SELECT ... FROM dbos.workflow_status", {}, _Missing(self.error))

    def destroy(self):
        pass


@pytest.fixture
def pg(monkeypatch, tmp_path):
    import dbos

    monkeypatch.setattr(db, "dbos_url", lambda *_a, **_k: PG)
    monkeypatch.setattr(dbos, "DBOSClient", _Client)
    hub = tmp_path / "ops"
    hub.mkdir()
    return hub


@pytest.mark.parametrize("code", ["42P01", "3F000"])  # no table, no schema
def test_runs_are_empty_before_the_engine_has_started(pg, monkeypatch, code):
    monkeypatch.setattr(_Client, "error", code)
    assert observe.runs(pg) == []
    assert observe.schedule_runs(pg, "s1") == []
    hubs = [{"path": str(pg), "key": "ops"}]
    assert observe.run_counts(hubs, "2026-01-01T00:00:00Z") == {"ops": {"runs": 0, "failed": 0, "cancelled": 0}}


def test_personal_runs_are_empty_before_the_engine_has_started(pg, monkeypatch):
    from hubzoid.workflows import runtime

    monkeypatch.setattr(runtime, "load_definitions", lambda _hub: [SimpleNamespace(name="weekly")])
    assert observe.personal_runs(pg, "meera@co.org", "acct-1") == []


def test_other_database_errors_still_fail(pg, monkeypatch):
    monkeypatch.setattr(_Client, "error", "42501")  # permission denied
    with pytest.raises(sa.exc.ProgrammingError):
        observe.runs(pg)
