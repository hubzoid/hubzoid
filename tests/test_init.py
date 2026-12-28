"""Tests for `hubzoid init` scaffolding behavior (Item 1 of the deployment plan).

Covers:
  - Default hub name (`demo-hub`).
  - The starter: every folder, a small sample, and the retired --template flag.
  - Agents-repo wrapper: parent files written only when parent is fresh.
  - Idempotency: re-running does not overwrite, does not error.
  - The fresh-parent heuristic.
  - `--force` overrides hub-folder skips.
  - `hubzoid init .` skips the parent-wrapper logic (in-place mode).
"""
from __future__ import annotations

from pathlib import Path
import subprocess

import pytest
from typer.testing import CliRunner

from hubzoid.cli import _parent_looks_fresh, app

runner = CliRunner()


def _only_run(run):
    """A stand-in for the `subprocess` a module sees, so no other module gets the fake."""
    import subprocess as real
    import types
    return types.SimpleNamespace(**{**vars(real), "run": run})


def _run_init(tmp_path: Path, *args: str):
    """Invoke `hubzoid init` with cwd set to tmp_path."""
    import os

    cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        return runner.invoke(app, ["init", *args])
    finally:
        os.chdir(cwd)


# ---------------------------------------------------------------------------
# Parent-freshness heuristic
# ---------------------------------------------------------------------------
def test_fresh_parent_when_empty(tmp_path):
    assert _parent_looks_fresh(tmp_path, ignore="anything")


def test_fresh_parent_with_only_dotfiles(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".DS_Store").touch()
    (tmp_path / ".venv").mkdir()
    assert _parent_looks_fresh(tmp_path, ignore="ignored")


def test_fresh_parent_with_readme_and_requirements(tmp_path):
    (tmp_path / "README.md").write_text("# project\n")
    (tmp_path / "requirements.txt").write_text("flask\n")
    (tmp_path / "LICENSE").write_text("Apache-2.0\n")
    assert _parent_looks_fresh(tmp_path, ignore="ignored")


def test_not_fresh_when_sibling_hub_exists(tmp_path):
    (tmp_path / "devops-agent").mkdir()
    (tmp_path / "devops-agent" / "AGENTS.md").touch()
    assert not _parent_looks_fresh(tmp_path, ignore="new-hub")


def test_not_fresh_when_random_folder_exists(tmp_path):
    (tmp_path / "src").mkdir()
    assert not _parent_looks_fresh(tmp_path, ignore="ignored")


def test_fresh_when_only_the_target_hub_exists(tmp_path):
    (tmp_path / "demo-hub").mkdir()
    # The hub we are about to create is ignored from the freshness check.
    assert _parent_looks_fresh(tmp_path, ignore="demo-hub")


# ---------------------------------------------------------------------------
# Init: default name + hub folder content
# ---------------------------------------------------------------------------
def test_init_writes_the_starter_with_every_folder(tmp_path):
    """Default `hubzoid init`: a small starter (a rule to edit, a check that the
    edit worked) and every folder Hubzoid reads, empty ones kept with .gitkeep."""
    res = _run_init(tmp_path)
    assert res.exit_code == 0, res.output
    hub = tmp_path / "demo-hub"
    for rel in ("AGENTS.md", ".env", "README.md", ".gitignore", "knowledge/house-rules.md",
                "evals/refund-window.md", "connectors/.mcp.json"):
        assert (hub / rel).is_file(), rel
    for folder in ("skills", "agents", "tools_local", "workflows", "schedule", "raw_data"):
        assert [p.name for p in (hub / folder).iterdir()] == [".gitkeep"], folder
    assert "fictional" in (hub / "AGENTS.md").read_text()
    assert (hub / "AGENTS.md").read_text().startswith("---\n")  # frontmatter, no fixed name
    assert "name:" not in (hub / "AGENTS.md").read_text().split("---")[1]
    assert "30 days" in (hub / "knowledge" / "house-rules.md").read_text()
    assert "$500" in (hub / "knowledge" / "house-rules.md").read_text()  # USD, as product defaults say
    assert "refund 40 days" in res.output
    for repo in ("software-factory-hub", "order-desk-hub", "customer-desk-hub", "engineering-desk-hub"):
        assert f"github.com/hubzoid/{repo}" in res.output
    assert "Engineering Desk" in res.output and "gitzoid" not in res.output.lower()  # renamed 25 Oct 2026


def test_the_starter_loads_as_a_hub(tmp_path):
    from hubzoid.evals import cases
    from hubzoid.loaders import agents as agents_loader
    from hubzoid.loaders import knowledge as knowledge_loader

    assert _run_init(tmp_path, "hub").exit_code == 0
    hub = tmp_path / "hub"
    main = agents_loader.load_main(hub)
    assert main.spec.description and len(main.spec.suggestions) == 3
    assert {k.name for k in knowledge_loader.load_all(hub)} == {"house-rules"}
    assert [c.name for c in cases.discover(hub)] == ["refund-window"]


@pytest.mark.parametrize("name", ["operations", "minimal", "demo", "watchtower", "gitzoid", "no-such-template"])
def test_a_template_flag_says_where_it_went_and_creates_nothing(tmp_path, name):
    res = _run_init(tmp_path, "x", "--template", name)
    assert res.exit_code == 2
    assert "no longer bundles templates" in res.output and "Nothing was created" in res.output
    assert not (tmp_path / "x").exists() and not (tmp_path / "requirements.txt").exists()
    if name == "gitzoid":
        assert "now the Engineering Desk" in res.output
        assert "git clone https://github.com/hubzoid/engineering-desk-hub engineering-desk" in res.output
        assert "gitzoid-hub" not in res.output
    elif name != "no-such-template":
        assert "tree/v2.0.1/hubzoid/templates/" + name in res.output
    short = _run_init(tmp_path, "y", "-t", name)
    assert short.exit_code == 2 and not (tmp_path / "y").exists()


def test_help_lists_no_templates(tmp_path):
    res = runner.invoke(app, ["init", "--help"])
    assert res.exit_code == 0
    for name in ("operations", "minimal", "watchtower", "gitzoid", "--template"):
        assert name not in res.output


