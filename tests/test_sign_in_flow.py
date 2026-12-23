"""Adding people who already have an account, renewing an unused invitation, and
what someone who manages one agent sees of the people in it."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hubzoid import portal
from hubzoid.access import store_for
from hubzoid.access.service import AccessService, Actor, Denied
from hubzoid.auth import links, users
from tests import _dummy
from tests.test_auth_accounts import ORIGIN, OWNER, owner  # noqa: F401 - fixture
from tests.test_auth_accounts import hub as sqlite_hub  # noqa: F401 - fixture

MANAGER, OTHER = "mgr@example.com", "other@example.com"


def who(email: str) -> Actor:
    return Actor(email, "console", "session")


def token(out: dict) -> str:
    return out["link"].split("token=", 1)[1]


@pytest.fixture
def hub(sqlite_hub, request, monkeypatch):  # noqa: F811
    """A hub on SQLite, or on PostgreSQL where a test asks for it."""
    if getattr(request, "param", None) == "postgres":
        monkeypatch.setenv("HUBZOID_OPERATIONAL_DB", request.getfixturevalue("fresh_postgres_url"))
    return sqlite_hub


@pytest.fixture
def svc(hub, owner):  # noqa: F811
    gs, st = store_for(hub), users.store(hub)
    for email in (MANAGER, OTHER):
        user = st.create(email=email, name=email.split("@")[0], password=_dummy.password(email))
        gs.upsert_identity(email=email, owui_id=user["id"], display=user["name"], pending=False)
        for perm in ("use_hub", "manage_access"):
            gs.grant(email, "sales", perm, actor="test")
    return AccessService(hub)


def invite(svc, by: str = MANAGER, email: str = "priya@example.com") -> dict:
    return svc.create_account(who(by), email=email, name="Priya", grants=[("sales", "use_hub")])


def client(hub, email: str) -> TestClient:  # noqa: F811
    app = FastAPI()
    admin = OWNER == email
    app.include_router(portal.build_router(hub, admin_resolver=lambda _r: portal.PortalAdmin(
        subject=email, is_org_admin=admin, manageable=frozenset({"sales"}))))
    return TestClient(app)


def test_adding_someone_removed_from_the_agent_gives_the_access_back(hub, svc):  # noqa: F811
    """The reported case: removed, then added again by the same manager."""
    invite(svc)
    links_before = users.find_by_email(hub, "priya@example.com")
    svc.apply_access_change(who(MANAGER), "priya@example.com", "sales", [("revoke", "use_hub")])
    c = client(hub, MANAGER)
    body = {"email": "priya@example.com", "name": "P", "grants": [{"hub": "sales", "permission": "use_hub"}]}
    # API callers still get the same refusal; the web app then gives the access.
    refused = c.post("/portal/api/accounts", json=body, headers=ORIGIN)
    assert refused.status_code == 409 and refused.json()["code"] == "account_exists"
    given = c.post("/portal/api/accounts/grant", json={"email": body["email"], "grants": body["grants"]},
                   headers=ORIGIN)
    assert given.status_code == 200 and given.json()["can_renew_invitation"] is True
    assert store_for(hub).can("priya@example.com", "sales", "use_hub")
    assert users.find_by_email(hub, "priya@example.com") == links_before  # the account is untouched


def test_the_manager_who_invited_can_renew_an_unused_invitation(hub, svc):  # noqa: F811
    first = invite(svc)
    again = svc.renew_invitation(who(MANAGER), "priya@example.com")
    assert links.inspect(hub, token(again))["valid"] and not links.inspect(hub, token(first))["valid"]
    # An organization administrator can too.
    assert links.inspect(hub, token(svc.renew_invitation(who(OWNER), "priya@example.com")))["valid"]


@pytest.mark.parametrize("used", ["password", "sign_in", "google", "typed_password", "admin", "directory"])
def test_an_account_in_use_never_gets_a_link_this_way(hub, svc, used):  # noqa: F811
    first = invite(svc)
    st = users.store(hub)
    account = users.find_by_email(hub, "priya@example.com")
    if used == "password":
        links.consume(hub, token(first), password=_dummy.password("p"))
    elif used == "sign_in":
        st.touch_login(account["id"])
    elif used == "google":
        st.link_identity(provider="google", issuer="https://accounts.google.com", subject="1",
                         user_id=account["id"], email=account["email"])
    elif used == "typed_password":
        st.set_password(account["id"], _dummy.password("typed"))
    elif used == "admin":
        st.set_role(account["id"], "admin")
    else:
        from hubzoid.auth.schema import engine_for, users as table

        with engine_for(hub).begin() as conn:
            conn.execute(table.update().where(table.c.id == account["id"]).values(managed_by="scim"))
    for actor in (MANAGER, OWNER):
        with pytest.raises(Denied) as exc:
            svc.renew_invitation(who(actor), "priya@example.com")
        assert exc.value.code == "cannot_renew"
    # The check is repeated in the transaction that writes the link.
    with pytest.raises(links.AccountUsed):
        links.create(hub, account["id"], only_unused=True)


def test_a_link_never_reaches_a_manager_who_did_not_invite_them(hub, svc):  # noqa: F811
    """A link signs in as that person: typing an email must not be enough."""
    first = invite(svc)
    with pytest.raises(Denied) as exc:
        svc.renew_invitation(who(OTHER), "priya@example.com")
    with pytest.raises(Denied) as unknown:
        svc.renew_invitation(who(OTHER), "nobody@example.com")
    assert (exc.value.code, exc.value.message) == (unknown.value.code, unknown.value.message)
    out = svc.grant_existing_account(who(OTHER), email="priya@example.com", grants=[("sales", "use_hub")])
    assert out["can_renew_invitation"] is False
    assert links.inspect(hub, token(first))["valid"]  # the link already sent still works


def test_the_inviter_loses_it_once_the_account_holds_more_than_they_can_give(hub, svc):  # noqa: F811
    invite(svc)
    store_for(hub).grant("priya@example.com", "sales", "manage_access", actor="test")
    with pytest.raises(Denied):
        svc.renew_invitation(who(MANAGER), "priya@example.com")
    store_for(hub).revoke("priya@example.com", "sales", "manage_access", actor="test")
    svc.apply_access_change(who(MANAGER), "priya@example.com", "sales", [("revoke", "use_hub")])
    with pytest.raises(Denied):  # and while they hold nothing in the manager's agents
        svc.renew_invitation(who(MANAGER), "priya@example.com")


def _between_check_and_link(monkeypatch, change):
    """Run `change` once, after the checks pass and before the link is written."""
    real, done = links.create, []

    def create(*args, **kwargs):
        if not done:
            done.append(True)
            change()
        return real(*args, **kwargs)

    monkeypatch.setattr(links, "create", create)


@pytest.mark.parametrize("change", ["more_access", "manager_removed", "admin_link"])
def test_a_change_made_while_renewing_is_not_missed(hub, svc, monkeypatch, change):  # noqa: F811
    first, gs, made = invite(svc), store_for(hub), {}
    account = users.find_by_email(hub, "priya@example.com")

    def apply():
        if change == "more_access":
            gs.grant("priya@example.com", "sales", "manage_access", actor="test")
        elif change == "manager_removed":
            gs.revoke(MANAGER, "sales", "manage_access", actor="test")
        else:
            made["token"], _ = links.create(hub, account["id"], created_by=OWNER)

    _between_check_and_link(monkeypatch, apply)
    with pytest.raises(Denied):
        svc.renew_invitation(who(MANAGER), "priya@example.com")
    # Nothing was replaced: the last link made by someone allowed to still works.
    assert links.inspect(hub, made.get("token") or token(first))["valid"]


def test_an_unrelated_change_while_renewing_is_checked_again(hub, svc, monkeypatch):  # noqa: F811
    invite(svc)
    _between_check_and_link(monkeypatch, lambda: store_for(hub).grant(
        "someone@example.com", "sales", "use_hub", actor="test"))
    assert links.inspect(hub, token(svc.renew_invitation(who(MANAGER), "priya@example.com")))["valid"]


def _start(hub, work):  # noqa: F811
    """Run `work` on another connection and return (thread, outcome) once it has
    sent its first write and is waiting for the lock this transaction holds."""
    import threading

    from sqlalchemy import event

    from hubzoid.auth.schema import engine_for

    writing, outcome = threading.Event(), {}

    def run():
        try:
            outcome["result"] = work()
        except Exception as exc:  # noqa: BLE001 - each test asserts the kind
            outcome["error"] = exc

    thread = threading.Thread(target=run, daemon=True)

    def seen(_conn, _cursor, statement, *_rest):
        writes = statement.lstrip()[:6].upper() in ("UPDATE", "INSERT", "DELETE")
        if threading.current_thread() is thread and (writes or "FOR UPDATE" in statement):
            writing.set()

    engines = {engine_for(hub), store_for(hub)._engine}
    for engine in engines:
        event.listen(engine, "before_cursor_execute", seen)
    try:
        thread.start()
        assert writing.wait(20), outcome
        thread.join(0.5)
        assert thread.is_alive(), f"nothing made it wait: {outcome}"
    finally:
        for engine in engines:
            event.remove(engine, "before_cursor_execute", seen)
    return thread, outcome


both_databases = pytest.mark.parametrize(
    "hub", ["sqlite", pytest.param("postgres", marks=pytest.mark.slow)], indirect=True)


@both_databases
def test_the_first_link_cannot_be_used_while_it_is_replaced(hub, svc, monkeypatch):  # noqa: F811
    first, waiting = invite(svc), []
    account = users.find_by_email(hub, "priya@example.com")
    real = links._open_invitation

    def checked(conn, user_id):
        waiting.append(_start(hub, lambda: links.consume(hub, token(first), password=_dummy.password("p"))))
        return real(conn, user_id)

    monkeypatch.setattr(links, "_open_invitation", checked)
    second, _ = links.create(hub, account["id"], only_unused=True)
    monkeypatch.setattr(links, "_open_invitation", real)
    thread, outcome = waiting[0]
    thread.join(30)
    assert isinstance(outcome.get("error"), links.LinkInvalid), outcome
    assert links.invitation(hub, account["id"])["open"]  # no password was set
    assert links.inspect(hub, second)["valid"]


@both_databases
def test_a_link_being_used_is_not_replaced(hub, svc, monkeypatch):  # noqa: F811
    first, waiting, calls = invite(svc), [], []
    account = users.find_by_email(hub, "priya@example.com")
    real = links._usable

    def usable(*args):
        calls.append(1)
        if len(calls) == 2:  # the check inside the transaction that uses the link
            waiting.append(_start(hub, lambda: links.create(hub, account["id"], only_unused=True)))
        return real(*args)

    monkeypatch.setattr(links, "_usable", usable)
    assert links.consume(hub, token(first), password=_dummy.password("p"))["user_id"] == account["id"]
    thread, outcome = waiting[0]
    thread.join(30)
    assert isinstance(outcome.get("error"), links.AccountUsed), outcome


@both_databases
def test_access_cannot_change_between_the_check_and_the_link(hub, svc, monkeypatch):  # noqa: F811
    invite(svc)
    gs, waiting, real = store_for(hub), [], links._latest_by

    def latest(conn, user_id):  # read after the access check, in the same transaction
        if conn.in_transaction() and not waiting and checking:
            waiting.append(_start(hub, lambda: gs.grant(
                "priya@example.com", "sales", "manage_access", actor="test")))
        return real(conn, user_id)

    checking, create = [], links.create

    def creating(*args, **kwargs):
        checking.append(True)
        return create(*args, **kwargs)

    monkeypatch.setattr(links, "create", creating)
    monkeypatch.setattr(links, "_latest_by", latest)
    made = svc.renew_invitation(who(MANAGER), "priya@example.com")
    thread, outcome = waiting[0]
    thread.join(30)
    assert "error" not in outcome
    assert links.inspect(hub, token(made))["valid"]  # decided and written before the change


def test_the_inviter_can_renew_long_after_the_link_expired(hub, svc):  # noqa: F811
    import time

    from hubzoid.auth import sessions
    from hubzoid.auth.schema import engine_for

    invite(svc)
    used = invite(svc, email="used@example.com")
    links.consume(hub, token(used), password=_dummy.password("p"))
    sessions._sweeps.clear()
    sessions._sweep(engine_for(hub), time.time() + 60 * 86400)
    sessions._sweeps.clear()
    with engine_for(hub).connect() as conn:
        assert links._latest_by(conn, users.find_by_email(hub, "used@example.com")["id"]) is None
    assert svc.renew_invitation(who(MANAGER), "priya@example.com")["link"]


def test_a_manager_lists_their_people_and_how_they_sign_in_only(hub, svc):  # noqa: F811
    invite(svc)
    svc.create_account(who(OWNER), email="outside@example.com", name="Outside", grants=[])
    people = client(hub, MANAGER).get("/portal/api/people").json()["people"]
    assert {p["subject"] for p in people} >= {"priya@example.com", MANAGER}
    assert "outside@example.com" not in {p["subject"] for p in people}
    priya = next(p for p in people if p["subject"] == "priya@example.com")
    assert priya["sign_in"] == "invited"   # until she uses her link and sets a password
    assert not {"two_step", "last_sign_in"} & set(priya)
    # Priya's access is all in the manager's agent, so her name and phone are theirs to change.
    assert priya["can_edit_details"] is True and priya["phone"] is None
    # Account actions stay with organization administrators.
    c = client(hub, MANAGER)
    assert c.get("/portal/api/accounts/priya@example.com").status_code == 403
    assert c.post("/portal/api/accounts/priya@example.com/password", json={}, headers=ORIGIN).status_code == 403
    full = client(hub, OWNER).get("/portal/api/people").json()["people"]
    assert "outside@example.com" in {p["subject"] for p in full} and "two_step" in full[0]
