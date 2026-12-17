"""The access and workflow-access endpoints read each thing once per request
(#207): on a hub seeded with 3 or 30 people, workflows and markdown tasks
(tests/api_budget, seed_access), their SQL statements and file opens are the
same, and a person's own runs read their owners, series and copies once for
the page. On Postgres every statement is a round trip: /portal/api/access ran
about 13 a person, and every listing parsed every workflow and task file."""
from __future__ import annotations

import pytest

ROUTES = (r"^/api/workflow-access|^/api/me/access|^/portal/api/(access|me|permissions|summary|workflows"
          r"|people|accounts|access-changes|change-requests|audit$|hubs$|my$|my/runs$|overview)")


@pytest.mark.slow
def test_access_endpoints_cost_the_same_for_3_or_30(tmp_path, monkeypatch):
    from tests.api_budget import measure

    errors: list = []
    (tmp_path / "few").mkdir()
    (tmp_path / "many").mkdir()
    few = measure(3, only=ROUTES, monkeypatch=monkeypatch, tmp=tmp_path / "few", errors=errors)
    many = measure(30, only=ROUTES, monkeypatch=monkeypatch, tmp=tmp_path / "many", errors=errors)
    assert not errors
    assert len(many) >= 18
    for path, b in many.items():
        a = few[path]
        assert a["status"] == b["status"] == 200, (path, a, b)
        assert b["sql"] <= a["sql"] + 2, (path, a["sql"], b["sql"])
        assert b["opens"] <= a["opens"], (path, a["opens"], b["opens"])
