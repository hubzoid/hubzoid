"""Agent managers change the name and phone of people only in agents they
manage; a number they record matches senders only in those agents until an
organization administrator confirms it.

The deployment (tests.test_access_service): finance and ops. ROOT is the
organization administrator; DELEGATE manages finance and holds ledger there.
"""
from __future__ import annotations

import pytest

from hubzoid.access.resolver import load_resolver

from tests.test_access_service import DELEGATE, ROOT, dep  # noqa: F401 — shared fixture
from tests.test_portal_accounts import PASSWORD, api  # noqa: F401 — shared fixture

ANA = "ana@x.org"
NUMBER = "919800000001"


def _person(api, email, grants, name="Ana"):
    uid = api.owui.add_user(email, name, role="user")
    api.gs.upsert_identity(email=email, owui_id=uid, display=name)
    for hub, perm in grants:
        api.gs.grant(email, hub, perm, actor="test")
    return uid


def _manager_account(api):
    api.gs.upsert_identity(email=DELEGATE, owui_id=api.owui.add_user(DELEGATE, "Dele"))


def _row(client, email):
    people = client.get("/portal/api/people", params={"q": email}).json()["people"]
    return next(p for p in people if p["subject"] == email)


def _phone(client, email, number):
    return client.post(f"/portal/api/accounts/{email}/phone", json={"phone": number})


def test_manager_sets_phone_and_name_for_someone_only_in_their_agent(api):
    _manager_account(api)
    _person(api, ANA, [("finance", "use_hub"), ("finance", "ledger")])
    dele = api.as_(DELEGATE)
    r = _phone(dele, ANA, "+91 98000 00001")
    assert r.status_code == 200, r.text
    assert r.json()["phone"] == NUMBER and r.json()["phone_set_by"] == DELEGATE
    r = dele.post(f"/portal/api/accounts/{ANA}/name", json={"name": "Ana Rao"})
    assert r.status_code == 200, r.text
    assert api.owui.by_email(ANA)["name"] == "Ana Rao"
    assert api.gs.identity(ANA)["display"] == "Ana Rao"
    row = _row(dele, ANA)
    assert row["can_edit_details"] is True
    assert row["phone"] == NUMBER and row["phone_set_by"] == DELEGATE
    # Kept apart from confirmed numbers: an older process reading only the
    # confirmed column never sees it.
    assert api.gs.identity(ANA)["phone"] is None
    actions = {e["action"] for e in api.gs.read_access_audit(20, subject=ANA)}
    assert "phone_set_by_manager" in actions


def test_a_managers_number_matches_only_in_agents_they_manage(api):
    _manager_account(api)
    _person(api, ANA, [("finance", "use_hub")])
    assert _phone(api.as_(DELEGATE), ANA, NUMBER).status_code == 200
    # Ana is given ops later, by an administrator: the number still isn't hers there.
    api.gs.grant(ANA, "ops", "use_hub", actor="test")
    finance, ops = load_resolver(api.dirs["finance"]), load_resolver(api.dirs["ops"])
    assert finance("whatsapp", NUMBER)["email"] == ANA
    assert ops("whatsapp", NUMBER) is None
    # An administrator confirms it: now it is hers everywhere.
    root = api.as_(ROOT)
    assert _row(root, ANA)["phone_set_by"] == DELEGATE
    r = root.post(f"/portal/api/accounts/{ANA}/phone/confirm")
    assert r.status_code == 200 and r.json()["phone_set_by"] is None, r.text
    assert ops("whatsapp", NUMBER)["email"] == ANA
    assert api.gs.identity(ANA)["phone"] == NUMBER and api.gs.manager_phone(ANA) is None
    again = root.post(f"/portal/api/accounts/{ANA}/phone/confirm")
    assert again.status_code == 409 and again.json()["code"] == "nothing_to_confirm"


def test_a_managers_number_stops_matching_when_they_stop_managing(api):
    _manager_account(api)
    _person(api, ANA, [("finance", "use_hub")])
    assert _phone(api.as_(DELEGATE), ANA, NUMBER).status_code == 200
    finance = load_resolver(api.dirs["finance"])
    assert finance("whatsapp", NUMBER)["email"] == ANA
    api.gs.revoke(DELEGATE, "finance", "manage_access", actor="test")
    assert finance("whatsapp", NUMBER) is None
    api.gs.grant(DELEGATE, "finance", "manage_access", actor="test")
    api.gs.suspend(DELEGATE, actor="test")
    assert finance("whatsapp", NUMBER) is None