# ---------------------------------------------------------------------------
# Init: agents-repo wrapper at parent level
# ---------------------------------------------------------------------------
def test_init_writes_wrapper_when_parent_is_fresh(tmp_path):
    _run_init(tmp_path, "devops-agent")
    assert (tmp_path / "requirements.txt").is_file()
    assert (tmp_path / ".gitignore").is_file()
    assert (tmp_path / "README.md").is_file()
    reqs = (tmp_path / "requirements.txt").read_text()
    assert "hubzoid==" in reqs


def test_init_skips_wrapper_when_parent_is_dirty(tmp_path):
    # Pre-existing sibling folder makes the parent look non-fresh.
    (tmp_path / "src").mkdir()
    _run_init(tmp_path, "devops-agent")
    assert not (tmp_path / "requirements.txt").exists()
    assert not (tmp_path / ".gitignore").exists()
    # README.md was not there to begin with and should not have been added.
    assert not (tmp_path / "README.md").exists()


def test_init_second_run_does_not_overwrite_wrapper(tmp_path):
    _run_init(tmp_path, "devops-agent")
    custom = "# my edits\n"
    (tmp_path / "README.md").write_text(custom)
    (tmp_path / "requirements.txt").write_text("hubzoid==99.0.0\n")

    # Second hub. README and requirements should be preserved verbatim.
    res = _run_init(tmp_path, "support-agent")
    assert res.exit_code == 0, res.output
    assert (tmp_path / "support-agent" / "AGENTS.md").is_file()
    assert (tmp_path / "README.md").read_text() == custom
    assert "99.0.0" in (tmp_path / "requirements.txt").read_text()


def test_init_multi_hub_layout(tmp_path):
    """Multi-hub: multiple `hubzoid init` calls yield sibling hubs."""
    _run_init(tmp_path, "devops-agent")
    _run_init(tmp_path, "support-agent")
    _run_init(tmp_path, "research-agent")
    for name in ("devops-agent", "support-agent", "research-agent"):
        assert (tmp_path / name / "AGENTS.md").is_file()
    # Wrapper written exactly once.
    assert (tmp_path / "requirements.txt").is_file()


# ---------------------------------------------------------------------------
# Idempotency + --force
# ---------------------------------------------------------------------------
def test_init_idempotent_on_existing_hub(tmp_path):
    _run_init(tmp_path, "devops-agent")
    agents_md = (tmp_path / "devops-agent" / "AGENTS.md").read_text()
    # Add a custom edit; second init should NOT overwrite it.
    (tmp_path / "devops-agent" / "AGENTS.md").write_text("# my custom prompt\n")
    res = _run_init(tmp_path, "devops-agent")
    assert res.exit_code == 0, res.output
    assert (tmp_path / "devops-agent" / "AGENTS.md").read_text() == "# my custom prompt\n"
    assert "# my custom prompt" not in agents_md  # sanity: edits diverged from template


def test_init_force_overwrites_hub_files(tmp_path):
    _run_init(tmp_path, "devops-agent")
    (tmp_path / "devops-agent" / "AGENTS.md").write_text("# stale\n")
    res = _run_init(tmp_path, "devops-agent", "--force")
    assert res.exit_code == 0, res.output
    assert (tmp_path / "devops-agent" / "AGENTS.md").read_text().startswith("---")


# ---------------------------------------------------------------------------
# In-place mode (legacy `hubzoid init .`)
# ---------------------------------------------------------------------------
def test_init_dot_skips_parent_wrapper(tmp_path):
    """`hubzoid init .` scaffolds into cwd and does NOT touch the parent."""
    res = _run_init(tmp_path, ".")
    assert res.exit_code == 0, res.output
    assert (tmp_path / "AGENTS.md").is_file()
    # parent of tmp_path is the pytest tmp root; we must not write there.
    assert not (tmp_path.parent / "requirements.txt").exists()


def test_new_hub_gets_a_random_bridge_key(tmp_path):
    r1 = _run_init(tmp_path, "one")
    r2 = _run_init(tmp_path, "two")
    assert r1.exit_code == 0 and r2.exit_code == 0

    def key(name):
        for line in (tmp_path / name / ".env").read_text().splitlines():
            if line.startswith("BRIDGE_API_KEYS="):
                return line.split("=", 1)[1].split()[0]
        return None

    assert key("one") and key("one") != "dev"
    assert key("one") != key("two")
    assert ((tmp_path / "one" / ".env").stat().st_mode & 0o777) == 0o600


def test_init_explicit_codex_model_and_existing_model_preserved(tmp_path):
    first = _run_init(tmp_path, "codex-hub", "--model", "codex-local")
    assert first.exit_code == 0, first.output
    env = tmp_path / "codex-hub" / ".env"
    assert "\nMODEL=codex-local\n" in env.read_text()
    old = env.read_bytes()
    again = _run_init(tmp_path, "codex-hub", "--model", "claude-local")
    assert again.exit_code == 0
    assert env.read_bytes() == old


def test_first_runtime_selection(monkeypatch):
    import hubzoid.cli as cli
    monkeypatch.setattr(cli, "_available_local_models", lambda: ["codex-local"])
    assert cli._choose_initial_model() == "codex-local"
    monkeypatch.setattr(cli, "_available_local_models", lambda: [])
    assert cli._choose_initial_model() is None
    monkeypatch.setattr(cli, "_available_local_models", lambda: ["claude-local", "codex-local"])
    monkeypatch.setattr(cli.typer, "prompt", lambda *a, **kw: 2)
    assert cli._choose_initial_model() == "codex-local"


# ---------------------------------------------------------------------------
# A model for a new hub: a signed-in CLI, a pasted key, or the default
# ---------------------------------------------------------------------------
def _interactive(monkeypatch, *, local=(), answers=()):
    """A terminal session: `local` signed-in CLIs, `answers` typed at prompts."""
    import hubzoid.cli as cli

    replies = list(answers)
    asked = []

    def prompt(text, **kw):
        asked.append((text, kw))
        return replies.pop(0)

    monkeypatch.setattr(cli, "_interactive", lambda: True)
    monkeypatch.setattr(cli, "_available_local_models", lambda: list(local))
    monkeypatch.setattr(cli.typer, "prompt", prompt)
    return asked


def _env(hub):
    return (hub / ".env").read_text()


