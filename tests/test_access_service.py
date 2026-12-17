"""The authorization service: scope, the delegate ceiling and access changes.

No model, no network: a two-hub deployment on SQLite and, where accounts are
involved, an in-memory account directory that takes passwords. Helpers here
are reused by the account, change-request, portal and tool tests.
"""
from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import httpx
import pytest

from hubzoid import deployment
import hubzoid.access as access
from hubzoid.access.accounts import AccountError
from hubzoid.access.service import AccessService, Actor, Denied

ROOT = "root@x.org"
DELEGATE = "dele@x.org"
SERVICE = "svc@x.org"


class FakeOwui:
    """An account directory (``access.accounts.AccountDirectory``) that takes
    passwords, in memory: the service's password path, which a directory
    without one-time links uses. Records every call so tests can assert what
    was sent. ``fail`` maps "add"|"update"|"delete" to an HTTP-like status that
    makes that call fail; ``down`` makes every call fail as unreachable."""

    def __init__(self):
        self.users: dict[str, dict] = {}
        self.requests: list[tuple[str, str, dict]] = []
        self.fail: dict[str, int] = {}
        self.reject_password = False
        self.down = False

    def add_user(self, email, name, role="user"):
        uid = str(uuid.uuid4())
        self.users[uid] = dict(id=uid, email=email, name=name, role=role)
        return uid

    def by_email(self, email):
        return next((u for u in self.users.values() if u["email"] == email), None)

    @staticmethod
    def _view(user):
        return {k: user.get(k) for k in ("id", "email", "name", "role")} if user else None

    def _call(self, op, path, body=None):
        from hubzoid.access.accounts import AccountsUnavailable

        if self.down:
            raise AccountsUnavailable("The chat app could not be reached. Try again shortly.")
        self.requests.append((op, path, dict(body or {})))
        if op in self.fail:
            if self.fail[op] < 500:  # a clear refusal: nothing happened
                raise AccountError(422, "rejected", "The chat app rejected the change.")
            raise AccountError(502, "chat_app_error", "The chat app failed. Try again shortly.",
                               certain=False)

    def create(self, *, email, name, password, role="user"):
        self._call("add", "/add", dict(email=email, name=name, password=password, role=role))
        if self.by_email(email):
            raise AccountError(409, "account_exists", "An account with this email already exists.")
        if self.reject_password:
            raise AccountError(422, "rejected", "The chat app rejected this account.")
        return self._view(self.users[self.add_user(email, name, role="user")])

    def get(self, account_id):
        self._call("get", f"/{account_id}")
        return self._view(self.users.get(account_id))

    def find(self, email):
        self._call("find", "/find", dict(email=email))
        return self._view(self.by_email((email or "").strip().lower()))

    def admins(self):
        self._call("admins", "/admins")
        return [u["email"] for u in self.users.values() if u["role"] == "admin"]

    def update(self, account_id, *, password=None, role=None, name=None):
        body = {k: v for k, v in (("password", password), ("role", role), ("name", name)) if v is not None}
        if not body:
            return
        self._call("update", f"/{account_id}/update", body)
        user = self.users.get(account_id)
        if not user:
            raise AccountError(422, "rejected", "The chat app rejected the change.")
        for k in ("role", "name"):
            if k in body:
                user[k] = body[k]
        if "password" in body:
            user["password_changed"] = True

    def delete(self, account_id):
        self._call("delete", f"/{account_id}")
        if account_id not in self.users:
            raise AccountError(409, "not_found", "The chat account no longer exists.")
        del self.users[account_id]


