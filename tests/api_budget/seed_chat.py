"""The web app's chat: conversations with messages, collaborators both ways,
runs, feedback, notifications, folders, tags, bookmarks, files, artifacts,
snapshot links, sources (retrieval), an export and a fork.

``seed`` writes what only a run would make (messages, a run, what an answer
read) straight to the store; ``seed_with_client`` makes the rest through the
API as the signed-in administrator, as the web app would. Everything scales
with ``n``: the administrator's ``main`` conversation has ``2n`` messages and
``n`` collaborators, and ``n`` of everything else exists besides.
"""
from __future__ import annotations

import time

ORIGIN = {"Origin": "http://testserver"}


def _people(hub, n):
    from hubzoid.auth import users

    return [users.find_by_email(hub, f"p{i}@example.org") for i in range(n)]


def _conversation(st, conv_id, owner, email, hub, n_messages, t):
    st.create_conversation(conv_id=conv_id, owner_id=owner, owner_email=email, hub=hub.name, agent=hub.name,
                           title=f"Plan {conv_id}", title_source="user", now=t)
    parent = None
    ids = []
    for j in range(n_messages):
        role = "user" if j % 2 == 0 else "assistant"
        text = f"{'Question' if role == 'user' else 'Answer'} {j} about the quarterly plan of {conv_id}"
        mid = f"m-{conv_id}-{j:03d}"
        st.insert_message(message_id=mid, conversation_id=conv_id, parent_id=parent, role=role,
                          content=[{"type": "text", "text": text}], text=text, now=t + j * 0.001)
        ids.append(mid)
        parent = mid
    st.update_conversation(conv_id, head_id=parent, updated_at=t + n_messages * 0.001)
    return ids


def seed(hub, n, ctx):
    import sqlalchemy as sa

    from hubzoid.chat import graph as g
    from hubzoid.chat import store as cstore
    from hubzoid.signals import service as signals

    st = cstore.for_hub(hub)
    admin = ctx["admin"]
    people = _people(hub, n)
    t = time.time() - 3600
    main = "chat-seed-main"
    msgs = _conversation(st, main, admin.id, admin.email, hub, 2 * n, t + 100)
    mine = [main]
    for i in range(n):
        cid = f"chat-seed-{i:03d}"
        _conversation(st, cid, admin.id, admin.email, hub, 4, t + i)
        mine.append(cid)
    theirs = [f"chat-shared-{i:03d}" for i in range(n)]
    for i, p in enumerate(people):
        _conversation(st, theirs[i], p["id"], p["email"], hub, 4, t + 50 + i)
    with st.engine.begin() as conn:
        for i, cid in enumerate(theirs):  # theirs, with the administrator as a collaborator
            conn.execute(g.members.insert().values(conversation_id=cid, principal_type="user", principal_id=admin.id,
                                                   role="editor" if i % 2 else "viewer", added_by=people[i]["id"],
                                                   created_at=t))
            conn.execute(g.member_sets.insert().values(conversation_id=cid, revision=1, updated_at=t))
        # One reply's run, as the engine records it.
        g.ensure_initial_branch(conn, {"id": main, "owner_id": admin.id}, admin.id)
        branch = conn.execute(sa.select(g.branches.c.id).where(g.branches.c.conversation_id == main)).scalar()
        conn.execute(g.runs.insert().values(
            id="run-chat-seed-main", conversation_id=main, branch_id=branch, message_id=msgs[-1], actor_id=admin.id,
            kind="send", input_snapshot="{}", status="complete", cancel_requested=0, operation_id=None, error=None,
            created_at=t, updated_at=t))
    # What the last answer read (Based on): n knowledge files.
    (hub / "knowledge").mkdir(exist_ok=True)
    for i in range(n):
        (hub / "knowledge" / f"seed-note-{i}.md").write_text(f"# Note {i}\n\nThe quarterly plan, part {i}.\n")
    signals.save_reads(hub, conversation_id=main, message_id=msgs[-1], account_id=admin.id,
                       reads=[{"path": f"knowledge/seed-note-{i}.md", "sha": "0" * 64, "learnings": []}
                              for i in range(n)])
    # A link made before 2.0 (one per conversation).
    st.save_share(conversation_id=main, owner_id=admin.id, title="Plan", agent=hub.name,
                  snapshot={"title": "Plan", "agent": hub.name, "messages": []})
    ctx["chat_seed"] = {"main": main, "mine": mine, "theirs": theirs, "messages": msgs, "people": people}
    # Per route prefix: {cid} is also a hub change, a parity candidate or a collection elsewhere.
    return {"routes": {
        "/api/conversations/": {"cid": main, "conv_id": main, "mid": msgs[-1]},
        "/api/runs/": {"message_id": msgs[-1]},
        "/api/chat/runs/": {"run_id": "run-chat-seed-main"},
        "/api/messages/": {"mid": msgs[-1]},
        "/api/chat/helpers": {"?": f"conversation_id={main}"},
        "/api/chat/artifacts": {"?": f"conversation_id={main}"},
        "/api/chat/authoring/files/": {"?": "path=AGENTS.md"},
        "/artifacts/": {"chat_id": f"web-{main}", "filename": "report-0.md"}}}


