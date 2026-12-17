"""Files with lasting identity, references and artifacts (HUB-74) through the API."""
from __future__ import annotations

import hashlib
import json
import time

import pytest
from fastapi.testclient import TestClient

from tests.chat_helpers import ORIGIN, PEOPLE, as_people, build_app, make_hub, who
from tests.test_chat_operations import h, new_conv


@pytest.fixture
def hub(tmp_path, monkeypatch):
    import dataclasses

    from hubzoid.auth import users

    hub = make_hub(tmp_path, monkeypatch)
    for key, p in list(PEOPLE.items()):
        u = users.create(hub, email=p.email, name=p.name)
        monkeypatch.setitem(PEOPLE, key, dataclasses.replace(p, id=u["id"]))
    return hub


@pytest.fixture
def client(hub):
    with TestClient(build_app()) as c:
        yield c


def upload(client, data: bytes, name="orders.csv", mime="text/csv", conversation=None, headers=ORIGIN):
    """One request (POST /api/chat/files), attached to ``conversation`` when given."""
    r = client.post("/api/chat/files", headers=h(headers), files={"file": (name, data, mime)})
    assert r.status_code == 201, r.text
    d = r.json()
    if conversation:
        att = client.post(f"/api/conversations/{conversation}/files/reuse", headers=h(headers),
                          json={"file_id": d["file_id"]})
        assert att.status_code == 201, att.text
    return ready(client, d["file_id"], headers)


def ready(client, file_id, headers=ORIGIN):
    end = time.time() + 10
    while time.time() < end:
        d = client.get(f"/api/chat/files/{file_id}", headers=headers).json()
        if d["state"] != "validating":
            return d
        time.sleep(0.05)
    raise AssertionError("still validating")


def test_one_request_upload_ranges_and_preview(client):
    data = b"id,qty\n" + b"1,2\n" * 50
    d = upload(client, data)
    assert d["state"] == "ready" and d["content_sha256"] == hashlib.sha256(data).hexdigest()
    part = client.get(f"/api/chat/files/{d['file_id']}/content", headers={"Range": "bytes=0-5"})
    assert part.status_code == 206 and part.content == data[:6] and part.headers["content-range"].endswith(f"/{len(data)}")
    full = client.get(f"/api/chat/files/{d['file_id']}/content")
    assert full.content == data and full.headers["x-content-type-options"] == "nosniff"
    assert "attachment" in full.headers["content-disposition"]
    assert "qty" in client.get(f"/api/chat/files/{d['file_id']}/preview").json()["text"]


def test_types_limits_and_refused_bytes(client):
    r = client.post("/api/chat/files", headers=h(), files={"file": (
        "macro.xlsm", b"PK\x03\x04", "application/vnd.ms-excel.sheet.macroEnabled.12")})
    assert r.status_code == 415
    r = client.post("/api/chat/files", headers={**h(), "Content-Length": str(10**9)}, content=b"x")
    assert r.status_code == 413
    r = client.post("/api/chat/files", headers=h(), files={"file": (
        "pic.png", b"<html><script>alert(1)</script></html>", "image/png")})
    assert r.status_code == 415 and r.json()["detail"]["code"] == "type_mismatch"


