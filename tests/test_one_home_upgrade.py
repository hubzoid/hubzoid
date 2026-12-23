"""`hubzoid upgrade` and the op_0080 cleanup: nothing kept only in the
database is dropped before it is written into its file."""
from __future__ import annotations

import json
import time

import pytest
from sqlalchemy import create_engine, inspect, text
from typer.testing import CliRunner

from hubzoid import cli, migrations
from tests._alembic import migrate_to


def _to(engine, revision: str) -> None:
    """Bring a store to one revision (as a 2.0 development database is)."""
    migrate_to(engine, revision)


@pytest.fixture
def hub(tmp_path, monkeypatch):
    for key in ("DATABASE_URL", "HUBZOID_OPERATIONAL_DB", "HUBZOID_DEPLOYMENT_FILE", "HUBZOID_DATA_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HUBZOID_SECRET_KEY", "x" * 43 + "=")
    hub = tmp_path / "ops"
    (hub / ".hubzoid").mkdir(parents=True)
    (hub / "AGENTS.md").write_text("---\nname: Ops\n---\nbody")
    return hub


def _seed(hub):
    eng = create_engine(f"sqlite:///{hub / '.hubzoid' / 'hub.db'}")
    _to(eng, "op_0071")
    now = time.time()
    conf = {"version": 1, "identity": {"name": "Example Ops"}}
    with eng.begin() as c:
        c.execute(text("INSERT INTO hz_branding_revisions (id, deployment_id, digest, configuration_json, "
                       "theme_json, assets_json, validator_version, created_at) VALUES ('r1', 'd', 'sha256:1', "
                       ":c, 'null', '[]', 'v', :t)"), {"c": json.dumps(conf), "t": now})
        c.execute(text("INSERT INTO hz_branding_active (deployment_id, revision_id, generation) "
                       "VALUES ('d', 'r1', 1)"))
        c.execute(text("INSERT INTO hz_authoring_versions (id, hub_id, path, sha256, content, published_by, "
                       "published_at) VALUES ('v1', 'ops', 'AGENTS.md', 's', 'old text', 'u', :t)"), {"t": now})
    return eng


def test_the_cleanup_refuses_until_the_upgrade_wrote_everything_out(hub):
    eng = _seed(hub)
    with pytest.raises(RuntimeError, match="hubzoid upgrade"):
        migrations.upgrade(eng, "operational")
    assert "hz_branding_revisions" in inspect(eng).get_table_names()   # nothing dropped

    result = CliRunner().invoke(cli.app, ["upgrade", str(hub)])
    assert result.exit_code == 0, result.output
    doc = (hub / "hubzoid.yaml").read_text()
    assert "Example Ops" in doc and "brand:" in doc
    assert list((hub / ".hubzoid" / "exports" / "workspace-versions" / "ops").glob("*AGENTS.md"))
    tables = set(inspect(create_engine(f"sqlite:///{hub / '.hubzoid' / 'hub.db'}")).get_table_names())
    assert "hz_branding_revisions" not in tables and "hz_authoring_versions" not in tables
    assert "hz_branding_legal" in tables                              # each person's stays


def test_a_dry_run_changes_nothing(hub):
    eng = _seed(hub)
    result = CliRunner().invoke(cli.app, ["upgrade", str(hub), "--dry-run"])
    assert result.exit_code == 0 and "would:" in result.output
    assert not (hub / "hubzoid.yaml").exists()
    assert "hz_branding_revisions" in inspect(eng).get_table_names()


def test_a_fresh_database_needs_no_upgrade(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'new.db'}")
    migrations.upgrade(eng, "operational")
    assert migrations.current(eng, "operational") == "op_0102"