@pytest.mark.parametrize("grants", [
    [("finance", "use_hub"), ("ops", "use_hub")],   # also uses an agent they don't manage
    [("finance", "payroll")],                       # holds more than the manager could give
    [("ops", "use_hub")],                           # nothing in the manager's agents
])
def test_manager_cannot_change_someone_who_is_not_only_theirs(api, grants):
    _manager_account(api)
    _person(api, ANA, grants)
    dele = api.as_(DELEGATE)
    for r in (_phone(dele, ANA, NUMBER),
              dele.post(f"/portal/api/accounts/{ANA}/name", json={"name": "X"})):
        assert r.status_code == 403 and r.json()["code"] == "cannot_edit_details", r.text
    assert api.gs.phone_match(NUMBER) is None and api.owui.by_email(ANA)["name"] == "Ana"
    if any(h == "finance" for h, _p in grants):
        row = _row(dele, ANA)
        assert row["can_edit_details"] is False and "phone" not in row


def test_manager_cannot_change_administrators_themselves_or_blocked_people(api):
    _manager_account(api)
    dele = api.as_(DELEGATE)
    for target in (ROOT, DELEGATE):
        assert _phone(dele, target, NUMBER).status_code == 403
    _person(api, ANA, [("finance", "use_hub")])
    api.gs.suspend(ANA, actor="test")
    assert _phone(dele, ANA, NUMBER).status_code == 403


def test_numbers_stay_unique_across_confirmed_and_managers_numbers(api):
    _manager_account(api)
    _person(api, ANA, [("finance", "use_hub")])
    _person(api, "ben@x.org", [("finance", "use_hub")], name="Ben")
    dele = api.as_(DELEGATE)
    assert _phone(dele, ANA, NUMBER).status_code == 200
    for client in (dele, api.as_(ROOT)):
        taken = _phone(client, "ben@x.org", NUMBER)
        assert taken.status_code == 409 and taken.json()["code"] == "phone_taken"
    # An administrator replacing a manager's number confirms the new one.
    root = api.as_(ROOT)
    assert _phone(root, ANA, "919800000002").json()["phone_set_by"] is None
    assert api.gs.manager_phone(ANA) is None and api.gs.identity(ANA)["phone"] == "919800000002"
    assert _phone(root, ANA, "").json()["phone"] is None
    assert api.gs.phone_match("919800000002") is None


def test_manager_adds_someone_with_a_phone(api):
    _manager_account(api)
    r = api.as_(DELEGATE).post("/portal/api/accounts", json=dict(
        email="cara@x.org", name="Cara", password=PASSWORD, phone="+91 98000 00007",
        grants=[dict(hub="finance", permission="use_hub")]))
    assert r.status_code == 200, r.text
    assert r.json()["phone"] == "919800000007" and r.json()["phone_set_by"] == DELEGATE
    assert api.gs.manager_phone("cara@x.org")["phone"] == "919800000007"
    assert load_resolver(api.dirs["finance"])("whatsapp", "919800000007")["email"] == "cara@x.org"
    assert load_resolver(api.dirs["ops"])("whatsapp", "919800000007") is None


def test_a_directory_managed_name_is_changed_in_the_directory(api, monkeypatch):
    _manager_account(api)
    _person(api, ANA, [("finance", "use_hub")])
    real_get = api.owui.get
    monkeypatch.setattr(api.owui, "get", lambda uid: dict(real_get(uid), managed=True))
    r = api.as_(ROOT).post(f"/portal/api/accounts/{ANA}/name", json={"name": "X"})
    assert r.status_code == 409 and r.json()["code"] == "directory_managed"


def test_people_shows_a_phone_only_to_whoever_manages_it(api):
    _manager_account(api)
    _person(api, ANA, [("finance", "use_hub")])
    _person(api, "ben@x.org", [("finance", "use_hub"), ("ops", "use_hub")], name="Ben")
    api.gs.set_phone("ben@x.org", "919800000003", actor="test")
    dele = api.as_(DELEGATE)
    assert "phone" not in _row(dele, "ben@x.org")
    root = _row(api.as_(ROOT), "ben@x.org")
    assert root["phone"] == "919800000003" and root["can_edit_details"] is True