@pytest.mark.parametrize("key,setting,model", [
    ("sk-or-v1-" + "a" * 40, "OPENROUTER_API_KEY", "openrouter/anthropic/claude-haiku-4.5"),
    ("sk-ant-api03-" + "b" * 40, "ANTHROPIC_API_KEY", "anthropic/claude-haiku-4-5"),
    ("sk-proj-" + "c" * 40, "OPENAI_API_KEY", "openai/gpt-4o-mini"),
])
def test_a_pasted_key_is_saved_for_its_provider(tmp_path, monkeypatch, key, setting, model):
    asked = _interactive(monkeypatch, answers=[key])
    res = _run_init(tmp_path, "hub")
    assert res.exit_code == 0, res.output
    env = _env(tmp_path / "hub")
    assert f"\nMODEL={model}\n{setting}={key}\n" in env
    assert "\nMODEL=claude-local" not in env
    assert ((tmp_path / "hub" / ".env").stat().st_mode & 0o777) == 0o600
    assert key not in res.output                      # never echoed
    assert asked[0][1].get("hide_input") is True
    assert "Check the model" not in res.output


def test_an_unrecognised_key_asks_for_the_provider(tmp_path, monkeypatch):
    _interactive(monkeypatch, answers=["xk-" + "d" * 40, 2])
    res = _run_init(tmp_path, "hub")
    assert res.exit_code == 0, res.output
    assert "\nMODEL=anthropic/claude-haiku-4-5\nANTHROPIC_API_KEY=xk-" in _env(tmp_path / "hub")


def test_a_subscription_token_or_malformed_key_is_refused(tmp_path, monkeypatch):
    _interactive(monkeypatch, answers=["sk-ant-oat01-" + "e" * 40, "not a key # x", ""])
    res = _run_init(tmp_path, "hub")
    assert res.exit_code == 0, res.output
    out = " ".join(res.output.split())
    assert "subscription token" in out and "does not look like an API key" in out
    env = _env(tmp_path / "hub")
    assert "\nMODEL=claude-local" in env and "e" * 40 not in env and "not a key" not in env


def test_skipping_keeps_the_default_model(tmp_path, monkeypatch):
    _interactive(monkeypatch, answers=[""])
    res = _run_init(tmp_path, "hub")
    assert res.exit_code == 0, res.output
    assert "\nMODEL=claude-local" in _env(tmp_path / "hub")
    assert "Check the model" in res.output


def test_a_signed_in_cli_needs_no_key(tmp_path, monkeypatch):
    asked = _interactive(monkeypatch, local=["claude-local"])
    res = _run_init(tmp_path, "hub")
    assert res.exit_code == 0, res.output
    assert asked == []
    assert "\nMODEL=claude-local\n" in _env(tmp_path / "hub")


def test_an_explicit_model_is_never_prompted_for(tmp_path, monkeypatch):
    asked = _interactive(monkeypatch)
    res = _run_init(tmp_path, "hub", "--model", "openai/gpt-4o-mini")
    assert res.exit_code == 0, res.output
    assert asked == [] and "\nMODEL=openai/gpt-4o-mini\n" in _env(tmp_path / "hub")


def test_non_interactive_init_neither_probes_nor_prompts(tmp_path, monkeypatch):
    import hubzoid.cli as cli

    monkeypatch.setattr(cli, "_available_local_models", lambda: pytest.fail("probed"))
    monkeypatch.setattr(cli.typer, "prompt", lambda *a, **k: pytest.fail("prompted"))
    res = _run_init(tmp_path, "hub")       # CliRunner's stdin is not a terminal
    assert res.exit_code == 0, res.output
    assert "\nMODEL=claude-local" in _env(tmp_path / "hub")
    assert "hubzoid init` in a terminal" in _env(tmp_path / "hub")


@pytest.mark.parametrize("stop", ["abort", "interrupt", "eof"])
def test_stopping_at_the_key_question_saves_nothing_and_the_next_run_asks_again(tmp_path, monkeypatch, stop):
    """Ctrl-C (or Ctrl-D) at the question leaves no half-made hub, so running
    the same command again asks again instead of keeping MODEL=claude-local."""
    import click
    import hubzoid.cli as cli

    _interactive(monkeypatch)
    error = {"abort": click.exceptions.Abort(), "interrupt": KeyboardInterrupt(), "eof": EOFError()}[stop]

    def interrupted(text, **kw):
        raise error

    monkeypatch.setattr(cli.typer, "prompt", interrupted)
    res = _run_init(tmp_path, "hub")
    assert res.exit_code == 130, res.output
    assert "Nothing was saved" in res.output and "Traceback" not in res.output
    assert list(tmp_path.iterdir()) == []

    asked = _interactive(monkeypatch, answers=["sk-or-v1-" + "a" * 40])
    res = _run_init(tmp_path, "hub")
    assert res.exit_code == 0, res.output
    assert asked and "\nOPENROUTER_API_KEY=sk-or-v1-" in _env(tmp_path / "hub")


def test_ctrl_d_at_the_real_key_prompt_saves_nothing(tmp_path, monkeypatch):
    """The real prompt, not a stand-in: typer's prompt ends in click's Abort
    when the input ends, as it does on Ctrl-C or Ctrl-D in a terminal."""
    import hubzoid.cli as cli

    monkeypatch.setattr(cli, "_interactive", lambda: True)
    monkeypatch.setattr(cli, "_available_local_models", lambda: [])
    monkeypatch.chdir(tmp_path)
    res = runner.invoke(app, ["init", "hub"], input="")
    assert res.exit_code == 130, res.output
    assert "Nothing was saved" in res.output and "Traceback" not in res.output
    assert list(tmp_path.iterdir()) == []


def test_a_pasted_key_in_a_cloned_hub_is_kept_out_of_git(tmp_path, monkeypatch):
    """A hub cloned without .env, whose .gitignore doesn't list it: init adds
    .env there before saving the key, and keeps every other line."""
    hub = tmp_path / "hub"
    hub.mkdir()
    (hub / "AGENTS.md").write_text("# hub\n")
    (hub / ".gitignore").write_text("node_modules/\n")
    _interactive(monkeypatch, answers=["sk-or-v1-" + "a" * 40])
    res = _run_init(tmp_path, "hub")
    assert res.exit_code == 0, res.output
    assert (hub / ".gitignore").read_text().splitlines()[0] == "node_modules/"
    assert ".env" in (hub / ".gitignore").read_text().splitlines()
    assert "so git leaves the key out" in " ".join(res.output.split())


