"""``hubzoid learning``, ``hubzoid learnings`` and ``hubzoid memory`` from a script
(not a terminal): status and suggestions work, deciding and switching need a
person in their own terminal and are refused and logged."""
from __future__ import annotations

import json

from typer.testing import CliRunner

from hubzoid.cli import app
from tests.chat_helpers import make_hub

PRICE = "Orders over 10,000 need a second check."


def _run(*args):
    r = CliRunner().invoke(app, [*args, "--json"])
    return r.exit_code, json.loads(r.stdout)


def test_cli_status_suggest_and_refusals(tmp_path, monkeypatch):
    hub = make_hub(tmp_path, monkeypatch)
    (hub / "knowledge").mkdir(exist_ok=True)
    (hub / "knowledge" / "pricing.md").write_text(f"---\nname: pricing\ndescription: P\n---\n\n{PRICE}\n")
    code, out = _run("learning", "status", str(hub))
    assert code == 0 and {s["key"]: s["on"] for s in out["switches"]}["dreaming"] is False
    assert out["publish"]["mode"] in ("none", "local")
    code, out = _run("learnings", "suggest", str(hub), "--file", "knowledge/pricing.md", "--replace", PRICE,
                     "--text", "Orders over 5,000 need a second check.")
    assert code == 0 and out["status"] == "pending" and out["origin"] == "unknown"
    lid = out["id"]
    code, out = _run("learnings", "decide", str(hub), str(lid), "--decision", "approve")
    assert code != 0 and out["detail"]["code"] == "human_action_required"
    code, out = _run("learning", "set", str(hub), "dreaming", "on")
    assert code != 0 and out["detail"]["code"] == "owner_only"
    code, out = _run("learnings", "publish", str(hub), "--dry-run")
    assert code == 0 and out["dry_run"] is True
    code, out = _run("learnings", "history", str(hub))
    assert {"suggested", "setting_refused"} <= {h["action"] for h in out["items"]}
    code, out = _run("memory", "list", str(hub))
    assert code == 0 and out["items"] == []