def test_deleting_an_account_frees_a_managers_number_too(api):
    """A number an agent manager recorded goes when the account is deleted,
    like a confirmed one, and can then be given to someone else."""
    _manager_account(api)
    _person(api, ANA, [("finance", "use_hub")])
    assert _phone(api.as_(DELEGATE), ANA, NUMBER).status_code == 200
    root = api.as_(ROOT)
    r = root.request("DELETE", f"/portal/api/accounts/{ANA}", json={"confirm_email": ANA})
    assert r.status_code == 200, r.text
    assert api.gs.manager_phone(ANA) is None and api.gs.phone_match(NUMBER) is None
    assert _phone(root, "bo@x.org", NUMBER).status_code == 200
    assert api.gs.subject_for_phone(NUMBER) == "bo@x.org"


def test_a_managers_number_left_on_a_deleted_account_is_free(api):
    """Should a deleted account still hold a manager's number, giving the
    number to someone takes it from them, for a new account too."""
    _manager_account(api)
    _person(api, ANA, [("finance", "use_hub")])
    root = api.as_(ROOT)
    r = root.request("DELETE", f"/portal/api/accounts/{ANA}", json={"confirm_email": ANA})
    assert r.status_code == 200, r.text
    with api.gs.engine.begin() as conn:
        from sqlalchemy import text

        conn.execute(text("INSERT INTO hz_manager_phones (subject, phone, set_by, created) "
                          "VALUES (:s, :p, 'x', 0)"), {"s": ANA, "p": NUMBER})
    r = api.as_(DELEGATE).post("/portal/api/accounts", json=dict(
        email="cara@x.org", name="Cara", password=PASSWORD, phone=NUMBER,
        grants=[dict(hub="finance", permission="use_hub")]))
    assert r.status_code == 200, r.text
    assert api.gs.manager_phone(ANA) is None
    assert api.gs.manager_phone("cara@x.org")["phone"] == NUMBER


def test_a_manager_is_not_told_who_holds_a_taken_number(api):
    """An administrator learns who has a number; an agent manager gets the
    plain refusal, since the holder may be outside their agents."""
    _manager_account(api)
    _person(api, "ben@x.org", [("finance", "use_hub")], name="Ben")
    _person(api, "olu@x.org", [("ops", "use_hub")], name="Olu Secret")
    root = api.as_(ROOT)
    assert _phone(root, "olu@x.org", NUMBER).status_code == 200
    taken = _phone(api.as_(DELEGATE), "ben@x.org", NUMBER)
    assert taken.status_code == 409, taken.text
    assert "olu" not in taken.text.lower() and "secret" not in taken.text.lower()
    assert "holder" not in taken.json()
    assert taken.json()["detail"] == "This number already belongs to someone else."
    r = api.as_(DELEGATE).post("/portal/api/accounts", json=dict(
        email="cara@x.org", name="Cara", password=PASSWORD, phone=NUMBER,
        grants=[dict(hub="finance", permission="use_hub")]))
    assert r.status_code == 409 and "olu" not in r.text.lower(), r.text
    admin_taken = _phone(api.as_(ROOT), "ben@x.org", NUMBER)
    assert admin_taken.status_code == 409 and "olu@x.org" in admin_taken.text


def test_only_a_holder_whose_account_is_gone_gives_a_number_up(api, monkeypatch):
    """If a live person gets the number between the check and the write, the
    write refuses instead of taking it from them."""
    from hubzoid.access.service import AccessService, Actor

    _person(api, "olu@x.org", [("ops", "use_hub")], name="Olu")
    api.gs.set_phone("olu@x.org", NUMBER, actor=ROOT)
    # As if the check ran before Olu got the number.
    monkeypatch.setattr(AccessService, "check_phone",
                        lambda self, subject, phone, **_k: NUMBER)
    from hubzoid.access.service import Denied

    with pytest.raises(Denied) as err:
        api.svc.set_phone(Actor(subject=ROOT, surface="console", via="session"), ANA, NUMBER)
    assert err.value.code == "phone_taken"
    assert api.gs.identity("olu@x.org")["phone"] == NUMBER