def test_a_git_repo_that_already_ignores_env_is_left_alone(tmp_path, monkeypatch):
    import subprocess

    hub = tmp_path / "hub"
    hub.mkdir()
    (hub / "AGENTS.md").write_text("# hub\n")
    (hub / ".gitignore").write_text("node_modules/\n")          # the hub's own doesn't list it
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text(".env\n")              # the repo's, above the hub, does
    _interactive(monkeypatch, answers=["sk-or-v1-" + "a" * 40])
    res = _run_init(tmp_path, "hub")
    assert res.exit_code == 0, res.output
    assert "git leaves the key out" not in res.output
    assert (hub / ".gitignore").read_text() == "node_modules/\n"


def _git_repo(path):
    import subprocess

    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@example.org"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "t"], check=True)


def test_a_key_is_never_saved_into_a_env_git_tracks(tmp_path, monkeypatch):
    """A repo that committed .env, deleted here: adding it to .gitignore
    wouldn't untrack it, so the key isn't saved at all."""
    import subprocess

    _git_repo(tmp_path)
    hub = tmp_path / "hub"
    hub.mkdir()
    (hub / "AGENTS.md").write_text("# hub\n")
    (hub / ".env").write_text("MODEL=claude-local\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "hub/.env", "hub/AGENTS.md"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-qm", "hub", "--no-gpg-sign"], check=True)
    (hub / ".env").unlink()
    _interactive(monkeypatch, answers=["sk-or-v1-" + "a" * 40])
    res = _run_init(tmp_path, "hub")
    assert res.exit_code == 0, res.output
    out = " ".join(res.output.split())
    assert "key was not saved: git tracks .env" in out
    assert "sk-or-v1-" not in _env(hub) and "\nMODEL=claude-local" in _env(hub)
    # The random /v1 API key stays out too, and init says what that means.
    assert "\nBRIDGE_API_KEYS=" not in _env(hub) and "public key 'dev'" in out


def test_a_folder_git_does_not_answer_for_gets_no_key(tmp_path, monkeypatch):
    """A `.git` git can't read (here a broken gitfile; elsewhere a repo of
    another user, or a timeout) is not taken as "not in git"."""
    (tmp_path / ".git").write_text("gitdir: /nowhere\n")
    hub = tmp_path / "hub"
    hub.mkdir()
    (hub / "AGENTS.md").write_text("# hub\n")
    (hub / ".gitignore").write_text(".env\n")
    _interactive(monkeypatch, answers=["sk-or-v1-" + "a" * 40])
    res = _run_init(tmp_path, "hub")
    assert res.exit_code == 0, res.output
    assert "git didn't answer whether it tracks .env" in " ".join(res.output.split())
    assert "sk-or-v1-" not in _env(hub)


def test_a_cloned_hub_in_git_gets_env_ignored_before_the_key_is_saved(tmp_path, monkeypatch):
    import subprocess

    _git_repo(tmp_path)
    hub = tmp_path / "hub"
    hub.mkdir()
    (hub / "AGENTS.md").write_text("# hub\n")
    (hub / ".gitignore").write_bytes(b"node_modules/")              # no newline at the end
    _interactive(monkeypatch, answers=["sk-or-v1-" + "a" * 40])
    res = _run_init(tmp_path, "hub")
    assert res.exit_code == 0, res.output
    assert (hub / ".gitignore").read_bytes().startswith(b"node_modules/\n# The hub's keys")
    assert subprocess.run(["git", "-C", str(hub), "check-ignore", "-q", ".env"]).returncode == 0
    assert "OPENROUTER_API_KEY=sk-or-v1-" in _env(hub)


def test_a_linked_gitignore_is_left_alone_and_the_key_not_saved(tmp_path, monkeypatch):
    hub = tmp_path / "hub"
    hub.mkdir()
    (hub / "AGENTS.md").write_text("# hub\n")
    other = tmp_path / "other.txt"
    other.write_text("keep me\n")
    (hub / ".gitignore").symlink_to(other)
    _interactive(monkeypatch, answers=["sk-or-v1-" + "a" * 40])
    res = _run_init(tmp_path, "hub")
    assert res.exit_code == 0, res.output
    assert other.read_text() == "keep me\n" and "sk-or-v1-" not in _env(hub)
    assert "is a link" in " ".join(res.output.split())


@pytest.mark.parametrize("text, ignored", [
    (".env\n", True), ("!.env\n*.env\n", True), (".*\n", True), ("**/.env\n", True), ("/.env\n", True),
    (".env\n!.env\n", False), (".env\n!.*\n", False), ("node_modules/\n", False),
    (".env/\n", False), ("config/.env\n", False), ("# .env\n", False),
])
def test_outside_git_the_last_rule_that_matches_env_wins(text, ignored):
    import hubzoid.cli as cli

    assert cli._ignores_env(text) is ignored


def test_force_never_writes_a_starter_file_through_a_link(tmp_path):
    hub = tmp_path / "hub"
    hub.mkdir()
    other = tmp_path / "other.txt"
    other.write_text("keep me\n")
    (hub / ".gitignore").symlink_to(other)
    (hub / "README.md").symlink_to(tmp_path / "missing.md")       # a dangling link isn't followed either
    res = _run_init(tmp_path, "hub", "--force")
    assert res.exit_code == 0, res.output
    assert other.read_text() == "keep me\n" and not (tmp_path / "missing.md").exists()


def test_force_replaces_env_with_a_private_file(tmp_path, monkeypatch):
    import os
    import stat

    hub = tmp_path / "hub"
    hub.mkdir()
    env = hub / ".env"
    env.write_text("MODEL=openai/gpt-4o-mini\n")
    env.chmod(0o644)
    linked = tmp_path / "hardlink"
    os.link(env, linked)
    res = _run_init(tmp_path, "hub", "--force")
    assert res.exit_code == 0, res.output
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    assert linked.read_text() == "MODEL=openai/gpt-4o-mini\n"        # the other name isn't rewritten
    assert not list(hub.glob(".hubzoid-write-*")) and not list(hub.glob("..env*"))


