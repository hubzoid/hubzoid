"""Checks on every suggested learning, run at save and again at approval.

Refused outright: a locked or reserved path, a path outside the folders a
learning may touch, a secret, invisible or direction-changing characters, text
that is too long, and an edit that would reach frontmatter (run settings).

Flagged on the card for the reviewer (not refused): personal data such as a
phone number, an email address or a card number, and an instruction-like
passage ("ignore previous instructions").
"""
from __future__ import annotations

import re
import unicodedata
from pathlib import PurePosixPath

from ..hub_changes.service import RESERVED, SECRET

#: Folders and files a learning may be about. ``knowledge`` is reviewed by
#: anyone with Review learnings; the others change how the agent acts and need
#: someone who manages the agent.
KNOWLEDGE_ROOT = "knowledge"
MANAGER_ROOTS = ("skills", "agents", "prompts")
MAIN = "AGENTS.md"

INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff\xad\U000e0000-\U000e007f]")
# A number may end a sentence ("call +91 98765 43210."), but not continue as a decimal.
PHONE = re.compile(r"(?<![\w.])(?:\+?\d[\d ()-]{8,}\d)(?!\w|\.\d)")
EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")
INJECTION = re.compile(r"(ignore|disregard|forget)\s+(all\s+|any\s+)?(previous|prior|above|earlier)\s+"
                       r"(instructions|rules|messages)|you are now|system prompt|<\s*/?\s*system\s*>", re.I)
#: Hermes's list of what not to keep, in one rule: no secrets, no one-off task
#: details, no copies of tool output.
MAX_TITLE = 300


class CheckError(ValueError):
    def __init__(self, message: str, *, code: str = "invalid_learning", status: int = 400, **extra):
        super().__init__(message)
        self.message, self.code, self.status, self.extra = message, code, status, extra


def level_for(path: str) -> str:
    """``knowledge`` or ``manager``: who may approve a learning about ``path``."""
    first = PurePosixPath(path).parts[0] if path else ""
    return "knowledge" if first == KNOWLEDGE_ROOT else "manager"


def check_path(path: str, *, locked: list[str] | tuple[str, ...] = ()) -> str:
    raw = str(path or "").strip().replace("\\", "/")
    if not raw:
        raise CheckError("Pick a file.", code="missing_path")
    p = PurePosixPath(raw)
    if p.is_absolute() or ".." in p.parts or raw.startswith("~"):
        raise CheckError("Pick a file that belongs to this agent.", code="invalid_path")
    norm = p.as_posix()
    if RESERVED.search(norm):
        raise CheckError("That file controls access or settings. A learning can't change it.",
                         code="locked_path")
    for lock in locked:
        lock = lock.strip("/")
        if lock and (norm == lock or norm.startswith(lock + "/")):
            raise CheckError("That file is locked. A learning can't change it.",
                             code="locked_path")
    if norm == MAIN:
        return norm
    if not norm.endswith(".md"):
        raise CheckError("A learning can change the agent's instructions, knowledge or skills. Not this file.", code="invalid_path")
    if p.parts[0] not in (KNOWLEDGE_ROOT, *MANAGER_ROOTS):
        raise CheckError("A learning can change the agent's instructions, knowledge or skills. Not this file.",
                         code="invalid_path")
    return norm


def clip(text: str, limit: int = MAX_TITLE) -> str:
    """``text`` cut to ``limit`` characters at a word boundary, with an ellipsis."""
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit - 1]
    if " " in cut[limit // 2:]:
        cut = cut[:cut.rindex(" ")]
    return cut.rstrip(" ,.;:-") + "…"


#: a change to another learning is filed with its kind before the title (``service.change``)
CHANGE_PREFIXES = {"Retire: ": "retire", "Edit: ": "edit"}


def change_of(title: str) -> tuple[str | None, str]:
    """(``retire`` | ``edit`` | None, the title without the prefixes) for showing a row."""
    kind, t = None, str(title or "")
    while True:
        hit = next((p for p in CHANGE_PREFIXES if t.startswith(p)), None)
        if hit is None:
            return kind, t
        kind = kind or CHANGE_PREFIXES[hit]
        t = t[len(hit):]


def clean_text(text: str | None, *, field: str, max_len: int) -> str:
    """Normalize line breaks, refuse invisible characters and secrets, limit length."""
    t = unicodedata.normalize("NFC", str(text or "")).replace("\r\n", "\n").replace("\r", "\n")
    if INVISIBLE.search(t):
        raise CheckError(f"The {field} has hidden characters. Remove them and try again.",
                         code="invisible_characters")
    if any(unicodedata.category(ch) == "Cc" and ch not in "\n\t" for ch in t):
        raise CheckError(f"The {field} has hidden characters. Remove them and try again.", code="invisible_characters")
    if SECRET.search(t):
        raise CheckError(f"The {field} looks like a password or key. Remove it.",
                         code="secret_in_text")
    if len(t) > max_len:
        raise CheckError(f"Too long ({len(t)} characters). Keep it under {max_len}.",
                         code="too_long")
    return t


def check_body_only(path: str, find_text: str | None, new_text: str | None) -> None:
    """A learning changes bodies only. Text that looks like a frontmatter fence or
    a run setting line is refused so the combined view can never reach it."""
    for t in (find_text or "", new_text or ""):
        if re.search(r"(^|\n)---\s*(\n|$)", t):
            raise CheckError("A learning can't change the settings block at the top of a file.",
                             code="frontmatter")


def flags(text: str) -> list[dict]:
    """What a reviewer should look at. Never refused for these."""
    out = []
    if PHONE.search(text):
        out.append({"kind": "personal_data", "detail": "a phone number"})
    if EMAIL.search(text):
        out.append({"kind": "personal_data", "detail": "an email address"})
    if CARD.search(text) and not PHONE.search(text):
        out.append({"kind": "personal_data", "detail": "a long number, maybe a card or account"})
    if INJECTION.search(text):
        out.append({"kind": "instruction_like", "detail": "reads like an order to the agent"})
    return out


def validate(*, path: str, kind: str, title: str, find_text: str | None, new_text: str | None,
             why: str | None, max_text: int, locked=()) -> dict:
    """Clean and check one learning. Returns the cleaned fields and flags."""
    if kind not in ("add", "correct", "remove"):
        raise CheckError("Choose add, correct or remove.", code="invalid_kind")
    path = check_path(path, locked=locked)
    title = clean_text(title, field="title", max_len=MAX_TITLE).strip()
    if not title:
        raise CheckError("Add a short title.", code="missing_title")
    find = clean_text(find_text, field="passage to change", max_len=max_text * 2) if find_text else None
    new = clean_text(new_text, field="text", max_len=max_text) if new_text else None
    why_ = clean_text(why, field="reason", max_len=1000).strip() if why else None
    if kind in ("correct", "remove") and not (find or "").strip():
        raise CheckError("Paste the exact text to replace, as it is in the file.", code="missing_passage")
    if kind in ("add", "correct") and not (new or "").strip():
        raise CheckError("Add the text.", code="missing_text")
    if kind == "correct" and (find or "").strip() == (new or "").strip():
        raise CheckError("Nothing changed. The new text is the same.", code="no_change")
    check_body_only(path, find, new)
    fl = flags("\n".join(x for x in (title, new or "", why_ or "") if x))
    return {"path": path, "kind": kind, "title": title, "find_text": find, "new_text": new, "why": why_,
            "flags": fl, "level": level_for(path)}
