"""After Dreaming's learning on a topic is approved, only evidence from later
counts: a new correction on an answer that was already corrected before the
approval is new evidence, not part of the old incident."""
from __future__ import annotations

import time

from hubzoid import runtime
from hubzoid.dreaming import service as dream
from hubzoid.learnings import service as ls
from hubzoid.signals import service as signals
from tests.test_dreaming import PLAN, FakeModel, _corrections, hub  # noqa: F401 - fixture


def test_a_later_correction_on_an_answer_corrected_before_counts(hub, monkeypatch):  # noqa: F811
    fake = FakeModel(plan=PLAN)
    monkeypatch.setattr(runtime, "complete_once", fake)
    _corrections(hub, 3, ["ana", "ben"])
    rid = dream.run_now(hub, requested_by="admin@localhost", since_days=30)["id"]
    [p] = dream.get_run(hub, rid)["summary"]["proposed"]
    ch = ls.get(hub, p["learning_id"])
    ls.decide(hub, ch["id"], actor="admin@localhost", decision="approve", revision=ch["revision"],
              digest=ch["digest"], via="app", human=True)
    time.sleep(0.01)
    # The same answer as the first correction (m0), corrected again after the approval.
    signals.record(hub, "correction", account_id="u_cy", email="cy@example.org", conversation_id=None,
                   message_id="m0", note="It is 6,000 now", topic="pricing")
    [(_topic, incs)] = dream.incidents(hub, dream.collect_signals(hub, 0), []).items()
    latest = max(i["at"] for i in incs)
    assert latest > float(ls.get(hub, ch["id"])["decided_at"] or 0), "the new correction's time was lost"
    [topic] = dream.run_now(hub, requested_by="admin@localhost", since_days=30)["summary"]["topics"]
    assert topic["seen"] == 1 and topic.get("state") is None, topic
