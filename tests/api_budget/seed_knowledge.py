"""Seed the knowledge group's records: learnings, hub changes, Dreaming runs,
conversation review, signals, parity candidates, requests (HITL), channel
connections with deliveries and threads, intake items, ratings and the Get
started cards. N of each, so a page that reads one thing per record shows it.

``cid`` is the conversation id ``seed_core`` returns (review reads it). Hub
changes, parity candidates and channels share the ``{cid}`` name, so they get
their own ids through the per-route ``routes`` params.
"""
from __future__ import annotations

import hashlib
import json
import time
import uuid

CHANNEL = "desk"
FILES = 3   # learnings name a few notes, as people's do


def _knowledge(hub):
    folder = hub / "knowledge"
    folder.mkdir(exist_ok=True)
    for i in range(FILES):
        (folder / f"topic{i}.md").write_text(f"# Topic {i}\n\nWhat we know about topic {i}.\n")


def _learnings(hub, n, admin_email):
    """N learnings on a few notes, every other one approved."""
    from hubzoid.learnings import service

    first = None
    for i in range(n):
        ch = service.suggest(hub, actor=admin_email, via="app", path=f"knowledge/topic{i % FILES}.md", kind="add",
                             title=f"Topic {i} fact", new_text=f"Fact number {i} about the topic.",
                             why="Seen in chat", present=True, origin="own_words")
        first = first or ch["id"]
        if i % 2 == 0:
            service.decide(hub, ch["id"], actor=admin_email, decision="approve", revision=ch["revision"],
                           digest=ch["digest"], human=True)
    return first


def _hub_changes(hub, n, admin_email):
    from hubzoid.hub_changes import service as hc

    first = None
    for i in range(n):
        ch = hc.propose(hub, title=f"Change {i}", edits=[{"path": f"knowledge/change{i}.md",
                                                           "content": f"# Change {i}\n"}],
                        actor=admin_email, via="chat", reason="seed", present=False)
        first = first or ch["id"]
    return first


def _dreaming(hub, n, admin_email):
    from hubzoid.learnings.store import dream_findings, dream_runs, dream_topics, ensure, hub_id

    hid, t = hub_id(hub), time.time()
    first = None
    with ensure(hub).begin() as c:
        for i in range(n):
            rid = c.execute(dream_runs.insert().values(
                hub_id=hid, state="done", dry_run=0, scope="team", requested_by=admin_email, chats_read=i,
                summary_json=json.dumps({"topics": [f"topic{i}"], "proposed": 1}), started_at=t - 60,
                finished_at=t - 30, created_at=t - 60 + i)).inserted_primary_key[0]
            first = first or rid
            c.execute(dream_findings.insert().values(
                hub_id=hid, run_id=rid, kind="gap", topic=f"topic{i}", summary="A question went unanswered.",
                message_ids_json="[]", status="open", created_at=t))
            c.execute(dream_topics.insert().values(hub_id=hid, topic=f"topic{i}", state="gathering",
                                                   updated_at=t))
    return first


def _messages(hub, n, ctx):
    """A question and an answer in each of the admin's conversations."""
    from hubzoid.chat import store as cstore

    st = cstore.for_hub(hub)
    convs, _ = st.list_conversations(ctx["admin"].id, limit=200)
    answers = []
    for k, conv in enumerate(convs):
        q = cstore.new_id("m")
        st.insert_message(message_id=q, conversation_id=conv["id"], parent_id=None, role="user",
                          content=[{"type": "text", "text": f"Question {k} about pricing"}],
                          text=f"Question {k} about pricing")
        a = cstore.new_id("m")
        st.insert_message(message_id=a, conversation_id=conv["id"], parent_id=q, role="assistant",
                          content=[{"type": "text", "text": f"Answer {k}"}], text=f"Answer {k}")
        st.touch(conv["id"], head_id=a)
        answers.append((conv["id"], a))
    return answers


def _signals(hub, answers, ctx):
    from hubzoid.signals import service as sig

    for k, (cid, mid) in enumerate(answers):
        sig.record(hub, "rating_down" if k % 2 else "correction", account_id=ctx["admin"].id,
                   email=ctx["admin"].email, conversation_id=cid, message_id=mid, note=f"Wrong answer {k}")


def _parity(hub, n, admin_email):
    from hubzoid.parity import store
    from tests.test_parity import bundle, ob

    svc = store.service_for(hub)
    first = None
    for i in range(n):
        out = svc.create(bundle(ledger=[ob(1), ob(2), ob(3 + i)]), actor=admin_email)
        first = first or out["id"]
    return first


def _requests(hub, n, ctx, run_id):
    """Requests the admin asked; the newest takes the Dreaming run's number as
    its id, so ``{rid}`` names one of each."""
    import sqlalchemy as sa

    from hubzoid.hitl import service, store as st

    caller = service.Caller(account_id=ctx["admin"].id, email=ctx["admin"].email)
    rid = None
    for i in range(n):
        rid = service.create(hub, hub.name, caller, kind="approval", title=f"Send report {i}", tool="send",
                             arguments={"to": f"p{i}@example.org"}, workflow_id=f"wf-{i}")["id"]
    with service.engine(hub).begin() as c:
        c.execute(sa.update(st.requests).where(st.requests.c.id == rid).values(id=str(run_id)))
        c.execute(sa.update(st.events).where(st.events.c.request_id == rid).values(request_id=str(run_id)))
    return str(run_id)


