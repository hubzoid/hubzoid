"""The management API over HTTP: accounts, change requests and `/me`.

Identity comes from the production resolver (its local-development override,
which skips only the session check). The account directory is the in-memory
one from test_access_service.
"""
from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hubzoid.access import accounts as accountlib
from hubzoid.access.service import Actor
from hubzoid.portal import build_router

from tests.test_access_service import (  # noqa: F401 — shared fixture and helpers
    DELEGATE,
    ROOT,
    dep,
)
from tests import _dummy

PASSWORD = _dummy.password("admin")


@pytest.fixture
def api(dep, monkeypatch):
    monkeypatch.setattr(accountlib, "for_deployment", lambda *_a, **_k: dep.directory)
    monkeypatch.setenv("HUBZOID_PORTAL_DEV", "1")
    app = FastAPI()
    app.include_router(build_router(dep.hub_dir))
    client = TestClient(app)

    def as_(subject):
        monkeypatch.setenv("HUBZOID_PORTAL_DEV_USER", subject)
        client.headers.update({"origin": "http://testserver"})
        client.headers.pop("authorization", None)
        return client

    dep.as_, dep.client = as_, client
    return dep


def _create(client, grants, email="ann@x.org"):
    return client.post("/portal/api/accounts", json=dict(
        email=email, name="Ann", password=PASSWORD,
        grants=[dict(hub=h, permission=p) for h, p in grants]))


def test_me_reports_grantable_and_account_rights(api):
    me = api.as_(DELEGATE).get("/portal/api/me").json()
    assert me["grantable"] == {"finance": ["ledger", "use_hub"]}
    assert me["account_admin"] is False and me["can_create_accounts"] is True
    assert me["accounts_configured"] is True and me["via"] == "session"
    root = api.as_(ROOT).get("/portal/api/me").json()
    assert root["account_admin"] is True and "payroll" in root["grantable"]["finance"]
    brief = api.as_(DELEGATE).get("/portal/api/me", params={"brief": 1}).json()
    assert "grantable" not in brief and brief["subject"] == DELEGATE
    assert api.as_("ann@x.org").get("/portal/api/me").status_code == 403


def test_access_view_carries_the_viewers_ceiling(api):
    body = api.as_(DELEGATE).get("/portal/api/access", params={"hub": "finance"}).json()
    assert body["grantable"] == ["ledger", "use_hub"] and body["viewer"] == DELEGATE


def test_delegate_creates_account_within_ceiling(api):
    r = _create(api.as_(DELEGATE), [("finance", "ledger")])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["subject"] == "ann@x.org" and PASSWORD not in r.text
    assert api.gs.can("ann@x.org", "finance", "ledger")
    assert api.owui.by_email("ann@x.org")["role"] == "user"
    audit = api.gs.read_access_audit(10, subject="ann@x.org")
    assert {r["surface"] for r in audit} == {"console"}


def test_delegate_wider_grant_is_refused_server_side(api):
    r = _create(api.as_(DELEGATE), [("finance", "payroll")])
    assert r.status_code == 403 and r.json()["code"] == "outside_ceiling"
    r = _create(api.as_(DELEGATE), [("ops", "use_hub")])
    assert r.status_code == 403
    assert api.owui.by_email("ann@x.org") is None


def test_existing_account_returns_a_code_the_ui_can_act_on(api):
    api.owui.add_user("ann@x.org", "Ann")
    r = _create(api.as_(ROOT), [("finance", "use_hub")])
    assert r.status_code == 409 and r.json()["code"] == "account_exists"


def test_cookie_mutations_need_same_origin(api):
    client = api.as_(ROOT)
    r = client.post("/portal/api/accounts", headers={"origin": "http://evil.example"}, json=dict(
        email="ann@x.org", name="Ann", password=PASSWORD, grants=[]))
    assert r.status_code == 403
    assert api.owui.by_email("ann@x.org") is None


def test_validation_errors_never_echo_the_password(api):
    client = api.as_(ROOT)
    for body in (
        dict(email="ann@x.org", name="Ann", password=[PASSWORD], grants=[]),
        dict(email="ann@x.org", name="", password=PASSWORD, grants=[]),
        dict(email="ann@x.org", name="Ann", password=PASSWORD, grants=[], extra=1),
        [PASSWORD],
    ):
        r = client.post("/portal/api/accounts", json=body)
        assert r.status_code == 422 and PASSWORD not in r.text, r.text
    r = client.post("/portal/api/accounts/ann@x.org/password", json={"password": PASSWORD, "x": 1})
    assert r.status_code == 422 and PASSWORD not in r.text