def seed_with_client(client, hub, n, ctx):
    from hubzoid import memory as memlib

    seeded = ctx["chat_seed"]
    main, mine, theirs, msgs, people = (seeded[k] for k in ("main", "mine", "theirs", "messages", "people"))
    chat = client.app.state.chat
    admin = chat.engine.actor(ctx["admin"])

    def ok(resp):
        assert resp.status_code < 300, (resp.request.method, str(resp.request.url), resp.status_code, resp.text[:300])
        return resp.json() if resp.content else None

    # Collaborators on the main conversation: everyone.
    ok(client.put(f"/api/conversations/{main}/collaborators", headers=ORIGIN, json={
        "expected_revision": 0,
        "members": [{"principal_id": p["email"], "role": "editor" if i % 2 else "viewer"} for i, p in enumerate(people)]}))
    # Ratings: the administrator's on every conversation, and everyone's on their own.
    for cid in mine:
        last = msgs[-1] if cid == main else f"m-{cid}-003"
        ok(client.put(f"/api/conversations/{cid}/messages/{last}/feedback", headers=ORIGIN,
                      json={"expected_revision": "absent", "rating": "positive", "comment": "Useful"}))
    for i, p in enumerate(people):
        conv = chat.store.get_conversation(theirs[i])
        chat.feedback.put_feedback(conv, p["id"], f"m-{theirs[i]}-001", {"rating": "negative", "comment": "Too long"})
    # A notice for each reply the administrator was waiting for.
    for i, cid in enumerate(mine + theirs):
        chat.feedback.on_run_terminal(run_id=f"run-notice-{i}", conversation_id=cid, branch_id="b", message_id="m",
                                      actor_id=admin.id, status="complete", stopped_by_self=False)
    # Folders (some nested), tags, bookmarks, and a place for every conversation.
    folders, tags = [], []
    for i in range(n):
        parent = folders[i - 1] if i % 3 else None
        folders.append(ok(client.post("/api/chat/folders", headers=ORIGIN, json={
            "name": f"Folder {i}", "parent_id": parent,
            "defaults": {"parameters": {"temperature": 0.2}}}))["id"])
        tags.append(ok(client.post("/api/chat/tags", headers=ORIGIN, json={"name": f"Tag {i}"}))["id"])
    for i, cid in enumerate(mine):
        ok(client.patch(f"/api/conversations/{cid}/organization", headers=ORIGIN, json={
            "folder_id": folders[i % n], "tag_ids": tags[: 1 + i % 3], "pinned_position": i if i % 4 == 0 else None}))
        ok(client.post("/api/chat/bookmarks", headers=ORIGIN, json={"conversation_id": cid, "label": f"Mark {i}"}))
    # Files: n uploads, each attached to the main conversation.
    file_ids = []
    for i in range(n):
        f = ok(client.post("/api/chat/files", headers=ORIGIN,
                           files={"file": (f"notes-{i}.txt", f"Notes {i} for the plan".encode(), "text/plain")}))
        file_ids.append(f["file_id"])
        ok(client.post(f"/api/conversations/{main}/files/reuse", headers=ORIGIN, json={"file_id": f["file_id"]}))
    # Artifacts: n documents the main conversation's answer wrote.
    folder = memlib.chat_artifact_dir(hub, f"web-{main}")
    for i in range(n):
        (folder / f"report-{i}.md").write_text(f"# Report {i}\n\nThe plan.\n")
    arts = chat.files.capture_artifacts(conversation_id=main, branch_id=None, actor_id=admin.id, run_id=None,
                                        message_id=msgs[-1], since=0)
    # Snapshot links: one for each of the administrator's conversations.
    token = None
    for cid in mine:
        head = msgs[-1] if cid == main else f"m-{cid}-003"
        pv = ok(client.post("/api/shares/previews", headers=ORIGIN, json={
            "conversation_id": cid, "head_message_id": head, "audience": {"type": "deployment"}, "allow_copy": True}))
        share = ok(client.post("/api/shares", headers=ORIGIN, json={"preview_id": pv["preview_id"],
                                                                    "digest": pv["digest"]}))
        if cid == main:
            token = share["url"].rsplit("/", 1)[1]
    # Sources: n collections, each read by everyone.
    readers = [p["email"] for p in people]
    job = None
    for i in range(n):
        coll = f"sources-{i:03d}"
        ok(client.put(f"/api/chat/retrieval/collections/{coll}", headers=ORIGIN, json={
            "expected_revision": "absent", "manifest": {
                "title": f"Sources {i}", "readers": readers,
                "sources": [{"id": "plan", "kind": "text", "title": "Plan", "text": f"The quarterly plan, part {i}."},
                            {"id": "file", "kind": "upload", "file_id": file_ids[i]}]}}))
        job = chat.retrieval.start_sync(admin, coll, background=False)
    q = ok(client.post("/api/chat/retrieval/queries", headers=ORIGIN, json={"query": "quarterly plan"}))
    # An export of every conversation, and a fork of the main one (an engine operation).
    export = ok(client.post("/api/chat/exports", headers=ORIGIN, json={"resource_ids": mine}))
    fork = ok(client.post(f"/api/conversations/{main}/operations", headers={**ORIGIN, "Idempotency-Key": "seed-fork"},
                          json={"kind": "fork", "source_head_id": msgs[-1]}))
    # Someone's copy of the main conversation's link (a share operation).
    copy = chat.sharing.copy(token, admin.id, admin.email, chat.model_label,
                             chat.sharing.copy_preview(token, admin.id)["digest"])
    # Let the reindexing these changes scheduled finish before anything is measured.
    deadline = time.time() + 5
    while chat.search._timer is not None and time.time() < deadline:
        time.sleep(0.05)
    chat.search.rebuild()
    return {"routes": {
        "/api/chat/files/": {"file_id": file_ids[0]},
        "/api/conversations/": {"cid": main, "conv_id": main, "mid": msgs[-1], "file_id": file_ids[0]},
        "/api/chat/artifacts/": {"artifact_id": arts[0]["artifact_id"], "version_id": arts[0]["current_version_id"]},
        "/api/shares/": {"token": token},
        "/api/chat/retrieval/collections/": {"cid": "sources-000"},
        "/api/chat/retrieval/jobs/": {"jid": job["job_id"]},
        "/api/chat/retrieval/citations/": {"cit": q["results"][0]["citation_id"]},
        "/api/chat/exports/": {"eid": export["id"]},
        "/api/chat/folders/": {"fid": folders[-1]},
        "/api/chat/operations/": {"op_id": fork["operation_id"]},
        "/api/chat/share-operations/": {"op_id": copy["operation_id"]}}}