def make_deployment(tmp_path, monkeypatch, *, owui: FakeOwui | None = None):
    """finance (ledger, payroll) and ops (inventory), both managed. ROOT is the
    organization administrator; DELEGATE manages finance and holds ledger."""
    for key in ("HUBZOID_OPERATIONAL_DB", "DATABASE_URL", "HUBZOID_DEPLOYMENT",
                "HUBZOID_PUBLIC_URL", "HUBZOID_UI",
                "HUBZOID_RESTRICTED_SURFACES", "HUBZOID_MANAGEMENT_TOOLS", "HUBZOID_ACCESS_TOOLS",
                "HUBZOID_CHANGE_REQUEST_TTL", "HUBZOID_PORTAL_DEV", "HUBZOID_PORTAL_DEV_USER"):
        monkeypatch.delenv(key, raising=False)
    access._stores.clear()
    dirs = {}
    for name, perms in (("finance", ("ledger", "payroll")), ("ops", ("inventory",))):
        d = tmp_path / name
        (d / "restricted").mkdir(parents=True)
        for perm in perms:
            (d / "restricted" / f"{perm}.py").write_text("# permission declaration")
        dirs[name] = d
    deployment.save(
        tmp_path / "gateway" / "deployment.json",
        hubs=[dict(key=n, name=n.title(), path=str(d), model_id=n) for n, d in dirs.items()],
        operational_url=f"sqlite:///{tmp_path}/ops.db",
    )
    gs = access.store_for(dirs["finance"])
    gs.bootstrap([ROOT])
    gs.grant(DELEGATE, "finance", "manage_access", actor="test")
    gs.grant(DELEGATE, "finance", "ledger", actor="test")
    owui = owui or FakeOwui()
    directory = owui
    svc = AccessService(dirs["finance"], accounts=directory)
    return SimpleNamespace(dirs=dirs, gs=gs, svc=svc, owui=owui, directory=directory,
                           hub_dir=dirs["finance"])


def actor(subject, surface="console", via="session"):
    return Actor(subject=subject, surface=surface, via=via)


@pytest.fixture
def dep(tmp_path, monkeypatch):
    return make_deployment(tmp_path, monkeypatch)


# ---- scope and ceiling --------------------------------------------------------

def test_scope_from_store_only(dep):
    assert dep.svc.scope(actor(ROOT)).org_admin
    assert set(dep.svc.scope(actor(ROOT)).hubs) == {"finance", "ops"}
    s = dep.svc.scope(actor(DELEGATE))
    assert not s.org_admin and s.hubs == ("finance",)
    assert not dep.svc.scope(actor("nobody@x.org")).any
    assert not dep.svc.scope(actor("workflow:daily")).any
    assert not dep.svc.scope(actor("*")).any


def test_ceiling_matrix(dep):
    svc, gs = dep.svc, dep.gs
    full = {"use_hub", "manage_access", "curator", "ledger", "payroll", "share_public_links", "jev",
            "access_tools", "workflows_view", "workflows_manage", "schedule_reports", "share_domain_links",
            "chat_dictation", "chat_read_aloud", "chat_web_search", "chat_model_compare", "mcp_delegates",
            "suggest_learnings", "review_learnings", "review_conversations"}
    assert svc.ceiling(actor(ROOT), "finance") == full
    # A delegate: what they hold, never manage_access.
    assert svc.ceiling(actor(DELEGATE), "finance") == {"use_hub", "ledger"}
    with pytest.raises(Denied) as e:
        svc.ceiling(actor(DELEGATE), "ops")
    assert e.value.status == 403
    # A public hub gives the delegate entry, never tools.
    gs.grant("*", "finance", "use_hub", actor="test", carry_over_public=True)
    assert svc.ceiling(actor(DELEGATE), "finance") == {"use_hub", "ledger"}
    # A blocked delegate manages nothing.
    gs.suspend(DELEGATE, actor="test")
    with pytest.raises(Denied):
        svc.ceiling(actor(DELEGATE), "finance")
    assert svc.grantable(actor(DELEGATE)) == {}


# ---- delegate rules -------------------------------------------------------------

def test_delegate_grants_within_ceiling(dep):
    dep.svc.apply_access_change(actor(DELEGATE), "ann@x.org", "finance", [("grant", "ledger")])
    assert dep.gs.can("ann@x.org", "finance", "ledger")
    assert dep.gs.can("ann@x.org", "finance", "use_hub")


