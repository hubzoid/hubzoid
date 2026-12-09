"""What `pip install hubzoid` ships and installs.

1.0.1 shipped a wheel without two packages because the package list was kept by
hand. These checks read the build configuration itself, so a new directory of
Python modules that would not ship fails here, before a release.
"""
from __future__ import annotations

import glob
import re
import tomllib
from pathlib import Path

import pytest
from setuptools import find_packages

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "hubzoid"
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())


def _packages() -> set[str]:
    find = PYPROJECT["tool"]["setuptools"]["packages"]["find"]
    assert find.get("namespaces") is False, "only directories with __init__.py are packages"
    return set(find_packages(where=str(ROOT), include=find["include"], exclude=find.get("exclude", ())))


def _package_data() -> set[Path]:
    """Every file under hubzoid/ that the package-data globs ship."""
    files: set[Path] = set()
    for pattern in PYPROJECT["tool"]["setuptools"]["package-data"]["hubzoid"]:
        for match in glob.glob(pattern, root_dir=PKG, recursive=True, include_hidden=True):
            if (PKG / match).is_file():
                files.add((PKG / match).resolve())
    return files


def _python_dirs() -> list[Path]:
    return sorted({p.parent for p in PKG.rglob("*.py") if "__pycache__" not in p.parts})


def test_every_directory_of_python_modules_ships():
    packages, data = _packages(), _package_data()
    missing = []
    for folder in _python_dirs():
        dotted = ".".join(folder.relative_to(ROOT).parts)
        if dotted in packages:
            continue
        modules = [p.resolve() for p in folder.glob("*.py")]
        if not all(m in data for m in modules):
            missing.append(dotted)
    assert not missing, (
        f"{missing} would not ship: add an __init__.py (every package under hubzoid/ "
        "ships) or cover the files in [tool.setuptools.package-data]")


def test_every_package_directory_is_found():
    found = _packages()
    on_disk = {".".join(p.parent.relative_to(ROOT).parts) for p in PKG.rglob("__init__.py")
               if "__pycache__" not in p.parts}
    assert on_disk == found
    for name in ("hubzoid.auth", "hubzoid.chat", "hubzoid.connectors", "hubzoid.migrations.operational"):
        assert name in found, name


def test_package_data_covers_migrations_stock_marks_and_the_web_app():
    data = _package_data()
    for rel in ("migrations/operational/versions/0009_accounts.py",
                "migrations/operational/script.py.mako"):
        assert (PKG / rel).resolve() in data, rel
    marks = [p for p in (PKG / "core_assets" / "stock-marks").iterdir() if p.suffix in (".svg", ".png")]
    assert marks and all(p.resolve() in data for p in marks)
    index = PKG / "portal_dist" / "index.html"
    if index.is_file():
        assert index.resolve() in data


def test_no_hub_templates_ship():
    """Ready-to-use hubs are their own repos. `hubzoid init` writes its starter
    from code, so no hub folder ships in the package."""
    assert not (PKG / "templates").exists()
    globs = PYPROJECT["tool"]["setuptools"]["package-data"]["hubzoid"]
    assert not [g for g in globs if g.startswith("templates")]
    assert not any((ROOT / name).exists() for name in ("demo-hub", "templates"))


def test_bytecode_never_ships():
    """Local runs leave __pycache__ beside package files; a wheel built
    afterwards must not carry it."""
    excluded = PYPROJECT["tool"]["setuptools"]["exclude-package-data"]["hubzoid"]
    assert "*.pyc" in excluded and "**/__pycache__/*" in excluded


