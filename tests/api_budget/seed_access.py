"""Access and workflow-access records for the API budget (``tests.api_budget``).

Per seeded person: a signed-in identity, a "center" attribute in the hub and a workflow grant; N
markdown tasks (disabled, so no engine starts) with their schedule state beside the N code workflows;
an explicit workflow-access policy naming every person; and one pending
change request for ``/portal/api/change-requests/{request_id}``.
"""
from __future__ import annotations

TASK = """---
schedule: "0 7 * * 1"
enabled: false
---
Write the weekly note {i}.
"""


def seed(hub, n, ctx):
    from datetime import datetime

    from hubzoid import access, scheduling
    from hubzoid.access.service import AccessService, Actor
    from hubzoid.auth import users
    from hubzoid.workflows import access as wf_access

    from . import ADMIN

    gs = access.store_for(hub)
    sched = hub / "schedule"
    state = scheduling.ScheduleState(hub)
    sched.mkdir(exist_ok=True)
    for i in range(n):
        (sched / f"note_{i}.md").write_text(TASK.format(i=i))
        # Each task fired once and skipped a slot: its schedule state.
        state.record_fired(f"note_{i}", datetime.now(), result="done", missed=1)
    people = [f"p{i}@example.org" for i in range(n)]
    # Each person signed in once: their identity names their account.
    for user in users.list_users(hub):
        if user.get("email") in people:
            users.sync_identity(hub, user)
    for i, email in enumerate(people):
        gs.set_attr(hub.name, email, "center", f"center-{i % 3}")
        gs.grant(email, hub.name, f"wf_report_{i}", actor="seed")
    wf_access.apply(hub, wf_access.dump([wf_access.Grant(email, "*", "view_runs") for email in people]),
                    expected_revision=wf_access.revision(hub), actor=ADMIN)
    request = AccessService(hub).propose(
        Actor(ADMIN, "console", "session"),
        {"kind": "access", "hub": hub.name, "subject": people[0] if people else ADMIN,
         "grant": ["workflows_manage"]})
    # A person other than the signed-in administrator (their own account is refused).
    return {"subject": people[0] if people else ADMIN, "request_id": request["id"]}