def _channel(hub, n, ctx):
    """N connections on the test adapter (``tests/channel_fake.py``); the first
    with N threads and deliveries."""
    from hubzoid.access import store_for
    from hubzoid.capabilities import channel_permission
    from hubzoid.channels import admission, config, registry
    from tests.channel_fake import FakeAdapter, delivery, headers

    if "fake" not in registry.known():   # taken away again with the harness's other settings
        ctx["monkeypatch"].setitem(registry._registered, "fake", FakeAdapter())
    secret = "seed-secret"
    ctx["monkeypatch"].setenv("FAKE_CHANNEL_SECRET", secret)
    for k in range(n):
        cid = CHANNEL if k == 0 else f"{CHANNEL}-{k}"
        data = {"version": 1, "id": cid, "provider": "fake", "enabled": True, "agent": "main",
                "provider_config": {"secret_ref": "env:FAKE_CHANNEL_SECRET"}}
        config.apply(hub, config.load_text(hub, config.render(data)).data, expected_revision="absent", actor="seed")
    gs = store_for(hub)
    for i in range(n):
        gs.grant(f"p{i}@example.org", hub.name, channel_permission(CHANNEL), actor="seed")
    for i in range(n):
        raw, did = delivery({"id": f"e{i}", "thread": f"t{i}", "user": f"U{i}", "text": f"hello {i}",
                             "trigger": False}, delivery_id=f"d{i}")
        admission.receive(hub, CHANNEL, raw, headers(secret, raw, did), {})
    from hubzoid.channels import store

    threads = store.list_threads(hub, config.hub_of(hub), CHANNEL, limit=1)["items"]
    return threads[0]["id"] if threads else None


def _intake(hub, n):
    import sqlalchemy as sa

    from hubzoid import secretbox
    from hubzoid.channels import config, store
    from hubzoid.intake import service as intake

    hub_key, t = config.hub_of(hub), time.time()
    first = att = None
    with store.engine(hub).begin() as c:
        for i in range(n):
            iid = str(uuid.uuid4())
            first = first or iid
            c.execute(sa.text(
                "INSERT INTO hz_intake_items (id,hub,channel_id,provider,delivery_id,provider_message_id,sender_json,"
                "subject,summary,envelope_enc,trust_json,state,reason,revision,created,updated) VALUES "
                "(:i,:h,:c,'email',:d,:m,:s,:sub,'',:e,:tr,'quarantined','unknown_sender',1,:t,:t)"),
                {"i": iid, "h": hub_key, "c": CHANNEL, "d": str(uuid.uuid4()), "m": f"<m{i}@example.com>",
                 "s": json.dumps({"address": f"buyer{i}@example.com"}), "sub": f"Order {i}",
                 "e": secretbox.encrypt_json(hub, {"text": f"Please send {i} boxes."}),
                 "tr": json.dumps({"decision": "unknown"}), "t": t + i})
            aid = str(uuid.uuid4())
            att = att or aid
            c.execute(sa.text(
                "INSERT INTO hz_intake_attachments (id,hub,intake_id,part,filename,media_type,declared_bytes,"
                "actual_bytes,sha256,state,attempts,created,updated) VALUES "
                "(:a,:h,:i,'1','order.txt','text/plain',5,5,:sha,'failed',1,:t,:t)"),
                {"a": aid, "h": hub_key, "i": iid, "sha": hashlib.sha256(b"order").hexdigest(), "t": t})
    # The first item's attachment is stored, as capture stores one.
    stored = intake.files_for(hub).register_bytes(f"intake:{CHANNEL}", "order.txt", "text/plain", b"order",
                                                  origin="intake", check_type=False)
    intake._set_attachment(hub, att, state="available", file_id=stored["file_id"] if isinstance(stored, dict)
                           else str(stored), error_code=None)
    return first, att


def _get_started(hub):
    (hub / "get-started.yaml").write_text(
        "version: 1\ncards:\n  - id: results\n    title: Results\n    line: Reviewed answers\n")


def seed(hub, n, ctx) -> dict:
    from hubzoid.access import store_for

    admin = ctx["admin"].email
    gs = store_for(hub)
    gs.grant(admin, hub.name, "review_conversations", actor="seed")
    _knowledge(hub)
    lid = _learnings(hub, n, admin)
    hub_change = _hub_changes(hub, n, admin)
    run = _dreaming(hub, n, admin)
    answers = _messages(hub, n, ctx)
    ctx["knowledge_answers"] = answers
    _signals(hub, answers, ctx)
    parity = _parity(hub, n, admin)
    rid = _requests(hub, n, ctx, run)
    tid = _channel(hub, n, ctx)
    item, attachment = _intake(hub, n)
    _get_started(hub)
    return {"lid": lid, "rid": rid, "tid": tid, "item_id": item, "attachment_id": attachment,
            "routes": {"/api/hub-changes/": {"cid": hub_change},
                       "/api/parity/candidates/": {"cid": parity},
                       "/api/parity/candidates/{cid}/diff": {"cid": parity, "?": "base=1"},
                       "/api/hubs/{hub_id}/channels/": {"cid": CHANNEL},
                       "/api/dreaming/explain": {"?": "topic=topic0"}}}


def seed_with_client(client, hub, n, ctx) -> dict:
    """Ratings through the API, and reads that fill the review log."""
    headers = {"Origin": "http://testserver"}
    for k, (cid, mid) in enumerate(ctx.get("knowledge_answers") or ()):
        client.put(f"/api/conversations/{cid}/messages/{mid}/feedback", headers=headers,
                   json={"rating": "negative" if k % 2 else "positive", "expected_revision": "absent"})
        client.get(f"/api/review/conversations/{cid}", headers=headers)
    return {}
