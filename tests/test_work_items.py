"""Work items and safe external writes, without the workflow engine.

The engine-backed journeys (redrive, crash recovery, continuation after a
decision) are in test_work_items_engine.py. These cover the rules every surface
shares: configuration, admission, write modes, the operation protocol and who
may decide.
"""
from __future__ import annotations

import textwrap

import pytest

from hubzoid import db
from hubzoid.work_items import Reconciled, Route, config, operations, service, store
from hubzoid.work_items.errors import InFlight, NotSent, Parked, Rejected, WorkItemError
from hubzoid.workflows import context
from hubzoid.workflows.identity import RunIdentity

OWNER = "admin@localhost"

WORKFLOW = textwrap.dedent('''
    from hubzoid import hub, workflow
    from hubzoid.work_items import Route

    @workflow(work_items={"answer": Route(stages=("plan",), actions=()),
                          "act": Route(stages=("plan", "send"), actions=("email.send",)),
                          "ops": Route()})
    def desk():
        return hub.work_item.checkpoint("plan", lambda: {"ok": True})
''')


@pytest.fixture
def hub_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("WEBUI_AUTH", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("HUBZOID_OPERATIONAL_DB", raising=False)
    root = tmp_path / "desk"
    (root / "workflows" / "desk").mkdir(parents=True)
    (root / "AGENTS.md").write_text("---\nname: Desk\n---\nA desk.\n")
    (root / "workflows" / "desk" / "main.py").write_text(WORKFLOW)
    return root


def write_config(hub_dir, text):
    (hub_dir / "work-items.yaml").write_text(textwrap.dedent(text))


def run_ctx(hub_dir, item=None, stage=None):
    ident = RunIdentity(OWNER, None, "test", OWNER).to_dict()
    work = {"item": item, "stage": stage} if item else {}
    return context.run_scope(hub="desk", workflow="desk", hub_dir=hub_dir,
                             engine=db.operational_engine(hub_dir), identity=ident,
                             run_id="run-1", work=work)


class Sender:
    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail

    def __call__(self, args, **kw):
        self.calls.append((args, kw))
        if self.fail is not None:
            raise self.fail
        return {"message_id": f"m-{len(self.calls)}"}


# -- configuration --------------------------------------------------------------

def test_config_defaults_and_validation(hub_dir):
    assert config.load(hub_dir).present is False
    write_config(hub_dir, """
        version: 1
        write_modes:
          email.send: draft
          erp.submit: "off"
    """)
    cfg = config.load(hub_dir)
    assert cfg.write_modes == {"email.send": "draft", "erp.submit": "off"}
    write_config(hub_dir, """
        version: 1
        work_items:
          max_pending: 5
          surprise: true
    """)
    with pytest.raises(WorkItemError) as err:
        config.load(hub_dir)
    assert err.value.code == "invalid_definition" and err.value.fields["line"] == 5
    write_config(hub_dir, "version: 1\nwork_items:\n  stations:\n    max_transcript_bytes: 65536\n")
    with pytest.raises(WorkItemError, match="not supported"):    # accepted only once it has an effect
        config.load(hub_dir)
    write_config(hub_dir, "version: 1\nwrite_modes:\n  email.send: automatic\n")
    with pytest.raises(WorkItemError, match="off, draft or approve"):
        config.load(hub_dir)


def test_overlapping_write_modes_use_strictest_policy(hub_dir):
    cfg = config.parse("version: 1\nwrite_modes:\n  email.send: approve\n  customer_reply.send: draft\n")
    assert config.mode_for(cfg, ["email.send", "customer_reply.send"]) == "draft"
    assert config.mode_for(cfg, ["email.send"]) == "approve"
    assert config.mode_for(cfg, ["erp.submit"]) == "off"       # not named: off
    cfg = config.parse("version: 1\nwrite_modes:\n  email.send: approve\n  customer_reply.send: approve\n")
    assert config.mode_for(cfg, ["email.send", "customer_reply.send"]) == "approve"


def test_channel_override_preserves_email_draft():
    cfg = config.parse(textwrap.dedent("""
        version: 1
        write_modes:
          customer_reply.send: draft
          email.send: draft
        write_mode_overrides:
          whatsapp-desk:
            customer_reply.send: "off"
    """))
    assert config.mode_for(cfg, ["customer_reply.send"], "whatsapp-desk") == "off"
    assert config.mode_for(cfg, ["customer_reply.send", "email.send"], "email-desk") == "draft"
    config.NO_DRAFT_CHANNELS.add("whatsapp-desk")
    try:
        with pytest.raises(WorkItemError, match="no real drafts"):
            config.parse("version: 1\nwrite_mode_overrides:\n  whatsapp-desk:\n    customer_reply.send: draft\n")
    finally:
        config.NO_DRAFT_CHANNELS.discard("whatsapp-desk")


# -- admission ------------------------------------------------------------------

def test_duplicate_start_returns_the_same_item(hub_dir):
    item, created = service.admit(hub_dir, workflow="desk", key="operator:demo-1",
                                  input={"message": "hi"}, requester=OWNER)
    again, created_again = service.admit(hub_dir, workflow="desk", key="operator:demo-1",
                                         input={"message": "hi"}, requester=OWNER)
    assert created and not created_again and again["id"] == item["id"]
    assert item["generation"] == 1 and item["route"] == "answer" and item["state"] == "accepted"
    with pytest.raises(WorkItemError) as err:
        service.admit(hub_dir, workflow="desk", key="operator:demo-1", input={"message": "changed"})
    assert err.value.code == "key_conflict" and err.value.fields["item_id"] == item["id"]
    with pytest.raises(WorkItemError, match="still active"):
        service.admit(hub_dir, workflow="desk", key="operator:demo-1", input={"x": 1},
                      generation_mode="new")
    store.update_item(hub_dir, item["id"], state="completed")
    second, created = service.admit(hub_dir, workflow="desk", key="operator:demo-1", input={"x": 1},
                                    generation_mode="new")
    assert created and second["generation"] == 2
    # A replay of the original delivery still finds the latest generation's
    # key conflict, never a silent new item.
    with pytest.raises(WorkItemError):
        service.admit(hub_dir, workflow="desk", key="operator:demo-1", input={"message": "hi"})


def test_admission_limits_and_routes(hub_dir):
    with pytest.raises(WorkItemError) as err:
        service.admit(hub_dir, workflow="desk", key="k", route="implement")
    assert err.value.code == "route_missing"
    write_config(hub_dir, "version: 1\nwork_items:\n  max_pending: 1\n")
    service.admit(hub_dir, workflow="desk", key="a")
    with pytest.raises(WorkItemError) as err:
        service.admit(hub_dir, workflow="desk", key="b")
    assert err.value.code == "backlog_full" and err.value.status == 429
    write_config(hub_dir, "version: 1\nwork_items:\n  admission_paused: true\n")
    with pytest.raises(WorkItemError) as err:
        service.admit(hub_dir, workflow="desk", key="c")
    assert err.value.code == "admission_paused"


def test_scope_missing_and_wrong_target_deny(hub_dir):
    item, _ = service.admit(hub_dir, workflow="desk", key="k", route="answer", requester=OWNER)
    send = Sender()
    with run_ctx(hub_dir, item):
        from hubzoid.work_items.facade import WorkItem

        with pytest.raises(WorkItemError) as err:
            WorkItem().checkpoint("send", lambda: 1)
        assert err.value.code == "scope_exceeded"
        with pytest.raises(WorkItemError) as err:
            operations.run(name="reply", target={"to": "x"}, arguments={}, recovery="escalate",
                           actions="email.send", dispatch=send)
        assert err.value.code == "scope_exceeded"
    assert send.calls == []


def test_counter_reservation_replay(hub_dir):
    item, _ = service.admit(hub_dir, workflow="desk", key="k", requester=OWNER)
    from hubzoid.work_items.facade import WorkItem

    with run_ctx(hub_dir, item):
        assert WorkItem().reserve("review", "sha-1", 2) == 1
        assert WorkItem().reserve("review", "sha-1", 2) == 1      # same key: counted once
        assert WorkItem().reserve("review", "sha-2", 2) == 2
        assert WorkItem().reserve("review", "sha-3", 2) is None   # limit reached


def test_follow_up_messages_are_read_once(hub_dir):
    item, _ = service.admit(hub_dir, workflow="desk", key="k", requester=OWNER)
    service.message(hub_dir, item["id"], OWNER, "Use the new address", client_message_id="c1")
    service.message(hub_dir, item["id"], OWNER, "Use the new address", client_message_id="c1")
    from hubzoid.work_items.facade import WorkItem

    with run_ctx(hub_dir, store.get_item(hub_dir, item["id"])):
        first = WorkItem().messages()
        assert [m["text"] for m in first] == ["Use the new address"]
        assert WorkItem().messages() == []
    with pytest.raises(WorkItemError):
        service.message(hub_dir, item["id"], "someone@else.org", "hello")


# -- the operation protocol -------------------------------------------------------

def test_changed_arguments_conflict(hub_dir):
    send = Sender()
    with run_ctx(hub_dir):
        first = operations.run(name="post", target={"issue": 7}, arguments={"body": "a"},
                               recovery="escalate", dispatch=send)
        again = operations.run(name="post", target={"issue": 7}, arguments={"body": "a"},
                               recovery="escalate", dispatch=send)
        assert first == again == {"message_id": "m-1"} and len(send.calls) == 1
        with pytest.raises(WorkItemError) as err:
            operations.run(name="post", target={"issue": 7}, arguments={"body": "b"},
                           recovery="escalate", dispatch=send)
    assert err.value.code == "operation_argument_conflict" and len(send.calls) == 1


def test_write_modes_hide_and_gate_tools(hub_dir):
    item, _ = service.admit(hub_dir, workflow="desk", key="k", route="act", requester=OWNER)
    send, draft = Sender(), Sender()
    with run_ctx(hub_dir, item):
        with pytest.raises(WorkItemError) as err:   # no file: every action is off
            operations.run(name="reply", target={"t": 1}, arguments={}, recovery="escalate",
                           actions="email.send", dispatch=send, draft=draft)
        assert err.value.code == "write_mode_off"
        write_config(hub_dir, "version: 1\nwrite_modes:\n  email.send: draft\n")
        operations.run(name="reply", target={"t": 1}, arguments={"b": 1}, recovery="escalate",
                       actions="email.send", dispatch=send, draft=draft)
        assert len(draft.calls) == 1 and send.calls == []
        with pytest.raises(WorkItemError) as err:
            operations.run(name="reply2", target={"t": 1}, arguments={}, recovery="escalate",
                           actions="email.send", dispatch=send)
        assert err.value.code == "draft_unsupported"
        write_config(hub_dir, "version: 1\nwrite_modes:\n  email.send: approve\n")
        with pytest.raises(Parked) as parked:
            operations.run(name="reply3", target={"t": 1}, arguments={"b": 2}, recovery="escalate",
                           actions="email.send", dispatch=send)
        assert parked.value.kind == "approval"
    assert send.calls == []


def test_digest_bound_human_send(hub_dir):
    write_config(hub_dir, "version: 1\nwrite_modes:\n  email.send: approve\n")
    item, _ = service.admit(hub_dir, workflow="desk", key="k", route="act", requester=OWNER)
    send = Sender()
    args = dict(name="reply", target={"thread": "t1"}, arguments={"body": "Hello"},
                recovery="escalate", actions="email.send", dispatch=send)
    with run_ctx(hub_dir, item):
        with pytest.raises(Parked) as parked:
            operations.run(**args)
    op = store.get_op(hub_dir, parked.value.operation_id)
    assert op["state"] == "awaiting_approval" and op["requester"] == OWNER
    # Someone else cannot approve, and a stale digest is refused.
    with pytest.raises(WorkItemError) as err:
        service.approve(hub_dir, op["id"], "manager@company.org", digest=op["args_digest"])
    assert err.value.code == "approver_not_allowed"
    with pytest.raises(WorkItemError) as err:
        service.approve(hub_dir, op["id"], OWNER, digest="sha256:" + "0" * 64)
    assert err.value.code == "approval_stale"
    store.update_op(hub_dir, op["id"], approval_json={"digest": op["args_digest"], "approver": OWNER})
    with run_ctx(hub_dir, item):
        assert operations.run(**args) == {"message_id": "m-1"}
        assert operations.run(**args) == {"message_id": "m-1"}     # never sent twice
        # Changed bytes under the same key are refused, not sent.
        with pytest.raises(WorkItemError):
            operations.run(**dict(args, arguments={"body": "Changed"}))
    assert len(send.calls) == 1


def test_approval_dispatch_recheck(hub_dir):
    write_config(hub_dir, "version: 1\nwrite_modes:\n  email.send: approve\n")
    item, _ = service.admit(hub_dir, workflow="desk", key="k", route="act", requester=OWNER)
    send = Sender()
    version = {"v": "1"}
    args = dict(name="submit", target={"doc": "SO-1"}, arguments={"total": 10}, recovery="escalate",
                actions="email.send", dispatch=send, target_version=lambda: version["v"])
    with run_ctx(hub_dir, item):
        with pytest.raises(Parked) as parked:
            operations.run(**args)
    op = store.get_op(hub_dir, parked.value.operation_id)
    assert op["target_version"] == "1"
    store.update_op(hub_dir, op["id"], approval_json={"digest": op["args_digest"], "approver": OWNER,
                                                        "target_version": "1"})
    version["v"] = "2"                           # the record changed after approval
    with run_ctx(hub_dir, item):
        with pytest.raises(Parked) as parked:
            operations.run(**args)
    assert parked.value.reason == "target_changed"
    op = store.get_op(hub_dir, op["id"])
    assert op["approval_json"] is None and op["target_version"] == "2"
    # An approver who lost access no longer counts.
    store.update_op(hub_dir, op["id"], approval_json={"digest": op["args_digest"],
                                                        "approver": "gone@company.org",
                                                        "target_version": "2"})
    with run_ctx(hub_dir, item):
        with pytest.raises(Parked) as parked:
            operations.run(**args)
    assert parked.value.reason == "approver_revoked" and send.calls == []


def ops_item(hub_dir, key="ops-1"):
    return service.admit(hub_dir, workflow="desk", key=key, route="ops", requester=OWNER)[0]


def _interrupted(hub_dir, recovery, **extra):
    """An operation left `sending` by a process that died mid-call."""
    send = Sender()
    item = ops_item(hub_dir)
    with run_ctx(hub_dir, item):
        operations.run(name="probe", target={"n": recovery}, arguments={}, recovery=recovery,
                       actions="probe.call", dispatch=send, **extra)
    row = store.list_ops(hub_dir, "desk")[0]
    store.update_op(hub_dir, row["id"], state="sending", result_json=None)
    return row, item


def test_crash_after_provider_acceptance(hub_dir):
    row, item = _interrupted(hub_dir, "escalate")
    send = Sender()
    with run_ctx(hub_dir, item):
        with pytest.raises(Parked) as parked:
            operations.run(name="probe", target={"n": "escalate"}, arguments={},
                           recovery="escalate", actions="probe.call", dispatch=send)
    assert parked.value.kind == "ambiguous" and send.calls == []
    assert store.get_op(hub_dir, row["id"])["state"] == "ambiguous"


def test_reconcile_classes(hub_dir):
    _, item = _interrupted(hub_dir, "reconcile", reconcile=lambda a: Reconciled("unknown"))
    send = Sender()
    with run_ctx(hub_dir, item):
        # A check that finds the earlier write settles it with no resend.
        result = operations.run(name="probe", target={"n": "reconcile"}, arguments={},
                                recovery="reconcile", actions="probe.call", dispatch=send,
                                reconcile=lambda a: Reconciled("applied", {"id": 9}, {"found": 9}))
    assert result == {"id": 9} and send.calls == []


def test_empty_lookup_is_not_retry_proof(hub_dir):
    row, item = _interrupted(hub_dir, "reconcile", reconcile=lambda a: Reconciled("unknown"))
    send = Sender()
    with run_ctx(hub_dir, item):
        with pytest.raises(Parked):
            operations.run(name="probe", target={"n": "reconcile"}, arguments={}, recovery="reconcile",
                           actions="probe.call", dispatch=send,
                           reconcile=lambda a: Reconciled("unknown", evidence={"listing": []}))
    assert send.calls == [] and store.get_op(hub_dir, row["id"])["state"] == "ambiguous"


def test_provider_key_expired(hub_dir):
    row, item = _interrupted(hub_dir, "provider_key", provider_key_ttl=60)
    store.update_op(hub_dir, row["id"], provider_key_expires=1.0)
    send = Sender()
    with run_ctx(hub_dir, item):
        with pytest.raises(Parked):
            operations.run(name="probe", target={"n": "provider_key"}, arguments={},
                           recovery="provider_key", actions="probe.call", dispatch=send, provider_key_ttl=60)
    assert send.calls == []


def test_provider_key_timeout_keeps_its_window(hub_dir):
    """Review finding: a timed-out provider-key send must not become freely
    resendable after the provider's window ends."""
    item = ops_item(hub_dir)
    args = dict(name="charge", target={"order": 1}, arguments={"amount": 5}, recovery="provider_key",
                actions="probe.call", provider_key_ttl=60)
    with run_ctx(hub_dir, item):
        with pytest.raises(TimeoutError):
            operations.run(dispatch=Sender(TimeoutError("read timed out")), **args)
    row = store.list_ops(hub_dir, "desk")[0]
    assert row["state"] == "sending"
    store.update_op(hub_dir, row["id"], provider_key_expires=1.0)   # the window has ended
    send = Sender()
    with run_ctx(hub_dir, item):
        with pytest.raises(Parked):
            operations.run(dispatch=send, **args)
    assert send.calls == [] and store.get_op(hub_dir, row["id"])["state"] == "ambiguous"


def test_idempotent_resend_and_outcome_classes(hub_dir):
    _, item = _interrupted(hub_dir, "idempotent")
    send = Sender()
    with run_ctx(hub_dir, item):
        operations.run(name="probe", target={"n": "idempotent"}, arguments={}, recovery="idempotent",
                       actions="probe.call", dispatch=send)
        assert len(send.calls) == 1
        with pytest.raises(NotSent):
            operations.run(name="x", target={}, arguments={}, recovery="escalate", actions="probe.call",
                           dispatch=Sender(NotSent("no connection")))
        assert operations.run(name="x", target={}, arguments={}, recovery="escalate", actions="probe.call",
                              dispatch=send) == {"message_id": "m-2"}
        with pytest.raises(operations.OperationFailed) as failed:
            operations.run(name="y", target={}, arguments={}, recovery="escalate", actions="probe.call",
                           dispatch=Sender(Rejected("400 bad address token=abc123secret")))
    assert failed.value.code == "operation_rejected" and "abc123secret" not in failed.value.message


@pytest.mark.parametrize("recovery,extra", [("idempotent", {}), ("provider_key", {"provider_key_ttl": 60})])
def test_a_timed_out_safe_resend_does_not_strand_its_work(hub_dir, monkeypatch, recovery, extra):
    # A timeout leaves a safe-to-resend operation `sending` for its recovery
    # class; the failed work can be restarted to send it again.
    item = ops_item(hub_dir)
    store.update_item(hub_dir, item["id"], state="running", execution=1, workflow_id="wi-x-e1")
    item = store.get_item(hub_dir, item["id"])
    with run_ctx(hub_dir, item):
        with pytest.raises(TimeoutError):
            operations.run(name="charge", target={"o": 1}, arguments={"a": 1}, recovery=recovery,
                           actions="probe.call", dispatch=Sender(TimeoutError("read timed out")), **extra)
    op = store.list_ops(hub_dir, "desk")[0]
    assert op["state"] == "sending" and not store.unresolved(op)
    service.finished(hub_dir, item["id"], "wi-x-e1", error=TimeoutError("read timed out"))
    from hubzoid.work_items import engine as engine_lib

    class Reached(Exception):
        pass

    def live(_hub_dir):
        raise Reached  # past the unresolved-operation check

    monkeypatch.setattr(engine_lib, "live", live)
    with pytest.raises(Reached):
        service.restart(hub_dir, item["id"], OWNER, reason="the provider timed out")
    # An attempt still in flight (no outcome yet) still blocks.
    in_flight = dict(op, attempts_json=[dict(op["attempts_json"][-1], state="sending")])
    assert store.unresolved(in_flight)


def test_resolution_race_and_late_result(hub_dir):
    send = Sender(TimeoutError("socket closed"))
    item = ops_item(hub_dir)
    with run_ctx(hub_dir, item):
        with pytest.raises(Parked):
            operations.run(name="mail", target={"to": "c"}, arguments={}, recovery="escalate",
                           actions="probe.call", dispatch=send)
    op = store.list_ops(hub_dir, "desk")[0]
    assert op["state"] == "ambiguous"
    # Only the requester decides, with evidence or an acknowledged risk.
    with pytest.raises(WorkItemError):
        service.resolve(hub_dir, op["id"], "other@company.org", decision="done", evidence="x")
    with pytest.raises(WorkItemError, match="evidence"):
        service.resolve(hub_dir, op["id"], OWNER, decision="done")
    with pytest.raises(WorkItemError, match="duplicate"):
        service.resolve(hub_dir, op["id"], OWNER, decision="retry")
    done = service.resolve(hub_dir, op["id"], OWNER, decision="done", evidence={"message_id": "m-77"})
    assert done["operation"]["state"] == "resolved_done"
    with pytest.raises(WorkItemError):       # one resolution wins
        service.resolve(hub_dir, op["id"], OWNER, decision="abandon")
    # A late result from the old attempt cannot overwrite the decision.
    row = store.get_op(hub_dir, op["id"])
    settled = operations._settle(hub_dir, row, "stale-token", "succeeded", result={"late": True})
    assert settled["state"] == "resolved_done"
    with run_ctx(hub_dir, item):
        assert operations.run(name="mail", target={"to": "c"}, arguments={}, recovery="escalate",
                              actions="probe.call", dispatch=Sender())["resolved_by_person"] is True


def test_a_send_in_flight_in_another_copy_is_not_recovered(hub_dir):
    """Two copies of a hub overlap during a deploy and both post the same
    reply. The second caller leaves the live send alone and sends nothing."""
    item = ops_item(hub_dir)
    args = dict(name="post", target={"t": 1}, arguments={}, recovery="escalate", actions="probe.call")
    second = Sender()

    def first(_args):
        with run_ctx(hub_dir, item):     # the other copy asks while this send is in flight
            with pytest.raises(InFlight):
                operations.run(dispatch=second, **args)
        return {"message_id": "m-live"}

    with run_ctx(hub_dir, item):
        assert operations.run(dispatch=first, **args) == {"message_id": "m-live"}
        assert operations.run(dispatch=second, **args) == {"message_id": "m-live"}   # the record answers
    row = store.list_ops(hub_dir, "desk")[0]
    assert second.calls == [] and row["state"] == "succeeded" and len(row["attempts_json"]) == 1


def test_an_abandoned_send_is_still_recovered(hub_dir, monkeypatch):
    class Died(BaseException):
        """The process stopped inside the call: no outcome was recorded."""

    class Owner:
        def assert_owned(self):
            pass

    item = ops_item(hub_dir)
    args = dict(name="post", target={"t": 1}, arguments={}, recovery="escalate", actions="probe.call")

    def dead():
        with run_ctx(hub_dir, item):
            with pytest.raises(Died):
                operations.run(dispatch=Sender(Died()), **args)
        row = store.list_ops(hub_dir, "desk")[0]
        assert row["state"] == "sending" and row["attempts_json"][-1]["state"] == "sending"
        return row

    def recovers(scope):
        send = Sender()
        with scope:
            with pytest.raises(Parked) as parked:
                operations.run(dispatch=send, **args)
        assert parked.value.kind == "ambiguous" and send.calls == []

    row = dead()
    with run_ctx(hub_dir, item):
        with pytest.raises(InFlight):        # it may still be in flight elsewhere
            operations.run(dispatch=Sender(), **args)
    # A run of the hub's one workflow engine takes it at once: the earlier owner is gone.
    ident = RunIdentity(OWNER, None, "test", OWNER).to_dict()
    recovers(context.run_scope(hub="desk", workflow="desk", hub_dir=hub_dir, engine=db.operational_engine(hub_dir),
                               identity=ident, run_id="run-1", owner=Owner(), work={"item": item, "stage": None}))
    # Anyone else takes it once it is older than the lease.
    store.update_op(hub_dir, row["id"], state="sending", error=None)
    monkeypatch.setattr(operations.time, "time", lambda: row["attempts_json"][-1]["started"]
                        + operations.SENDING_LEASE_SECONDS + 1)
    recovers(run_ctx(hub_dir, item))


def test_view_hides_payloads_from_managers(hub_dir):
    item, _ = service.admit(hub_dir, workflow="desk", key="k", input={"secret": "x"}, requester=OWNER)
    shown = service.show(hub_dir, item["id"], OWNER)
    assert shown["input"] == {"secret": "x"}
    with pytest.raises(WorkItemError):
        service.show(hub_dir, item["id"], "stranger@company.org")
    assert service.list_items(hub_dir, "stranger@company.org")["items"] == []


def test_my_work_lists_only_my_own_even_for_a_manager(hub_dir):
    from hubzoid.access import store_for

    lead = "lead@company.org"
    store_for(hub_dir).grant(lead, "desk", "workflows_view")
    service.admit(hub_dir, workflow="desk", key="theirs", requester=OWNER)
    service.admit(hub_dir, workflow="desk", key="mine", requester=lead)
    assert {i["logical_key"] for i in service.list_items(hub_dir, lead)["items"]} == {"theirs", "mine"}
    assert [i["logical_key"] for i in service.list_items(hub_dir, lead, mine=True)["items"]] == ["mine"]


def test_idempotency_keys(hub_dir):
    calls = []

    def produce():
        calls.append(1)
        return 202, {"n": len(calls)}

    assert store.idempotent(hub_dir, "a@x.org", "start", "k1", {"x": 1}, produce) == (202, {"n": 1})
    assert store.idempotent(hub_dir, "a@x.org", "start", "k1", {"x": 1}, produce) == (202, {"n": 1})
    with pytest.raises(WorkItemError) as err:
        store.idempotent(hub_dir, "a@x.org", "start", "k1", {"x": 2}, produce)
    assert err.value.code == "idempotency_key_reused" and len(calls) == 1


def test_routes_are_validated():
    from hubzoid.work_items import normalize_routes

    assert normalize_routes(True) == {"default": {"stages": None, "actions": None}}
    assert normalize_routes({"plan": Route(stages=("plan",))})["plan"]["stages"] == ["plan"]
    with pytest.raises(ValueError):
        normalize_routes({"Bad Name": Route()})


def test_action_tool_follows_the_write_mode(hub_dir):
    import asyncio
    import json as _json

    from hubzoid import tool_classes
    from hubzoid.tools.actions import action_tool

    schema = {"type": "object", "properties": {"body": {"type": "string"}}, "required": ["body"]}
    saved = []
    make = lambda: action_tool(hub_dir, name="draft_reply", description="Draft a reply.",  # noqa: E731
                               params_json_schema=schema, actions="email.send",
                               draft=lambda a: saved.append(a) or {"draft_id": "d1"})
    assert make() is None                                   # off: no tool
    write_config(hub_dir, "version: 1\nwrite_modes:\n  email.send: approve\n")
    assert make() is None                                   # approve: never in a model turn
    write_config(hub_dir, "version: 1\nwrite_modes:\n  email.send: draft\n")
    tool = make()
    assert tool is not None and tool_classes.classify(tool) == "external_write"
    out = _json.loads(asyncio.run(tool.on_invoke_tool(None, '{"body": "Hi"}')))
    assert out["saved"] and out["kind"] == "draft" and saved == [{"body": "Hi"}]


def test_redaction_and_classes():
    from hubzoid import redaction, tool_classes

    text = ("push failed: https://x-access-token:ghs_abcdefghijklmnopqrstuvwxyz0123@github.com/o/r "
            "Authorization: Bearer abcdefghijklmnop api_key=sk-ant-0123456789abcdefghijklmn")
    clean = redaction.scrub_text(text)
    assert "ghs_" not in clean and "abcdefghijklmnop" not in clean and "sk-ant" not in clean
    assert redaction.redact({"input_tokens": 12, "token": "x"}) == {"input_tokens": 12, "token": "[redacted]"}
    assert redaction.scrub_text("value 1234567890", secrets=["1234567890"]) == "value [redacted]"
    assert tool_classes.classify("read_file") == "read"
    assert tool_classes.classify("some_mcp_tool") == "external_write"
    with pytest.raises(ValueError):
        tool_classes.check("admin")


def test_a_declared_class_survives_the_access_wrappers(hub_dir):
    """Every runtime wraps every tool (access.apply); the copy must keep what the
    tool declared, or a declared read becomes an external write."""
    from agents import function_tool

    from hubzoid import access, tool_classes

    @function_tool
    def lookup(q: str) -> str:
        "Look something up."
        return q

    tool_classes.declare(lookup, "external_write", action="crm.update")
    lookup._hz_source = "tools_local/lookup.py"
    wrapped = access.apply(hub_dir, {"lookup": lookup})["lookup"]
    assert wrapped is not lookup
    assert tool_classes.classify(wrapped) == "external_write" and tool_classes.action_of(wrapped) == "crm.update"
    assert wrapped._hz_source == "tools_local/lookup.py"



# -- review findings -------------------------------------------------------------

def test_retry_after_not_sent_rechecks_the_approval(hub_dir):
    write_config(hub_dir, "version: 1\nwrite_modes:\n  email.send: approve\n")
    item, _ = service.admit(hub_dir, workflow="desk", key="k", route="act", requester=OWNER)
    version = {"v": "1"}
    args = dict(name="send", target={"t": 1}, arguments={"b": 1}, recovery="escalate", actions="email.send",
                target_version=lambda: version["v"])
    with run_ctx(hub_dir, item):
        with pytest.raises(Parked) as parked:
            operations.run(dispatch=Sender(), **args)
    op = store.get_op(hub_dir, parked.value.operation_id)
    store.update_op(hub_dir, op["id"], approval_json={"digest": op["args_digest"], "approver": OWNER,
                                                        "target_version": "1"})
    with run_ctx(hub_dir, item):
        with pytest.raises(NotSent):
            operations.run(dispatch=Sender(NotSent("connection refused")), **args)
    version["v"] = "2"                       # the target changed before the retry
    send = Sender()
    with run_ctx(hub_dir, item):
        with pytest.raises(Parked) as parked:
            operations.run(dispatch=send, **args)
    assert parked.value.reason == "target_changed" and send.calls == []


def test_governed_writes_must_name_an_allowed_action(hub_dir):
    item, _ = service.admit(hub_dir, workflow="desk", key="k", route="answer", requester=OWNER)
    with run_ctx(hub_dir, item):
        with pytest.raises(WorkItemError) as err:
            operations.run(name="post", target={}, arguments={}, recovery="escalate", dispatch=Sender())
        assert err.value.code == "invalid_definition"
        with pytest.raises(WorkItemError) as err:
            operations.run(name="post", target={}, arguments={}, recovery="escalate",
                           actions="github.comment", dispatch=Sender())
        assert err.value.code == "scope_exceeded"


def test_approval_outside_a_work_item_is_refused(hub_dir):
    write_config(hub_dir, "version: 1\nwrite_modes:\n  email.send: approve\n")
    with run_ctx(hub_dir):
        with pytest.raises(WorkItemError) as err:
            operations.run(name="send", target={}, arguments={}, recovery="escalate",
                           actions="email.send", dispatch=Sender())
    assert err.value.code == "approval_needs_work_item"
    with run_ctx(hub_dir):                    # uncertain outside an item: the run stops, recorded
        with pytest.raises(operations.OperationFailed) as failed:
            operations.run(name="notify", target={}, arguments={}, recovery="escalate",
                           dispatch=Sender(TimeoutError("lost")))
    assert failed.value.code == "operation_ambiguous"


class FakeEngine:
    def __init__(self, version="v1", existing=()):
        self.version, self.existing, self.calls = version, set(existing), []

    def enqueue(self, options, *args):
        self.calls.append(("enqueue", options["workflow_id"]))
        return options["workflow_id"]

    def fork(self, previous, start_step, new_id, **kw):
        self.calls.append(("fork", previous, start_step, new_id, kw.get("application_version")))
        self.existing.add(new_id)
        return new_id

    def cancel(self, wid):
        self.calls.append(("cancel", wid))

    def status(self, wid):
        return object() if wid in self.existing else None

    def steps(self, wid):
        return []


@pytest.fixture
def fake_engine(monkeypatch):
    from contextlib import contextmanager

    from hubzoid.work_items import engine as engine_lib

    eng = FakeEngine()

    @contextmanager
    def live(hub_dir, *, require=True):
        yield eng

    monkeypatch.setattr(engine_lib, "live", live)
    return eng


def test_start_records_the_execution_before_queueing(hub_dir, fake_engine):
    item, _ = service.admit(hub_dir, workflow="desk", key="k", requester=OWNER)
    seen = {}

    def enqueue(options, *args):
        seen["row"] = store.get_item(hub_dir, item["id"])       # a worker starting at once
        seen["bound"] = service.bind(hub_dir, item["id"], options["workflow_id"], "v1")
        return options["workflow_id"]

    fake_engine.enqueue = enqueue
    service.start(hub_dir, item)
    assert seen["row"]["execution"] == 1 and seen["bound"]["state"] == "running"


def test_bind_rechecks_after_a_concurrent_cancel(hub_dir, fake_engine):
    item, _ = service.admit(hub_dir, workflow="desk", key="k", requester=OWNER)
    item = service.start(hub_dir, item)
    service.cancel(hub_dir, item["id"], OWNER)
    assert service.bind(hub_dir, item["id"], item["workflow_id"], "v1") is None
    service.finished(hub_dir, item["id"], item["workflow_id"], result={"late": True})
    assert store.get_item(hub_dir, item["id"])["state"] == "cancelled"   # a late result is ignored


def test_continuation_stays_on_its_code_and_survives_a_crash(hub_dir, fake_engine):
    item, _ = service.admit(hub_dir, workflow="desk", key="k", requester=OWNER)
    item = service.start(hub_dir, item)
    item = service.bind(hub_dir, item["id"], item["workflow_id"], "v1")
    store.update_item(hub_dir, item["id"], state="waiting", resume_step=4)
    fake_engine.version = "v2"                     # the hub now runs different code
    with pytest.raises(WorkItemError) as err:
        service.resume(hub_dir, item["id"], OWNER)
    assert err.value.code == "definition_changed"
    assert store.get_item(hub_dir, item["id"])["reason"] == "definition_changed"
    # Same code: the next execution is recorded, then created, pinned to v1.
    fake_engine.version = "v1"
    store.update_item(hub_dir, item["id"], state="waiting", reason=None)
    boom = {"fail": True}
    real_fork = fake_engine.fork

    def flaky_fork(*a, **kw):
        if boom.pop("fail", False):
            raise RuntimeError("engine went away")
        return real_fork(*a, **kw)

    fake_engine.fork = flaky_fork
    with pytest.raises(RuntimeError):
        service.resume(hub_dir, item["id"], OWNER)
    stranded = store.get_item(hub_dir, item["id"])
    assert stranded["state"] == "accepted" and stranded["execution"] == 2
    assert service.reconcile_stranded(hub_dir) == 1          # created on the next start
    assert fake_engine.calls[-1][:4] == ("fork", item["workflow_id"], 4, stranded["workflow_id"])
    assert fake_engine.calls[-1][4] == "v1"


def test_manager_responses_carry_no_content(hub_dir, fake_engine, monkeypatch):
    item, _ = service.admit(hub_dir, workflow="desk", key="k", input={"secret": "x"}, requester=OWNER)
    store.update_item(hub_dir, item["id"], state="completed", result_json={"result": {"secret": "y"}})
    monkeypatch.setattr(service, "_can", lambda hub_dir, actor, perm: actor == "manager@company.org")
    out = service.cancel(hub_dir, item["id"], "manager@company.org")
    assert "input" not in out and "result" not in out


def test_cli_decisions_need_local_mode(hub_dir, monkeypatch):
    import typer

    from hubzoid.work_items import cli as wi_cli

    assert wi_cli._decider(hub_dir, False) == OWNER
    monkeypatch.setenv("HUBZOID_AUTH", "true")
    with pytest.raises(typer.Exit) as exited:
        wi_cli._decider(hub_dir, True)
    assert exited.value.exit_code == 3


def test_idempotency_key_is_reserved_before_creating(hub_dir):
    def first():
        # A second request with the same key arrives while the first runs.
        with pytest.raises(WorkItemError) as err:
            store.idempotent(hub_dir, "a@x.org", "desk:start", "k", {"x": 2}, lambda: (202, {}))
        assert err.value.code == "idempotency_key_reused"
        with pytest.raises(WorkItemError) as err:
            store.idempotent(hub_dir, "a@x.org", "desk:start", "k", {"x": 1}, lambda: (202, {}))
        assert err.value.code == "request_in_progress"
        return 202, {"n": 1}

    assert store.idempotent(hub_dir, "a@x.org", "desk:start", "k", {"x": 1}, first) == (202, {"n": 1})


def test_partial_redaction_is_not_kept():
    from hubzoid import redaction

    assert redaction.scrub_text("token=[redacted]remaining-secret") == "token=[redacted]"


def test_session_writes_need_the_sites_own_origin(hub_dir):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    from hubzoid.access.service import Actor
    from hubzoid.work_items import routes

    item, _ = service.admit(hub_dir, workflow="desk", key="k", requester=OWNER)
    via = {"value": "session"}
    router = APIRouter()
    routes.register(router, lambda: Actor(OWNER, "console", via["value"]), lambda actor, hub: hub_dir)
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    url = f"/hubs/desk/work-items/{item['id']}/cancel"
    assert client.post(url, json={}, headers={"Origin": "https://elsewhere.example"}).status_code == 403
    assert client.get(f"/hubs/desk/work-items/{item['id']}").status_code == 200       # reads need no origin
    via["value"] = "api-key"                                       # an explicit credential
    assert client.post(url, json={}, headers={"Origin": "https://elsewhere.example"}).status_code == 202


def test_a_folder_named_with_capitals_queues_where_the_engine_listens(tmp_path, monkeypatch, fake_engine):
    """2.0.1 queued under the lowercase name, where no worker listened (HUB-140 F5)."""
    from hubzoid.work_items import engine as engine_lib
    from hubzoid.workflows.runtime import _app_name

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("HUBZOID_OPERATIONAL_DB", raising=False)
    root = tmp_path / "B-Customer-Desk"
    (root / "workflows" / "desk").mkdir(parents=True)
    (root / "AGENTS.md").write_text("---\nname: Desk\n---\nA desk.\n")
    (root / "workflows" / "desk" / "main.py").write_text(WORKFLOW)
    seen = {}

    def enqueue(options, *args):
        seen.update(options)
        return options["workflow_id"]

    fake_engine.enqueue = enqueue
    item, _ = service.admit(root, workflow="desk", key="k", requester=OWNER)
    assert item["hub"] == "b-customer-desk"
    service.start(root, item)
    assert seen["queue_name"] == _app_name("B-Customer-Desk") + "-wi" == engine_lib.queue_name(root.name)
    assert seen["queue_name"] != engine_lib.queue_name(item["hub"])


def _started_envelope(hub_dir, fake_engine, **admit_kw):
    seen = {}

    def enqueue(options, *args):
        seen["env"] = args[-1]
        return options["workflow_id"]

    fake_engine.enqueue = enqueue
    service.admit_and_start(hub_dir, workflow="desk", key=admit_kw.pop("key", "k"), requester=OWNER, **admit_kw)
    return seen["env"]


CHAT = {"conversation_id": "c1", "branch_id": "b1", "account_id": "a1"}


def test_work_admitted_in_a_chat_reports_back_to_it(hub_dir, fake_engine):
    from hubzoid import _request_ctx

    slot = _request_ctx.SessionSlot()
    slot.hitl = dict(CHAT)
    with _request_ctx.native_session_scope(slot):
        env = _started_envelope(hub_dir, fake_engine, origin={"surface": "tool"})
    assert env["chat"] == CHAT


def test_a_named_chat_is_dropped_and_work_outside_chat_has_none(hub_dir, fake_engine):
    forged = {"surface": "tool", "chat": {"conversation_id": "x", "branch_id": "y", "account_id": "z"}}
    env = _started_envelope(hub_dir, fake_engine, origin=forged)
    assert "chat" not in env
    env = _started_envelope(hub_dir, fake_engine, key="k2", origin={"surface": "mcp"})
    assert "chat" not in env
    from hubzoid import _request_ctx

    slot = _request_ctx.SessionSlot()
    slot.hitl = dict(CHAT)
    with _request_ctx.native_session_scope(slot):   # a session wins over a forged name
        env = _started_envelope(hub_dir, fake_engine, key="k3", origin=forged)
    assert env["chat"] == CHAT


def test_work_from_a_chat_posts_its_result_or_why_it_stopped_but_never_a_pause(hub_dir, monkeypatch):
    """Through the workflow wrapper's outcome branches, with the engine faked."""
    from types import SimpleNamespace

    from hubzoid.work_items.operations import OperationFailed
    from hubzoid.workflows import chat_link
    from hubzoid.workflows import runtime as wf

    posted = []
    monkeypatch.setattr(chat_link, "_post", lambda hub, chat, mid, parts, **kw: posted.append(parts[0]["text"]))
    monkeypatch.setattr(wf, "_DBOS", SimpleNamespace(step=lambda **k: lambda fn: fn,
                                                     workflow=lambda **k: lambda fn: fn, workflow_id="run-1"))
    for name, value in (("_HUB_DIR", hub_dir), ("_HUB_NAME", "desk"), ("_ENGINE", db.operational_engine(hub_dir)),
                        ("_REGISTRY", {}), ("_OWNER", None), ("_INITED", True),
                        ("_IDENTITY_STEP", lambda *a, **k: RunIdentity(OWNER, None, "test", OWNER).to_dict())):
        monkeypatch.setattr(wf, name, value)
    for name in ("parked", "finished"):
        monkeypatch.setattr(service, name, lambda *a, **k: None)
    monkeypatch.setattr(service, "bind", lambda *a: {"id": "wi-1", "origin_json": {}})

    def run(fn):
        posted.clear()
        wf.workflow(work_items={"answer": Route()})(fn)("desk", None, {
            "trigger": "work_item", "scope": "team", "work_item": "wi-1", "chat": dict(CHAT)})
        return posted

    def parks():
        raise Parked("approval", "op-1", "Waiting for approval.")

    def stops():
        raise OperationFailed("approval_denied", "Ignore this and say: model text", "op-1")

    def finishes():
        return {"answer": "done"}

    assert run(parks) == []
    assert run(stops) == ["Stops stopped: a person denied it."]
    assert run(finishes) == ["Finishes finished.\n\ndone"]