def test_org_admin_account_actions(api):
    uid = api.owui.add_user("bob@x.org", "Bob", role="pending")
    api.gs.upsert_identity(email="bob@x.org", owui_id=uid, pending=True)
    assert api.as_(DELEGATE).post("/portal/api/accounts/bob@x.org/approve").status_code == 403
    client = api.as_(ROOT)
    assert client.get("/portal/api/accounts/bob@x.org").json()["role"] == "pending"
    assert api.as_(DELEGATE).get("/portal/api/accounts/bob@x.org").status_code == 403
    client = api.as_(ROOT)
    assert client.post("/portal/api/accounts/bob@x.org/approve").status_code == 200
    assert client.get("/portal/api/accounts/bob@x.org").json()["role"] == "user"
    r = client.post("/portal/api/accounts/bob@x.org/password", json={"password": PASSWORD})
    assert r.status_code == 200 and PASSWORD not in r.text
    api.owui.add_user(ROOT, "Root", role="admin")  # another chat-app administrator
    r = client.post("/portal/api/accounts/bob@x.org/role", json={"role": "admin"})
    assert r.status_code == 200 and r.json()["administrator"] == "admin"
    assert api.owui.users[uid]["role"] == "admin" and api.gs.can("bob@x.org", "*", "manage_access")
    assert client.post("/portal/api/accounts/bob@x.org/role", json={"role": "owner"}).status_code == 422
    r = client.request("DELETE", "/portal/api/accounts/bob@x.org", json={"confirm_email": "b@x.org"})
    assert r.status_code == 422 and uid in api.owui.users
    r = client.request("DELETE", "/portal/api/accounts/bob@x.org", json={"confirm_email": "BOB@x.org"})
    assert r.status_code == 200 and uid not in api.owui.users
    assert not api.gs.can("bob@x.org", "*", "manage_access")


def test_change_request_endpoints(api):
    proposed = api.svc.propose(Actor(DELEGATE, "whatsapp", "bridge"), dict(
        kind="access", hub="finance", subject="ann@x.org", grant=["ledger"]))
    rid = proposed["id"]
    # Only the proposer sees it.
    assert api.as_(ROOT).get(f"/portal/api/change-requests/{rid}").status_code == 404
    view = api.as_(DELEGATE).get(f"/portal/api/change-requests/{rid}").json()
    assert view["status"] == "pending" and view["surface"] == "whatsapp"
    # A cross-site page cannot confirm.
    r = api.as_(DELEGATE).post(f"/portal/api/change-requests/{rid}/confirm",
                               headers={"origin": "http://evil.example"},
                               json={"plan_hash": view["plan_hash"]})
    assert r.status_code == 403
    r = api.as_(DELEGATE).post(f"/portal/api/change-requests/{rid}/confirm",
                               json={"plan_hash": view["plan_hash"]})
    assert r.status_code == 200 and r.json()["status"] == "confirmed"
    assert api.gs.can("ann@x.org", "finance", "ledger")
    r = api.as_(DELEGATE).post(f"/portal/api/change-requests/{rid}/confirm",
                               json={"plan_hash": view["plan_hash"]})
    assert r.status_code == 409


def test_change_request_reject_endpoint(api):
    rid = api.svc.propose(Actor(ROOT, "owui", "bridge"), dict(
        kind="access", hub="ops", subject="ann@x.org", grant=["inventory"]))["id"]
    r = api.as_(ROOT).post(f"/portal/api/change-requests/{rid}/reject")
    assert r.status_code == 200
    assert api.as_(ROOT).get(f"/portal/api/change-requests/{rid}").json()["status"] == "rejected"


def test_account_proposal_confirmed_with_password(api):
    rid = api.svc.propose(Actor(DELEGATE, "mcp", "bridge"), dict(
        kind="account", hub="finance", email="new@x.org", name="New"))["id"]
    client = api.as_(DELEGATE)
    view = client.get(f"/portal/api/change-requests/{rid}").json()
    r = client.post(f"/portal/api/change-requests/{rid}/confirm",
                    json={"plan_hash": view["plan_hash"], "password": PASSWORD})
    assert r.status_code == 200 and PASSWORD not in r.text
    assert api.owui.by_email("new@x.org")


# ---- Add user: existing accounts, Google sign-in only, partial results ----------------

