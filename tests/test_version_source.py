"""The version Settings shows: a source checkout's pyproject.toml wins over
installed metadata, which an editable install leaves at the version it was
installed at."""
from __future__ import annotations

import tomllib
from pathlib import Path

import hubzoid
from hubzoid import _source_version

ROOT = Path(hubzoid.__file__).resolve().parent.parent


def test_a_checkout_reports_its_own_pyproject_version():
    want = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert hubzoid.__version__ == want


def test_only_hubzoids_own_pyproject_counts(tmp_path):
    p = tmp_path / "pyproject.toml"
    assert _source_version(p) is None                          # no file: the installed metadata decides
    p.write_text('[project]\nname = "hubzoid"\nversion = "9.9.9"\n')
    assert _source_version(p) == "9.9.9"
    p.write_text('[project]\nname = "something-else"\nversion = "1.0"\n')
    assert _source_version(p) is None                          # a site-packages neighbour is not ours
    p.write_text("not toml [")
    assert _source_version(p) is None
