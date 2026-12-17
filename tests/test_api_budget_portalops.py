"""The Console's operations pages read each thing once per request: their
statements and file reads do not grow with the number of schedules, reports,
webhooks, connectors, station calls, sandbox profiles or eval cases
(tests/api_budget, seeded by seed_portalops)."""
from __future__ import annotations

import re

import pytest

from tests import api_budget

SMALL, LARGE = 3, 30
ROUTES = (
    "/portal/api/schedules", "/portal/api/my", "/portal/api/reports", "/portal/api/webhooks",
    "/portal/api/connections", "/portal/api/evals", "/portal/api/evals/summary",
    "/portal/api/hubs/{hub}/sandboxes/profiles", "/portal/api/hubs/{hub}/work-items/{item_id}/stations",
    "/portal/api/hubs/{hub}/work-items/{item_id}/handoffs/{doc_id}",
)


@pytest.fixture(scope="module")
def measured(tmp_path_factory):
    only = "^(" + "|".join(re.escape(r) for r in ROUTES) + ")$"
    out = {}
    for n in (SMALL, LARGE):
        errors: list = []
        out[n] = api_budget.measure(n, only=only, tmp=tmp_path_factory.mktemp(f"n{n}"), errors=errors)
        assert not [e for e in errors if "seed_portalops" in e], errors
    return out


@pytest.mark.slow
@pytest.mark.parametrize("route", ROUTES)
def test_operations_pages_cost_the_same_for_3_or_30_records(measured, route):
    few, many = measured[SMALL][route], measured[LARGE][route]
    assert few["status"] == many["status"] == 200, (few, many)
    assert many["sql"] <= few["sql"] + 2, (few, many)
    # Reports and webhooks read each workflow file once (when each team report
    # updates next; which workflows a webhook starts), not once per row.
    files = LARGE - SMALL if route in ("/portal/api/reports", "/portal/api/webhooks") else 0
    assert many["opens"] <= few["opens"] + files, (few, many)