def test_force_writes_env_where_the_hubs_env_rule_covers_it(tmp_path, monkeypatch):
    """While it's written (or if it's left behind), the new .env sits in a
    private folder under the same name, so `.env` in .gitignore covers it."""
    import os
    import stat

    hub = tmp_path / "hub"
    hub.mkdir()
    (hub / ".env").write_text("MODEL=openai/gpt-4o-mini\n")
    seen = []
    real = os.replace

    def replace(src, dst, *a, **k):
        src = Path(src)
        seen.append((src.name, src.parent.name, stat.S_IMODE(src.parent.stat().st_mode)))
        return real(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", replace)
    res = _run_init(tmp_path, "hub", "--force")
    assert res.exit_code == 0, res.output
    name, folder, mode = next(entry for entry in seen if entry[0] == ".env")
    assert folder.startswith(".hubzoid-write-") and mode == 0o700


def test_init_never_writes_through_a_linked_env(tmp_path, monkeypatch):
    hub = tmp_path / "hub"
    hub.mkdir()
    target = tmp_path / "elsewhere"
    (hub / ".env").symlink_to(target)
    _interactive(monkeypatch, answers=["sk-or-v1-" + "a" * 40])
    res = _run_init(tmp_path, "hub")
    assert res.exit_code == 2 and "is a link" in res.output, res.output
    assert not target.exists()


def test_a_env_made_while_init_asked_is_kept_and_the_key_not_saved(tmp_path, monkeypatch):
    import hubzoid.cli as cli

    hub = tmp_path / "hub"
    _interactive(monkeypatch)

    def prompt(text, **kw):
        hub.mkdir(exist_ok=True)
        (hub / ".env").write_text("MODEL=openai/gpt-4o-mini\n")   # another init, or the person
        return "sk-or-v1-" + "a" * 40

    monkeypatch.setattr(cli.typer, "prompt", prompt)
    res = _run_init(tmp_path, "hub")
    assert res.exit_code == 0, res.output
    assert _env(hub) == "MODEL=openai/gpt-4o-mini\n"
    assert "was created while init waited" in " ".join(res.output.split())


def test_a_hub_folder_an_earlier_init_left_without_env_asks_for_the_model(tmp_path, monkeypatch):
    """A 2.2.8 init stopped at the question had already written the hub's
    files: the next run still asks, since it writes the hub's first .env."""
    hub = tmp_path / "hub"
    hub.mkdir()
    (hub / "AGENTS.md").write_text("# hub\n")
    asked = _interactive(monkeypatch, answers=["sk-or-v1-" + "a" * 40])
    res = _run_init(tmp_path, "hub")
    assert res.exit_code == 0, res.output
    assert asked and "\nMODEL=openrouter/anthropic/claude-haiku-4.5\n" in _env(hub)


def test_an_existing_env_is_kept_and_nothing_is_asked(tmp_path, monkeypatch):
    hub = tmp_path / "hub"
    hub.mkdir()
    (hub / ".env").write_text("MODEL=openai/gpt-4o-mini\n")
    asked = _interactive(monkeypatch)
    res = _run_init(tmp_path, "hub")
    assert res.exit_code == 0, res.output
    assert asked == [] and _env(hub) == "MODEL=openai/gpt-4o-mini\n"


def test_starter_env_describes_the_web_app():
    from hubzoid.cli import _STARTER_ENV

    for needle in ("HUBZOID_AUTH=true", "HUBZOID_PUBLIC_URL", "HUBZOID_ADMIN_EMAIL",
                   "/oauth/google/callback", "MCP_SERVER"):
        assert needle in _STARTER_ENV, needle
    for gone in ("openwebui", "WEBUI_", "OWUI"):
        assert gone not in _STARTER_ENV, gone
    assert "first one is what Open WebUI sees" not in _STARTER_ENV


def test_private_files_are_never_readable_by_others(tmp_path):
    from hubzoid.cli import _write_private

    path = tmp_path / ".env"
    path.write_text("old")
    path.chmod(0o644)
    _write_private(path, "KEY=value\n")
    assert path.read_text() == "KEY=value\n" and (path.stat().st_mode & 0o777) == 0o600


def test_both_logins_offer_the_better_one_first_and_name_the_other(monkeypatch, capsys):
    import hubzoid.cli as cli
    from hubzoid import logins

    both = [logins.Login("codex-local", True, "subscription", "plus", 1),
            logins.Login("claude-local", True, "subscription", "max", 2)]
    monkeypatch.setattr(logins, "detect", lambda: both)
    assert cli._available_local_models() == ["claude-local", "codex-local"]
    monkeypatch.setattr(cli.typer, "prompt", lambda *a, **kw: 1)
    assert cli._choose_initial_model() == "claude-local"
    assert "Codex also signed in" in capsys.readouterr().out


def test_init_checks_the_model_answers_before_the_next_steps(tmp_path, monkeypatch):
    from hubzoid import factory_claude, runtime
    from hubzoid.logins import Login

    calls = []
    _interactive(monkeypatch, local=["claude-local"])
    monkeypatch.setattr(factory_claude, "claude_login",
                        lambda: Login("claude-local", True, "subscription", "max"))
    monkeypatch.setattr(runtime, "reply_check", lambda hub, **kw: calls.append(hub) or (True, ""))
    res = _run_init(tmp_path, "hub")
    assert res.exit_code == 0, res.output
    assert len(calls) == 1
    assert "Claude Code, Max plan answered." in res.output
    assert res.output.index("answered.") < res.output.index("Next:")


def test_init_survives_a_failed_reply_check_and_skips_it_for_a_key(tmp_path, monkeypatch):
    from hubzoid import factory_claude, runtime
    from hubzoid.logins import Login

    _interactive(monkeypatch, local=["claude-local"])
    monkeypatch.setattr(factory_claude, "claude_login", lambda: Login("claude-local", True, "subscription"))
    monkeypatch.setattr(runtime, "reply_check", lambda hub, **kw: (False, "timed out"))
    res = _run_init(tmp_path, "hub")
    assert res.exit_code == 0 and "did not answer: timed out" in res.output
    monkeypatch.setattr(runtime, "reply_check", lambda *a, **k: pytest.fail("no call for a key"))
    _interactive(monkeypatch, answers=["sk-or-v1-" + "a" * 40])
    assert _run_init(tmp_path, "hub2").exit_code == 0


def test_unit_tests_never_start_a_real_cli_or_model(tmp_path):
    """tests/conftest.py stands in for the login probes and the one check call
    (tests of those mark themselves `real_logins`)."""
    from hubzoid import factory_claude, factory_codex, runtime

    assert factory_claude.claude_login() is None and factory_codex.codex_login() is None
    assert runtime.reply_check(tmp_path) == (True, "")


def test_init_names_the_fix_for_a_login_it_cannot_use(monkeypatch, capsys):
    import hubzoid.cli as cli
    from hubzoid import logins

    monkeypatch.setattr(logins, "detect", lambda: [
        logins.Login("codex-local", True, problem="not_file_backed", fix="codex login --file")])
    assert cli._available_local_models() == []
    out = " ".join(capsys.readouterr().out.split())
    assert "Codex is signed in, but not in a file the runtime can use. Run `codex login --file`." in out


def test_the_reply_check_names_the_login_of_the_hubs_model(tmp_path, monkeypatch, capsys):
    import hubzoid.cli as cli
    from hubzoid import factory_claude, factory_codex, runtime
    from hubzoid.logins import Login

    hub = tmp_path / "hub"
    hub.mkdir()
    (hub / ".env").write_text("MODEL=codex-local\n")
    monkeypatch.setattr(factory_claude, "claude_login", lambda: Login("claude-local", True, "subscription", "max"))
    monkeypatch.setattr(factory_codex, "codex_login", lambda: Login("codex-local", True, "subscription", "plus"))
    used = []
    monkeypatch.setattr(runtime, "reply_check", lambda hub_dir, **kw: used.append(kw.get("model")) or (False, "slow"))
    cli._check_local_reply(hub)
    out = " ".join(capsys.readouterr().out.split())
    assert used == ["codex-local"] and "Codex, Plus plan did not answer: slow" in out
    assert "cli_auth_credentials_store" in out and "claude auth login" not in out


def test_a_key_only_claude_login_that_does_not_answer_points_to_the_key(tmp_path, monkeypatch, capsys):
    import hubzoid.cli as cli
    from hubzoid import factory_claude, runtime
    from hubzoid.logins import Login

    hub = tmp_path / "hub"
    hub.mkdir()
    (hub / ".env").write_text("MODEL=claude-local\n")
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-key")  # gitleaks:allow
    monkeypatch.setattr(factory_claude, "claude_login",
                        lambda: Login("claude-local", True, "api_key", None, 0, api_key_in_env=True))
    monkeypatch.setattr(runtime, "reply_check", lambda hub_dir, **kw: (False, "invalid key"))
    cli._check_local_reply(hub)
    out = " ".join(capsys.readouterr().out.split())
    assert "Claude Code, API key did not answer: invalid key. Check ANTHROPIC_API_KEY" in out
    assert "claude auth login" not in out and "fake-key" not in out


@pytest.mark.real_logins
def test_a_key_only_claude_setup_is_offered_by_init(monkeypatch):
    import subprocess

    import hubzoid.cli as cli
    from hubzoid import factory_claude, factory_codex

    factory_claude.clear_login_cache()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "inherited")  # gitleaks:allow
    monkeypatch.setattr(factory_claude.shutil, "which", lambda n: "/bin/claude" if n == "claude" else None)
    monkeypatch.setattr(factory_claude, "subprocess", _only_run(lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, '{"loggedIn": false}', "")))
    monkeypatch.setattr(factory_codex, "codex_login", lambda: None)
    try:
        assert cli._available_local_models() == ["claude-local"]
    finally:
        factory_claude.clear_login_cache()


