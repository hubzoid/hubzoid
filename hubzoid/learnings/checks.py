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


#: A title made from a learning's text: a short headline, never a paragraph.
SHORT_TITLE = 80
# "> 5,000" and ">= 3" compare; any other leading ">" is a quote.
_MD_LINE = re.compile(r"^\s*(?:#{1,6}\s+|>(?!\s*[\d=])\s*|[-*+]\s+(?:\[[ xX]\]\s+)?|\d+[.)]\s+)+")
_MD_LINK = re.compile(r"!?\[([^\]]*)\]\((?:[^()]|\([^()]*\))*\)")   # [text](url), parentheses in the url too
_MD_REF = re.compile(r"(?<!\w)!?\[([^\]]*)\]\[[^\]]*\]")                      # [text][ref] and [text][]
_MD_AUTO = re.compile(r"<((?:https?|mailto):[^>\s]+)>")
_MD_CLOSE = re.compile(r"\s+#+\s*$")                                         # "## Pricing ##"
_MD_CODE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")
# Marks count only in pairs around words, so "price * 0.8", "*.csv" and "a_b" keep their characters.
_MD_PAIRS = (re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*"),
             re.compile(r"(?<!\w)__(?=\S)(?!\w+__(?:\.\w|\())(.+?)(?<=\S)__(?!\w)"),   # not __init__.py
             re.compile(r"(?<![\w*])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*])"),
             re.compile(r"(?<!\w)_(?=[^\s_])(.+?)(?<=[^\s_])_(?!\w)"),
             re.compile(r"~~(?=\S)(.+?)(?<=\S)~~"))
# Half a pair, left when an older title was cut: "**Refunds take 7".
_MD_HALF = re.compile(r"(?<![\w*])\*\*(?=\w)|(?<=\w)\*\*(?![\w*])|`+")


def plain(text: str | None) -> str:
    """One line of Markdown as plain words: no heading, list or quote marks,
    no bold, code or link syntax. Code keeps every character."""
    raw = str(text or "")
    t = _MD_LINE.sub("", raw)
    if t != raw:
        t = _MD_CLOSE.sub("", t)
    code: list[str] = []

    def keep(m: re.Match) -> str:
        code.append(m.group(2))
        return f"\x00{len(code) - 1}\x00"

    t = _MD_CODE.sub(keep, t.replace("\x00", ""))
    for link in (_MD_LINK, _MD_REF, _MD_AUTO, *_MD_PAIRS):
        t = link.sub(r"\1", t)
    t = _MD_HALF.sub("", t)
    t = re.sub("\x00(\\d+)\x00", lambda m: code[int(m.group(1))], t)
    t = " ".join(t.split()).strip()
    return t if re.search(r"\w", t) else ""


def clip_words(text: str, limit: int = SHORT_TITLE) -> str:
    """Like ``clip``, but never cuts a word: it ends at the last space that
    fits. A first word longer than the limit (a long name or address) is kept
    whole, up to ``MAX_TITLE``."""
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit]          # the character after it is checked too: a space there ends a word
    if text[limit] == " ":
        return cut.rstrip(" ,.;:-") + "…"
    if " " in cut and cut.rindex(" ") >= limit // 2:
        return cut[:cut.rindex(" ")].rstrip(" ,.;:-") + "…"
    # A long word early on (a name, a path, an address): keep it whole rather
    # than leave a stub like "Use…". Past MAX_TITLE there is no word left to save.
    end = text.find(" ", limit)
    head = text if end < 0 else text[:end]
    if end >= 0:
        head = head.rstrip(" ,.;:-") + "…"
    return head if len(head) <= MAX_TITLE else head[:MAX_TITLE - 1] + "…"


def title_from(text: str | None, limit: int = SHORT_TITLE) -> str:
    """A title for a learning saved without one: the text's first heading, or
    else its first line, in plain words and cut at a word."""
    lines = [ln for ln in str(text or "").replace("\r", "").split("\n") if ln.strip()]
    heading = next((ln for ln in lines if re.match(r"^\s*#{1,6}\s+\S", ln)), None)
    for ln in ([heading] if heading else []) + lines:
        t = plain(ln)
        if t:
            return clip_words(t, limit)
    return ""


def display_title(title: str | None, text: str | None = None, limit: int = SHORT_TITLE) -> str:
    """The title to show. Older learnings saved from chat took the first 300
    characters of their text as the title ("## Reporting a price… The `price`
    field…"): when the title is the start of the text, it is made again from
    the text. Any other title only loses its Markdown marks, and a long one is
    cut at a word. Nothing stored changes."""
    t = " ".join(str(title or "").split())
    body = " ".join(str(text or "").split())
    stem = t.rstrip("…").rstrip()
    if body and len(stem) >= 20 and body.startswith(stem):
        made = title_from(text, limit)
        if made:
            return made
    if not t:
        return ""
    # A title made only of marks ("**") falls back to the text, then to a word.
    return clip_words(plain(t), limit) or title_from(text, limit) or "Learning"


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