def test_someone_known_only_by_email_keeps_their_number(api):
    """A number given to someone who has access by email but no account yet
    waits for them."""
    api.gs.upsert_identity(email="new@x.org")
    api.gs.grant("new@x.org", "finance", "use_hub", actor="test")
    api.gs.set_phone("new@x.org", NUMBER, actor=ROOT)
    taken = _phone(api.as_(ROOT), ANA, NUMBER)
    assert taken.status_code == 409 and "new@x.org" in taken.text
    assert api.gs.identity("new@x.org")["phone"] == NUMBER


def test_confirm_is_for_the_number_the_administrator_saw(api):
    _manager_account(api)
    _person(api, ANA, [("finance", "use_hub")])
    assert _phone(api.as_(DELEGATE), ANA, NUMBER).status_code == 200
    assert _phone(api.as_(DELEGATE), ANA, "919800000002").status_code == 200
    root = api.as_(ROOT)
    stale = root.post(f"/portal/api/accounts/{ANA}/phone/confirm", json={"phone": NUMBER})
    assert stale.status_code == 409 and stale.json()["code"] == "phone_changed", stale.text
    assert api.gs.identity(ANA)["phone"] is None
    ok = root.post(f"/portal/api/accounts/{ANA}/phone/confirm", json={"phone": "919800000002"})
    assert ok.status_code == 200 and api.gs.identity(ANA)["phone"] == "919800000002"


def test_a_confirmed_number_wins_over_a_managers_an_older_process_left(api):
    """An older process during an upgrade sets only the confirmed number. The
    manager's number it didn't know about then holds nothing."""
    _manager_account(api)
    _person(api, ANA, [("finance", "use_hub")])
    assert _phone(api.as_(DELEGATE), ANA, NUMBER).status_code == 200
    with api.gs.engine.begin() as conn:
        from sqlalchemy import text

        conn.execute(text("UPDATE hz_identities SET phone='919800000002' WHERE subject=:s"),
                     {"s": ANA})
    assert api.gs.phone_match(NUMBER) is None
    assert api.gs.phone_match("919800000002") == (ANA, None)
    row = _row(api.as_(ROOT), ANA)
    assert row["phone"] == "919800000002" and row["phone_set_by"] is None
    _person(api, "ben@x.org", [("finance", "use_hub")], name="Ben")
    assert _phone(api.as_(DELEGATE), "ben@x.org", NUMBER).status_code == 200


def test_a_replaced_account_drops_a_managers_number(api):
    _manager_account(api)
    _person(api, ANA, [("finance", "use_hub")])
    assert _phone(api.as_(DELEGATE), ANA, NUMBER).status_code == 200
    api.gs.bind_new_account(ANA, owui_id="another-account", display="Ana 2",
                            grants={"finance": [("grant", "use_hub")]}, actor=ROOT,
                            replace=True)
    assert api.gs.manager_phone(ANA) is None and api.gs.phone_match(NUMBER) is None


def test_people_offers_no_edits_for_an_unavailable_account(api):
    _manager_account(api)
    _person(api, ANA, [("finance", "use_hub")])
    api.gs.upsert_identity(email=ANA, owui_id=api.gs.identity(ANA)["owui_id"], pending=True)
    row = _row(api.as_(DELEGATE), ANA)
    assert row["can_edit_details"] is False
    assert _phone(api.as_(DELEGATE), ANA, NUMBER).status_code == 403


def test_another_manager_sees_no_setters_email(api):
    from hubzoid.access.service import Actor

    view = api.svc.phone_view({"phone": NUMBER, "set_by": "acct"}, None, {"acct": DELEGATE}.get,
                              viewer=Actor(subject="other@x.org", surface="console", via="session"))
    assert view == {"phone": NUMBER, "phone_set_by": "another agent manager"}
    view = api.svc.phone_view({"phone": NUMBER, "set_by": "acct"}, None, {"acct": DELEGATE}.get,
                              viewer=Actor(subject=DELEGATE, surface="console", via="session"))
    assert view["phone_set_by"] == DELEGATE