def _no_claude_keys(monkeypatch):
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
                "AWS_SECRET_NAME", "HUBZOID_HUB_SECRET_NAME", "MODEL"):
        monkeypatch.delenv(key, raising=False)


def _claude_hub(tmp_path, env="MODEL=claude-local\n"):
    hub = tmp_path / "hub"
    hub.mkdir()
    (hub / "AGENTS.md").write_text("# hub\n")
    (hub / ".env").write_text(env)
    return hub


@pytest.mark.real_logins
def test_a_claude_hub_without_claude_code_names_the_install(tmp_path, monkeypatch):
    import hubzoid.cli as cli
    from hubzoid import factory_claude

    _no_claude_keys(monkeypatch)
    monkeypatch.setattr(factory_claude, "claude_login", lambda: None)
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    problem = cli._claude_code_problem(_claude_hub(tmp_path))
    assert "Claude Code is not installed" in problem and "claude auth login" in problem


@pytest.mark.real_logins
def test_a_claude_hub_signed_out_names_the_login(tmp_path, monkeypatch):
    import hubzoid.cli as cli
    from hubzoid import factory_claude
    from hubzoid.logins import Login

    _no_claude_keys(monkeypatch)
    monkeypatch.setattr(factory_claude, "claude_login", lambda: Login("claude-local", False))
    problem = cli._claude_code_problem(_claude_hub(tmp_path))
    assert "not signed in" in problem and "`claude auth login`" in problem


@pytest.mark.real_logins
@pytest.mark.parametrize("env", ["MODEL=claude-local\nANTHROPIC_API_KEY=sk-ant-x\n",  # gitleaks:allow
                                 "MODEL=openai/gpt-4o-mini\n"])
def test_a_key_or_another_model_needs_no_claude_code(tmp_path, monkeypatch, env):
    import hubzoid.cli as cli
    from hubzoid import factory_claude

    _no_claude_keys(monkeypatch)
    monkeypatch.setattr(factory_claude, "claude_login", lambda: None)
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    assert cli._claude_code_problem(_claude_hub(tmp_path, env)) is None


@pytest.mark.real_logins
def test_run_stops_with_the_fix_when_claude_code_is_not_installed(tmp_path, monkeypatch):
    import hubzoid.cli as cli

    _no_claude_keys(monkeypatch)
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    hub = _claude_hub(tmp_path)
    res = runner.invoke(app, ["run", str(hub), "--no-open"])
    out = " ".join(res.output.split())
    assert res.exit_code == 2 and "Claude Code isn't ready" in out and "claude auth login" in out


@pytest.mark.real_logins
def test_init_says_claude_code_is_missing_before_run(tmp_path, monkeypatch):
    import hubzoid.cli as cli
    from hubzoid import factory_claude

    _no_claude_keys(monkeypatch)
    monkeypatch.setattr(factory_claude, "claude_login", lambda: None)
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    res = _run_init(tmp_path, "hub")
    out = " ".join(res.output.split())
    assert res.exit_code == 0, res.output
    assert "Claude Code isn't ready" in out and "Claude Code is not installed" in out


