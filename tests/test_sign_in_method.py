"""The organization's sign-in setting: off it changes nothing; on, everyone who
would use a password signs in with Google, existing people move over once and
keep their account, and nobody joins by signing up."""
from __future__ import annotations

import pytest
from typer.testing import CliRunner

from hubzoid.access import store_for
from hubzoid.access.service import AccessService, Actor, Denied
from hubzoid.access.store import MANAGE_ACCESS, ORG
from hubzoid.auth import links, routes, sessions, users
from hubzoid.auth import settings as auth_settings
from tests.test_auth_oidc import (client, error_of, google, hub, idp, sign_in,  # noqa: F401
                                  signed_in)

ORIGIN = {"origin": "http://testserver"}
PASSWORD = "a long enough password"


@pytest.fixture
def org(google, monkeypatch):  # noqa: F811
    """Google set up, without letting it attach to accounts by email."""
    monkeypatch.delenv("OAUTH_MERGE_ACCOUNTS_BY_EMAIL")
    auth_settings.clear_cache()
    yield google
    auth_settings.clear_cache()


def claims(email="ana@example.com", sub="g1", **kw):
    return {"sub": sub, "email": email, "email_verified": True, "hd": email.split("@")[1], **kw}


def account(hub, email="ana@example.com", role="user", password=PASSWORD):  # noqa: F811
    user = users.create(hub, email=email, name="Ana", role=role, password=password)
    users.sync_identity(hub, user)
    if role == "admin":
        store_for(hub).grant(email, ORG, MANAGE_ACCESS, actor="test")
    return user


def login(c, email="ana@example.com"):
    return c.post("/api/auth/login", json={"email": email, "password": PASSWORD}, headers=ORIGIN)


def turn_on(hub):  # noqa: F811
    auth_settings.set_sign_in_method(hub, "google", actor="test")


# ---- off ------------------------------------------------------------------------

