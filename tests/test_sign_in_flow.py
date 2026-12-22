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
from tests.test_auth_accounts import ORIGIN, OWNER, hub, owner  # noqa: F401 - fixtures

MANAGER, OTHER = "mgr@example.com", "other@example.com"


def who(email: str) -> Actor:
    return Actor(email, "console", "session")


def token(out: dict) -> str:
    return out["link"].split("token=", 1)[1]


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


def test_a_manager_lists_their_people_and_how_they_sign_in_only(hub, svc):  # noqa: F811
    invite(svc)
    svc.create_account(who(OWNER), email="outside@example.com", name="Outside", grants=[])
    people = client(hub, MANAGER).get("/portal/api/people").json()["people"]
    assert {p["subject"] for p in people} >= {"priya@example.com", MANAGER}
    assert "outside@example.com" not in {p["subject"] for p in people}
    priya = next(p for p in people if p["subject"] == "priya@example.com")
    assert priya["sign_in"] == "password"
    assert not {"two_step", "last_sign_in", "phone"} & set(priya)
    # Account actions stay with organization administrators.
    c = client(hub, MANAGER)
    assert c.get("/portal/api/accounts/priya@example.com").status_code == 403
    assert c.post("/portal/api/accounts/priya@example.com/password", json={}, headers=ORIGIN).status_code == 403
    full = client(hub, OWNER).get("/portal/api/people").json()["people"]
    assert "outside@example.com" in {p["subject"] for p in full} and "two_step" in full[0]
