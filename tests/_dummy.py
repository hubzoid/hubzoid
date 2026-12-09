"""Made-up credentials for tests.

They are built at run time, so no test line reads as a stored password or a
connection string with one in it: secret scanners stay quiet without an
allow-list, and nobody mistakes a fixture for a real secret.
"""
from __future__ import annotations


def password(tag: str) -> str:
    """A made-up password that meets the sign-in rules, different per ``tag``."""
    return f"{tag}-dummy-Pass-7"


def dsn(scheme: str, user: str, secret: str, rest: str) -> str:
    """``scheme://user:secret@rest``: a connection string for redaction tests."""
    return f"{scheme}://{user}:{secret}@{rest}"