def test_reuse_follows_conversation_access_and_delete_needs_no_references(client, monkeypatch):
    cid, _ = new_conv(client)
    other, _ = new_conv(client)
    d = upload(client, b"a,b\n1,2\n", conversation=cid)
    att = client.post(f"/api/conversations/{other}/files/reuse", headers=h(), json={"file_id": d["file_id"]})
    assert att.status_code == 201 and att.json()["id"] == d["file_id"] and att.json()["name"].startswith("orders")
    refs = client.get(f"/api/chat/files/{d['file_id']}/references").json()["items"]
    assert {r["conversation_id"] for r in refs} == {cid, other}
    as_people(monkeypatch)
    assert client.get(f"/api/chat/files/{d['file_id']}", headers=who("ana")).status_code == 404
    # Shared with Ana as a viewer: she can read the file through that conversation, not reuse-write.
    conv = client.app.state.chat.store.get_conversation(cid)
    client.app.state.chat.sharing.set_collaborators(conv, conv["owner_id"],
                                                    [{"email": "ana@example.org", "role": "viewer"}], 0)
    assert client.get(f"/api/chat/files/{d['file_id']}", headers=who("ana")).status_code == 200
    assert client.post(f"/api/conversations/{cid}/files/reuse", headers=h(who("ana")),
                       json={"file_id": d["file_id"]}).status_code == 404  # viewer can't write there
    monkeypatch.undo()
    busy = client.request("DELETE", f"/api/chat/files/{d['file_id']}", headers=ORIGIN, json={})
    assert busy.status_code == 409 and busy.json()["detail"]["code"] == "file_in_use"
    for r in refs:
        assert client.delete(f"/api/chat/files/{d['file_id']}/references/{r['reference_id']}",
                             headers=ORIGIN).status_code == 204
    gone = client.request("DELETE", f"/api/chat/files/{d['file_id']}", headers=ORIGIN, json={})
    assert gone.status_code == 202 and gone.json()["state"] == "deleted"
    assert client.get(f"/api/chat/files/{d['file_id']}/content").status_code == 404


def test_the_upload_id_is_the_file_id_and_attaching_references_it(client):
    cid, _ = new_conv(client)
    d = upload(client, b"hello", name="notes.txt", mime="text/plain", conversation=cid)
    assert client.get(f"/api/chat/files/{d['file_id']}/content").content == b"hello"
    items = client.get("/api/chat/files", params={"conversation_id": cid}).json()["items"]
    assert [f["file_id"] for f in items] == [d["file_id"]]


def test_a_file_deleted_from_the_store_stays_readable_in_old_chats(client):
    from hubzoid import memory as memlib
    from hubzoid.chat.store import chat_key

    cid, _ = new_conv(client)
    d = upload(client, b"sku,qty\nA1,4\n", conversation=cid)
    folder = memlib.chat_upload_dir(client.app.state.chat.hub_dir,
                                    chat_key(client.app.state.chat.store.get_conversation(cid)))
    for r in client.get(f"/api/chat/files/{d['file_id']}/references").json()["items"]:
        client.delete(f"/api/chat/files/{d['file_id']}/references/{r['reference_id']}", headers=ORIGIN)
    gone = client.request("DELETE", f"/api/chat/files/{d['file_id']}", headers=ORIGIN, json={})
    assert gone.status_code == 202
    assert client.get(f"/api/chat/files/{d['file_id']}/content").status_code == 404
    assert (folder / "orders.csv").read_bytes() == b"sku,qty\nA1,4\n"   # the chat's own link keeps the bytes


def test_artifacts_capture_versions_and_conflicting_edit(client):
    from hubzoid import memory as memlib
    from hubzoid.chat.store import chat_key

    cid, b = new_conv(client)
    chat = client.app.state.chat
    conv = chat.store.get_conversation(cid)
    folder = memlib.chat_artifact_dir(chat.hub_dir, chat_key(conv))
    (folder / "report.html").write_text("<h1>Orders</h1>")
    owner = conv["owner_id"]
    t0 = time.time() - 5
    made = chat.files.capture_artifacts(conversation_id=cid, branch_id=b["id"], actor_id=owner, run_id="r1",
                                        message_id="m1", since=t0)
    assert len(made) == 1 and made[0]["kind"] == "html" and made[0]["versions"][0]["provenance"] == "generated"
    assert chat.files.capture_artifacts(conversation_id=cid, branch_id=b["id"], actor_id=owner, run_id="r2",
                                        message_id="m2", since=t0) == []  # unchanged bytes: no new version
    art = client.get("/api/chat/artifacts", params={"conversation_id": cid}).json()["items"][0]
    v1 = art["versions"][0]["version_id"]
    src = client.get(f"/api/chat/artifacts/{art['artifact_id']}/versions/{v1}/content", params={"as": "text"}).json()
    assert src["text"] == "<h1>Orders</h1>"
    raw = client.get(f"/api/chat/artifacts/{art['artifact_id']}/versions/{v1}/content")
    assert raw.headers["content-type"] == "application/octet-stream"  # never served as a page
    stale = client.post(f"/api/chat/artifacts/{art['artifact_id']}/versions", headers=ORIGIN,
                        json={"content": "<h1>x</h1>", "base_version_id": v1, "expected_revision": 0})
    assert stale.status_code == 409
    ok = client.post(f"/api/chat/artifacts/{art['artifact_id']}/versions", headers=ORIGIN,
                     json={"content": "<h1>Orders (fixed)</h1>", "base_version_id": v1, "expected_revision": 1})
    assert ok.status_code == 201
    vers = ok.json()["versions"]
    assert [v["provenance"] for v in vers] == ["generated", "edited"] and vers[1]["base_version_id"] == v1


