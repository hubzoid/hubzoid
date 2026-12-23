"""The theme token contract shared by the chat app and the Console.

One resolved token set per appearance mode (light, dark, OLED) drives both
surfaces: the chat app's CSS variables and the Console's Ant Design tokens are
both generated from it (``css_variables``, ``antd_tokens``), so choosing an
agent never recolours the application and the two surfaces never drift.

A deployment may override tokens in ``branding/theme.json``::

    {"version": 1,
     "palettes": {"light": {"action": "#B5471F", "actionText": "#FFFFFF"}},
     "typography": {"fontFamily": "system", "monoFamily": "system-mono",
                    "baseSize": 16, "lineHeight": 1.5},
     "shape": {"controlRadius": 8, "cardRadius": 14}}

Colours are opaque six-digit hex only: no alpha, URLs, CSS expressions or
variable names. Every mode is checked for contrast (4.5:1 text, 3:1 focus and
control boundaries) and a failure names the mode, the pair and the measured
ratio. Customer colours are never adjusted silently.

The built-in palettes come from ``hubzoid-theme.json`` beside this file, a byte
copy of Hubzoid Studio's ``hubzoid-theme-app.json`` export (HubzoidStudio
``tokens/tokens.json``, app part). Change the theme in Studio, then copy the
file. ``tests/test_chat_theme_source.py`` checks its shape, its contrast and that it
ships in the wheel.

A deployment that overrides any colour of a mode was checked against the
palette that came before Studio's export. That mode keeps filling its other
tokens from that earlier palette (``LEGACY``), so its look and its contrast do
not move under it. Dark overrides also keep OLED on the earlier palette. A mode
with no colour override gets the current built-in palette. Typography and
shape fill from the current defaults either way.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

MODES = ("light", "dark", "oled")
HEX = re.compile(r"^#[0-9A-Fa-f]{6}$")

TOKENS = (
    "canvas", "surface", "elevated", "sunken", "hover", "pressed",
    "text", "bodyText", "mutedText", "border", "borderSoft", "input",
    "action", "actionText", "actionHover", "actionActive", "actionSoft", "link",
    "focus", "selection", "selectionText", "danger", "dangerText",
    "successText", "successBackground", "successBorder",
    "warningText", "warningBackground", "warningBorder",
    "errorText", "errorBackground", "errorBorder",
    "infoText", "infoBackground", "infoBorder",
)

# The palette before Studio's export (to 2.2.7). Frozen: deployments that override
# colours fill the rest of that mode from here. Do not change these values.
_LEGACY_LIGHT = {
    # Studio: white page, soft neutral sidebar, restrained boundaries.
    "canvas": "#FFFFFF", "surface": "#FAFAF8", "elevated": "#FFFFFF", "sunken": "#F2F2F0",
    "hover": "#E7E6E2", "pressed": "#DDDCDA",
    "text": "#0B0B0C", "bodyText": "#242426", "mutedText": "#5E5E65",
    "border": "#E7E6E2", "borderSoft": "#EFEFEC", "input": "#89898F",
    "action": "#B5471F", "actionText": "#FFFFFF", "actionHover": "#913617",
    "actionActive": "#7D2E18", "actionSoft": "#F8E8DF", "link": "#B5471F",
    "focus": "#6B6B70", "selection": "#F8E8DF", "selectionText": "#242421",
    "danger": "#B3312C", "dangerText": "#FFFFFF",
    "successText": "#286841", "successBackground": "#EAF4EC", "successBorder": "#C9E2D1",
    "warningText": "#795416", "warningBackground": "#FAF0DB", "warningBorder": "#EFDCA6",
    "errorText": "#B3312C", "errorBackground": "#FBEAE7", "errorBorder": "#F0CBC5",
    # Information uses the accent's soft tint: one accent, no blue.
    "infoText": "#B5471F", "infoBackground": "#FBEDE7", "infoBorder": "#F1CDBE",
}

_LEGACY_DARK = {
    # Studio: neutral near-black, raised menus, quiet hairlines and Signal Orange.
    "canvas": "#111113", "surface": "#151516", "elevated": "#222224", "sunken": "#222224",
    "hover": "#222224", "pressed": "#2C2C30",
    "text": "#FAFAF8", "bodyText": "#EBEBE9", "mutedText": "#B5B5BC",
    "border": "#29292E", "borderSoft": "#232327", "input": "#6B6B70",
    "action": "#E5572A", "actionText": "#0B0B0C", "actionHover": "#F06A40",
    "actionActive": "#DE5126", "actionSoft": "#2B1F1A", "link": "#F28B66",
    "focus": "#B5B5BC", "selection": "#3A2A22", "selectionText": "#ECECEC",
    "danger": "#E0716A", "dangerText": "#111111",
    "successText": "#9FD0AE", "successBackground": "#17261C", "successBorder": "#2D4A39",
    "warningText": "#E6C283", "warningBackground": "#2B2518", "warningBorder": "#5A4826",
    "errorText": "#F0A09A", "errorBackground": "#2E1C1B", "errorBorder": "#633838",
    "infoText": "#F28B66", "infoBackground": "#2B1F1A", "infoBorder": "#5A3324",
}

# Black: true black surfaces for OLED screens, otherwise the dark palette.
_LEGACY_OLED = dict(_LEGACY_DARK, **{
    "canvas": "#000000", "surface": "#000000", "elevated": "#141414", "sunken": "#1C1C1C",
    "hover": "#191919", "pressed": "#222222", "border": "#262626", "borderSoft": "#1A1A1A",
    "actionSoft": "#2B1F1A", "selection": "#2B1F1A",
})

LEGACY = {"light": _LEGACY_LIGHT, "dark": _LEGACY_DARK, "oled": _LEGACY_OLED}

#: Hubzoid Studio's app theme export, shipped with the package.
SOURCE = Path(__file__).with_name("hubzoid-theme.json")


def _load_builtin() -> dict[str, dict[str, str]]:
    data = json.loads(SOURCE.read_text(encoding="utf-8"))
    palettes = data["palettes"]
    for mode in MODES:
        if set(palettes[mode]) != set(TOKENS):
            raise RuntimeError(f"{SOURCE.name}: {mode} does not carry exactly the theme tokens")
    return {mode: dict(palettes[mode]) for mode in MODES}


BUILTIN = _load_builtin()
_LIGHT, _DARK, _OLED = BUILTIN["light"], BUILTIN["dark"], BUILTIN["oled"]
#: Background tokens a dark override does not carry into OLED.
_OLED_OWN = ("canvas", "surface", "elevated", "sunken", "hover", "pressed", "border",
             "borderSoft")

FONTS = {
    "inter": 'Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif',
    "system": '-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif',
    "serif": 'Georgia, "Times New Roman", serif',
}
MONO_FONTS = {
    "jetbrains-mono": '"JetBrains Mono", ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace',
    "system-mono": 'ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace',
}
TYPOGRAPHY_DEFAULTS = {"fontFamily": "inter", "monoFamily": "jetbrains-mono", "baseSize": 14,
                       "lineHeight": 1.55}
SHAPE_DEFAULTS = {"controlRadius": 8, "cardRadius": 12}

# (foreground, background, minimum ratio, what it is)
PAIRS = (
    ("text", "canvas", 4.5, "text on the page"),
    ("text", "surface", 4.5, "text on panels"),
    ("text", "elevated", 4.5, "text on cards and dialogs"),
    ("bodyText", "canvas", 4.5, "message text"),
    ("mutedText", "canvas", 4.5, "secondary text on the page"),
    ("mutedText", "surface", 4.5, "secondary text on panels"),
    ("mutedText", "elevated", 4.5, "secondary text on cards"),
    ("actionText", "action", 4.5, "button label"),
    ("actionText", "actionHover", 4.5, "button label on hover"),
    ("link", "canvas", 4.5, "links on the page"),
    ("link", "elevated", 4.5, "links on cards"),
    ("selectionText", "selection", 4.5, "selected item"),
    ("dangerText", "danger", 4.5, "destructive button label"),
    ("successText", "successBackground", 4.5, "success message"),
    ("warningText", "warningBackground", 4.5, "warning message"),
    ("errorText", "errorBackground", 4.5, "error message"),
    ("infoText", "infoBackground", 4.5, "information message"),
    ("errorText", "canvas", 4.5, "error text on the page"),
    ("focus", "canvas", 3.0, "focus ring"),
    ("input", "canvas", 3.0, "input boundary"),
    ("action", "canvas", 3.0, "button boundary"),
)

LIMITS = {"manifest_bytes": 64 * 1024}


class ThemeError(ValueError):
    def __init__(self, code: str, message: str, *, pointer: str | None = None, **extra: Any):
        super().__init__(message)
        self.code = code
        self.message = message
        self.pointer = pointer
        self.extra = extra


def _luminance(hex_colour: str) -> float:
    def channel(v: int) -> float:
        c = v / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (int(hex_colour[i:i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast(a: str, b: str) -> float:
    la, lb = _luminance(a), _luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def _check_object(value: Any, allowed: set[str], pointer: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ThemeError("validation_failed", f"{pointer or '/'} must be an object.", pointer=pointer)
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ThemeError("unknown_key", f"Unknown key {unknown[0]!r} at {pointer or '/'}.",
                         pointer=f"{pointer}/{unknown[0]}")
    return value


def validate_manifest(manifest: Any) -> dict:
    """Check a theme manifest's shape. Returns it normalised (colours upper
    case). Raises ``ThemeError``. Contrast is checked by ``resolve``."""
    manifest = _check_object(manifest, {"version", "palettes", "typography", "shape"}, "")
    if manifest.get("version") != 1:
        raise ThemeError("unsupported_schema", "theme.json needs \"version\": 1.", pointer="/version")
    out: dict = {"version": 1}
    palettes = _check_object(manifest.get("palettes"), set(MODES), "/palettes")
    out["palettes"] = {}
    for mode, colours in palettes.items():
        colours = _check_object(colours, set(TOKENS), f"/palettes/{mode}")
        clean = {}
        for token, colour in colours.items():
            if not isinstance(colour, str) or not HEX.match(colour):
                raise ThemeError("validation_failed",
                                 f"{mode}.{token} must be a six-digit hex colour like #B5471F.",
                                 pointer=f"/palettes/{mode}/{token}")
            clean[token] = colour.upper()
        out["palettes"][mode] = clean
    typo = _check_object(manifest.get("typography"), set(TYPOGRAPHY_DEFAULTS), "/typography")
    if "fontFamily" in typo and typo["fontFamily"] not in FONTS:
        raise ThemeError("validation_failed", f"fontFamily must be one of {', '.join(FONTS)}.",
                         pointer="/typography/fontFamily")
    if "monoFamily" in typo and typo["monoFamily"] not in MONO_FONTS:
        raise ThemeError("validation_failed", f"monoFamily must be one of {', '.join(MONO_FONTS)}.",
                         pointer="/typography/monoFamily")
    if "baseSize" in typo and (not isinstance(typo["baseSize"], int) or isinstance(typo["baseSize"], bool)
                               or not 14 <= typo["baseSize"] <= 20):
        raise ThemeError("validation_failed", "baseSize is a whole number of pixels from 14 to 20.",
                         pointer="/typography/baseSize")
    if "lineHeight" in typo and (not isinstance(typo["lineHeight"], (int, float))
                                 or isinstance(typo["lineHeight"], bool)
                                 or not 1.4 <= typo["lineHeight"] <= 2):
        raise ThemeError("validation_failed", "lineHeight is from 1.4 to 2.", pointer="/typography/lineHeight")
    out["typography"] = dict(typo)
    shape = _check_object(manifest.get("shape"), set(SHAPE_DEFAULTS), "/shape")
    for key, top in (("controlRadius", 16), ("cardRadius", 24)):
        if key in shape and (not isinstance(shape[key], int) or isinstance(shape[key], bool)
                             or not 0 <= shape[key] <= top):
            raise ThemeError("validation_failed", f"{key} is a whole number of pixels from 0 to {top}.",
                             pointer=f"/shape/{key}")
    out["shape"] = dict(shape)
    return out


def contrast_failures(palettes: dict[str, dict[str, str]]) -> list[dict]:
    failures = []
    for mode in MODES:
        pal = palettes[mode]
        for fg, bg, minimum, what in PAIRS:
            ratio = contrast(pal[fg], pal[bg])
            if ratio + 1e-9 < minimum:
                failures.append({"mode": mode, "foreground": fg, "background": bg,
                                 "ratio": round(ratio, 2), "minimum": minimum, "what": what})
    return failures


def resolve(manifest: dict | None = None, *, check: bool = True) -> dict:
    """The complete theme: every token in every mode, typography and shape.
    Raises ``ThemeError(contrast_failure)`` when ``check`` and a pair fails."""
    manifest = validate_manifest(manifest) if manifest else {"version": 1, "palettes": {},
                                                               "typography": {}, "shape": {}}
    given = manifest["palettes"]
    # A mode with colour overrides keeps the palette it was checked against (see the module notes).
    light = LEGACY["light"] if given.get("light") else BUILTIN["light"]
    dark = LEGACY["dark"] if given.get("dark") else BUILTIN["dark"]
    oled = LEGACY["oled"] if given.get("dark") or given.get("oled") else BUILTIN["oled"]
    palettes = {
        "light": {**light, **given.get("light", {})},
        "dark": {**dark, **given.get("dark", {})},
        "oled": {**oled,
                 **{k: v for k, v in given.get("dark", {}).items() if k not in _OLED_OWN},
                 **given.get("oled", {})},
    }
    if check:
        failures = contrast_failures(palettes)
        if failures:
            first = failures[0]
            raise ThemeError(
                "contrast_failure",
                (f"{first['mode']}: {first['foreground']} on {first['background']} "
                 f"({first['what']}) is {first['ratio']}:1, it needs {first['minimum']}:1."),
                pointer=f"/palettes/{first['mode']}/{first['foreground']}", failures=failures)
    typography = {**TYPOGRAPHY_DEFAULTS, **manifest["typography"]}
    shape = {**SHAPE_DEFAULTS, **manifest["shape"]}
    return {"version": 1, "palettes": palettes, "typography": typography, "shape": shape}


def css_variables(resolved: dict, mode: str) -> dict[str, str]:
    """CSS custom properties for one mode, for the chat app and the Console."""
    p = resolved["palettes"][mode]
    t = resolved["typography"]
    s = resolved["shape"]
    return {
        # chat app (app.css)
        "--hz-bg": p["canvas"], "--hz-canvas": p["surface"], "--hz-raised": p["elevated"],
        "--hz-sunken": p["sunken"], "--hz-hover": p["hover"], "--hz-active": p["pressed"],
        "--hz-ink": p["text"], "--hz-body": p["bodyText"], "--hz-mute": p["mutedText"],
        "--hz-line": p["border"], "--hz-line-soft": p["borderSoft"], "--hz-input": p["input"],
        "--hz-accent": p["action"], "--hz-accent-hover": p["actionHover"],
        "--hz-accent-active": p["actionActive"],
        "--hz-accent-ink": p["actionText"], "--hz-accent-soft": p["actionSoft"],
        "--hz-accent-text": p["link"], "--hz-danger": p["errorText"],
        "--hz-danger-solid": p["danger"], "--hz-danger-ink": p["dangerText"],
        "--hz-danger-soft": p["errorBackground"],
        "--hz-success": p["successText"], "--hz-success-soft": p["successBackground"],
        "--hz-warning": p["warningText"], "--hz-warning-soft": p["warningBackground"],
        "--hz-info": p["infoText"], "--hz-info-soft": p["infoBackground"],
        "--hz-code-bg": p["surface"], "--hz-focus": p["focus"],
        "--hz-selection": p["selection"], "--hz-selection-ink": p["selectionText"],
        "--hz-font-sans": FONTS[t["fontFamily"]], "--hz-font-mono": MONO_FONTS[t["monoFamily"]],
        "--hz-line-height": str(t["lineHeight"]),
        "--hz-radius-control": f"{s['controlRadius']}px", "--hz-radius-card": f"{s['cardRadius']}px",
        # Console (portal.css)
        "--paper": p["elevated"], "--canvas": p["surface"], "--ink": p["text"],
        "--mute": p["mutedText"], "--line": p["border"], "--accent": p["link"],
        "--subtle": p["surface"], "--subtle-border": p["borderSoft"],
    }


def public(resolved: dict) -> dict:
    """What ``GET /api/chat/theme`` returns: tokens, typography, shape and the
    CSS variables of each mode. No source paths or draft data."""
    return {
        "version": 1,
        "palettes": resolved["palettes"],
        "typography": resolved["typography"],
        "shape": resolved["shape"],
        "css": {mode: css_variables(resolved, mode) for mode in MODES},
        "fonts": {"sans": FONTS[resolved["typography"]["fontFamily"]],
                  "mono": MONO_FONTS[resolved["typography"]["monoFamily"]]},
    }