def _normalize(name: str) -> str:
    """A distribution name as PEP 503 compares it."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirement_names(reqs: list[str]) -> dict[str, str]:
    out = {}
    for req in reqs:
        name = _normalize(re.split(r"[\s\[<>=!~;]", req, maxsplit=1)[0])
        out[name] = req
    return out


def test_open_webui_is_not_a_dependency_or_an_extra():
    core = _requirement_names(PYPROJECT["project"]["dependencies"])
    assert "open-webui" not in core
    extras = PYPROJECT["project"]["optional-dependencies"]
    assert "openwebui" not in extras
    assert not any("open-webui" in dep for deps in extras.values() for dep in deps)
    assert not (ROOT / "requirements-openwebui.lock").exists()


def test_web_app_dependencies_are_declared_with_bounds():
    core = _requirement_names(PYPROJECT["project"]["dependencies"])
    assert core["pwdlib"].startswith("pwdlib[argon2,bcrypt]")
    for name in ("pwdlib", "authlib", "itsdangerous", "python-multipart", "markdown"):
        assert ">=" in core[name] and "<" in core[name], core[name]


def test_the_core_install_keeps_open_webuis_release_lines():
    """open-webui pinned these shared packages exactly while it was required. A
    core install without those caps drifted (openai 2.54 broke openai-agents
    0.17 on every run), so each keeps a release line and its floor is the first
    reviewed version. Security fixes moved mcp, cryptography, pypdf, pillow and
    authlib off Open WebUI's lines (pydantic too, for CVE-2026-133426), and boto3
    moved with litellm."""
    core = _requirement_names(PYPROJECT["project"]["dependencies"])
    owui_pins = {"openai": "2.29.0", "mcp": "1.30", "tiktoken": "0.13",
                 "fastapi": "0.136.3", "uvicorn": "0.51", "httpx": "0.28.1", "pydantic": "2.14.0",
                 "cryptography": "50", "pypdf": "7.1.1", "pillow": "13.0", "sqlalchemy": "2.0.50",
                 "alembic": "1.18.4", "boto3": "1.43.1", "authlib": "1.9.6", "itsdangerous": "2.2",
                 "markdown": "3.10.2"}
    for name, floor in owui_pins.items():
        spec = core[name]
        assert f">={floor}" in spec, spec
        major, minor = floor.split(".")[:2] if "." in floor else (floor, None)
        cap = f"<{major}.{int(minor) + 1}" if minor is not None and name != "sqlalchemy" else None
        if name == "cryptography":
            cap = "<51"
        if name == "sqlalchemy":
            cap = "<2.1"
        assert cap in spec, (name, spec)
    # aiohttp is the one exception: it is left to litellm, which needs 3.14.2+.
    assert "aiohttp" not in core
    # The reviewed lock agrees with the floors.
    pins = _pins("requirements.lock")
    assert pins["openai"] == "2.29.0" and pins["mcp"] == "1.30.0"
    assert tuple(int(p) for p in pins["aiohttp"].split(".")) >= (3, 14, 2)


def test_requirements_txt_mirrors_the_dependencies():
    lines = [ln.strip() for ln in (ROOT / "requirements.txt").read_text().splitlines()
             if ln.strip() and not ln.startswith("#")]
    assert lines == PYPROJECT["project"]["dependencies"]


def _pins(name: str) -> dict[str, str]:
    pins = {}
    for line in (ROOT / name).read_text().splitlines():
        m = re.match(r"^([A-Za-z0-9_.-]+)==([^\s;]+)", line)
        if m:
            pins[_normalize(m.group(1))] = m.group(2)
    return pins


def test_the_lock_is_slim():
    core = _pins("requirements.lock")
    for heavy in ("open-webui", "torch", "av", "transformers", "sentence-transformers", "chromadb"):
        assert heavy not in core, heavy
    for name in ("pwdlib", "authlib", "itsdangerous", "python-multipart", "fastapi", "psycopg", "markdown"):
        assert name in core, name


@pytest.mark.parametrize("lock", ["requirements.lock"])
def test_locks_pin_this_release_line(lock):
    """Each lock satisfies the declared bounds of the web app dependencies."""
    pins = _pins(lock)
    assert pins["pwdlib"].startswith("0.3.")
    assert pins["python-multipart"].startswith("0.0.")
    # The image installs the lock, then the package with --no-deps: a dependency
    # the lock does not name is missing there (openapi-spec-validator was). This
    # checks names only, not environment markers.
    assert set(_requirement_names(PYPROJECT["project"]["dependencies"])) - set(pins) == set()