def _file_rows(chat) -> int:
    import sqlalchemy as sa

    from hubzoid.chat.file_service import files

    with chat.files.engine.connect() as conn:
        return conn.execute(sa.select(sa.func.count()).select_from(files)).scalar()


def test_artifact_edit_race_is_a_conflict_and_stores_nothing(client, monkeypatch):
    from hubzoid import memory as memlib
    from hubzoid.chat.store import chat_key

    cid, b = new_conv(client)
    chat = client.app.state.chat
    conv = chat.store.get_conversation(cid)
    (memlib.chat_artifact_dir(chat.hub_dir, chat_key(conv)) / "plan.md").write_text("# Plan")
    art = chat.files.capture_artifacts(conversation_id=cid, branch_id=b["id"], actor_id=conv["owner_id"],
                                       run_id="r1", message_id="m1", since=time.time() - 5)[0]
    v1, url = art["current_version_id"], f"/api/chat/artifacts/{art['artifact_id']}/versions"
    before = _file_rows(chat)
    # A stale save is refused before any bytes are stored.
    stale = client.post(url, headers=ORIGIN, json={"content": "# Old", "base_version_id": v1, "expected_revision": 0})
    assert stale.status_code == 409 and _file_rows(chat) == before
    # Two saves on the same base: the other one lands while this one stores its bytes.
    real = chat.files.register_bytes
    raced = []

    def racing(*args, **kwargs):
        if not raced:
            raced.append(True)
            chat.files._version(conversation_id=cid, branch_id=b["id"], actor_id=conv["owner_id"], title="plan.md",
                                mime="text/markdown", data=b"# Theirs", run_id=None, message_id=None,
                                provenance="edited", base_version_id=v1, expected_revision=1)
        return real(*args, **kwargs)

    monkeypatch.setattr(chat.files, "register_bytes", racing)
    mine = client.post(url, headers=ORIGIN, json={"content": "# Mine", "base_version_id": v1, "expected_revision": 1})
    assert raced and mine.status_code == 409
    assert _file_rows(chat) == before + 1   # only the saved version's file remains
    latest = client.get(f"/api/chat/artifacts/{art['artifact_id']}").json()
    assert latest["revision"] == 2 and len(latest["versions"]) == 2
    monkeypatch.setattr(chat.files, "register_bytes", real)

    # Later still: the other save commits after this one's checks inside its
    # transaction (no row lock on SQLite). The conditional update refuses it.
    check = chat.files._check_base
    calls = []

    def late(art, provenance, base, expected):
        calls.append(1)
        if len(calls) == 2:   # the recheck inside the transaction
            chat.files._version(conversation_id=cid, branch_id=b["id"], actor_id=conv["owner_id"], title="plan.md",
                                mime="text/markdown", data=b"# Theirs again", run_id=None, message_id=None,
                                provenance="edited", base_version_id=latest["current_version_id"], expected_revision=2)
        return check(art, provenance, base, expected)

    monkeypatch.setattr(chat.files, "_check_base", late)
    late_save = client.post(url, headers=ORIGIN, json={"content": "# Mine again",
                                                        "base_version_id": latest["current_version_id"],
                                                        "expected_revision": 2})
    assert late_save.status_code == 409
    final = client.get(f"/api/chat/artifacts/{art['artifact_id']}").json()
    assert final["revision"] == 3 and [v["provenance"] for v in final["versions"]] == ["generated", "edited", "edited"]
    assert _file_rows(chat) == before + 2