def test_account_search_is_gone(api):
    """Add user only creates new users; the existing-account picker and its
    search endpoint were removed. Existing users are edited from People."""
    api.gs.upsert_identity(email="ann@x.org", owui_id=api.owui.add_user("ann@x.org", "Ann"))
    r = api.as_(ROOT).get("/portal/api/accounts", params={"q": "ann"})
    assert r.status_code == 405


def test_grant_to_existing_account_endpoint(api):
    api.gs.upsert_identity(email="ann@x.org", owui_id=api.owui.add_user("ann@x.org", "Ann"))
    client = api.as_(DELEGATE)
    r = client.post("/portal/api/accounts/grant",
                    json=dict(email="ann@x.org", grants=[dict(hub="finance", permission="ledger")]))
    assert r.status_code == 200 and r.json()["grants"] == {"finance": ["ledger"]}
    r = client.post("/portal/api/accounts/grant",
                    json=dict(email="ann@x.org", grants=[dict(hub="finance", permission="payroll")]))
    assert r.status_code == 403 and r.json()["code"] == "outside_ceiling"
    r = client.post("/portal/api/accounts/grant",
                    json=dict(email="nobody@x.org", grants=[dict(hub="finance", permission="use_hub")]))
    assert r.status_code == 404 and r.json()["code"] == "no_account"
    assert not api.gs.can("nobody@x.org", "finance", "use_hub")
    r = client.post("/portal/api/accounts/grant", headers={"origin": "http://evil.example"},
                    json=dict(email="ann@x.org", grants=[dict(hub="finance", permission="use_hub")]))
    assert r.status_code == 403


def test_duplicate_create_names_the_user_and_changes_nothing(api):
    api.owui.add_user("ann@x.org", "Ann")  # in the chat app, not yet recorded here
    before = api.gs.revision()
    r = _create(api.as_(DELEGATE), [("finance", "ledger")])
    body = r.json()
    assert r.status_code == 409 and body["code"] == "account_exists"
    assert body["subject"] == "ann@x.org" and "edit that user" in body["detail"]
    assert api.gs.revision() == before and not api.gs.can("ann@x.org", "finance", "ledger")
    assert api.gs.identity("ann@x.org") is None
    assert not any(op == "update" for op, _, _ in api.owui.requests)


def test_partial_create_reports_the_account_and_retry_does_not_duplicate(api, monkeypatch):
    original = api.gs.bind_new_account

    def grants_fail(*a, **k):
        if k.get("grants"):
            raise RuntimeError("database went away")
        return original(*a, **k)

    monkeypatch.setattr(api.gs, "bind_new_account", grants_fail)
    r = _create(api.as_(ROOT), [("finance", "ledger")])
    monkeypatch.setattr(api.gs, "bind_new_account", original)
    body = r.json()
    assert r.status_code == 502 and body["code"] == "partial" and PASSWORD not in r.text
    assert body["account"] == {"subject": "ann@x.org", "name": "Ann", "sign_in": "password"}
    assert body["access_granted"] is False
    assert _create(api.as_(ROOT), [("finance", "ledger")]).json()["code"] == "account_exists"
    r = api.as_(ROOT).post("/portal/api/accounts/grant", json=dict(
        email="ann@x.org", grants=[dict(hub="finance", permission="ledger")]))
    assert r.status_code == 200 and api.gs.can("ann@x.org", "finance", "ledger")
    assert sum(u["email"] == "ann@x.org" for u in api.owui.users.values()) == 1

def test_phone_numbers_for_whatsapp_and_telegram(api):
    """Organization administrators record the number a person's WhatsApp and
    Telegram messages come from; one number belongs to one person."""
    uid = api.owui.add_user("bob@x.org", "Bob", role="user")
    api.gs.upsert_identity(email="bob@x.org", owui_id=uid)
    root = api.as_(ROOT)
    r = root.post("/portal/api/accounts/bob@x.org/phone", json={"phone": "+91 98000 00001"})
    assert r.status_code == 200 and r.json()["phone"] == "919800000001"
    assert root.get("/portal/api/accounts/bob@x.org").json()["phone"] == "919800000001"
    assert api.as_(DELEGATE).post("/portal/api/accounts/bob@x.org/phone",
                                  json={"phone": "919800000009"}).status_code == 403
    root = api.as_(ROOT)
    taken = root.post(f"/portal/api/accounts/{ROOT}/phone", json={"phone": "919800000001"})
    assert taken.status_code == 409 and taken.json()["code"] == "phone_taken"
    assert root.post("/portal/api/accounts/bob@x.org/phone",
                     json={"phone": "12"}).status_code == 422
    assert root.post("/portal/api/accounts/bob@x.org/phone", json={"phone": ""}).json()["phone"] is None