@pytest.mark.parametrize("subject,hub,ops,status,code", [
    ("ann@x.org", "finance", [("grant", "payroll")], 403, "outside_ceiling"),
    ("ann@x.org", "finance", [("grant", "manage_access")], 403, "forbidden"),
    ("ann@x.org", "ops", [("grant", "use_hub")], 403, "forbidden"),
    (DELEGATE, "finance", [("grant", "use_hub")], 403, "self_change"),
    (ROOT, "finance", [("grant", "ledger")], 403, "forbidden"),
    ("*", "finance", [("grant", "use_hub")], 403, "no_new_everyone"),
    ("ann@x.org", "*", [("grant", "manage_access")], 403, "forbidden"),
    ("ann@x.org", "finance", [("grant", "no_such_tool")], 422, "unknown_permission"),
])
def test_delegate_refusals(dep, subject, hub, ops, status, code):
    before = dep.gs.revision()
    with pytest.raises(Denied) as e:
        dep.svc.apply_access_change(actor(DELEGATE), subject, hub, ops)
    assert (e.value.status, e.value.code) == (status, code)
    assert dep.gs.revision() == before  # nothing written


def test_delegate_self_elevation_is_refused(dep):
    # Neither a tool they lack nor manage rights, even for themselves.
    for ops in ([("grant", "payroll")], [("grant", "manage_access")], [("revoke", "ledger")]):
        with pytest.raises(Denied):
            dep.svc.apply_access_change(actor(DELEGATE), DELEGATE, "finance", ops)
    assert not dep.gs.can(DELEGATE, "finance", "payroll")


def test_revoke_symmetry(dep):
    gs, svc = dep.gs, dep.svc
    gs.grant("ann@x.org", "finance", "ledger", actor="test")
    gs.grant("bob@x.org", "finance", "ledger", actor="test")
    gs.grant("bob@x.org", "finance", "payroll", actor="test")
    # A capability the delegate holds can be removed...
    svc.apply_access_change(actor(DELEGATE), "ann@x.org", "finance", [("revoke", "ledger")])
    assert not gs.can("ann@x.org", "finance", "ledger")
    # ...one they don't hold cannot...
    with pytest.raises(Denied) as e:
        svc.apply_access_change(actor(DELEGATE), "bob@x.org", "finance", [("revoke", "payroll")])
    assert e.value.code == "outside_ceiling"
    # ...and removing all access would remove payroll too, so it is refused.
    with pytest.raises(Denied) as e:
        svc.apply_access_change(actor(DELEGATE), "bob@x.org", "finance", [("revoke", "use_hub")])
    assert e.value.code == "outside_ceiling" and "payroll" in e.value.message
    assert gs.can("bob@x.org", "finance", "payroll")
    # Entry alone can be removed.
    svc.apply_access_change(actor(DELEGATE), "ann@x.org", "finance", [("revoke", "use_hub")])
    assert not gs.can("ann@x.org", "finance", "use_hub")


def test_delegate_cannot_remove_another_manager(dep):
    dep.gs.grant("co@x.org", "finance", "manage_access", actor="test")
    with pytest.raises(Denied) as e:
        dep.svc.apply_access_change(actor(DELEGATE), "co@x.org", "finance", [("revoke", "use_hub")])
    assert e.value.status == 403


def test_workflow_subjects_follow_the_ceiling(dep):
    dep.svc.apply_access_change(actor(DELEGATE), "workflow:close", "finance", [("grant", "ledger")])
    assert dep.gs.can("workflow:close", "finance", "ledger")
    with pytest.raises(Denied):
        dep.svc.apply_access_change(actor(DELEGATE), "workflow:close", "finance",
                                    [("grant", "payroll")])


def test_ceiling_is_live(dep):
    dep.gs.revoke(DELEGATE, "finance", "ledger", actor="test")
    with pytest.raises(Denied) as e:
        dep.svc.apply_access_change(actor(DELEGATE), "ann@x.org", "finance", [("grant", "ledger")])
    assert e.value.code == "outside_ceiling"


# ---- organization administrators and common rules --------------------------------