def test_spreadsheets_and_csv_preview_as_tables(client):
    """CSV and Excel documents a run writes show as tables in the Documents
    pane (?as=table), read on the server; a CSV keeps its text source."""
    import io

    from openpyxl import Workbook

    from hubzoid import memory as memlib
    from hubzoid.chat.store import chat_key

    cid, b = new_conv(client)
    chat = client.app.state.chat
    conv = chat.store.get_conversation(cid)
    folder = memlib.chat_artifact_dir(chat.hub_dir, chat_key(conv))
    (folder / "orders.csv").write_text("SKU,Qty\nA1,3\n=cmd,1\n")
    wb = Workbook()
    wb.active.title = "Orders"
    wb.active.append(["SKU", "Qty"])
    wb.active.append(["A1", 3])
    wb.create_sheet("Notes").append(["checked"])
    buf = io.BytesIO()
    wb.save(buf)
    (folder / "book.xlsx").write_bytes(buf.getvalue())
    (folder / "old.xls").write_bytes(b"\xd0\xcf\x11\xe0 not really")
    made = chat.files.capture_artifacts(conversation_id=cid, branch_id=b["id"], actor_id=conv["owner_id"],
                                        run_id="r1", message_id="m1", since=time.time() - 5)
    # ``kind`` is unchanged (API clients, source editing); ``preview`` says how the web app shows it.
    kinds = {a["title"]: (a["kind"], a["preview"]) for a in made}
    assert kinds == {"orders.csv": ("text", "table"), "book.xlsx": ("download", "table"),
                     "old.xls": ("download", "download")}
    arts = {a["title"]: a for a in client.get("/api/chat/artifacts", params={"conversation_id": cid}).json()["items"]}

    def table(title):
        a = arts[title]
        return client.get(f"/api/chat/artifacts/{a['artifact_id']}/versions/{a['current_version_id']}/content",
                          params={"as": "table"})

    csv_out = table("orders.csv").json()
    assert csv_out["sheets"][0]["rows"] == [["SKU", "Qty"], ["A1", "3"], ["=cmd", "1"]]   # text cells, shown as is
    xlsx = table("book.xlsx").json()["sheets"]
    assert [s["name"] for s in xlsx] == ["Orders", "Notes"] and xlsx[0]["rows"][1] == ["A1", "3"]
    r = table("old.xls")
    assert r.status_code == 422 and r.json()["detail"]["code"] == "preview_unsupported"
    a = arts["orders.csv"]
    src = client.get(f"/api/chat/artifacts/{a['artifact_id']}/versions/{a['current_version_id']}/content",
                     params={"as": "text"}).json()
    assert src["text"].startswith("SKU,Qty")


def test_documents_saved_before_tables_show_as_tables():
    from hubzoid.chat.file_service import artifact_kind, preview_kind

    assert preview_kind("text", "orders.CSV") == "table" and preview_kind("download", "book.xlsx") == "table"
    assert preview_kind("text", "notes.txt") == "text" and preview_kind("html", "x.csv.html") == "html"
    assert artifact_kind("data.tsv", "text/tab-separated-values") == "text"     # stored kinds are unchanged
    assert artifact_kind("report.pdf", "application/pdf") == "pdf"


def test_artifact_frame_fits_wide_pages_and_reports_blocked_hosts(client):
    from hubzoid.chat.file_routes import PROBE

    page = client.get("/api/chat/artifact-frame").text
    assert json.dumps(PROBE) in page and "hz-frame-blocked" in page and "hz-frame-fit" in page
    assert "MIN = 0.6" in page and "viewBox" in page
    # The probe reports only a host name, never a path or query.
    assert "new URL(u).hostname" in PROBE and "blockedURI" in PROBE and "pathname" not in PROBE