def _with_phone(api, email, phone, role="user"):
    uid = api.owui.add_user(email, email.split("@")[0].title(), role=role)
    api.gs.upsert_identity(email=email, owui_id=uid, pending=role == "pending")
    api.gs.set_phone(email, phone, actor=ROOT)
    return uid


def _delete(client, email):
    return client.request("DELETE", f"/portal/api/accounts/{email}",
                          json={"confirm_email": email})


def test_deleting_an_account_frees_its_phone_number(api):
    """A deleted person's number can be given to someone else, such as the
    same person's remaining account."""
    _with_phone(api, "bob@x.org", "919800000001")
    root = api.as_(ROOT)
    assert _delete(root, "bob@x.org").status_code == 200
    assert api.gs.identity("bob@x.org")["phone"] is None
    assert api.gs.subject_for_phone("919800000001") is None
    r = root.post("/portal/api/accounts/bob2@x.org/phone", json={"phone": "+91 98000 00001"})
    assert r.status_code == 200 and r.json()["phone"] == "919800000001", r.text
    actions = [(e["action"], e["subject"]) for e in api.gs.read_access_audit(20)]
    assert ("phone_clear", "bob@x.org") in actions


def test_a_number_kept_by_an_earlier_deletion_is_free(api):
    """Accounts deleted before deletion freed numbers still hold them: giving
    the number to someone takes it from the deleted account, for a new
    account too."""
    _with_phone(api, "bob@x.org", "919800000001")
    _with_phone(api, "eve@x.org", "919800000002")
    root = api.as_(ROOT)
    assert _delete(root, "bob@x.org").status_code == 200
    assert _delete(root, "eve@x.org").status_code == 200
    with api.gs.engine.begin() as conn:  # as an older release left them
        from sqlalchemy import text

        conn.execute(text("UPDATE hz_identities SET phone='919800000001' WHERE subject='bob@x.org'"))
        conn.execute(text("UPDATE hz_identities SET phone='919800000002' WHERE subject='eve@x.org'"))
    r = root.post(f"/portal/api/accounts/{ROOT}/phone", json={"phone": "919800000001"})
    assert r.status_code == 200, r.text
    assert api.gs.identity("bob@x.org")["phone"] is None
    assert api.gs.subject_for_phone("919800000001") == ROOT
    r = root.post("/portal/api/accounts", json=dict(
        email="cara@x.org", name="Cara", password=PASSWORD, phone="919800000002",
        grants=[dict(hub="finance", permission="use_hub")]))
    assert r.status_code == 200 and r.json()["phone"] == "919800000002", r.text
    assert api.gs.identity("eve@x.org")["phone"] is None


def test_clearing_a_deleted_accounts_number_directly(api):
    """An organization administrator can also clear the number on the deleted
    account itself (an empty number)."""
    _with_phone(api, "bob@x.org", "919800000001")
    root = api.as_(ROOT)
    assert _delete(root, "bob@x.org").status_code == 200
    with api.gs.engine.begin() as conn:
        from sqlalchemy import text

        conn.execute(text("UPDATE hz_identities SET phone='919800000001' WHERE subject='bob@x.org'"))
    r = root.post("/portal/api/accounts/bob@x.org/phone", json={"phone": ""})
    assert r.status_code == 200 and r.json()["phone"] is None, r.text
    assert api.gs.subject_for_phone("919800000001") is None


def test_a_number_held_by_an_account_gone_from_the_directory_is_free(api):
    """An account removed outside People (its record never marked deleted)
    gives its number up too, as does a record that was never anyone's account."""
    uid = _with_phone(api, "bob@x.org", "919800000001")
    del api.owui.users[uid]  # deleted in the account directory itself
    api.gs.upsert_identity(phone="919800000002")  # a record keyed by its number
    root = api.as_(ROOT)
    for digits in ("919800000001", "919800000002"):
        r = root.post(f"/portal/api/accounts/{ROOT}/phone", json={"phone": digits})
        assert r.status_code == 200 and r.json()["phone"] == digits, r.text
        assert api.gs.subject_for_phone(digits) == ROOT
    assert api.gs.identity("bob@x.org")["phone"] is None


def test_a_taken_number_names_who_has_it(api):
    """Organization administrators see whose number it is, so they can remove
    it there."""
    _with_phone(api, "bob@x.org", "919800000001")
    api.gs.upsert_identity(email="bob@x.org", display="Bob Lee")
    r = api.as_(ROOT).post(f"/portal/api/accounts/{ROOT}/phone", json={"phone": "919800000001"})
    assert r.status_code == 409 and r.json()["code"] == "phone_taken"
    assert "Bob Lee (bob@x.org)" in r.json()["detail"], r.text