def test_org_admin_keeps_scope(dep):
    svc, gs = dep.svc, dep.gs
    svc.apply_access_change(actor(ROOT), "ann@x.org", "ops", [("grant", "inventory")])
    with pytest.raises(Denied) as e:  # nobody creates new access for everyone
        svc.apply_access_change(actor(ROOT), "*", "finance", [("grant", "use_hub")])
    assert (e.value.status, e.value.code) == (403, "no_new_everyone")
    svc.apply_access_change(actor(ROOT), "co@x.org", "*", [("grant", "manage_access")])
    assert gs.can("ann@x.org", "ops", "inventory") and gs.can("co@x.org", "*", "manage_access")
    svc.apply_access_change(actor(ROOT), "co@x.org", "*", [("revoke", "manage_access")])
    with pytest.raises(Denied) as e:  # last admin
        svc.apply_access_change(actor(ROOT), ROOT, "*", [("revoke", "manage_access")])
    assert e.value.status == 409


def test_blocked_and_stale_revision(dep):
    svc, gs = dep.svc, dep.gs
    gs.suspend("ann@x.org", actor="test")
    with pytest.raises(Denied) as e:
        svc.apply_access_change(actor(ROOT), "ann@x.org", "finance", [("grant", "use_hub")])
    assert e.value.code == "blocked"
    stale = gs.revision()
    gs.grant("bob@x.org", "finance", "use_hub", actor="test")
    with pytest.raises(Denied) as e:
        svc.apply_access_change(actor(ROOT), "cy@x.org", "finance", [("grant", "use_hub")],
                                expected_revision=stale)
    assert e.value.code == "conflict"


def test_changes_are_audited_with_surface_and_request(dep):
    dep.svc.apply_access_change(actor(DELEGATE, surface="api", via="api-key"), "ann@x.org",
                                "finance", [("grant", "ledger")], request_id="req-1")
    rows = dep.gs.read_access_audit(10, subject="ann@x.org")
    assert {r["action"] for r in rows} == {"grant"}
    assert all(r["surface"] == "api" and r["request_id"] == "req-1" and r["actor"] == DELEGATE
               for r in rows)


def test_store_failure_fails_closed(dep, monkeypatch):
    import hubzoid.access as pkg

    def broken(_):
        raise RuntimeError("db down")

    monkeypatch.setattr(pkg, "store_for", broken)
    with pytest.raises(Denied) as e:
        dep.svc.apply_access_change(actor(ROOT), "ann@x.org", "finance", [("grant", "use_hub")])
    assert e.value.status == 503


def test_only_organization_administrators_grant_access_tools(dep):
    svc, gs = dep.svc, dep.gs
    with pytest.raises(Denied) as e:
        svc.apply_access_change(actor(DELEGATE), "ann@x.org", "finance", [("grant", "access_tools")])
    assert e.value.code == "outside_ceiling"
    svc.apply_access_change(actor(ROOT), DELEGATE, "finance", [("grant", "access_tools")])
    assert gs.can(DELEGATE, "finance", "access_tools")
    # Holding it does not let a delegate pass it on.
    assert "access_tools" not in svc.ceiling(actor(DELEGATE), "finance")
    with pytest.raises(Denied) as e:
        svc.apply_access_change(actor(DELEGATE), "ann@x.org", "finance", [("grant", "access_tools")])
    assert e.value.code == "outside_ceiling" and "Only organization administrators" in e.value.message
    assert not gs.can("ann@x.org", "finance", "access_tools")


# ---- reading access ----------------------------------------------------------------

def _unavailable(gs, subject):
    from sqlalchemy import text

    with gs.engine.begin() as conn:
        conn.execute(text("INSERT INTO hz_meta(k, v) VALUES(:k, '1') "
                          "ON CONFLICT (k) DO UPDATE SET v='1'"),
                     {"k": "account_unavailable:" + subject})