@pytest.mark.parametrize("revision", ["op_0073", "op_0080"])
def test_feedback_and_one_home_branches_join_without_losing_existing_rows(tmp_path, revision):
    eng = create_engine(f"sqlite:///{tmp_path / 'existing.db'}")
    _to(eng, revision)
    with eng.begin() as c:
        c.execute(text("INSERT INTO hz_feedback (id, hub_id, conversation_id, message_id, author_id, "
                       "rating, reason_ids, tags, revision, created_at, updated_at) "
                       "VALUES ('f', 'ops', 'c', 'm', 'u', 'up', '[]', '[]', 1, 1, 1)"))
        c.execute(text("INSERT INTO hz_grants (subject, hub, permission) "
                       "VALUES ('owner@example.org', 'ops', 'use_hub')"))
    migrations.upgrade(eng, "operational")
    assert migrations.current(eng, "operational") == "op_0102"
    tables = set(inspect(eng).get_table_names())
    assert "hz_feedback_tool_replies" in tables and "hz_branding_revisions" not in tables
    columns = {row["name"]: row for row in inspect(eng).get_columns("hz_feedback")}
    assert "target_kind" in columns and columns["conversation_id"]["nullable"]
    with eng.connect() as c:
        assert c.execute(text("SELECT rating FROM hz_feedback WHERE id='f'")).scalar_one() == "up"
        assert c.execute(text("SELECT subject FROM hz_grants")).scalar_one() == "owner@example.org"


def test_a_repository_with_its_own_agents_md_uses_the_gateway_manifest(tmp_path, monkeypatch):
    # A folder of hubs often has an AGENTS.md for coding agents: with a
    # gateway's data folder named, its hubs come from the manifest.
    from hubzoid import deployment

    for key in ("DATABASE_URL", "HUBZOID_OPERATIONAL_DB", "HUBZOID_DEPLOYMENT_FILE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HUBZOID_SECRET_KEY", "x" * 43 + "=")
    root = tmp_path / "repo"
    (root / "sales").mkdir(parents=True)
    (root / "AGENTS.md").write_text("Notes for coding agents.\n")
    (root / "sales" / "AGENTS.md").write_text("---\nname: Sales\n---\nbody")
    gw = root / "gateway-data"
    deployment.save(gw / "deployment.json", hubs=[dict(key="sales", name="Sales", path=str(root / "sales"),
                                                       model_id="sales", slug="sales")],
                    operational_url=f"sqlite:///{gw / 'op.db'}", public_url="https://hubs.example.org",
                    auth=True, name="Acme")
    result = CliRunner().invoke(cli.app, ["upgrade", str(root), "--data-dir", str(gw)])
    assert result.exit_code == 0, result.output
    doc = (root / "hubzoid.yaml").read_text()
    assert "- sales" in doc and "public_url: https://hubs.example.org" in doc and "name: Acme" in doc


def test_upgrade_reads_the_database_named_in_the_hubs_env(hub, tmp_path):
    """A hub whose database is named only in its .env: upgrade must use that
    one, and never make a new, empty file of its own (not even on a dry run)."""
    elsewhere = tmp_path / "store" / "op.db"
    elsewhere.parent.mkdir()
    eng = create_engine(f"sqlite:///{elsewhere}")
    _to(eng, "op_0100")
    (hub / ".env").write_text(f"DATABASE_URL=sqlite:///{elsewhere}\n")
    dry = CliRunner().invoke(cli.app, ["upgrade", str(hub), "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert not (hub / ".hubzoid" / "hub.db").exists()
    done = CliRunner().invoke(cli.app, ["upgrade", str(hub)])
    assert done.exit_code == 0, done.output
    assert migrations.current(eng, "operational") == "op_0102"
    assert not (hub / ".hubzoid" / "hub.db").exists()


@pytest.mark.parametrize("args", [["--dry-run"], []])
def test_upgrade_refuses_when_it_finds_no_database(hub, args):
    result = CliRunner().invoke(cli.app, ["upgrade", str(hub), *args])
    assert result.exit_code == 2 and "Found no operational database" in " ".join(result.output.split())
    assert not (hub / ".hubzoid" / "hub.db").exists()


@pytest.mark.parametrize("args", [["--dry-run"], []])
def test_upgrade_refuses_a_database_named_in_the_env_that_isnt_there(hub, tmp_path, args):
    (hub / ".env").write_text(f"DATABASE_URL=sqlite:///{tmp_path / 'mistyped.db'}\n")
    result = CliRunner().invoke(cli.app, ["upgrade", str(hub), *args])
    assert result.exit_code == 2 and "Found no operational database" in " ".join(result.output.split())
    assert not (tmp_path / "mistyped.db").exists()
