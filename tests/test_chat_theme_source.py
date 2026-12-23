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


# Where hubzoid/chat/hubzoid-theme.json came from: HubzoidStudio's app theme export
# (public/brand/hubzoid-theme-app.json). Change the theme in Studio, copy the export
# here byte for byte, then update both values. A hand edit to the copy fails below.
STUDIO_EXPORT = {
    "commit": "b245489d76754abc482fe362982da023f1285472",
    "sha256": "03e4c520734091a7e1a7751a9773e84ee688d3b7c2b27fe37793cc6a6a33a0b7",
}


def test_the_theme_file_is_studios_export_byte_for_byte():
    assert hashlib.sha256(theme.SOURCE.read_bytes()).hexdigest() == STUDIO_EXPORT["sha256"]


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


# Every colour each file paints with before /api/chat/theme answers. A name missing
# from a block fails the test, so a deleted line can't pass by being left out.
_APP_FIRST_PAINT = [
    "--hz-bg", "--hz-canvas", "--hz-raised", "--hz-sunken", "--hz-hover", "--hz-active", "--hz-ink",
    "--hz-body", "--hz-mute", "--hz-line", "--hz-line-soft", "--hz-input", "--hz-accent",
    "--hz-accent-active", "--hz-accent-hover", "--hz-accent-ink", "--hz-accent-soft", "--hz-accent-text",
    "--hz-danger", "--hz-danger-ink", "--hz-danger-solid", "--hz-danger-soft", "--hz-success",
    "--hz-success-soft", "--hz-warning", "--hz-warning-soft", "--hz-info", "--hz-info-soft",
    "--hz-code-bg", "--hz-focus",
]
_PORTAL_FIRST_PAINT = [
    "--hz-accent", "--hz-accent-ink", "--hz-success", "--hz-success-soft", "--hz-warning",
    "--hz-warning-soft", "--hz-danger", "--hz-danger-solid", "--hz-danger-soft", "--hz-info", "--hz-info-soft",
]
# The settings console's own names, and the theme variable each one copies.
_PORTAL_CONSOLE = {
    "--paper": "--hz-raised", "--canvas": "--hz-canvas", "--ink": "--hz-ink", "--mute": "--hz-mute",
    "--line": "--hz-line", "--accent": "--hz-accent-text", "--subtle": "--hz-canvas",
    "--subtle-border": "--hz-line-soft",
}


def _first_paint(css: str) -> dict[str, dict[str, str]]:
    """What each mode paints with: the black theme sets data-theme="dark" and
    data-appearance="oled", so it takes the dark block with the oled block on top."""
    light, dark = _block(css, ":root"), _block(css, ':root[data-theme="dark"]')
    oled = {**dark, **(_block(css, ':root[data-appearance="oled"]') if ':root[data-appearance="oled"] {' in css else {})}
    return {"light": light, "dark": dark, "oled": oled}


def test_first_paint_colours_are_the_builtin_theme_in_every_mode():
    resolved = theme.resolve()
    expected = {m: {k: v.lower() for k, v in theme.css_variables(resolved, m).items()} for m in theme.MODES}
    app = _first_paint((ROOT / "portal/src/app/app.css").read_text(encoding="utf-8"))
    portal = _first_paint((ROOT / "portal/src/portal.css").read_text(encoding="utf-8"))
    for mode in theme.MODES:
        for name in _APP_FIRST_PAINT:
            assert app[mode].get(name) == expected[mode][name], ("app.css", mode, name)
        for name in _PORTAL_FIRST_PAINT:
            assert portal[mode].get(name) == expected[mode][name], ("portal.css", mode, name)
        # The console's own names are not replaced when the theme loads, and the black
        # theme keeps the dark console, as it did before.
        console_mode = "light" if mode == "light" else "dark"
        for name, source in _PORTAL_CONSOLE.items():
            assert portal[mode].get(name) == expected[console_mode][source], ("portal.css", mode, name)


def test_the_loaded_theme_replaces_every_first_paint_colour():
    """After /api/chat/theme answers, the page sets its css variables on <html>.
    Each first-paint colour must be among them, in every mode, so none outlives the load."""
    payload = theme.public(theme.resolve())
    for mode in theme.MODES:
        names = set(payload["css"][mode])
        assert set(_APP_FIRST_PAINT) <= names, mode
        assert set(_PORTAL_FIRST_PAINT) <= names, mode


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