def _directive(policy: str, name: str) -> str:
    return next(d.strip() for d in policy.split(";") if d.strip().split(" ")[0] == name)


def test_artifact_frame_is_locked_down(client, monkeypatch):
    monkeypatch.delenv("HUBZOID_ARTIFACT_ALLOW_ORIGINS", raising=False)
    r = client.get("/api/chat/artifact-frame")
    frame = r.headers["content-security-policy"]
    from hubzoid.chat.file_routes import child_csp

    child = child_csp()
    assert json.dumps(child) in r.text  # the child's policy is a JSON string inside the script
    assert 'sandbox="allow-scripts"' in r.text
    assert _directive(frame, "frame-src") == "frame-src blob:" and _directive(child, "frame-src") == "frame-src 'none'"
    # Framed only by the app, through X-Frame-Options: a frame-ancestors in the
    # policy would be inherited by the blob: child, and Safari then refuses it
    # (the sandboxed wrapper's origin is opaque, never 'self').
    assert "frame-ancestors" not in frame and "frame-ancestors" not in child
    assert r.headers["x-frame-options"] == "SAMEORIGIN"
    # The blob: child inherits the frame's policy and both apply: each one
    # lets a chart library load from a CDN, and neither allows a request.
    for policy in (frame, child):
        assert "default-src 'none'" in policy
        assert "https://cdn.jsdelivr.net" in _directive(policy, "script-src")
        assert _directive(policy, "connect-src") == "connect-src 'none'"
        assert _directive(policy, "form-action") == "form-action 'none'"
        assert _directive(policy, "font-src") == "font-src data:"
        assert "unsafe-eval" not in policy


def test_artifact_origins_setting(monkeypatch):
    from hubzoid.artifacts import csp

    monkeypatch.setenv("HUBZOID_ARTIFACT_ALLOW_ORIGINS", "none")
    assert "https://" not in csp.policy()
    monkeypatch.setenv("HUBZOID_ARTIFACT_ALLOW_ORIGINS", "https://charts.example.com, http://plain.example, x")
    policy = csp.policy()
    assert "https://charts.example.com" in _directive(policy, "img-src")
    assert "cdn.jsdelivr.net" not in policy and "plain.example" not in policy


def test_storage_is_local_and_s3_files_fail_one_by_one(client, tmp_path):
    import uuid

    from pydantic import ValidationError

    from hubzoid.chat import storage as st
    from hubzoid.chat.file_service import FilesSettings, files, storage_configs

    # Older settings documents still validate; nothing writes to S3 any more.
    with pytest.raises(ValidationError):
        FilesSettings.model_validate({"storage": {"adapter": "local", "bucket": "b"}})
    FilesSettings.model_validate({"storage": {"adapter": "s3", "bucket": "b", "credential_ref": "env:HZ_S3"}})
    with pytest.raises(st.StorageError):
        st.for_settings(tmp_path, {"adapter": "s3", "bucket": "b"})
    local = st.LocalStorage(tmp_path)
    local.put("x/y", b"z")
    assert local.read("x/y") == b"z"
    with pytest.raises(st.StorageError):
        local.put("../escape", b"no")
    # A file an older release stored in S3: that file answers 503, the hub keeps working.
    svc = client.app.state.chat.files
    d = upload(client, b"a,b\n")
    with svc.engine.begin() as conn:
        conn.execute(storage_configs.insert().values(id="sc_olds3", adapter="s3", created_at=0,
                                                     config_json=json.dumps({"adapter": "s3", "bucket": "b"})))
        fid = str(uuid.uuid4())
        row = dict(conn.execute(files.select().where(files.c.file_id == d["file_id"])).first()._mapping)
        conn.execute(files.insert().values({**row, "file_id": fid, "storage_config_id": "sc_olds3"}))
    r = client.get(f"/api/chat/files/{fid}/content")
    assert r.status_code == 503 and r.json()["detail"]["code"] == "storage_unavailable"
    assert client.get(f"/api/chat/files/{d['file_id']}/content").content == b"a,b\n"
    assert svc.unreadable_files() == 1
    assert any(c["check"] == "s3_files" and not c["ok"] for c in svc.doctor(write_probe=False)["checks"])