def test_off_by_default_and_nothing_changes(org, idp, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ENABLE_SIGNUP", "true")
    account(org)
    c = client(org)
    body = c.get("/api/auth/session").json()
    assert body["password"] is True and body["signup"] is True
    assert login(c).status_code == 200
    idp.claims = claims()
    assert error_of(sign_in(client(org), provider="google")) == "not_linked"
    assert "method" not in AccessService(org).sign_in_options()


def test_the_setting_is_inert_without_google(org, monkeypatch):
    turn_on(org)
    assert auth_settings.google_sign_in(org)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET")
    assert not auth_settings.google_sign_in(org)
    account(org)
    assert login(client(org)).status_code == 200


# ---- on -------------------------------------------------------------------------

def test_password_sign_up_and_links_are_closed(org, monkeypatch):
    monkeypatch.setenv("ENABLE_SIGNUP", "true")
    user = account(org)
    token, _ = links.create(org, user["id"], purpose="reset_password", created_by="x")
    turn_on(org)
    c = client(org)
    body = c.get("/api/auth/session").json()
    assert body["password"] is False and body["signup"] is False
    assert [p["id"] for p in body["providers"]] == ["google"]
    r = login(c)
    assert r.status_code == 403 and "password_disabled" in r.text
    r = c.post("/api/auth/signup", headers=ORIGIN,
               json={"email": "new@example.com", "name": "New", "password": PASSWORD})
    assert r.status_code == 403 and users.store(org).find_by_email("new@example.com") is None
    for t in (token, "not-a-link"):  # the same answer: it tells nothing about a link
        assert c.get(f"/api/auth/link/{t}").json() == {
            "valid": False, "purpose": None, "email": None, "sign_in": "google"}
    r = c.post(f"/api/auth/link/{token}", json={"password": PASSWORD + "2"}, headers=ORIGIN)
    assert r.status_code == 409 and "google_sign_in" in r.text
    # Refused before it was used: it works again if the setting goes back.
    auth_settings.set_sign_in_method(org, "any", actor="test")
    r = c.post(f"/api/auth/link/{token}", json={"password": PASSWORD + "2"}, headers=ORIGIN)
    assert r.status_code == 200, r.text


def test_an_existing_person_moves_over_once_and_keeps_their_account(org, idp):  # noqa: F811
    user = account(org)
    gs = store_for(org)
    gs.grant("ana@example.com", "sales", "use_hub", actor="test")
    old = client(org)
    assert login(old).status_code == 200
    token, _ = links.create(org, user["id"], purpose="reset_password", created_by="x")
    epoch = users.store(org).get(user["id"])["auth_epoch"]
    turn_on(org)
    assert signed_in(old) == "ana@example.com", "turning it on signs nobody out"
    idp.claims = claims()
    c = client(org)
    r = sign_in(c, provider="google")
    assert r.headers["location"] == "/c/abc"
    now = users.store(org).get(user["id"])
    assert signed_in(c) == "ana@example.com" and now["id"] == user["id"]
    assert not now["has_password"] and not now["password_enabled"]
    assert now["auth_epoch"] > epoch, "API keys and connections made before stop"
    sessions.reset_cache()
    assert signed_in(old) is None, "whoever held the password is out"
    assert "use_hub" in gs.permissions_for("ana@example.com", "sales")
    # The next time it is an ordinary linked sign-in, and it ends nothing.
    again = client(org)
    sign_in(again, provider="google")
    assert signed_in(again) == signed_in(c) == "ana@example.com"
    auth_settings.set_sign_in_method(org, "any", actor="test")
    assert links.inspect(org, token)["valid"] is False


def test_someone_who_linked_google_before_loses_their_password_once(org, idp):  # noqa: F811
    user = account(org)
    st = users.store(org)
    st.link_identity(provider="google", issuer=idp.issuer, subject="g1",
                     user_id=user["id"], email="ana@example.com")
    idp.claims = claims()
    c = client(org)
    sign_in(c, provider="google")
    assert st.get(user["id"])["has_password"], "off, linking Google keeps the password"
    for turn in range(2):  # on, off, given a password again, on
        old = client(org)
        assert login(old).status_code == 200
        token, _ = links.create(org, user["id"], purpose="reset_password", created_by="x")
        turn_on(org)
        c = client(org)
        sign_in(c, provider="google")
        now = st.get(user["id"])
        assert signed_in(c) == "ana@example.com"
        assert not now["has_password"] and not now["password_enabled"]
        sessions.reset_cache()
        assert signed_in(old) is None, "whoever held the password is out"
        again = client(org)
        sign_in(again, provider="google")
        sessions.reset_cache()
        assert signed_in(again) == signed_in(c) == "ana@example.com", "only once"
        auth_settings.set_sign_in_method(org, "any", actor="test")
        assert links.inspect(org, token)["valid"] is False
        assert login(client(org)).status_code != 200
        st.set_password_enabled(user["id"], True)
        st.set_password(user["id"], PASSWORD)


def test_only_an_address_google_manages_opens_a_used_account(org, idp):  # noqa: F811
    user = account(org)
    turn_on(org)
    idp.claims = claims()
    del idp.claims["hd"]  # a personal Google account opened with the work address
    assert error_of(sign_in(client(org), provider="google")) == "google_not_confirmed"
    assert users.store(org).get(user["id"])["has_password"], "nothing changed"
    # Checked again as it is written: the account may have been used meanwhile.
    assert users.store(org).connect_provider(
        user["id"], provider="google", issuer="i", subject="s", email="ana@example.com",
        only_unused=True) is None
    # An invitation nobody used has nothing in it to take over.
    users.create(org, email="new@example.com", name="New", password_enabled=False)
    idp.claims = claims("new@example.com", "g2")
    del idp.claims["hd"]
    c = client(org)
    sign_in(c, provider="google")
    assert signed_in(c) == "new@example.com"
    account(org, "ana@gmail.com")
    idp.claims = {"sub": "g3", "email": "ana@gmail.com", "email_verified": True}
    c = client(org)
    sign_in(c, provider="google")
    assert signed_in(c) == "ana@gmail.com"


def test_accounts_that_never_move(org, idp):  # noqa: F811
    st = users.store(org)
    turn_on(org)
    idp.claims = claims(email_verified=False)
    user = account(org)
    assert error_of(sign_in(client(org), provider="google")) == "email_not_verified"
    st.link_identity(provider="microsoft", issuer="https://ms", subject="m1",
                     user_id=user["id"], email="ana@example.com")
    idp.claims = claims()
    assert error_of(sign_in(client(org), provider="google")) == "google_not_connected"
    account(org, "bo@example.com")
    store_for(org).suspend("bo@example.com", actor="test")
    idp.claims = claims("bo@example.com", "g2")
    assert error_of(sign_in(client(org), provider="google")) == "suspended"
    assert st.find_by_email("bo@example.com")["has_password"]


def test_nobody_joins_except_a_reader_of_company_reports(org, idp, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ENABLE_OAUTH_SIGNUP", "true")
    turn_on(org)
    idp.claims = claims("new@example.com")
    assert error_of(sign_in(client(org), provider="google")) == "no_account"
    monkeypatch.setenv("OAUTH_ALLOWED_DOMAINS", "example.com")
    assert error_of(sign_in(client(org), provider="google")) == "no_account"
    monkeypatch.setenv("HUBZOID_SHARE_DOMAINS", "example.com")  # company report links are on
    c = client(org)
    sign_in(c, provider="google")
    assert signed_in(c) == "new@example.com"
    assert store_for(org).is_reader("new@example.com")


def test_no_provider_adds_anyone_but_a_linked_one_still_works(org, idp, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ENABLE_OAUTH_SIGNUP", "true")
    monkeypatch.setenv("OPENID_PROVIDER_URL", idp.discovery_url)
    monkeypatch.setenv("OAUTH_CLIENT_ID", idp.client_id)
    monkeypatch.setenv("OAUTH_CLIENT_SECRET", idp.client_secret)
    turn_on(org)
    user = account(org)
    users.store(org).link_identity(provider="oidc", issuer=idp.issuer, subject="o1",
                                   user_id=user["id"], email="ana@example.com")
    idp.claims = claims(sub="o1")
    c = client(org)
    sign_in(c, provider="oidc")
    assert signed_in(c) == "ana@example.com"
    idp.claims = claims("new@example.com", "o2")
    assert error_of(sign_in(client(org), provider="oidc")) == "no_account"
    assert users.store(org).find_by_email("new@example.com") is None


# ---- adding people ----------------------------------------------------------------

def test_a_new_person_gets_google_without_a_choice(org):
    turn_on(org)
    account(org, "boss@example.com", role="admin")
    svc = AccessService(org)
    boss = Actor(subject="boss@example.com", surface="web", via="session")
    assert svc.sign_in_options()["method"] == "google"
    made = svc.create_account(boss, email="kai@example.com", name="Kai",
                              grants=[("sales", "use_hub")])
    assert made["sign_in"] == "google" and "link" not in made
    user = users.store(org).find_by_email("kai@example.com")
    assert not user["password_enabled"] and not user["has_password"]
    for kw in ({"sign_in": "password"}, {"password": PASSWORD}):
        with pytest.raises(Denied) as e:
            svc.create_account(boss, email="lee@example.com", name="Lee", grants=[], **kw)
        assert e.value.code == "google_sign_in"
    assert users.store(org).find_by_email("lee@example.com") is None


def test_an_account_proposed_in_chat_is_confirmed_without_a_password(org):
    account(org, "boss@example.com", role="admin")
    svc = AccessService(org)
    boss = Actor(subject="boss@example.com", surface="web", via="session")
    asked = svc.propose(boss, {"kind": "account", "email": "kai@example.com", "name": "Kai",
                               "hub": "sales", "grant": ["use_hub"]})
    turn_on(org)
    plan_hash = svc.get_request(boss, asked["id"])["plan_hash"]
    with pytest.raises(Denied) as e:  # a page opened before the setting changed
        svc.confirm(boss, asked["id"], plan_hash=plan_hash, password=PASSWORD)
    assert e.value.code == "google_sign_in"
    done = svc.confirm(boss, asked["id"], plan_hash=plan_hash)
    assert done["status"] == "confirmed" and "link" not in done
    assert not users.store(org).find_by_email("kai@example.com")["password_enabled"]
    # Turned off while the page was open: the answer carries a link to share.
    asked = svc.propose(boss, {"kind": "account", "email": "lee@example.com", "name": "Lee",
                               "hub": "sales", "grant": ["use_hub"]})
    auth_settings.set_sign_in_method(org, "any", actor="test")
    plan_hash = svc.get_request(boss, asked["id"])["plan_hash"]
    assert svc.confirm(boss, asked["id"], plan_hash=plan_hash)["link"]


# ---- the switch -------------------------------------------------------------------

def test_only_an_admin_signed_in_with_google_turns_it_on(org, idp):  # noqa: F811
    boss = account(org, "boss@example.com", role="admin")
    account(org)
    url = "/api/auth/sign-in-method"
    member = client(org)
    login(member)
    assert member.get(url).status_code == 403
    assert member.put(url, json={"method": "google"}, headers=ORIGIN).status_code == 403
    c = client(org)
    login(c, "boss@example.com")
    body = c.get(url).json()
    assert body["method"] == "any" and body["google"] and body["people"] == 2
    assert not body["linked"] and not body["signed_in_with_google"]
    r = c.put(url, json={"method": "google"}, headers=ORIGIN)
    assert r.status_code == 409 and "google_first" in r.text
    assert c.put(url, json={"method": "x"}, headers=ORIGIN).status_code == 422
    # Link it, then sign in with it.
    idp.claims = claims("boss@example.com", "boss")
    start = c.get("/oauth/google/login", params={"link": "1"}, follow_redirects=False)
    assert start.headers["location"].startswith("http://127.0.0.1")
    users.store(org).link_identity(provider="google", issuer=idp.issuer, subject="boss",
                                   user_id=boss["id"], email="boss@example.com")
    c = client(org)
    sign_in(c, provider="google")
    r = c.put(url, json={"method": "google"}, headers=ORIGIN)
    assert r.status_code == 200 and r.json()["method"] == "google", r.text
    assert routes.password_login_open(org) is False
    r = c.put(url, json={"method": "any"}, headers=ORIGIN)
    assert r.json()["method"] == "any" and routes.password_login_open(org) is True


def test_the_server_command_brings_passwords_back(org):
    from hubzoid.auth.cli import admin_app

    account(org)
    turn_on(org)
    run = CliRunner()
    r = run.invoke(admin_app, ["reset-password", "ana@example.com", str(org)])
    assert r.exit_code == 1 and "sign-in-method any" in r.output
    assert run.invoke(admin_app, ["sign-in-method", "nope", str(org)]).exit_code == 2
    r = run.invoke(admin_app, ["sign-in-method", "any", str(org)])
    assert r.exit_code == 0, r.output
    auth_settings.clear_cache()
    assert login(client(org)).status_code == 200


def test_the_server_command_needs_an_admin_who_signed_in_with_google(org):
    from hubzoid.auth.cli import admin_app

    st = users.store(org)
    run = CliRunner()

    def command():
        r = run.invoke(admin_app, ["sign-in-method", "google", str(org)])
        auth_settings.clear_cache()
        return r.exit_code, auth_settings.google_sign_in(org)

    ana, boss = account(org), account(org, "boss@example.com", role="admin")
    for user, sub in ((ana, "g1"), (boss, "g2")):
        st.link_identity(provider="google", issuer="i", subject=sub, user_id=user["id"],
                         email=user["email"])
    st.touch_identity("i", "g1", "ana@example.com")
    assert command() == (1, False), "a member, and an admin who only linked it"
    st.touch_identity("i", "g2", "meera@example.com")  # someone else's Google, linked long ago
    assert command() == (1, False), "an admin whose Google is someone else's can't get back in"
    st.touch_identity("i", "g2", "boss@example.com")
    account(org, "other@example.com", role="admin")
    store_for(org).suspend("boss@example.com", actor="test")
    assert command() == (1, False), "a blocked admin can't get in"
    store_for(org).suspend("boss@example.com", actor="test", suspended=False)
    assert command() == (0, True)


def test_someone_elses_old_link_never_takes_the_account_from_its_owner(org, idp):  # noqa: F811
    """A Google account linked before links had to match (Meera's, on Ana's
    account): once the organization signs in with Google, Meera's next sign-in
    must not end Ana's password and leave Meera as the only way in."""
    user = account(org)
    st = users.store(org)
    st.link_identity(provider="google", issuer=idp.issuer, subject="meera-g",
                     user_id=user["id"], email="meera@example.com")
    turn_on(org)
    idp.claims = claims("meera@example.com", "meera-g")
    meera = client(org)
    sign_in(meera, provider="google")
    assert signed_in(meera) == "ana@example.com"  # the old link still signs in (and is listed to fix)
    now = st.get(user["id"])
    assert now["has_password"] and now["password_enabled"], "Meera's sign-in ended Ana's password"
    assert st.get(user["id"])["auth_epoch"] == user["auth_epoch"], "and Ana's keys"


def test_the_count_of_people_without_a_password_is_only_those_on_their_own_google(org, idp):  # noqa: F811
    """Turning Google-only off says how many have no password and keep using
    Google: not someone on Microsoft, or someone with no way in at all."""
    boss = account(org, "boss@example.com", role="admin")
    st = users.store(org)
    st.link_identity(provider="google", issuer=idp.issuer, subject="boss", user_id=boss["id"],
                     email="boss@example.com")
    for email, provider, linked in (("moved@example.com", "google", "moved@example.com"),
                                    ("ms@example.com", "microsoft", "ms@example.com"),
                                    ("other@example.com", "google", "someone.else@example.com"),
                                    ("none@example.com", None, None)):
        u = users.create(org, email=email, name="X", role="user", password=None)
        st.set_password_enabled(u["id"], False)
        if provider:
            st.link_identity(provider=provider, issuer="https://idp.example", subject=email, user_id=u["id"],
                             email=linked)
    idp.claims = claims("boss@example.com", "boss")
    c = client(org)
    sign_in(c, provider="google")
    body = c.get("/api/auth/sign-in-method").json()
    assert body["google_only"] == 1, body
