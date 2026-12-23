"""The built-in theme comes from Hubzoid Studio (hubzoid/chat/hubzoid-theme.json),
and a deployment that overrides colours keeps the palette it was checked against."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from hubzoid.chat import theme
from tests.chat_helpers import build_app, make_hub

ROOT = Path(__file__).resolve().parents[1]


def _palette_digest(palettes: dict) -> str:
    return hashlib.sha256(json.dumps(palettes, sort_keys=True).encode()).hexdigest()


def test_the_studio_file_carries_exactly_what_the_sdk_reads():
    data = json.loads(theme.SOURCE.read_text(encoding="utf-8"))
    assert list(data) == ["version", "palettes", "typography", "shape"]
    assert data["version"] == 1
    for mode in theme.MODES:
        assert set(data["palettes"][mode]) == set(theme.TOKENS), mode
        for token, colour in data["palettes"][mode].items():
            assert theme.HEX.match(colour) and colour == colour.upper(), (mode, token, colour)
    # The defaults here are the ones Studio exports.
    assert data["typography"] == theme.TYPOGRAPHY_DEFAULTS
    assert data["shape"] == theme.SHAPE_DEFAULTS
    # It is a valid manifest in its own right.
    assert theme.validate_manifest(data)["palettes"] == data["palettes"]


def test_the_builtin_palettes_pass_every_contrast_pair():
    assert theme.contrast_failures(theme.BUILTIN) == []
    assert theme.contrast_failures(theme.LEGACY) == []


def test_the_legacy_palette_is_frozen():
    """Deployments with colour overrides were checked against these values."""
    assert _palette_digest(theme.LEGACY) == "70f8b178d0769671fe50c38b5309adb2c829d241d6d065827056203c18bd9b99"


def test_no_manifest_or_no_colour_override_gets_the_studio_palette():
    assert theme.resolve()["palettes"] == theme.BUILTIN
    shape_only = theme.resolve({"version": 1, "typography": {"baseSize": 16}, "shape": {"cardRadius": 14}})
    assert shape_only["palettes"] == theme.BUILTIN
    assert shape_only["typography"]["baseSize"] == 16 and shape_only["shape"]["cardRadius"] == 14


def test_a_partial_light_theme_resolves_exactly_as_before():
    given = {"canvas": "#FDFCFA", "input": "#7A7A80", "link": "#9E3D1A"}
    got = theme.resolve({"version": 1, "palettes": {"light": given}})
    assert got["palettes"]["light"] == {**theme.LEGACY["light"], **given}
    # Same CSS, byte for byte, as resolving on the legacy palette.
    before = {**got, "palettes": {**got["palettes"], "light": {**theme.LEGACY["light"], **given}}}
    assert theme.css_variables(got, "light") == theme.css_variables(before, "light")
    # Modes without overrides move to the Studio palette.
    assert got["palettes"]["dark"] == theme.BUILTIN["dark"]
    assert got["palettes"]["oled"] == theme.BUILTIN["oled"]


def test_a_dark_override_reaches_oled_on_the_legacy_palette():
    got = theme.resolve({"version": 1, "palettes": {"dark": {"link": "#FF9A70", "canvas": "#101012"}}})
    assert got["palettes"]["dark"] == {**theme.LEGACY["dark"], "link": "#FF9A70", "canvas": "#101012"}
    # The link reaches OLED, the page colour does not (OLED keeps its own black surfaces).
    assert got["palettes"]["oled"] == {**theme.LEGACY["oled"], "link": "#FF9A70"}
    assert got["palettes"]["light"] == theme.BUILTIN["light"]


def test_an_oled_only_override_keeps_dark_on_the_studio_palette():
    got = theme.resolve({"version": 1, "palettes": {"oled": {"elevated": "#101010"}}})
    assert got["palettes"]["oled"] == {**theme.LEGACY["oled"], "elevated": "#101010"}
    assert got["palettes"]["dark"] == theme.BUILTIN["dark"]


def test_the_theme_route_serves_the_studio_palette(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    make_hub(tmp_path, monkeypatch)
    body = TestClient(build_app()).get("/api/chat/theme").json()
    assert set(body) >= {"version", "palettes", "typography", "shape", "css", "fonts", "revision"}
    assert body["revision"] == "builtin"
    assert body["palettes"] == theme.BUILTIN
    light = body["css"]["light"]
    assert light["--hz-mute"] == theme.BUILTIN["light"]["mutedText"]
    assert light["--hz-info"] == light["--hz-accent-text"]  # information is orange, never blue


def test_the_theme_file_is_package_data():
    import tomllib

    data = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"]["hubzoid"]
    assert "chat/hubzoid-theme.json" in data


@pytest.mark.slow
def test_the_theme_file_ships_in_the_wheel(tmp_path):
    subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "-q",
                    "-w", str(tmp_path), str(ROOT)], check=True)
    wheel = next(tmp_path.glob("hubzoid-*.whl"))
    with zipfile.ZipFile(wheel) as z:
        assert z.read("hubzoid/chat/hubzoid-theme.json") == theme.SOURCE.read_bytes()


def _block(css: str, selector: str) -> dict[str, str]:
    start = css.index(selector + " {")
    body = css[start:css.index("}", start)]
    return {m.group(1): m.group(2).lower() for m in re.finditer(r"(--[a-z0-9-]+):\s*(#[0-9a-fA-F]{6});", body)}


@pytest.mark.parametrize("path", ["portal/src/app/app.css", "portal/src/portal.css"])
def test_first_paint_colours_are_the_builtin_theme(path):
    """Before /api/chat/theme answers, the page paints with these. They must be the built-in theme's."""
    css = (ROOT / path).read_text(encoding="utf-8")
    resolved = theme.resolve()
    for selector, mode in ((":root", "light"), (':root[data-theme="dark"]', "dark")):
        expected = {k: v.lower() for k, v in theme.css_variables(resolved, mode).items() if v.startswith("#")}
        got = _block(css, selector)
        shared = sorted(set(got) & set(expected))
        assert shared, (path, selector)
        assert {k: got[k] for k in shared} == {k: expected[k] for k in shared}, (path, selector)


def test_cards_connect_pages_and_the_offline_page_take_their_colours_from_the_theme():
    from hubzoid.apps.config import builtin_html
    from hubzoid.chat import devices
    from hubzoid.connect_journey import pages

    light, dark = theme.BUILTIN["light"], theme.BUILTIN["dark"]
    card = builtin_html("table")
    assert f"--fg: {light['text']};" in card and f"--fg: {dark['text']};" in card
    assert f"--accent: {light['link']};" in card
    css = pages._css()
    assert f"--mute:{light['mutedText']}" in css and f"--mute:{dark['mutedText']}" in css
    assert f"--info:{light['infoText']}" in css  # information is orange, never blue
    custom = theme.resolve({"version": 1, "palettes": {"light": {"canvas": "#FDFCFA"}}})
    shell = devices.offline_shell(custom)
    assert "--bg:#FDFCFA" in shell and f"--bg:{dark['canvas']}" in shell
    # Hand-written style files carry no palette of their own.
    for rel in ("hubzoid/apps/builtin/card.css",):
        assert not re.search(r"#[0-9a-fA-F]{6}\b", (ROOT / rel).read_text(encoding="utf-8")), rel