@pytest.mark.real_logins
def test_the_sdks_own_claude_counts_as_installed_for_run(tmp_path, monkeypatch):
    """claude-agent-sdk runs its bundled `claude` before any on PATH, so `run`
    must not stop for a missing PATH `claude` when the SDK has its own."""
    import hubzoid.cli as cli
    from hubzoid import logins

    _no_claude_keys(monkeypatch)
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(logins, "bundled_claude", lambda: "/sdk/_bundled/claude")
    assert cli._claude_code_problem(_claude_hub(tmp_path), probe_login=False) is None


@pytest.mark.real_logins
def test_signed_out_with_only_the_sdks_claude_says_to_install_and_sign_in(tmp_path, monkeypatch):
    import hubzoid.cli as cli
    from hubzoid import factory_claude
    from hubzoid.logins import Login

    _no_claude_keys(monkeypatch)
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(factory_claude, "claude_login", lambda: Login("claude-local", False))
    problem = " ".join(cli._claude_code_problem(_claude_hub(tmp_path)).split())
    assert "not signed in" in problem and "Install Claude Code" in problem and "claude auth login" in problem


@pytest.mark.real_logins
def test_the_login_probe_uses_the_sdks_claude(monkeypatch):
    from hubzoid import factory_claude, logins

    seen = []
    monkeypatch.setattr(factory_claude.shutil, "which", lambda name: None)
    monkeypatch.setattr(logins, "bundled_claude", lambda: "/sdk/_bundled/claude")

    def fake_run(cmd, **kw):
        seen.append(cmd[0])
        return subprocess.CompletedProcess(cmd, 0, stdout='{"loggedIn": true, "authMethod": "claude.ai", '
                                                          '"subscriptionType": "max"}', stderr="")

    monkeypatch.setattr(factory_claude.subprocess, "run", fake_run)
    factory_claude.clear_login_cache()
    try:
        assert factory_claude.claude_login().signed_in and seen == ["/sdk/_bundled/claude"]
    finally:
        factory_claude.clear_login_cache()