def test_restart_recovers_files_left_validating_and_syncs_left_running(client):
    from hubzoid.chat.file_service import files
    from hubzoid.chat.retrieval import jobs

    svc = client.app.state.chat.files
    d = upload(client, b"sku,qty\nA1,4\n")
    with svc.engine.begin() as conn:  # as if the process stopped mid-check
        conn.execute(files.update().where(files.c.file_id == d["file_id"]).values(state="validating", created_at=0))
        conn.execute(jobs.insert().values(id="j-stuck", hub_id=client.app.state.chat.retrieval.hub,
                                          collection_id="c", operation="sync", principal_id="p", state="indexing",
                                          counters_json="{}", created_at=0, updated_at=0))
    assert svc.recover() == 1
    assert client.get(f"/api/chat/files/{d['file_id']}", headers=ORIGIN).json()["state"] == "ready"
    assert client.app.state.chat.retrieval.recover() == 1
    with svc.engine.connect() as conn:
        assert conn.execute(jobs.select().where(jobs.c.id == "j-stuck")).first().error_code == "interrupted"


def test_someone_elses_reuse_never_locks_the_owner_out(client, monkeypatch):
    cid, _ = new_conv(client)
    d = upload(client, b"secret,1\n", conversation=cid)
    conv = client.app.state.chat.store.get_conversation(cid)
    sharing = client.app.state.chat.sharing
    sharing.set_collaborators(conv, conv["owner_id"], [{"email": "ana@example.org", "role": "viewer"}], 0)
    as_people(monkeypatch)
    ana = who("ana")
    mine, _ = new_conv(client, ana)
    assert client.post(f"/api/conversations/{mine}/files/reuse", headers=h(ana),
                       json={"file_id": d["file_id"]}).status_code == 201
    sharing.set_collaborators(conv, conv["owner_id"], [], 1)  # Ana removed from the chat
    assert client.get(f"/api/chat/files/{d['file_id']}", headers=ana).status_code == 200  # via her reuse
    monkeypatch.undo()
    refs = client.get(f"/api/chat/files/{d['file_id']}/references").json()["items"]
    assert [r.get("elsewhere") for r in refs].count(True) == 1  # the owner sees it, not where
    assert all(r["conversation_id"] in (cid, None) for r in refs)
    own = next(r for r in refs if r["conversation_id"] == cid)
    client.delete(f"/api/chat/files/{d['file_id']}/references/{own['reference_id']}", headers=ORIGIN)
    gone = client.request("DELETE", f"/api/chat/files/{d['file_id']}", headers=ORIGIN, json={})
    assert gone.status_code == 202, gone.text
    as_people(monkeypatch)
    assert client.get(f"/api/chat/files/{d['file_id']}", headers=ana).status_code == 404


def test_a_viewer_attaches_nothing_and_other_image_types_are_files(client, monkeypatch):
    cid, _ = new_conv(client)
    conv = client.app.state.chat.store.get_conversation(cid)
    client.app.state.chat.sharing.set_collaborators(conv, conv["owner_id"],
                                                    [{"email": "ana@example.org", "role": "viewer"}], 0)
    as_people(monkeypatch)
    ana = who("ana")
    tiff = client.post("/api/chat/files", headers=h(ana), files={"file": ("scan.tiff", b"II*\x00rest", "image/tiff")})
    assert tiff.status_code == 201   # not a picture the models take: kept as a file, not refused
    r = client.post(f"/api/conversations/{cid}/operations", headers={**h(ana), "Idempotency-Key": "k-viewer"}, json={
        "kind": "send", "content": [{"type": "file", "file_id": tiff.json()["file_id"]}]})
    assert r.status_code in (403, 404)
    monkeypatch.undo()
    assert client.get("/api/chat/files", params={"conversation_id": cid}).json()["items"] == []


