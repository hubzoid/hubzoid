"""The capability catalogue: registration, grouping, configuration status and
the authorization rules the Console relies on.

No model and no network: the two-hub SQLite deployment from
test_access_service, a throwaway registered capability and a fake tool.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging

import pytest
from agents.tool import FunctionTool
from agents.tool_context import ToolContext
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hubzoid import capabilities, config_secrets, deployment
from hubzoid.access import Identity, identity_scope
from hubzoid.access.guard import guard_tool
from hubzoid.access.service import Denied
from hubzoid.capabilities import Capability
from hubzoid.portal import build_router

from tests.test_access_service import (  # noqa: F401 — shared fixture and helpers
    DELEGATE,
    ROOT,
    actor,
    dep,
)

FAKE_SECRET = "sk-probe-VALUE-must-not-leak-4242"


@pytest.fixture
def register(monkeypatch):
    """Register throwaway capabilities for one test only."""
    monkeypatch.setattr(capabilities, "_registry", dict(capabilities._registry))
    monkeypatch.setattr(config_secrets, "_base_env", None)  # deployment layer = os.environ
    for key in ("HZ_PROBE_KEY", "HZ_PROBE_ON", "AWS_SECRET_NAME"):
        monkeypatch.delenv(key, raising=False)
    return capabilities.register


@pytest.fixture
def api(dep, monkeypatch):
    monkeypatch.setenv("HUBZOID_PORTAL_DEV", "1")
    app = FastAPI()
    app.include_router(build_router(dep.hub_dir))
    client = TestClient(app)

    def as_(subject):
        monkeypatch.setenv("HUBZOID_PORTAL_DEV_USER", subject)
        client.headers.update({"origin": "http://testserver"})
        return client

    dep.as_ = as_
    return dep


def _apply(client, subject, *ops):
    return client.post("/portal/api/access/apply", json=dict(
        subject=subject, hub="finance",
        operations=[dict(action=a, permission=p) for a, p in ops]))


def _by_id(entries):
    return {e["permission"]: e for e in entries}


def _invoke(tool, args: dict) -> str:
    raw = json.dumps(args)
    ctx = ToolContext(context=None, tool_name=tool.name, tool_call_id="t", tool_arguments=raw)
    return asyncio.run(tool.on_invoke_tool(ctx, raw))


# ---- catalogue ------------------------------------------------------------------

def test_catalogue_groups_every_kind_and_keeps_the_old_fields(dep):
    entries = dep.svc.catalog("finance")
    by = _by_id(entries)
    assert {p: e["group"] for p, e in by.items()} == {
        "use_hub": "hub", "curator": "tools", "jev": "tools", "share_public_links": "tools",
        "chat_dictation": "tools", "chat_read_aloud": "tools", "chat_web_search": "tools",
        "chat_model_compare": "tools",
        "workflows_view": "tools", "workflows_manage": "tools", "access_tools": "tools",
        "schedule_reports": "tools", "share_domain_links": "tools", "mcp_delegates": "tools",
        "ledger": "restricted", "payroll": "restricted", "manage_access": "admin",
        "suggest_learnings": "learning", "review_learnings": "learning", "review_conversations": "learning"}
    # Display order follows the drawer's groups (no empty Workflows group): the
    # agent's own use, then Learning, the agent's own tools, Administration and
    # Built-in tools last. Inside Built-in tools every row has a sub-heading:
    # Chat features, From chat, Sharing, Assistants, Workflows.
    assert [e["permission"] for e in entries] == [
        "use_hub", "suggest_learnings", "review_learnings", "review_conversations", "ledger", "payroll",
        "manage_access", "chat_dictation", "chat_read_aloud", "chat_web_search", "chat_model_compare",
        "curator", "access_tools", "share_public_links", "share_domain_links", "jev", "mcp_delegates",
        "workflows_view", "workflows_manage", "schedule_reports"]
    assert [by[p]["section"] for p in ("curator", "chat_dictation", "workflows_view", "access_tools",
                                       "share_public_links", "jev")] == [
        "from_chat", "chat", "workflows", "from_chat", "sharing", "assistants"]
    assert all(e["section"] for e in entries if e["group"] == "tools")
    assert by["review_conversations"]["sensitive"] is True
    assert by["review_conversations"]["delegate_grantable"] is False
    for e in entries:
        assert {"permission", "label", "description", "sensitive", "group", "surfaces", "status",
                "available", "default", "delegate_grantable", "obsolete"} <= set(e)
    assert by["curator"]["label"] == "Edit this agent from chat"
    assert by["manage_access"]["delegate_grantable"] is False
    # The legacy wrapper returns the same capabilities for migration and the CLI.
    assert [e["permission"] for e in deployment.permission_catalog(dep.dirs["finance"])] == [
        e["permission"] for e in entries]


def test_restricted_discovery_never_runs_the_module(dep, tmp_path):
    marker = tmp_path / "executed"
    (dep.dirs["finance"] / "restricted" / "boom.py").write_text(
        f"open({str(marker)!r}, 'w').write('ran')\nraise RuntimeError('boom at import')\n")
    boom = _by_id(dep.svc.catalog("finance"))["boom"]
    assert boom["group"] == "restricted" and boom["available"] is True
    assert not marker.exists()


def test_permissions_yaml_labels_restricted_but_cannot_change_builtins(dep, caplog):
    identity = dep.dirs["finance"] / "identity"
    identity.mkdir()
    (identity / "permissions.yaml").write_text(
        "curator:\n  label: Anyone may write\n  sensitive: true\n"
        "manage_access:\n  label: Just chat\n"
        "payroll:\n  label: Run payroll\n  sensitive: true\n")
    with caplog.at_level(logging.WARNING, logger="hubzoid.capabilities"):
        by = _by_id(dep.svc.catalog("finance"))
    assert by["curator"]["label"] == "Edit this agent from chat" and not by["curator"]["sensitive"]
    assert by["manage_access"]["label"] == "Agent manager"
    assert by["payroll"]["label"] == "Run payroll" and by["payroll"]["sensitive"]
    assert "built-in 'curator'" in caplog.text


# ---- an ordinary registered capability ----------------------------------------------

@pytest.mark.signup_open
def test_registered_capability_appears_is_granted_and_enforced_without_bespoke_code(api, register):
    probe = register(Capability(permission="zz_probe", label="Probe tool", group="tools",
                                description="A throwaway capability.", surfaces=("chat",)))
    client = api.as_(ROOT)
    catalog = _by_id(client.get("/portal/api/access", params={"hub": "finance"}).json()["permissions"])
    assert (catalog["zz_probe"]["group"], catalog["zz_probe"]["label"], catalog["zz_probe"]["available"]) == (
        "tools", "Probe tool", True)

    async def run(_ctx, _raw):
        return "ran"

    tool = guard_tool(FunctionTool(name="probe_tool", description="probe", params_json_schema={
        "type": "object", "properties": {}, "additionalProperties": True},
        on_invoke_tool=run, strict_json_schema=False), probe.permission, api.hub_dir)
    ann = Identity.make("ann@x.org", surface="owui")

    # Off by default: hidden and refused, whatever the model's arguments claim.
    with identity_scope(ann):
        assert tool.is_enabled() is False
        assert "access denied" in _invoke(tool, {"user": ROOT, "as": ROOT})
    assert _apply(client, "ann@x.org", ("grant", "zz_probe")).status_code == 200
    with identity_scope(ann):
        assert tool.is_enabled() is True
        assert _invoke(tool, {}) == "ran"
    # Granting it implies entry only, nothing unrelated.
    assert api.gs.permissions_for("ann@x.org", "finance") == {"use_hub", "zz_probe"}
    # Revocation holds on the next call with the same tool instance.
    assert _apply(client, "ann@x.org", ("revoke", "zz_probe")).status_code == 200
    with identity_scope(ann):
        assert tool.is_enabled() is False
        assert "access denied" in _invoke(tool, {})
    with identity_scope(Identity.make(ROOT, surface="slack-channel")):
        assert "access denied" in _invoke(tool, {})  # the surface gate still applies


# ---- configuration status -----------------------------------------------------------

@pytest.mark.signup_open
def test_configuration_status_is_by_name_and_never_exposes_values(api, register, monkeypatch, caplog):
    register(Capability(permission="zz_keyed", label="Keyed tool", group="tools",
                        requires=("HZ_PROBE_KEY",), missing="Probe key missing"))
    register(Capability(permission="zz_switched", label="Switched tool", group="tools",
                        enabled_by="HZ_PROBE_ON"))
    hub_env = api.dirs["finance"] / ".env"

    def status(pid):
        e = _by_id(api.svc.catalog("finance"))[pid]
        return e["available"], e["status"]

    assert status("zz_keyed") == (False, "Probe key missing")
    hub_env.write_text("HZ_PROBE_KEY=\n")
    assert status("zz_keyed") == (False, "Probe key missing")  # blank is absent
    hub_env.write_text(f"HZ_PROBE_KEY={FAKE_SECRET}\n")
    assert status("zz_keyed") == (True, "")
    hub_env.write_text("")
    monkeypatch.setenv("HZ_PROBE_KEY", FAKE_SECRET)  # the deployment layer
    assert status("zz_keyed") == (True, "")
    monkeypatch.delenv("HZ_PROBE_KEY")

    # A named hub secret is never fetched here: absent locally means "Not checked".
    def no_fetch(*_a, **_k):
        raise AssertionError("the catalogue must not fetch secrets")

    monkeypatch.setattr(config_secrets, "fetch", no_fetch)
    monkeypatch.setattr(config_secrets, "load_secret", no_fetch)
    hub_env.write_text("HUBZOID_HUB_SECRET_NAME=hub/finance\n")
    assert status("zz_keyed") == (None, "Not checked")

    assert status("zz_switched") == (True, "")
    hub_env.write_text("HZ_PROBE_ON=false\n")
    assert status("zz_switched") == (False, "Turned off for this agent")
    hub_env.write_text(f"HZ_PROBE_ON=true\nHZ_PROBE_KEY={FAKE_SECRET}\n")
    assert status("zz_switched") == (True, "")

    # An unconfigured capability can still be granted; it simply cannot run yet.
    hub_env.write_text("")
    client = api.as_(ROOT)
    assert _apply(client, "ann@x.org", ("grant", "zz_keyed")).status_code == 200
    hub_env.write_text(f"HZ_PROBE_KEY={FAKE_SECRET}\n")
    with caplog.at_level(logging.DEBUG):
        responses = [client.get("/portal/api/access", params={"hub": "finance"}).text,
                     client.get("/portal/api/permissions", params={"hub": "finance"}).text,
                     client.get("/portal/api/me").text]
    assert all(FAKE_SECRET not in r for r in responses)
    assert FAKE_SECRET not in caplog.text


# ---- defaults, delegates and obsolete grants ------------------------------------------

def test_defaults_never_include_a_sensitive_capability(register):
    with pytest.raises(ValueError, match="sensitive"):
        Capability(permission="zz_bad", label="Bad", group="tools", sensitive=True, default="included")
    with pytest.raises(ValueError):
        Capability(permission="zz_bad", label="Bad", group="settings")
    register(Capability(permission="zz_once", label="Once", group="tools"))
    with pytest.raises(ValueError, match="already registered"):
        register(Capability(permission="zz_once", label="Other", group="tools", sensitive=True))


@pytest.mark.signup_open
def test_delegate_cannot_grant_admin_only_or_included_capabilities(api, register):
    register(Capability(permission="zz_admin_only", label="Admin only", group="tools",
                        sensitive=True, delegate_grantable=False))
    register(Capability(permission="zz_included", label="Email me", group="tools",
                        default="included", requires=("HZ_PROBE_KEY",),
                        missing="Email not configured"))
    api.gs.grant(DELEGATE, "finance", "zz_admin_only", actor="test")
    assert api.svc.ceiling(actor(DELEGATE), "finance") == {"use_hub", "ledger"}
    assert "zz_admin_only" not in api.svc.grantable(actor(DELEGATE))["finance"]

    r = _apply(api.as_(DELEGATE), "ann@x.org", ("grant", "zz_admin_only"))
    # The delegate holds it, so the refusal says admins only, not "not yours".
    assert r.status_code == 403 and r.json()["code"] == "outside_ceiling"
    assert "Only organization administrators can grant or remove Admin only (zz_admin_only)" in r.json()["detail"]
    assert "Outside your access" not in r.json()["detail"]
    assert not api.gs.can("ann@x.org", "finance", "zz_admin_only")
    assert _apply(api.as_(ROOT), "ann@x.org", ("grant", "zz_admin_only")).status_code == 200

    included = _by_id(api.svc.catalog("finance"))["zz_included"]
    assert (included["default"], included["available"], included["status"]) == (
        "included", False, "Email not configured")
    with pytest.raises(Denied) as e:
        api.svc.apply_access_change(actor(ROOT), "bob@x.org", "finance", [("grant", "zz_included")])
    assert (e.value.status, e.value.code) == (422, "included")
    assert "zz_included" not in api.svc.ceiling(actor(ROOT), "finance")


def test_obsolete_grants_stay_visible_and_removable_but_never_grantable(api):
    api.gs.grant("ann@x.org", "finance", "ledger", actor="test")
    api.gs.grant("ann@x.org", "finance", "old_tool", actor="test")
    client = api.as_(ROOT)
    body = client.get("/portal/api/access", params={"hub": "finance"}).json()
    old = _by_id(body["permissions"])["old_tool"]
    assert (old["obsolete"], old["available"], old["group"], old["status"]) == (
        True, False, "obsolete", "No longer available")
    assert "old_tool" in next(r for r in body["rows"] if r["subject"] == "ann@x.org")["perms"]

    assert _apply(client, "bob@x.org", ("grant", "old_tool")).status_code == 422
    # A delegate who does not hold it cannot remove it.
    assert _apply(api.as_(DELEGATE), "ann@x.org", ("revoke", "old_tool")).status_code == 403
    assert _apply(api.as_(ROOT), "ann@x.org", ("revoke", "old_tool")).status_code == 200
    assert api.gs.permissions_for("ann@x.org", "finance") == {"use_hub", "ledger"}
    assert "old_tool" not in _by_id(api.svc.catalog("finance"))


def test_connector_apps_appear_as_sensitive_hubzoid_tools(tmp_path, monkeypatch):
    """A connector offered in the agent gives connector_<id>; the catalogue
    shows it in the Connectors group, sensitive, without a bespoke UI row."""
    from tests import connect_helpers as h

    hub = tmp_path / "sales"
    hub.mkdir()
    (hub / "AGENTS.md").write_text("---\nname: sales\n---\nbody")
    db = tmp_path / "webui.db"
    h.seed_owui(db, users=[], secret="cap-secret", servers=[
        {"id": "gmail", "name": "Gmail", "url": "https://gmail-mcp.example.org/mcp"}])
    h.owui_env(monkeypatch, db, "cap-secret")
    h.isolated_store(tmp_path, monkeypatch)
    from hubzoid import connectors

    monkeypatch.setattr(connectors, "existing_engine", lambda hub_dir: connectors.engine(hub_dir))
    rows = {r["permission"]: r for r in capabilities.catalog(hub)}
    gmail = rows["connector_gmail"]
    assert gmail["group"] == "connectors" and gmail["sensitive"] is True
    assert "use_hub" in rows and rows["use_hub"]["group"] == "hub"


# ---- sections, probes and switches ---------------------------------------------------

def test_sections_order_rows_inside_their_group(api, register):
    register(Capability(permission="zz_a_flow", label="Flow", group="tools", section="workflows"))
    register(Capability(permission="zz_b_door", label="Door", group="tools", section="sharing"))
    register(Capability(permission="zz_z_plain", label="Plain", group="tools"))
    entries = api.svc.catalog("finance")
    tools = [e["permission"] for e in entries if e["group"] == "tools"]
    # Unsectioned rows first, then each section in SECTIONS order.
    assert tools.index("zz_z_plain") < tools.index("zz_b_door") < tools.index("zz_a_flow")
    # Inside a section, registration order, not the id.
    register(Capability(permission="zz_0_later", label="Later", group="tools", section="workflows"))
    tools = [e["permission"] for e in api.svc.catalog("finance") if e["group"] == "tools"]
    assert tools.index("zz_a_flow") < tools.index("zz_0_later")
    by = _by_id(entries)
    assert (by["zz_a_flow"]["section"], by["zz_b_door"]["section"], by["zz_z_plain"]["section"]) == (
        "workflows", "sharing", "")
    assert all("section" in e for e in entries)  # every kind of row carries the key
    with pytest.raises(ValueError, match="section"):
        Capability(permission="zz_bad_section", label="Bad", group="tools", section="nope")


def test_probe_says_why_a_capability_cannot_run_in_this_hub(api, register):
    def broken(_hub):
        raise RuntimeError("probe failed")

    asked = []
    register(Capability(permission="zz_probed", label="P", group="tools",
                        probe=lambda hub: "No workflows in this agent"))
    register(Capability(permission="zz_probe_ok", label="P", group="tools",
                        probe=lambda hub: asked.append(hub) or ""))
    register(Capability(permission="zz_probe_err", label="P", group="tools", probe=broken))
    register(Capability(permission="zz_probe_off", label="P", group="tools",
                        enabled_by="HZ_PROBE_ON", probe=lambda hub: "never asked"))
    (api.dirs["finance"] / ".env").write_text("HZ_PROBE_ON=false\n")
    by = _by_id(api.svc.catalog("finance"))
    status = {k: (by[k]["available"], by[k]["status"])
              for k in ("zz_probed", "zz_probe_ok", "zz_probe_err", "zz_probe_off")}
    assert status == {
        "zz_probed": (False, "No workflows in this agent"),
        "zz_probe_ok": (True, ""),
        "zz_probe_err": (None, "Not checked"),
        "zz_probe_off": (False, "Turned off for this agent"),  # the switch wins; probe not asked
    }
    assert asked and asked[0] == api.dirs["finance"]


def test_any_named_switch_turns_a_capability_off(api, register):
    cap = register(Capability(permission="zz_two", label="Two", group="tools",
                              enabled_by=("HZ_PROBE_ON", "HZ_PROBE_KEY")))
    hub_env = api.dirs["finance"] / ".env"
    assert _by_id(api.svc.catalog("finance"))["zz_two"]["available"] is True
    hub_env.write_text("HZ_PROBE_KEY=off\n")
    assert _by_id(api.svc.catalog("finance"))["zz_two"]["status"] == "Turned off for this agent"
    assert capabilities.switched_off(cap, {"HZ_PROBE_ON": "false"})
    assert capabilities.switched_off(cap, {"HZ_PROBE_ON": "true", "HZ_PROBE_KEY": "0"})
    assert not capabilities.switched_off(cap, {"HZ_PROBE_ON": "true"})
    assert not capabilities.switched_off(cap, {})


@pytest.mark.signup_open
def test_guard_tool_can_carry_its_own_surface_rule(api, register):
    cap = register(Capability(permission="zz_surf", label="Surf", group="tools"))
    assert _apply(api.as_(ROOT), "ann@x.org", ("grant", "zz_surf")).status_code == 200

    async def run(_ctx, _raw):
        return "ran"

    ft = FunctionTool(name="surf_tool", description="s", params_json_schema={
        "type": "object", "properties": {}, "additionalProperties": True},
        on_invoke_tool=run, strict_json_schema=False)
    default = guard_tool(ft, cap.permission, api.hub_dir)
    own = guard_tool(ft, cap.permission, api.hub_dir, surfaces=frozenset({"whatsapp"}))
    with identity_scope(Identity.make("ann@x.org", surface="whatsapp")):
        assert own.is_enabled() is True and _invoke(own, {}) == "ran"
        assert default.is_enabled() is False  # not a restricted-tool surface by default
    with identity_scope(Identity.make("ann@x.org", surface="owui")):
        assert own.is_enabled() is False and "access denied" in _invoke(own, {})
        assert default.is_enabled() is True


@pytest.mark.signup_open
def test_visible_map_decides_each_distinct_check_once(api, register, monkeypatch):
    from hubzoid.access import guard

    cap = register(Capability(permission="zz_many", label="Many", group="tools"))

    async def run(_ctx, _raw):
        return "ran"

    def tool(name):
        return FunctionTool(name=name, description="t", params_json_schema={
            "type": "object", "properties": {}, "additionalProperties": True},
            on_invoke_tool=run, strict_json_schema=False)

    shared_calls = []

    def shared(*_a, **_k):
        shared_calls.append(1)
        return False

    shared.hubzoid_permission = "zz_custom"
    registry = {f"t{i}": guard_tool(tool(f"t{i}"), cap.permission, api.hub_dir) for i in range(4)}
    registry["plain"] = tool("plain")
    registry["c1"] = dataclasses.replace(tool("c1"), is_enabled=shared)
    registry["c2"] = dataclasses.replace(tool("c2"), is_enabled=shared)
    calls = []
    real = guard.decide
    monkeypatch.setattr(guard, "decide", lambda *a, **k: calls.append(a[2]) or real(*a, **k))
    assert _apply(api.as_(ROOT), "ann@x.org", ("grant", "zz_many")).status_code == 200
    with identity_scope(Identity.make("ann@x.org", surface="owui")):
        shown = guard.visible_map(registry)
    assert shown == {"t0": True, "t1": True, "t2": True, "t3": True, "plain": True,
                     "c1": False, "c2": False}
    assert calls == ["zz_many"] and len(shared_calls) == 1
    with identity_scope(Identity.make("bob@x.org", surface="owui")):
        assert not any(guard.visible_map(registry)[f"t{i}"] for i in range(4))