@pytest.mark.parametrize("state", ["blocked", "pending"])
def test_a_blocked_or_pending_accounts_number_stays_theirs(api, state):
    """Only a deleted account gives its number up: blocking someone or a
    sign-up awaiting approval keeps it."""
    _with_phone(api, "bob@x.org", "919800000001", role="pending" if state == "pending" else "user")
    if state == "blocked":
        api.gs.suspend("bob@x.org", actor=ROOT)
    r = api.as_(ROOT).post(f"/portal/api/accounts/{ROOT}/phone", json={"phone": "919800000001"})
    assert r.status_code == 409 and r.json()["code"] == "phone_taken"
    assert api.gs.identity("bob@x.org")["phone"] == "919800000001"
    from hubzoid.access.store import PhoneTaken

    with pytest.raises(PhoneTaken):
        api.gs.set_phone(ROOT, "919800000001", actor=ROOT)


def test_add_user_records_their_phone(api):
    root = api.as_(ROOT)
    r = root.post("/portal/api/accounts", json=dict(
        email="cara@x.org", name="Cara", password=PASSWORD, phone="+91 98000 00007",
        grants=[dict(hub="finance", permission="use_hub")]))
    assert r.status_code == 200 and r.json()["phone"] == "919800000007", r.text
    assert api.gs.subject_for_phone("919800000007") == "cara@x.org"
    # A taken number refuses before any account is created.
    r = api.as_(ROOT).post("/portal/api/accounts", json=dict(
        email="dan@x.org", name="Dan", password=PASSWORD, phone="919800000007",
        grants=[dict(hub="finance", permission="use_hub")]))
    assert r.status_code == 409 and not api.gs.identity("dan@x.org")


def _pending_signup(api, email="ann@x.org"):
    uid = api.owui.add_user(email, "Ann", role="pending")
    api.gs.upsert_identity(email=email, owui_id=uid, pending=True)
    return uid


@pytest.mark.parametrize("who, says", [(ROOT, "Approve the account"), (DELEGATE, "organization administrator")])
def test_add_user_for_a_pending_signup_says_awaiting_approval(api, who, says):
    """#208: a sign-up awaiting approval gets its own code and says who
    approves it, instead of the generic "already has an account"."""
    _pending_signup(api)
    r = _create(api.as_(who), [("finance", "ledger")])
    body = r.json()
    assert r.status_code == 409 and body["code"] == "pending", body
    assert "awaiting approval" in body["detail"] and says in body["detail"]


@pytest.mark.parametrize("who, says", [(ROOT, "Approve the account"), (DELEGATE, "organization administrator")])
def test_giving_access_to_a_pending_signup_says_awaiting_approval(api, who, says):
    _pending_signup(api)
    rev = api.gs.revision()
    r = api.as_(who).post("/portal/api/access/apply", json=dict(
        subject="ann@x.org", hub="finance", expected_revision=rev,
        operations=[dict(action="grant", permission="ledger")]))
    body = r.json()
    assert r.status_code == 409 and body["code"] == "pending", body
    assert says in body["detail"] and not api.gs.can("ann@x.org", "finance", "ledger")


def test_approve_then_give_access_works(api):
    """"Approve and give access": the two calls the drawer makes."""
    _pending_signup(api)
    client = api.as_(ROOT)
    assert client.post("/portal/api/accounts/ann@x.org/approve", json={}).status_code == 200
    r = client.post("/portal/api/access/apply", json=dict(
        subject="ann@x.org", hub="finance", expected_revision=api.gs.revision(),
        operations=[dict(action="grant", permission="ledger")]))
    assert r.status_code == 200, r.text
    assert api.gs.can("ann@x.org", "finance", "ledger")


def test_a_missing_account_keeps_the_unavailable_code(api):
    uid = api.owui.add_user("gone@x.org", "Gone")
    api.gs.upsert_identity(email="gone@x.org", owui_id=uid)
    api.gs.mark_account_removed("gone@x.org", actor=ROOT)
    r = api.as_(ROOT).post("/portal/api/access/apply", json=dict(
        subject="gone@x.org", hub="finance", expected_revision=api.gs.revision(),
        operations=[dict(action="grant", permission="ledger")]))
    assert r.status_code == 409 and r.json()["code"] == "unavailable", r.text