def test_a_refused_quota_leaves_no_bytes(client, hub, monkeypatch):
    from hubzoid import attachments
    from hubzoid.chat.file_service import Err

    svc = client.app.state.chat.files
    store_root = svc._store()[1].root
    before = sorted(p for p in store_root.rglob("*") if p.is_file())
    real = svc.settings

    def tight():
        s = real()
        return {**s, "limits": {**s["limits"], "quota_bytes_per_person": 3}}

    monkeypatch.setattr(svc, "settings", tight)
    with pytest.raises(Err):
        attachments.save(hub, b"too much", "a.txt", "text/plain", "someone")
    assert sorted(p for p in store_root.rglob("*") if p.is_file()) == before


def test_a_fork_keeps_its_attachments(client):
    from tests.test_chat_operations import op, wait_run

    cid, b = new_conv(client)
    d = upload(client, b"a,b\n")
    sent = op(client, cid, {"kind": "send", "branch_id": b["id"], "expected_branch_revision": b["revision"],
                            "content": [{"type": "text", "text": "see"}, {"type": "file", "file_id": d["file_id"]}]})
    assert sent.status_code == 202, sent.text
    wait_run(client, sent.json()["run_id"])
    r = op(client, cid, {"kind": "fork", "source_head_id": sent.json()["assistant_message_id"], "scope": "path"})
    assert r.status_code == 201, r.text
    new = r.json()["new_conversation_id"]
    got = client.get(f"/api/conversations/{new}/files/{d['file_id']}")
    assert got.status_code == 200 and got.content == b"a,b\n"
    assert client.app.state.chat.files.local_for(new, d["file_id"]) == "orders.csv"


def test_linking_never_overwrites_a_taken_name(tmp_path):
    from hubzoid.chat.files import reserve_name

    src = tmp_path / "stored"
    src.write_bytes(b"new")
    folder = tmp_path / "chat"
    folder.mkdir()
    (folder / "a.csv").write_bytes(b"someone else's")
    name = reserve_name(folder, "a.csv", link_to=src)
    assert name == "a-2.csv" and (folder / "a.csv").read_bytes() == b"someone else's"
    assert (folder / name).read_bytes() == b"new" and (folder / name).stat().st_nlink == 2


def test_files_uploaded_at_once_all_succeed(client):
    """The composer uploads files in parallel; the first ones used to race to
    record the storage configuration and one failed with a 500."""
    from concurrent.futures import ThreadPoolExecutor

    from hubzoid.chat.file_service import storage_configs

    svc = client.app.state.chat.files
    with svc.engine.begin() as conn:
        conn.execute(storage_configs.delete())
    svc._adapters.clear()

    def one(n):
        return client.post("/api/chat/files", headers=h(), files={"file": (f"f{n}.txt", b"x", "text/plain")}).status_code

    with ThreadPoolExecutor(6) as pool:
        assert list(pool.map(one, range(6))) == [201] * 6


def test_capabilities_name_the_upload_limit(hub, monkeypatch):
    """The browser checks attachments against the deployment's limit, not a fixed 25 MiB."""
    monkeypatch.setenv("HUBZOID_MAX_UPLOAD_BYTES", str(5 * 1024 * 1024))
    with TestClient(build_app()) as c:
        caps = c.get("/api/chat/capabilities", headers=who("ana")).json()
    assert caps["uploads"] == {"max_file_bytes": 5 * 1024 * 1024}


def _limits(client, monkeypatch, **limits):
    svc = client.app.state.chat.files
    real = svc.settings

    def tight():
        s = real()
        return {**s, "limits": {**s["limits"], **limits}}

    monkeypatch.setattr(svc, "settings", tight)


def test_the_personal_allowance_refuses_with_403_quota_exceeded(client, monkeypatch):
    """#6: 403, not 413, which the upload UI reads as "file too large"."""
    _limits(client, monkeypatch, quota_bytes_per_person=10)
    upload(client, b"123456")
    r = client.post("/api/chat/files", headers=h(ORIGIN), files={"file": ("b.csv", b"789012", "text/csv")})
    detail = r.json()["detail"]
    assert r.status_code == 403 and detail["code"] == "quota_exceeded", r.text
    assert detail["remaining_bytes"] == 4 and "allowance" in detail["message"]