def test_hub_access_rows(dep):
    gs, svc = dep.gs, dep.svc
    gs.grant("ann@x.org", "finance", "ledger", actor="test")
    gs.upsert_identity(email="ann@x.org", owui_id="u-ann", display="Ann A")
    gs.set_attr("finance", "ann@x.org", "center", "Chennai")
    gs.grant("workflow:close", "finance", "ledger", actor="test")
    gs.grant("gone@x.org", "finance", "use_hub", actor="test")
    _unavailable(gs, "gone@x.org")
    gs.grant("cy@x.org", "ops", "inventory", actor="test")
    view = svc.hub_access(actor(DELEGATE), "finance")
    assert (view["hub"], view["revision"]) == ("finance", gs.revision())
    by = {r["subject"]: r for r in view["rows"]}
    assert list(by) == sorted(by)
    assert set(by) == {"ann@x.org", DELEGATE, ROOT, "workflow:close", "gone@x.org"}
    ann = by["ann@x.org"]
    assert (ann["display"], ann["status"], ann["kind"], ann["center"]) == (
        "Ann A", "active", "person", "Chennai")
    assert sorted(ann["perms"]) == ["ledger", "use_hub"] and ann["effective"] == ["ledger", "use_hub"]
    assert (by[ROOT]["perms"], by[ROOT]["inherited"]) == ([], ["manage_access"])
    assert (by["workflow:close"]["kind"], by["workflow:close"]["status"]) == ("service", "service")
    gone = by["gone@x.org"]  # grants kept, nothing effective while unavailable
    assert gone["perms"] == ["use_hub"] and gone["effective"] == []
    assert gone["account_unavailable"] and gone["blocked"] and not gone["suspended"]
    assert (view["public"], view["public_reliant"]) == (False, 0)
    # Everyone signed in: an approved account without its own grant relies on it.
    gs.grant("*", "finance", "use_hub", actor="test", carry_over_public=True)
    gs.upsert_identity(email="dan@x.org", owui_id="u-dan", display="Dan")
    view = svc.hub_access(actor(ROOT), "finance")
    assert (view["public"], view["public_reliant"]) == (True, 1)
    assert {r["subject"]: r for r in view["rows"]}["*"]["status"] == "everyone"


def test_hub_access_costs_the_same_for_3_or_30_people(dep):
    """#207: the Access tab read each person's attribute, identity and two
    block markers one by one (about 13 statements a person on Postgres). One
    snapshot now serves every row, so the count does not grow with people."""
    import sqlalchemy as sa

    gs, svc = dep.gs, dep.svc
    gs.grant("*", "finance", "use_hub", actor="test", carry_over_public=True)
    count = {"n": 0}

    def counted(*_a, **_k):
        count["n"] += 1

    def statements(n):
        for i in range(n):
            email = f"p{i}@x.org"
            gs.grant(email, "finance", "ledger", actor="test")
            gs.upsert_identity(email=email, owui_id=f"u-{i}", display=f"P {i}")
            gs.set_attr("finance", email, "center", "Chennai")
            gs.upsert_identity(email=f"r{i}@x.org", owui_id=f"u-r{i}", display=f"R {i}")
        _unavailable(gs, "p1@x.org")
        count["n"] = 0
        sa.event.listen(sa.engine.Engine, "before_cursor_execute", counted)
        try:
            view = svc.hub_access(actor(ROOT), "finance")
        finally:
            sa.event.remove(sa.engine.Engine, "before_cursor_execute", counted)
        return count["n"], view

    few, _ = statements(3)
    many, view = statements(30)
    assert many == few, (few, many)
    by = {r["subject"]: r for r in view["rows"]}
    assert (by["p7@x.org"]["center"], by["p7@x.org"]["display"], by["p7@x.org"]["status"]) == (
        "Chennai", "P 7", "active")
    assert by["p1@x.org"]["blocked"] and by["p1@x.org"]["effective"] == []
    assert view["public"] and view["public_reliant"] == 30  # the r… accounts, no grant of their own


@pytest.mark.parametrize("who,hub,status", [
    (DELEGATE, "ops", 403),
    (DELEGATE, "nope", 403),  # scope first: no hint whether it exists
    ("ann@x.org", "finance", 403),
    (ROOT, "nope", 404),
])
def test_hub_access_is_scoped(dep, who, hub, status):
    with pytest.raises(Denied) as e:
        dep.svc.hub_access(actor(who), hub)
    assert e.value.status == status