def test_bundled_claude_is_found_without_importing_the_sdk():
    import sys

    code = ("import sys, hubzoid.logins as l; p = l.bundled_claude(); "
            "print(p is None or p.endswith(('claude', 'claude.exe')), 'claude_agent_sdk' in sys.modules)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert out.stdout.split() == ["True", "False"], out.stdout + out.stderr


@pytest.mark.real_logins
@pytest.mark.parametrize("problem, code", [("Claude Code is not signed in.", 2), (None, 0)])
def test_check_model_stops_or_prints_the_reply(tmp_path, monkeypatch, problem, code):
    import hubzoid.cli as cli
    from hubzoid import runtime

    from hubzoid import factory_claude

    monkeypatch.setattr(cli, "_claude_code_problem", lambda hub, **kw: problem)
    monkeypatch.setattr(factory_claude, "login_known", lambda: True)
    monkeypatch.setattr(runtime, "complete_once", lambda hub, spec, **kw: {"text": " ready \n"})
    res = runner.invoke(app, ["check-model", str(_claude_hub(tmp_path))])
    assert res.exit_code == code
    assert ("not signed in" in res.output) if code else ("answered a test question: ready" in res.output)


@pytest.mark.real_logins
def test_check_model_does_not_stop_when_the_login_probe_times_out(tmp_path, monkeypatch):
    """`claude auth status` timing out is no proof of a sign-out: the test
    question runs, and its answer is what `run` prints."""
    import hubzoid.cli as cli
    from hubzoid import factory_claude, logins, runtime

    def slow(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 10)

    monkeypatch.setattr(logins, "claude_binary", lambda: "/usr/local/bin/claude")
    monkeypatch.setattr(factory_claude.subprocess, "run", slow)
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "AWS_SECRET_NAME",
              "HUBZOID_HUB_SECRET_NAME"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(runtime, "complete_once", lambda hub, spec, **kw: {"text": "ready"})
    hub = _claude_hub(tmp_path)
    factory_claude.clear_login_cache()
    try:
        assert cli._claude_code_problem(hub)     # the probe alone says "not signed in"
        res = runner.invoke(app, ["check-model", str(hub)])
    finally:
        factory_claude.clear_login_cache()
    assert res.exit_code == 0 and "answered a test question: ready" in res.output


@pytest.mark.real_logins
def test_check_model_says_why_the_model_did_not_answer(tmp_path, monkeypatch):
    import hubzoid.cli as cli
    from hubzoid import runtime

    monkeypatch.setattr(cli, "_claude_code_problem", lambda hub, **kw: None)

    def boom(*a, **k):
        raise RuntimeError("the provider refused the key")

    monkeypatch.setattr(runtime, "complete_once", boom)
    res = runner.invoke(app, ["check-model", str(_claude_hub(tmp_path, "MODEL=openai/gpt-4o-mini\n"))])
    assert res.exit_code == 1 and "did not answer a test question" in res.output and "Traceback" not in res.output


def _codex_login(problem=None, signed_in=True, version="0.190.0"):
    from hubzoid.codex_check import _refused_text, _unchecked_text
    from hubzoid.logins import Login

    fix = {"codex_refused": "npm install -g @openai/codex@0.180.0", "codex_unchecked": "hubzoid doctor",
           "codex_too_old": "npm install -g @openai/codex@latest"}.get(problem)
    detail = {"codex_refused": _refused_text(version, ["web_search"]) + f" Install a version Hubzoid has tested ({fix}).",
              "codex_unchecked": _unchecked_text(version, "the check did not finish in time"),
              "codex_too_old": f"Codex {version} is too old for codex-local, which needs 0.147.0 or newer."}.get(problem)
    return Login("codex-local", signed_in, version=version, problem=problem, fix=fix, detail=detail)


@pytest.mark.real_logins
@pytest.mark.parametrize("login, says", [
    (None, "Codex CLI is not installed"),
    ("codex_refused", "offers the model tools of its own (web_search)"),
    ("codex_too_old", "too old for codex-local, which needs 0.147.0 or newer. Run `npm install -g @openai/codex@latest`"),
    ("not signed in", "Codex 0.190.0 is not signed in"),
])
def test_check_model_stops_when_codex_is_not_ready(tmp_path, monkeypatch, login, says):
    """`run` stops with the reason and its fix, before any test question."""
    import hubzoid.cli as cli
    from hubzoid import factory_codex, runtime

    login = (None if login is None else _codex_login(signed_in=False) if login == "not signed in"
             else _codex_login(login))
    monkeypatch.setattr(cli, "_claude_code_problem", lambda hub, **kw: None)
    monkeypatch.setattr(factory_codex, "codex_login", lambda: login)
    monkeypatch.setattr(runtime, "complete_once", lambda *a, **k: pytest.fail("no test question"))
    monkeypatch.setattr(cli, "_TELEMETRY_EXTRA", {})
    res = runner.invoke(app, ["check-model", str(_claude_hub(tmp_path, "MODEL=codex-local\n"))])
    out = " ".join(res.output.split())
    assert res.exit_code == cli.CHECK_STOP_CODEX == 3 and says in out, out
    assert out.count("npm install -g") <= 1                  # the fix is named once
    assert cli._TELEMETRY_EXTRA.get("error_type") == "codex_not_ready"


@pytest.mark.real_logins
def test_a_codex_hubzoid_could_not_check_yet_is_left_to_the_test_question(tmp_path, monkeypatch):
    import hubzoid.cli as cli
    from hubzoid import factory_codex, runtime

    monkeypatch.setattr(cli, "_claude_code_problem", lambda hub, **kw: None)
    monkeypatch.setattr(factory_codex, "codex_login", lambda: _codex_login("codex_unchecked"))
    monkeypatch.setattr(runtime, "complete_once", lambda hub, spec, **kw: {"text": "ready"})
    res = runner.invoke(app, ["check-model", str(_claude_hub(tmp_path, "MODEL=codex-local\n"))])
    assert res.exit_code == 0 and "answered a test question: ready" in res.output


@pytest.mark.real_logins
@pytest.mark.parametrize("case", ["login_unknown", "remote"])
def test_check_model_leaves_an_unknown_codex_login_or_a_remote_runner_to_the_test_question(
        tmp_path, monkeypatch, case):
    """No answer from `codex login status` is no proof of a sign-out, and a hub
    whose turns run on an AgentCore runner doesn't use this machine's Codex."""
    import hubzoid.cli as cli
    from hubzoid import factory_codex, runtime
    from hubzoid.logins import Login

    monkeypatch.setattr(cli, "_claude_code_problem", lambda hub, **kw: None)
    if case == "remote":
        monkeypatch.setattr(runtime, "remote_enabled", lambda hub: True)
        monkeypatch.setattr(factory_codex, "codex_login", lambda: pytest.fail("checked the local Codex"))
    else:
        monkeypatch.setattr(factory_codex, "codex_login", lambda: Login(
            "codex-local", False, version="0.180.0", problem="login_unknown", fix=factory_codex.LOGIN_FIX,
            detail="Codex 0.180.0 did not answer `codex login status` within 10 seconds."))
    assert cli._codex_problem(_claude_hub(tmp_path, "MODEL=codex-local\n")) is None


def test_run_stops_when_its_check_says_codex_is_not_ready(capsys):
    import types

    import hubzoid.cli as cli

    proc = types.SimpleNamespace(returncode=3, communicate=lambda timeout=None: ("Codex 0.190.0 offers ...\n", ""))
    assert cli._finish_model_check(proc) is False
    assert "Codex isn't ready." in capsys.readouterr().out


@pytest.mark.parametrize("args", [["test"], ["eval", "run"], ["eval", "run", "--json"],
                                  ["schedule", "run", "{hub}", "daily"]])
@pytest.mark.parametrize("made", [True, False])
def test_commands_that_need_a_hub_name_the_fix_when_there_is_none(tmp_path, args, made):
    """A first run that points `test`, `eval run` or `schedule run` at the wrong
    folder gets doctor's one line and fix, not a traceback or "no eval cases"."""
    folder = tmp_path / "my-hub"
    if made:
        folder.mkdir()
    argv = [a.replace("{hub}", str(folder)) for a in args]
    if "{hub}" not in args:
        argv.insert(2 if args[0] != "test" else 1, str(folder))
    res = runner.invoke(app, argv)
    assert res.exit_code == 2, res.output
    assert "Traceback" not in res.output and "no eval cases" not in res.output
    assert ("is not a hub" if made else "not found") in res.output.replace("\n", " ")
    assert "hubzoid init my-hub" in " ".join(res.output.split())


def test_test_stops_with_the_fix_when_claude_code_is_missing(tmp_path, monkeypatch):
    import hubzoid.cli as cli
    from hubzoid import runtime

    monkeypatch.setattr(cli, "_claude_code_problem", lambda hub, **kw: "Claude Code is not installed.")
    monkeypatch.setattr(runtime, "build", lambda *a, **k: pytest.fail("no runtime without Claude Code"))
    res = runner.invoke(app, ["test", str(_claude_hub(tmp_path))])
    assert res.exit_code == 2 and "Claude Code isn't ready" in res.output and "not installed" in res.output


@pytest.mark.real_logins
@pytest.mark.parametrize("problem, answer, kind", [
    ("Claude Code is not installed.", None, "claude_code_missing"),
    (None, RuntimeError("refused"), "model_no_answer"),
    (None, {"text": ""}, "model_no_answer"),
    (None, {"text": "ready"}, None),
])
def test_check_model_reports_whether_the_model_answered(tmp_path, monkeypatch, problem, answer, kind):
    """Usage data says why a started hub could not answer (error kind only)."""
    import hubzoid.cli as cli
    from hubzoid import factory_claude, runtime

    def reply(*a, **k):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(cli, "_claude_code_problem", lambda hub, **kw: problem)
    monkeypatch.setattr(factory_claude, "login_known", lambda: True)
    monkeypatch.setattr(runtime, "complete_once", reply)
    monkeypatch.setattr(cli, "_TELEMETRY_EXTRA", {})
    runner.invoke(app, ["check-model", str(_claude_hub(tmp_path))])
    assert cli._TELEMETRY_EXTRA.get("error_type") == kind
    assert "check-model" not in cli._UNCOUNTED


def test_the_supervisor_reads_no_hub_secret_for_its_claude_check(tmp_path, monkeypatch):
    """The start check in `run` and the gateway reads the hub's .env only:
    a supervisor must not fetch a hub's named secret."""
    import hubzoid.cli as cli
    from hubzoid import config_secrets

    asked = []
    real = config_secrets.resolve_key
    monkeypatch.setattr(config_secrets, "resolve_key",
                        lambda hub, key, **kw: asked.append(kw.get("secrets", True)) or real(hub, key, secrets=False))
    cli._hub_model(_claude_hub(tmp_path), secrets=False)
    assert asked and not any(asked)