@pytest.mark.parametrize("off", [0, None])
def test_an_allowance_of_0_or_unset_is_off(client, monkeypatch, off):
    _limits(client, monkeypatch, quota_bytes_per_person=off, quota_bytes_per_conversation=off)
    cid, _b = new_conv(client)
    for i in range(3):
        upload(client, b"x" * 1000, name=f"{i}.csv", conversation=cid)


def test_the_conversation_allowance_counts_each_attached_file_once(client, monkeypatch):
    _limits(client, monkeypatch, quota_bytes_per_conversation=10)
    cid, _b = new_conv(client)
    first = upload(client, b"123456", conversation=cid)
    again = client.post(f"/api/conversations/{cid}/files/reuse", headers=h(ORIGIN), json={"file_id": first["file_id"]})
    assert again.status_code == 201, again.text      # the same file again adds nothing
    second = upload(client, b"789012", name="b.csv")
    r = client.post(f"/api/conversations/{cid}/files/reuse", headers=h(ORIGIN), json={"file_id": second["file_id"]})
    assert r.status_code == 403 and "quota_exceeded" in r.text, r.text
    other, _ = new_conv(client)
    ok = client.post(f"/api/conversations/{other}/files/reuse", headers=h(ORIGIN), json={"file_id": second["file_id"]})
    assert ok.status_code == 201, ok.text


def test_allowances_are_settings_that_refuse_a_negative_number():
    from pydantic import ValidationError

    from hubzoid.chat.file_service import LimitSettings

    assert LimitSettings(quota_bytes_per_person=0, quota_bytes_per_conversation=0).quota_bytes_per_conversation == 0
    with pytest.raises(ValidationError):
        LimitSettings(quota_bytes_per_conversation=-1)


def test_two_uploads_at_once_cannot_both_pass_the_allowance(client, hub, monkeypatch):
    """The check and the write hold one lock per hub and owner."""
    import threading

    from hubzoid import attachments
    from hubzoid.chat.file_service import Err

    _limits(client, monkeypatch, quota_bytes_per_person=10)
    results, start = [], threading.Barrier(4)

    def one(i):
        start.wait()
        try:
            attachments.save(hub, b"123456", f"{i}.txt", "text/plain", "racer")
            results.append("ok")
        except Err as exc:
            results.append(exc.code)

    threads = [threading.Thread(target=one, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == ["ok", "quota_exceeded", "quota_exceeded", "quota_exceeded"]


def test_references_and_artifacts_cost_the_same_for_3_or_30(client, hub):
    """Whether each conversation using a file is readable is one query for all
    of them, and a conversation's artifacts come with their versions at once."""
    from hubzoid import memory
    from hubzoid.auth import local_owner
    from tests.chat_helpers import costs_the_same

    chat = client.app.state.chat
    owner = chat.engine.actor(local_owner(hub))
    f = upload(client, b"a,b\n1,2\n")
    home, _ = new_conv(client)
    folder = memory.chat_artifact_dir(hub, f"web-{home}")

    def add(start, stop):
        for i in range(start, stop):
            cid, _ = new_conv(client)
            assert client.post(f"/api/conversations/{cid}/files/reuse", headers=h(ORIGIN),
                               json={"file_id": f["file_id"]}).status_code == 201
            (folder / f"report-{i}.md").write_text(f"# Report {i}\n")
        chat.files.capture_artifacts(conversation_id=home, branch_id=None, actor_id=owner.id, run_id=None,
                                     message_id=None, since=0)

    add(0, 3)
    refs, arts = f"/api/chat/files/{f['file_id']}/references", f"/api/chat/artifacts?conversation_id={home}"
    costs_the_same(client, [refs, arts], lambda: add(3, 30))
    assert len(client.get(refs).json()["items"]) == 30
    items = client.get(arts).json()["items"]
    assert len(items) == 30 and all(len(a["versions"]) == 1 for a in items)