def test_person_access_explains_sources(dep):
    gs, svc = dep.gs, dep.svc
    gs.grant("ann@x.org", "finance", "ledger", actor="test")
    gs.grant("ann@x.org", "ops", "inventory", actor="test")
    gs.grant("*", "finance", "use_hub", actor="test", carry_over_public=True)
    view = svc.person_access(actor(ROOT), "Ann@X.org")
    assert (view["subject"], view["organization_admin"], view["status"]) == (
        "ann@x.org", False, "awaiting-signup")
    by = {h["hub"]: {c["permission"]: c["sources"] for c in h["capabilities"]} for h in view["hubs"]}
    assert by == {"finance": {"ledger": ["direct"], "use_hub": ["direct", "everyone"]},
                  "ops": {"inventory": ["direct"], "use_hub": ["direct"]}}
    assert view["hubs"][0]["effective"] == ["ledger", "use_hub"]
    root = svc.person_access(actor(ROOT), ROOT, "finance")
    assert root["organization_admin"] and [h["hub"] for h in root["hubs"]] == ["finance"]
    assert {c["permission"]: c["sources"] for c in root["hubs"][0]["capabilities"]} == {
        "manage_access": ["organization"], "use_hub": ["everyone"]}


def test_person_access_stays_in_scope(dep):
    gs, svc = dep.gs, dep.svc
    gs.grant("ann@x.org", "ops", "inventory", actor="test")
    view = svc.person_access(actor(DELEGATE), "ann@x.org")
    assert [h["hub"] for h in view["hubs"]] == ["finance"]
    assert view["hubs"][0]["capabilities"] == []
    gs.grant("gone@x.org", "finance", "use_hub", actor="test")
    _unavailable(gs, "gone@x.org")
    gone = svc.person_access(actor(DELEGATE), "gone@x.org", "finance")
    assert gone["blocked"] and gone["hubs"][0]["capabilities"] and gone["hubs"][0]["effective"] == []
    for who, subject, hub, status in ((DELEGATE, "ann@x.org", "ops", 403),
                                      ("ann@x.org", DELEGATE, None, 403),
                                      (ROOT, "*", None, 422)):
        with pytest.raises(Denied) as e:
            svc.person_access(actor(who), subject, hub)
        assert e.value.status == status


def test_person_access_hides_people_outside_a_delegates_agents(dep):
    """"Everyone signed in" in a hub the delegate manages must not expose a
    person who only has access elsewhere: no name, account state or role."""
    gs, svc = dep.gs, dep.svc
    gs.grant("carol@x.org", "ops", "inventory", actor="test")
    gs.upsert_identity(email="carol@x.org", owui_id="u-carol", display="Carol Secret")
    gs.grant("*", "finance", "use_hub", actor="test", carry_over_public=True)
    view = svc.person_access(actor(DELEGATE), "carol@x.org")
    assert view["known"] is False
    assert (view["display"], view["status"], view["blocked"], view["organization_admin"]) == (
        None, None, None, None)
    assert [(h["hub"], h["capabilities"]) for h in view["hubs"]] == [
        ("finance", [{"permission": "use_hub", "sources": ["everyone"]}])]
    # An organization administrator sees the person; so does a delegate once
    # the person holds a grant of their own in one of the delegate's agents.
    assert svc.person_access(actor(ROOT), "carol@x.org")["display"] == "Carol Secret"
    gs.grant("carol@x.org", "finance", "use_hub", actor="test")
    seen = svc.person_access(actor(DELEGATE), "carol@x.org")
    assert seen["known"] is True and seen["display"] == "Carol Secret"


def test_person_access_never_shows_an_outsiders_own_grants(dep):
    """An organization administrator with no grant in a delegate's agents is
    an outsider to that delegate: none of their own grants are listed."""
    gs, svc = dep.gs, dep.svc
    gs.grant("boss@x.org", "*", "manage_access", actor="test")
    view = svc.person_access(actor(DELEGATE), "boss@x.org")
    assert view["known"] is False and view["organization_admin"] is None
    assert all(h["capabilities"] == [] for h in view["hubs"])


