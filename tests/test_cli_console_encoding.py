"""The CLI never crashes on a ✓ or ✗ the console can't encode (HUB-211):
a Windows console on cp1252 raised UnicodeEncodeError mid `eval run`."""
from __future__ import annotations

import io
import os
import subprocess
import sys

from hubzoid import cli


def test_a_legacy_code_page_stream_prints_a_replacement_instead_of_crashing(monkeypatch):
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", stream)
    cli._safe_console_streams()
    print("✓ passed ✗ failed")
    stream.flush()
    assert raw.getvalue().decode("cp1252").strip() == "? passed ? failed"


def test_a_utf8_stream_is_left_alone(monkeypatch):
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", stream)
    cli._safe_console_streams()
    assert stream.errors == "strict"


def test_the_command_line_survives_a_cp1252_console():
    env = {**os.environ, "PYTHONIOENCODING": "cp1252", "HUBZOID_TELEMETRY": "off"}
    code = "import sys; sys.argv = ['hubzoid', '--version']; from hubzoid import cli; " \
           "cli._safe_console_streams(); cli.console.print('[green]✓[/green] ok')"
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, timeout=60)
    assert out.returncode == 0, out.stderr.decode(errors="replace")
    assert b"? ok" in out.stdout
