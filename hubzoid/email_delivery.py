"""Owner email: a workflow tells the person it runs as that something is ready.

The recipient is always the run's own account email (see `workflows.identity`).
There is no to/cc/bcc parameter anywhere, so neither workflow code nor a model
can address anyone else. Links to published artifacts are authenticated viewer
links (`/portal/artifacts/<id>`), never public-link tokens.

Delivery uses one deployment-wide SMTP sender (`HUBZOID_SMTP_*`; a hub may
override, and Agent X's layered configuration can supply the values from an AWS
secret). `HUBZOID_EMAIL_DELIVERY=preview` writes the message to a private outbox
(`<hub>/.hubzoid/outbox/<person>/`) and says plainly that nothing was sent.
Missing configuration or an unusable recipient (`admin@localhost`, a
single-label domain, a pending or blocked account) is refused, never reported
as success.

Retries. Each send is recorded in `hz_email_deliveries` under a key unique to
its workflow step, before anything is sent:

  * the row moves to `sending` only after the server accepted the recipient,
    just before `DATA`. A failure before that point means nothing could have
    been accepted, so a retry sends again;
  * a crash or disconnect after `DATA` started is **ambiguous**: the message may
    or may not have been accepted. It is never resent automatically;
  * a re-executed step whose message was already accepted returns the recorded
    result instead of sending twice.

`accepted` means the SMTP server took the message for delivery. It does not
mean it reached the inbox; SMTP gives no such confirmation and no exactly-once
guarantee. The Message-ID is derived from the delivery id, so a duplicate is
recognizable. Credentials are sent only over TLS with certificate and hostname
verification, and never appear in results, records or logs.
"""
from __future__ import annotations

import html
import functools
import json
import logging
import os
import re
import secrets
import smtplib
import ssl
import time
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

log = logging.getLogger("hubzoid.email")

MAX_SUBJECT = 300
MAX_BODY = 1_000_000
MAX_HTML = 100_000        # markup of an html body; Gmail clips messages near 102 KB
FORMATS = ("text", "markdown", "html")
MAX_ATTEMPTS = 3          # tries for failures that happen before DATA
_TRUE = ("1", "true", "yes", "on")
_DOMAIN = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")


class EmailError(RuntimeError):
    """The email was not accepted for delivery. `result` has the details."""

    def __init__(self, result: dict):
        super().__init__(result["message"])
        self.result = result

    def __reduce__(self):
        # Workflow errors are pickled into the run's history.
        return (self.__class__, (self.result,))


@dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    username: str
    password: str
    sender: str
    starttls: bool
    use_ssl: bool
    timeout: float
    mode: str               # smtp | ses | mailbox | preview
    ses_region: str = ""
    ses_configuration_set: str = ""
    ses_identity_arn: str = ""
    mailbox: str = ""       # mailbox mode: the email channel id that sends


MODES = ("smtp", "ses", "mailbox", "preview")
PROVIDER = {"smtp": "the SMTP server", "ses": "Amazon SES", "mailbox": "the connected mailbox's provider"}


def config(env=None) -> SmtpConfig:
    env = os.environ if env is None else env
    use_ssl = (env.get("HUBZOID_SMTP_SSL") or "").strip().lower() in _TRUE
    starttls_raw = (env.get("HUBZOID_SMTP_STARTTLS") or "true").strip().lower()
    try:
        port = int(env.get("HUBZOID_SMTP_PORT") or (465 if use_ssl else 587))
    except ValueError:
        port = 465 if use_ssl else 587
    try:
        timeout = float(env.get("HUBZOID_SMTP_TIMEOUT") or 30)
    except ValueError:
        timeout = 30.0
    mode = (env.get("HUBZOID_EMAIL_DELIVERY") or "smtp").strip().lower()
    # In mailbox mode the connected mailbox is the sender (the provider sends as
    # it), so a deployment-wide HUBZOID_EMAIL_FROM never applies there. The
    # older HUBZOID_SMTP_FROM still works where the sender is configured.
    sender = "" if mode == "mailbox" else (env.get("HUBZOID_EMAIL_FROM") or env.get("HUBZOID_SMTP_FROM") or "")
    return SmtpConfig(
        host=(env.get("HUBZOID_SMTP_HOST") or "").strip(), port=port,
        username=(env.get("HUBZOID_SMTP_USERNAME") or "").strip(),
        password=env.get("HUBZOID_SMTP_PASSWORD") or "",
        sender=sender.strip(),
        starttls=(not use_ssl) and starttls_raw in _TRUE, use_ssl=use_ssl,
        timeout=timeout, mode=mode if mode in MODES else "invalid",
        ses_region=(env.get("HUBZOID_SES_REGION") or env.get("AWS_REGION")
                    or env.get("AWS_DEFAULT_REGION") or "").strip(),
        ses_configuration_set=(env.get("HUBZOID_SES_CONFIGURATION_SET") or "").strip(),
        ses_identity_arn=(env.get("HUBZOID_SES_IDENTITY_ARN") or "").strip(),
        mailbox=(env.get("HUBZOID_EMAIL_MAILBOX") or "").strip())


def _one_address(value: str) -> bool:
    """A sender: one address, optionally with a display name ("Reports <r@x.com>")."""
    from email.utils import getaddresses

    if not value or "\r" in value or "\n" in value:
        return False
    parsed = getaddresses([value])
    return len(parsed) == 1 and parsed[0][1].count("@") == 1


def _address(value: str) -> str:
    from email.utils import parseaddr

    return parseaddr(value)[1].strip().lower()


def config_problem(cfg: SmtpConfig) -> str | None:
    """Why this configuration cannot send, or None. Mailbox mode also needs
    `mailbox_problem` (it reads the hub's channel)."""
    if cfg.mode == "invalid":
        return "HUBZOID_EMAIL_DELIVERY must be 'smtp', 'ses', 'mailbox' or 'preview'."
    if cfg.mode == "preview":
        return None
    if cfg.mode == "ses":
        if not cfg.sender:
            return ("Email is not configured: set HUBZOID_EMAIL_FROM to an address or domain "
                    "verified in Amazon SES.")
        if not _one_address(cfg.sender):
            return "HUBZOID_EMAIL_FROM must be a single email address."
        if not cfg.ses_region:
            return "Amazon SES needs a region: set HUBZOID_SES_REGION (or AWS_REGION)."
        return None
    if cfg.mode == "mailbox":
        if not cfg.mailbox:
            return ("Mailbox delivery needs HUBZOID_EMAIL_MAILBOX: the id of an email channel "
                    "(channels/<id>.yaml) on Gmail or Microsoft 365 that is connected.")
        return None
    if not cfg.host or not cfg.sender:
        return ("Email is not configured: set HUBZOID_SMTP_HOST and HUBZOID_SMTP_FROM (and "
                "HUBZOID_SMTP_USERNAME / HUBZOID_SMTP_PASSWORD if the server needs them), "
                "set HUBZOID_EMAIL_DELIVERY=ses or mailbox to send without a stored password, or "
                "set HUBZOID_EMAIL_DELIVERY=preview to write emails to a local outbox instead.")
    if not _one_address(cfg.sender):
        return "HUBZOID_SMTP_FROM must be a single email address."
    if cfg.username and not (cfg.starttls or cfg.use_ssl):
        return ("HUBZOID_SMTP_USERNAME is set but TLS is off. Hubzoid does not send SMTP "
                "credentials over an unencrypted connection: enable HUBZOID_SMTP_STARTTLS or "
                "HUBZOID_SMTP_SSL.")
    return None


def single_mailbox(value: str | None) -> bool:
    """True when `value` is exactly one bare address: no display name, list,
    group or line break, so every transport reads the same single recipient."""
    from email.utils import getaddresses

    if not value or any(c in value for c in ",;:<>\"()\r\n\t ") or value.count("@") != 1:
        return False
    parsed = getaddresses([value])
    return len(parsed) == 1 and parsed[0] == ("", value)


def recipient_problem(email: str | None) -> str | None:
    """Why `email` cannot receive mail, or None."""
    if not email or "@" not in email:
        return "The account this workflow runs as has no email address."
    if not single_mailbox(email):
        return f"{email!r} is not one plain email address, so nothing is sent to it."
    domain = email.rsplit("@", 1)[1].lower()
    if (domain in ("localhost", "localdomain") or domain.endswith((".local", ".localhost",
                                                                    ".invalid", ".test"))
            or not _DOMAIN.match(domain)):
        return (f"{email} cannot receive email (it is a local or example account). Run the "
                "workflow as a real account (run_as or HUBZOID_WORKFLOW_USER), or set "
                "HUBZOID_EMAIL_DELIVERY=preview to write the email to a local outbox.")
    return None


def _clean(detail: str, cfg: SmtpConfig | None = None) -> str:
    detail = (detail or "").replace("\r", " ").replace("\n", " ")[:300]
    if cfg and cfg.password:
        detail = detail.replace(cfg.password, "[redacted]")
    return detail


def _engine(hub_dir):
    from . import db
    from .migrations import upgrade

    eng = db.operational_engine(Path(hub_dir))
    upgrade(eng, "operational")
    return eng


def _write_private(outbox: Path, folder: Path, path: Path, data: bytes) -> None:
    """Write a previewed email readable only by the account running Hubzoid:
    the folders are 0700 and the file is created 0600, never readable by
    others even for a moment. An existing file is never overwritten."""
    for d in (outbox, folder):
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(d, 0o700)  # an outbox made by an older release was 0755
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def _record(hub_dir, delivery_id: str) -> dict | None:
    with _engine(hub_dir).connect() as c:
        r = c.execute(text("SELECT * FROM hz_email_deliveries WHERE id=:i"),
                      {"i": delivery_id}).fetchone()
    return dict(r._mapping) if r else None


def _by_key(hub_dir, idem_key: str) -> dict | None:
    with _engine(hub_dir).connect() as c:
        r = c.execute(text("SELECT * FROM hz_email_deliveries WHERE idem_key=:k"),
                      {"k": idem_key}).fetchone()
    return dict(r._mapping) if r else None


def _update(hub_dir, delivery_id: str, _fence: dict | None = None, **values) -> int:
    """Update a delivery. `_fence` ({"attempts": n}) applies it only while this
    worker's claim still holds. Returns the number of rows changed."""
    values["updated"] = time.time()
    sets = ", ".join(f"{k}=:{k}" for k in values)
    where = " AND attempts=:fence_attempts" if _fence else ""
    with _engine(hub_dir).begin() as c:
        return c.execute(text(f"UPDATE hz_email_deliveries SET {sets} WHERE id=:id{where}"),
                         {**values, "id": delivery_id,
                          **({"fence_attempts": _fence["attempts"]} if _fence else {})}).rowcount


class _LostClaim(Exception):
    """Another worker took this delivery over: this one must not send it."""


def _start_sending(hub_dir, delivery_id: str, attempts: int) -> None:
    """Mark the hand-over to the mail service, the last step before a request
    goes out. Only the worker whose claim still holds may pass: a worker that
    stalled while another took its stale claim over stops here, unsent."""
    with _engine(hub_dir).begin() as c:
        moved = c.execute(text(
            "UPDATE hz_email_deliveries SET status='sending', updated=:t WHERE id=:id AND "
            "attempts=:a AND status='connecting'"),
            dict(t=time.time(), id=delivery_id, a=attempts)).rowcount
    if moved != 1:
        raise _LostClaim(delivery_id)


_POLL = 2.0   # seconds between looks at a delivery another worker holds


def _wait(hub_dir, delivery_id: str, *, stale_after: float, sleep) -> tuple[dict, bool]:
    """Wait while another worker holds the delivery (`connecting` or `sending`).
    Returns (row, abandoned): the row once it settles, or with abandoned=True
    once it has not changed for `stale_after` seconds (its worker died)."""
    row = _record(hub_dir, delivery_id)
    seen = (row["status"], row["attempts"], row["updated"])
    waited = 0.0
    while row["status"] in ("connecting", "sending"):
        if waited >= stale_after:
            return row, True
        sleep(_POLL)
        waited += _POLL
        row = _record(hub_dir, delivery_id)
        now = (row["status"], row["attempts"], row["updated"])
        if now != seen:
            seen, waited = now, 0.0
    return row, False


def _abandon_sending(hub_dir, row: dict) -> dict:
    """A `sending` row whose worker died: the message may have gone, so it ends
    ambiguous and is never sent again. Only that exact row state is changed;
    a worker that finished meanwhile keeps its outcome."""
    with _engine(hub_dir).begin() as c:
        c.execute(text(
            "UPDATE hz_email_deliveries SET status='ambiguous', detail=:d, updated=:t WHERE id=:id "
            "AND status='sending' AND attempts=:a AND updated=:u"),
            dict(d="interrupted while the mail service was receiving the message", t=time.time(),
                 id=row["id"], a=row["attempts"], u=row["updated"]))
    return _record(hub_dir, row["id"])


def _claim(hub_dir, delivery_id: str, seen: int, message_id: str, *, stale_after: float,
           mode: str | None = None, abandoned: float | None = None) -> bool:
    """Take the next attempt of a delivery, or return False when another worker
    holds it. A `connecting` row is taken over only once it is stale (its
    worker died before sending anything), or when this worker watched it sit
    unchanged at `abandoned` (its `updated`) for that long; `sending` never is.
    The attempt records the mode it is sent by."""
    now = time.time()
    with _engine(hub_dir).begin() as c:
        return c.execute(text(
            "UPDATE hz_email_deliveries SET status='connecting', attempts=:next, message_id=:m, "
            "mode=COALESCE(:mode, mode), updated=:t WHERE id=:id AND attempts=:seen AND "
            "(status IN ('pending', 'failed') OR (status='connecting' AND (updated < :stale OR "
            "updated = :abandoned)))"),
            dict(next=seen + 1, m=message_id, mode=mode, t=now, id=delivery_id, seen=seen,
                 stale=now - stale_after, abandoned=abandoned)).rowcount == 1


def _result(row: dict, message: str, **extra) -> dict:
    return dict(status=row["status"], sent=row["status"] == "accepted",
                delivery_id=row["id"], recipient=row["recipient"], message=message, **extra)


_MESSAGES = {
    "accepted": ("Accepted by {provider} for delivery to {to}. Delivery to the inbox "
                 "is not confirmed."),
    "previewed": "Preview only: no email was sent. Saved to {outbox}.",
    "ambiguous": ("Unknown whether the email to {to} was sent: the connection ended while the "
                  "mail service was receiving it. It is not resent automatically, to avoid a "
                  "duplicate. Check the inbox, and send again only if it did not arrive."),
}


def _artifact_links(hub_dir, owner: str, artifact_ids,
                    account: str | None = None) -> list[tuple[str, str]]:
    from . import artifacts

    out = []
    for aid in artifact_ids or ():
        art = artifacts.get(hub_dir, aid)
        # Owned by this run's account: the same email and, when both are known,
        # the same chat-app account (a replacement account links nothing).
        if (art is None or art.owner != owner
                or (art.owner_account and account and art.owner_account != account)):
            raise ValueError(f"Artifact {aid!r} is not a report owned by {owner}, so it cannot "
                             "be linked in their email.")
        out.append((art.title, artifacts.viewer_url(art.id, hub_dir)))
    return out


def _formatted_body(body: str) -> str:
    """Render opt-in Markdown with fixed email styles and a structural allowlist.

    Escape raw HTML before Markdown conversion, then remove images, unsafe link
    schemes and arbitrary attributes. Only artifact links are appended by the
    delivery layer; embedded Markdown links must use HTTP(S).
    """
    from html.parser import HTMLParser
    from urllib.parse import urlsplit

    import markdown

    styles = {
        "h1": "font-size:24px;line-height:1.2;color:#087f46;margin:0 0 20px",
        "h2": "font:700 12px/1.5 monospace;text-transform:uppercase;letter-spacing:1px;"
              "border-bottom:1px solid #e7e6e2;padding-bottom:10px;margin-top:26px",
        "h3": "font-size:15px;margin-top:22px",
        "p": "margin:12px 0;line-height:1.6",
        "li": "margin:7px 0;line-height:1.6",
        "blockquote": "margin:16px 0;padding:10px 16px;border-left:3px solid #12c46a;background:#f7f8f6",
        "pre": "white-space:pre-wrap;overflow-wrap:anywhere;background:#f7f8f6;padding:12px",
        "a": "color:#087f46",
    }
    allowed = set(styles) | {"ul", "ol", "strong", "em", "code", "br", "hr"}

    class SafeEmail(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.parts = []

        def handle_starttag(self, tag, attrs):
            if tag not in allowed:
                return
            attributes = f' style="{styles[tag]}"' if tag in styles else ""
            if tag == "a":
                href = dict(attrs).get("href") or ""
                # Reject control characters and malformed URLs, even if browsers normalize them.
                try:
                    valid = not any(ord(c) < 33 for c in href) and urlsplit(href).scheme.lower() in {"https", "http"}
                except ValueError:
                    valid = False
                if valid:
                    attributes += f' href="{html.escape(href, quote=True)}"'
            self.parts.append(f"<{tag}{attributes}>")

        def handle_endtag(self, tag):
            if tag in allowed and tag not in {"br", "hr"}:
                self.parts.append(f"</{tag}>")

        def handle_data(self, data):
            self.parts.append(html.escape(data))

    parser = SafeEmail()
    parser.feed(markdown.markdown(html.escape(body)))
    parser.close()
    return "".join(parser.parts)


# html bodies: the workflow's own layout, kept to what email clients render.
_HTML_TAGS = {"a", "b", "strong", "i", "em", "u", "s", "code", "pre", "br", "hr", "p", "div", "span", "small",
              "sup", "sub", "h1", "h2", "h3", "h4", "ul", "ol", "li", "blockquote",
              "table", "thead", "tbody", "tfoot", "tr", "td", "th"}
_HTML_DROPPED = {"script", "style", "head", "title", "template", "noscript", "iframe", "object", "embed",
                 "svg", "math", "textarea", "select", "button", "form"}   # removed with their content
_HTML_VOID = {"embed"}  # dropped, but has no content or end tag: never hides what follows it
_HTML_ATTRS = {"style", "align", "valign", "width", "height", "cellpadding", "cellspacing", "border",
               "role", "colspan", "rowspan", "bgcolor", "dir", "lang"}
_UNSAFE_STYLE = re.compile(r"(?i)url\s*\(|expression\s*\(|javascript:|@import|behaviou?r\s*:|-moz-binding|[<>\\]")
_BLOCK = {"p", "div", "h1", "h2", "h3", "h4", "ul", "ol", "li", "tr", "table", "blockquote", "pre", "hr", "br"}


def _safe_href(href: str) -> bool:
    from urllib.parse import urlsplit
    try:
        return not any(ord(c) < 33 for c in href) and urlsplit(href).scheme.lower() in {"https", "http", "mailto"}
    except ValueError:
        return False


def _safe_html(body: str) -> str:
    """An html body with only email-safe structure: an allowlist of tags and
    attributes, inline styles without URLs or expressions, HTTP(S) and mailto
    links. Scripts, styles, forms, images and comments are removed."""
    from html.parser import HTMLParser

    class Safe(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.parts, self.dropped = [], 0

        def handle_starttag(self, tag, attrs):
            if tag in _HTML_DROPPED and tag not in _HTML_VOID:
                self.dropped += 1
            if self.dropped or tag not in _HTML_TAGS:
                return
            kept = []
            for name, value in attrs:
                value = value or ""
                if name == "href" and tag == "a" and _safe_href(value):
                    kept.append((name, value))
                elif name in _HTML_ATTRS and not (name == "style" and _UNSAFE_STYLE.search(value)):
                    kept.append((name, value))
            self.parts.append(f"<{tag}" + "".join(f' {n}="{html.escape(v, quote=True)}"' for n, v in kept) + ">")

        def handle_startendtag(self, tag, attrs):
            self.handle_starttag(tag, attrs)
            if tag in _HTML_DROPPED and tag not in _HTML_VOID:
                self.dropped -= 1

        def handle_endtag(self, tag):
            if tag in _HTML_VOID:
                return
            if tag in _HTML_DROPPED:
                self.dropped = max(0, self.dropped - 1)
            elif not self.dropped and tag in _HTML_TAGS and tag not in {"br", "hr"}:
                self.parts.append(f"</{tag}>")

        def handle_data(self, data):
            if not self.dropped:
                self.parts.append(html.escape(data, quote=False))

    parser = Safe()
    parser.feed(body)
    parser.close()
    return "".join(parser.parts)


def _html_text(body: str) -> str:
    """The plain-text part of an html body: its visible text, one block per
    line, with each link's address after its text."""
    from html.parser import HTMLParser

    class Text(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.out, self.dropped, self.href, self.label = [], 0, None, ""

        def handle_starttag(self, tag, attrs):
            if tag in _HTML_VOID:
                return
            if tag in _HTML_DROPPED:
                self.dropped += 1
            elif tag == "li":
                self.out.append("\n- ")
            elif tag in _BLOCK:
                self.out.append("\n")
            elif tag in {"td", "th"}:
                self.out.append("  ")
            if tag == "a":
                href = dict(attrs).get("href") or ""
                self.href, self.label = (href if _safe_href(href) else None), ""

        def handle_endtag(self, tag):
            if tag in _HTML_VOID:
                return
            if tag in _HTML_DROPPED:
                self.dropped = max(0, self.dropped - 1)
            elif tag == "a" and self.href:
                if self.href.removeprefix("mailto:") != self.label.strip():
                    self.out.append(f" ({self.href})")
                self.href = None
            elif tag in _BLOCK:
                self.out.append("\n")

        def handle_data(self, data):
            if not self.dropped:
                self.out.append(data)
                if self.href:
                    self.label += data

    parser = Text()
    parser.feed(body)
    parser.close()
    lines = [" ".join(line.split()) for line in "".join(parser.out).splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def build_message(*, sender: str, recipient: str, subject: str, body: str,
                  links: list[tuple[str, str]], message_id: str, body_format: str = "text",
                  footer: str = "") -> EmailMessage:
    """`footer` (html only) is a plain sentence shown after the links; text and
    Markdown bodies carry their footer in `body`."""
    if body_format not in FORMATS:
        raise ValueError("Email body_format must be text, markdown or html.")
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = recipient
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=False, usegmt=True)
    msg["Message-ID"] = message_id
    text_body = body.rstrip()
    if body_format == "markdown":
        import re
        text_body = re.sub(r"\\([\\`*_{}\[\]()#+.!<>|~-])", r"\1", text_body)
    elif body_format == "html":
        safe = _safe_html(body)
        text_body = _html_text(safe)
        # A layout that already links a report keeps its own link; it is not repeated below.
        links = [(t, u) for t, u in links if f'href="{html.escape(u, quote=True)}"' not in safe]
    if links:
        text_body += "\n\n" + "\n".join(f"{title}: {url}" for title, url in links)
        text_body += "\n\n(Sign in to open these reports.)"
    if footer:
        text_body += "\n\n" + footer
    msg.set_content(text_body + "\n")
    items = "".join(f'<li><a href="{html.escape(url)}">{html.escape(title)}</a></li>'
                    for title, url in links)
    if body_format == "html":
        # The workflow's own layout on Hubzoid's email background; links and footer follow it.
        small = "max-width:640px;margin:14px auto 0;font:12px/1.6 system-ui,Arial,sans-serif;text-align:center"
        tail = "".join(f'<p style="{small}"><a href="{html.escape(url)}" style="color:#087f46">'
                       f'{html.escape(title)}</a></p>' for title, url in links)
        if links:
            tail += f'<p style="{small};color:#5f6773">Sign in to open these reports.</p>'
        if footer:
            tail += f'<p style="{small};color:#8a8f98;font-size:11px">{html.escape(footer)}</p>'
        msg.add_alternative("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
                            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"></head>"
                            "<body style=\"margin:0;padding:24px 12px;background:#f2f3f1;color:#0b0b0c\">"
                            + safe + tail + "</body></html>", subtype="html")
        return msg
    content = (_formatted_body(body) if body_format == "markdown" else
               "".join(f"<p>{html.escape(p)}</p>" for p in body.strip().split("\n\n") if p.strip()))
    html_body = ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
                 "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"></head>"
                 "<body style=\"margin:0;background:#f2f3f1;color:#0b0b0c\">"
                 "<div style=\"font-family:system-ui,Arial,sans-serif;font-size:14px;line-height:1.5;"
                 "max-width:640px;margin:24px auto;padding:24px;background:#fff;"
                 "border:1px solid #e7e6e2;border-radius:14px;overflow-wrap:anywhere\">" + content
                 + (f"<hr style=\"border:0;border-top:1px solid #e7e6e2;margin-top:24px\">"
                    f"<p><strong>Open the full report</strong></p><ul>{items}</ul>"
                    "<p style=\"color:#5f6773;font-size:12px\">Sign in to open these reports.</p>"
                    if links else "") + "</div></body></html>")
    if body_format == "text":
        # Preserve the existing presentation for workflows that have not opted in.
        html_body = ("<div style=\"font-family:system-ui,Arial,sans-serif;font-size:14px;"
                     "line-height:1.5\">" + content
                     + (f"<ul>{items}</ul><p style=\"color:#666\">Sign in to open these reports.</p>"
                        if links else "") + "</div>")
    msg.add_alternative(html_body, subtype="html")
    return msg


class _NotSent(Exception):
    """Failed before DATA: nothing can have been accepted."""

    def __init__(self, detail: str, code: int | None = None, permanent: bool = False):
        super().__init__(detail)
        self.detail, self.code, self.permanent = detail, code, permanent


class _Ambiguous(Exception):
    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


class _Rejected(Exception):
    """The server answered DATA with an error: it did not accept the message."""

    def __init__(self, detail: str, code: int):
        super().__init__(detail)
        self.detail, self.code = detail, code


def _smtp_send(cfg: SmtpConfig, msg: EmailMessage, recipient: str, on_data, smtp_factory):
    """One SMTP transaction in explicit stages, so a failure is classified by
    where it happened. Returns the DATA reply code."""
    ctx = ssl.create_default_context()
    try:
        if smtp_factory is not None:
            smtp = smtp_factory(cfg)
        elif cfg.use_ssl:
            smtp = smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=cfg.timeout, context=ctx)
        else:
            smtp = smtplib.SMTP(cfg.host, cfg.port, timeout=cfg.timeout)
    except (OSError, smtplib.SMTPException) as exc:
        raise _NotSent(f"could not connect to {cfg.host}:{cfg.port}: {type(exc).__name__}")
    try:
        try:
            smtp.ehlo()
            if cfg.starttls:
                smtp.starttls(context=ctx)
                smtp.ehlo()
            if cfg.username:
                smtp.login(cfg.username, cfg.password)
            code, resp = smtp.mail(cfg.sender)
            if code != 250:
                raise _NotSent(f"sender refused: {code} {resp!r}", code, permanent=code >= 500)
            code, resp = smtp.rcpt(recipient)
            if code not in (250, 251):
                raise _NotSent(f"recipient refused: {code} {resp!r}", code, permanent=code >= 500)
        except smtplib.SMTPAuthenticationError as exc:
            raise _NotSent(f"authentication failed ({exc.smtp_code})", exc.smtp_code, permanent=True)
        except smtplib.SMTPResponseException as exc:
            raise _NotSent(f"{type(exc).__name__} {exc.smtp_code}", exc.smtp_code,
                           permanent=exc.smtp_code >= 500)
        except (OSError, smtplib.SMTPException) as exc:
            raise _NotSent(f"{type(exc).__name__} before sending")
        on_data()
        try:
            code, resp = smtp.data(msg.as_bytes())
        except smtplib.SMTPResponseException as exc:
            raise _Rejected(f"message refused: {exc.smtp_code}", exc.smtp_code)
        except (OSError, smtplib.SMTPException) as exc:
            raise _Ambiguous(f"{type(exc).__name__} while the server was receiving the message")
        if code != 250:
            raise _Rejected(f"message refused: {code} {resp!r}", code)
        return code
    finally:
        try:
            smtp.quit()
        except Exception:  # noqa: BLE001 — after acceptance a failed QUIT changes nothing
            pass


# -- Amazon SES over its API, with the default AWS credential chain -------------------

# SES answers that mean the message was not taken and a later attempt may work.
_SES_RETRY = frozenset({"TooManyRequestsException", "ThrottlingException", "Throttling",
                        "ExpiredTokenException"})
_SES_HINT = {
    "AccessDeniedException": "the role may not send from this identity (ses:SendRawEmail)",
    "AccessDenied": "the role may not send from this identity (ses:SendRawEmail)",
    "MailFromDomainNotVerifiedException": "the sender's domain is not verified in SES",
    "AccountSuspendedException": "the SES account is suspended",
    "SendingPausedException": "sending is paused for this SES account or configuration set",
    "LimitExceededException": "an SES limit was reached",
    "UnrecognizedClientException": "AWS did not recognise the credentials",
    "InvalidClientTokenId": "AWS did not recognise the credentials",
    "SignatureDoesNotMatch": "the request signature was refused",
}
_ses_clients: dict = {}


def _wire(msg: EmailMessage) -> bytes:
    """The message as it goes on the wire, with CRLF line ends (RFC 5322), as
    smtplib would send it."""
    from email import policy

    return msg.as_bytes(policy=msg.policy.clone(linesep="\r\n", max_line_length=policy.SMTP.max_line_length))


def _ses_client(region: str, timeout: float = 30):
    """An SES v2 client from boto3's default credential chain (an ECS task role,
    an EC2 instance role, EKS pod identity, or AWS_PROFILE locally). Hubzoid
    never reads or passes AWS keys. botocore's own retries are off: one call is
    one send, so a message whose first attempt may have landed is never sent
    again behind our back. Tests replace this function."""
    key = (region, timeout)
    client = _ses_clients.get(key)
    if client is None:
        import boto3
        from botocore.config import Config

        client = boto3.session.Session().client(
            "sesv2", region_name=region,
            config=Config(retries={"total_max_attempts": 1, "mode": "standard"},
                          connect_timeout=min(10, timeout), read_timeout=timeout))
        _ses_clients[key] = client
    return client


def _ses_send(cfg: SmtpConfig, msg: EmailMessage, recipient: str, on_data, delivery_id: str | None = None) -> str:
    """One SES SendEmail call with the raw message. Returns SES's MessageId.

    Status first: a 5xx answer, a read timeout, a dropped connection, any other
    failure after the request went out, or a 200 without a MessageId may or
    may not have sent it (`_Ambiguous`). `MessageRejected` is SES refusing the
    message (`_Rejected`). Throttling is `_NotSent` and retried; every other
    4xx is `_NotSent` and final. Problems found before anything was sent
    (credentials, region, profile, parameters, no connection) are `_NotSent`.
    Details carry AWS error codes and exception names only."""
    try:
        from botocore import exceptions as bx
    except ImportError:
        raise _NotSent("boto3 is not installed", permanent=True) from None
    try:
        client = _ses_client(cfg.ses_region, cfg.timeout)
    except bx.NoRegionError:
        raise _NotSent("no AWS region configured", permanent=True) from None
    except (bx.CredentialRetrievalError, bx.EndpointConnectionError, bx.ConnectTimeoutError,
            bx.ReadTimeoutError) as exc:
        # The credential endpoint was briefly unreachable: nothing was sent, try again.
        raise _NotSent(f"could not reach AWS ({type(exc).__name__})") from None
    except Exception as exc:  # noqa: BLE001 - nothing has been sent yet
        raise _NotSent(f"could not create the SES client ({type(exc).__name__})", permanent=True) from None
    kwargs = dict(FromEmailAddress=cfg.sender, Destination={"ToAddresses": [recipient]},
                  Content={"Raw": {"Data": _wire(msg)}})
    if delivery_id:
        # Find the message in SES events and logs by Hubzoid's delivery id.
        kwargs["EmailTags"] = [{"Name": "hubzoid-delivery",
                                "Value": re.sub(r"[^A-Za-z0-9_-]", "-", delivery_id)[:256]}]
    if cfg.ses_configuration_set:
        kwargs["ConfigurationSetName"] = cfg.ses_configuration_set
    if cfg.ses_identity_arn:
        kwargs["FromEmailAddressIdentityArn"] = cfg.ses_identity_arn
    on_data()
    try:
        resp = client.send_email(**kwargs)
    except (bx.NoCredentialsError, bx.PartialCredentialsError, bx.ProfileNotFound) as exc:
        raise _NotSent(f"no usable AWS credentials ({type(exc).__name__}): give the task or instance a "
                       "role that may send with SES", permanent=True) from None
    except bx.NoRegionError:
        raise _NotSent("no AWS region configured", permanent=True) from None
    except bx.ParamValidationError:
        raise _NotSent("the SES request was invalid (ParamValidationError)", permanent=True) from None
    except (bx.CredentialRetrievalError, bx.EndpointConnectionError, bx.ConnectTimeoutError) as exc:
        # The credential endpoint or SES could not be reached: no request went out.
        raise _NotSent(f"could not reach AWS ({type(exc).__name__})") from None
    except bx.ClientError as exc:
        err = exc.response.get("Error") or {}
        code = str(err.get("Code") or "Unknown")[:80]
        status = int((exc.response.get("ResponseMetadata") or {}).get("HTTPStatusCode") or 0)
        if status >= 500 or not 400 <= status < 500:
            raise _Ambiguous(f"Amazon SES answered {status or 'without a status'} ({code}); the outcome "
                             "is unknown") from None
        if code == "MessageRejected":
            raise _Rejected(f"Amazon SES rejected the message ({code})", status) from None
        if code in _SES_RETRY:
            raise _NotSent(f"Amazon SES did not take the message ({code})", status) from None
        hint = _SES_HINT.get(code)
        raise _NotSent(f"Amazon SES refused the request ({code}{': ' + hint if hint else ''})", status,
                       permanent=True) from None
    except Exception as exc:  # noqa: BLE001 - read timeout, dropped connection: unknown
        raise _Ambiguous(f"{type(exc).__name__} while Amazon SES was receiving the message") from None
    status = int((resp.get("ResponseMetadata") or {}).get("HTTPStatusCode") or 200)
    message_id = str(resp.get("MessageId") or "")
    if status != 200 or not message_id:
        raise _Ambiguous(f"Amazon SES answered {status} without a MessageId; the outcome is unknown")
    return message_id


# -- A connected mailbox (Gmail or Microsoft 365) through its API, with OAuth ---------

# gmail.compose can send at Google too, but a draft-mode consent was given for
# drafts a person sends: workflow email needs the approve-mode gmail.send grant.
_GMAIL_SEND = frozenset({"https://www.googleapis.com/auth/gmail.send", "https://mail.google.com/"})


def _granted(scopes) -> set[str]:
    """Scopes as granted, compared case-insensitively; Graph may prefix its own."""
    out = set()
    for scope in scopes or ():
        scope = str(scope).strip()
        out.add(scope.lower())
        if scope.lower().startswith("https://graph.microsoft.com/"):
            out.add(scope[len("https://graph.microsoft.com/"):].lower())
    return out


def _mailbox(hub_dir, cfg: SmtpConfig, *, read_only: bool = False):
    """The email channel connection named by HUBZOID_EMAIL_MAILBOX, or raise
    `_NotSent` (permanent) saying what to fix. An outbound-only channel
    (`enabled: false`, no target) only sends; nothing reads its inbox.
    `read_only` (doctor) checks the channel file alone and touches no database."""
    from .channels import config as channels_config
    from .channels.errors import ChannelError

    missing = (f"HUBZOID_EMAIL_MAILBOX names {cfg.mailbox!r}, but this hub has no valid "
               f"channels/{cfg.mailbox}.yaml")
    try:
        if read_only:
            path = channels_config.file_for(Path(hub_dir), cfg.mailbox)
            v = channels_config.load_file(Path(hub_dir), path, expected_id=cfg.mailbox) if path.is_file() else None
            if v is None or not v.valid:
                raise _NotSent(missing, permanent=True)
            provider, settings, state = v.config.provider, v.settings, None
        else:
            conn = channels_config.active(Path(hub_dir), cfg.mailbox)
            provider, settings, state = conn.provider, conn.settings, conn.state or {}
    except ChannelError:
        raise _NotSent(missing, permanent=True) from None
    transport = getattr(settings, "transport", None)
    if provider != "email" or transport not in ("gmail", "microsoft365"):
        raise _NotSent(f"channel {cfg.mailbox!r} must be an email channel on Gmail or Microsoft 365 "
                       "(an IMAP mailbox sends over SMTP with a password)", permanent=True)
    if read_only:
        return settings
    _consent_problem(cfg, settings, state)
    return conn


def _consent_problem(cfg: SmtpConfig, settings, state: dict) -> None:
    """Raise `_NotSent` (permanent) unless the stored consent may send: given,
    not withdrawn, for this exact mailbox, app and token slot, with a send scope."""
    if state.get("email_blocked"):
        raise _NotSent(f"the consent for channel {cfg.mailbox!r} was withdrawn: connect the mailbox "
                       "again", permanent=True)
    if not state.get("email_scopes"):
        raise _NotSent(f"the mailbox of channel {cfg.mailbox!r} is not connected yet: connect it "
                       "(hubzoid channels email connect) first", permanent=True)
    from .channels.email.oauth import binding

    if state.get("email_binding") != binding(settings):
        raise _NotSent(f"channel {cfg.mailbox!r} changed since its mailbox was connected (or was "
                       "connected by an older release): connect it again", permanent=True)
    _check_send_scope(cfg, settings.transport, state.get("email_scopes"))


def _check_send_scope(cfg: SmtpConfig, transport: str, scopes) -> None:
    granted = _granted(scopes)
    if transport == "gmail" and not granted & _GMAIL_SEND:
        raise _NotSent(f"the Gmail consent for channel {cfg.mailbox!r} does not allow sending "
                       "(gmail.send): connect it again in approve mode", permanent=True)
    if transport == "microsoft365" and "mail.send" not in granted:
        raise _NotSent(f"the Microsoft 365 consent for channel {cfg.mailbox!r} does not include "
                       "Mail.Send: connect it again", permanent=True)


def mailbox_problem(hub_dir, cfg: SmtpConfig, *, read_only: bool = False) -> str | None:
    """Why mailbox mode cannot send from this hub, or None."""
    if cfg.mode != "mailbox":
        return None
    try:
        _mailbox(hub_dir, cfg, read_only=read_only)
    except _NotSent as exc:
        return exc.detail[:1].upper() + exc.detail[1:] + "."
    return None


def sending_config(hub_dir, cfg: SmtpConfig) -> SmtpConfig:
    """`cfg` with the sender this delivery uses, decided before the message is
    built: in mailbox mode always the connected mailbox (the provider sends as it)."""
    from dataclasses import replace

    if cfg.mode == "mailbox":
        try:
            return replace(cfg, sender=_mailbox(hub_dir, cfg, read_only=True).mailbox.strip())
        except _NotSent:
            return cfg
    return cfg


def _mailbox_token(conn, cfg: SmtpConfig) -> str:
    """A valid access token, renewed first if needed. Nothing is sent here, so
    every failure is `_NotSent`; a withdrawn or missing consent is final."""
    from .channels.email import oauth
    from .channels.errors import ChannelError

    try:
        token = oauth.access_token(conn)
    except ChannelError as exc:
        final = exc.code in ("auth_revoked", "auth_required", "credential_missing", "invalid_config",
                             "invalid_grant")
        raise _NotSent(f"the mailbox token could not be used ({exc.code})", permanent=final) from None
    except Exception as exc:  # noqa: BLE001 - token endpoint unreachable or slow: nothing was sent
        raise _NotSent(f"the mailbox token could not be renewed ({type(exc).__name__})") from None
    try:
        stored = oauth._tokens(conn)
    except ChannelError:
        stored = {}
    if stored.get("access_token") != token:
        # The mailbox was connected again while this token was fetched: the
        # token in hand may be the old grant's, so it is not used.
        raise _NotSent("the mailbox was connected again while sending; trying again")
    if stored.get("mailbox") != conn.settings.mailbox.strip().lower():
        # The token set records the mailbox the provider said consented.
        raise _NotSent(f"the stored token of channel {cfg.mailbox!r} is not for the mailbox "
                       f"{conn.settings.mailbox.strip()}: connect it again", permanent=True)
    if stored.get("scope"):
        # A renewal can narrow the grant: check what the provider granted last.
        _check_send_scope(cfg, conn.settings.transport, str(stored["scope"]).split())
    return token


def _mailbox_send(cfg: SmtpConfig, msg: EmailMessage, recipient: str, on_data, hub_dir) -> str:
    """Send through the provider's API with the mailbox's OAuth token. Accepted
    only on the provider's documented success: Gmail 200 with a message id,
    Microsoft Graph 202. Returns the Gmail message id ("" for Graph, which
    gives none)."""
    import base64

    import httpx

    from .channels.email import transports

    conn = _mailbox(hub_dir, cfg)
    token = _mailbox_token(conn, cfg)
    raw = _wire(msg)
    gmail = conn.settings.transport == "gmail"
    if gmail:
        url = f"{transports.Gmail().base()}/gmail/v1/users/me/messages/send"
        kw = {"json": {"raw": base64.urlsafe_b64encode(raw).decode().rstrip("=")}}
    else:
        url = f"{transports.Graph().base()}/me/sendMail"
        kw = {"content": base64.b64encode(raw), "headers": {"Content-Type": "text/plain"}}
    headers = {"Authorization": f"Bearer {token}", **kw.pop("headers", {})}
    on_data()
    try:
        resp = transports.http().request("POST", url, headers=headers, **kw)
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        raise _NotSent(f"could not reach the mail provider ({type(exc).__name__})") from None
    except Exception as exc:  # noqa: BLE001 - read timeout, dropped connection: unknown
        raise _Ambiguous(f"{type(exc).__name__} while the mail provider was receiving the message") from None
    status = resp.status_code
    if status == 429 or (status == 403 and _rate_limited(resp)):
        raise _NotSent(f"the mail provider asked to slow down ({status})", status)
    if status in (401, 403):
        raise _NotSent(f"the mail provider refused the token ({status})", status, permanent=True)
    if 400 <= status < 500:
        raise _Rejected(f"the mail provider refused the message ({status})", status)
    if gmail and status == 200:
        try:
            body = resp.json()
        except Exception:  # noqa: BLE001 - not JSON: the outcome is unknown
            body = None
        provider_id = body.get("id") if isinstance(body, dict) else None
        if isinstance(provider_id, str) and provider_id.strip():
            return provider_id.strip()[:200]
    elif not gmail and status == 202:
        return ""
    raise _Ambiguous(f"the mail provider answered {status} without the expected acceptance; the "
                     "outcome is unknown")


# Gmail's 403 reasons that mean "slow down", not "this token may not send".
_RATE_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded", "dailyLimitExceeded",
                           "quotaExceeded"})


def _rate_limited(resp) -> bool:
    try:
        error = resp.json().get("error") or {}
        reasons = {str(e.get("reason")) for e in error.get("errors") or () if isinstance(e, dict)}
    except Exception:  # noqa: BLE001 - an unreadable 403 is a refusal
        return False
    return bool(reasons & _RATE_REASONS)


def _headers_problem(msg: EmailMessage, recipient: str) -> str | None:
    """The built message addresses exactly the one recipient and nobody else."""
    if [str(v) for v in msg.get_all("To", [])] != [recipient]:
        return "the message is not addressed to exactly its one recipient"
    for name in ("Cc", "Bcc", "Resent-To", "Resent-Cc", "Resent-Bcc"):
        if msg.get(name) is not None:
            return f"the message carries a {name} header"
    return None


def _send(cfg: SmtpConfig, msg: EmailMessage, recipient: str, on_data, *, hub_dir=None,
          smtp_factory=None, delivery_id: str | None = None):
    """Send one message by the configured mode. Every mode raises `_NotSent`,
    `_Rejected` or `_Ambiguous` the same way. Returns (smtp_code, provider_id)."""
    problem = recipient_problem(recipient) or _headers_problem(msg, recipient)
    if problem:
        raise _NotSent(problem, permanent=True)
    handed_over = []

    def start():
        on_data()
        handed_over.append(True)

    try:
        if cfg.mode == "ses":
            return None, _ses_send(cfg, msg, recipient, start, delivery_id)
        if cfg.mode == "mailbox":
            return None, _mailbox_send(cfg, msg, recipient, start, hub_dir)
        return _smtp_send(cfg, msg, recipient, start, smtp_factory), None
    except (_NotSent, _Rejected, _Ambiguous, _LostClaim):
        raise
    except Exception as exc:  # noqa: BLE001 - classified by whether the message was handed over
        if handed_over:
            raise _Ambiguous(f"{type(exc).__name__} after the message was handed to the mail "
                             "service; the outcome is unknown") from None
        raise _NotSent(f"{type(exc).__name__} before sending") from None


def send_to_owner(hub_dir, *, hub: str, identity, subject: str, body: str,
                  artifact_ids=(), workflow: str | None = None, run_id: str | None = None,
                  idem_key: str | None = None, smtp_factory=None, sleep=time.sleep,
                  body_format: str = "text") -> dict:
    """Send (or preview) one email to the run's own account. Returns a result
    dict: status accepted | previewed | failed | ambiguous | refused, `sent`
    (True only for accepted), `delivery_id`, `recipient` and a `message`
    that says exactly what happened. Never raises for a delivery outcome."""
    from .workflows.identity import IdentityError, require_person

    try:
        require_person(identity, "Sending email")
    except IdentityError as exc:
        return dict(status="refused", sent=False, delivery_id=None, recipient=None,
                    message=str(exc))
    owner = identity.subject
    recipient = (identity.email or owner or "").strip().lower()
    subject = (subject or "").strip()
    if not subject or len(subject) > MAX_SUBJECT or "\n" in subject or "\r" in subject:
        return dict(status="refused", sent=False, delivery_id=None, recipient=recipient,
                    message=f"The subject must be one line of at most {MAX_SUBJECT} characters.")
    if body_format not in FORMATS:
        return dict(status="refused", sent=False, delivery_id=None, recipient=None,
                    message="Email body_format must be text, markdown or html.")
    body = body or ""
    if len(body) > (MAX_HTML if body_format == "html" else MAX_BODY):
        return dict(status="refused", sent=False, delivery_id=None, recipient=recipient,
                    message="The email body is too long; publish the content as a report and link it.")
    try:
        links = _artifact_links(hub_dir, owner, artifact_ids, identity.account_id)
    except ValueError as exc:
        return dict(status="refused", sent=False, delivery_id=None, recipient=recipient,
                    message=str(exc))
    return _deliver(hub_dir, hub=hub, owner=owner, recipient=recipient, subject=subject, body=body,
                    links=links, artifact_ids=artifact_ids, workflow=workflow, run_id=run_id,
                    idem_key=idem_key, smtp_factory=smtp_factory, sleep=sleep, body_format=body_format)


def _provider(mode: str | None) -> str:
    return PROVIDER.get(mode or "smtp", "the mail provider")


def _replayed(row: dict) -> dict:
    return _result(row, _MESSAGES[row["status"]].format(
        to=row["recipient"], outbox=row.get("detail") or "the outbox",
        provider=_provider(row.get("mode"))), repeated=True)


def _deliver(hub_dir, *, hub: str, owner: str, recipient: str, subject: str, body: str,
             links, artifact_ids, workflow, run_id, idem_key, smtp_factory, sleep, body_format="text",
             footer="") -> dict:
    """Send (or preview) one checked message to one recipient, recorded under
    `idem_key` so a retry never sends an accepted message twice."""
    row = _by_key(hub_dir, idem_key) if idem_key else None
    stale_after = config().timeout * 4 + 60
    abandoned = None
    if row is not None and row["status"] in ("connecting", "sending"):
        # Another worker holds it, or held it and died: wait for its outcome.
        row, gone = _wait(hub_dir, row["id"], stale_after=stale_after, sleep=sleep)
        if gone and row["status"] == "sending":
            # It may have been sent before its worker died: never sent again.
            row = _abandon_sending(hub_dir, row)
        elif gone:
            abandoned = row["updated"]   # it died before sending: take it over below
    # A replayed step answers from its record first, whatever the settings say now.
    if row is not None and row["status"] in ("accepted", "previewed", "ambiguous"):
        return _replayed(row)

    cfg = config()
    problem = config_problem(cfg) or mailbox_problem(hub_dir, cfg)
    if problem is None and cfg.mode != "preview":
        problem = recipient_problem(recipient)
    if problem is None and not single_mailbox(recipient) and cfg.mode == "preview":
        problem = f"{recipient!r} is not one plain email address."
    if problem:
        log.warning("email: not sent for %s: %s", owner, problem)
        return dict(status="refused", sent=False, delivery_id=None, recipient=recipient,
                    message=problem)
    cfg = sending_config(hub_dir, cfg)

    if row is not None:
        # pending / connecting / failed: nothing was accepted, so try again.
        delivery_id = row["id"]
    else:
        delivery_id = "e" + secrets.token_urlsafe(12)
        now = time.time()
        try:
            with _engine(hub_dir).begin() as c:
                c.execute(text(
                    "INSERT INTO hz_email_deliveries (id, idem_key, hub, workflow, run_id, owner, "
                    "recipient, subject, artifacts, mode, status, attempts, created, updated) VALUES "
                    "(:id, :k, :hub, :wf, :run, :owner, :to, :subj, :arts, :mode, 'pending', 0, :t, :t)"),
                    dict(id=delivery_id, k=idem_key, hub=hub, wf=workflow, run=run_id, owner=owner,
                         to=recipient, subj=subject, arts=json.dumps(list(artifact_ids or [])),
                         mode=cfg.mode, t=now))
        except IntegrityError:
            # Another worker recorded the same step first: that record decides.
            row = _by_key(hub_dir, idem_key)
            if row is None:
                raise
            return _deliver(hub_dir, hub=hub, owner=owner, recipient=recipient, subject=subject,
                            body=body, links=links, artifact_ids=artifact_ids, workflow=workflow,
                            run_id=run_id, idem_key=idem_key, smtp_factory=smtp_factory, sleep=sleep,
                            body_format=body_format, footer=footer)
    domain = (_address(cfg.sender).rsplit("@", 1)[-1] if "@" in cfg.sender else "hubzoid.local")
    message_id = f"<{delivery_id}@{domain}>"
    msg = build_message(sender=cfg.sender or "hubzoid-preview@localhost", recipient=recipient,
                        subject=subject, body=body, links=links, message_id=message_id, body_format=body_format,
                        footer=footer)

    if cfg.mode == "preview":
        from .workflows.identity import person_slug

        from .datadir import state

        outbox = state(hub_dir) / "outbox"
        folder = outbox / person_slug(owner)
        path = folder / f"{time.strftime('%Y%m%dT%H%M%S')}-{delivery_id}.eml"
        _write_private(outbox, folder, path, msg.as_bytes())
        _update(hub_dir, delivery_id, status="previewed", detail=str(path), message_id=message_id)
        log.info("email: preview for %s written to %s (not sent)", owner, path)
        return _result(_record(hub_dir, delivery_id), _MESSAGES["previewed"].format(outbox=path),
                       outbox=str(path))

    seen = (_record(hub_dir, delivery_id) or {}).get("attempts") or 0
    last = None
    attempt = lost = 0
    while attempt < MAX_ATTEMPTS:
        # Claim the attempt: only one worker sends a given delivery at a time.
        if not _claim(hub_dir, delivery_id, seen, message_id, stale_after=stale_after,
                      mode=cfg.mode, abandoned=abandoned):
            lost += 1
            row, gone = _wait(hub_dir, delivery_id, stale_after=stale_after, sleep=sleep)
            if gone and row["status"] == "sending":
                row = _abandon_sending(hub_dir, row)
            if row["status"] in ("accepted", "ambiguous", "previewed"):
                return _replayed(row)
            if lost > MAX_ATTEMPTS * 2:
                return _result(row, f"Another worker is sending the email to {recipient} now; it is "
                                    "not sent twice.", in_progress=True)
            # Failed, pending, or abandoned before sending: claim it again.
            seen, abandoned = row["attempts"], (row["updated"] if gone else None)
            continue
        attempt += 1
        seen += 1
        abandoned = None
        fence = dict(attempts=seen)
        try:
            code, provider_id = _send(cfg, msg, recipient,
                                      functools.partial(_start_sending, hub_dir, delivery_id, seen),
                                      hub_dir=hub_dir, smtp_factory=smtp_factory, delivery_id=delivery_id)
        except _LostClaim:
            # A stalled worker whose claim was taken over: it sent nothing. The
            # worker that took over decides the outcome.
            log.warning("email: delivery %s was taken over by another worker; not sent from here",
                        delivery_id)
            row, gone = _wait(hub_dir, delivery_id, stale_after=stale_after, sleep=sleep)
            if gone and row["status"] == "sending":
                row = _abandon_sending(hub_dir, row)
            if row["status"] in ("accepted", "ambiguous", "previewed"):
                return _replayed(row)
            return _result(row, f"The email to {recipient} was taken over by another worker and was "
                                "not sent from here.", in_progress=row["status"] == "connecting")
        except _NotSent as exc:
            last = exc
            _update(hub_dir, delivery_id, status="failed", detail=_clean(exc.detail, cfg),
                    smtp_code=exc.code if cfg.mode == "smtp" else None, _fence=fence)
            log.warning("email: attempt %d to %s failed before sending: %s", attempt,
                        recipient, _clean(exc.detail, cfg))
            if exc.permanent or attempt == MAX_ATTEMPTS:
                break
            sleep(min(2 ** attempt, 10))
            continue
        except _Rejected as exc:
            _update(hub_dir, delivery_id, status="failed", detail=_clean(exc.detail, cfg),
                    smtp_code=exc.code if cfg.mode == "smtp" else None, _fence=fence)
            row = _record(hub_dir, delivery_id)
            code = f" ({exc.code})" if exc.code else ""
            who = _provider(cfg.mode)
            return _result(row, f"{who[0].upper()}{who[1:]} refused the email to {recipient}{code}. "
                                "It was not sent.")
        except _Ambiguous as exc:
            _update(hub_dir, delivery_id, status="ambiguous", detail=_clean(exc.detail, cfg), _fence=fence)
            log.error("email: outcome unknown for %s: %s", recipient, _clean(exc.detail, cfg))
            return _result(_record(hub_dir, delivery_id),
                           _MESSAGES["ambiguous"].format(to=recipient))
        # The provider's own message id (SES, Gmail), to find the message there.
        _update(hub_dir, delivery_id, status="accepted", smtp_code=code,
                detail=f"{cfg.mode}:{provider_id}" if provider_id else None, _fence=fence)
        log.info("email: accepted by %s for %s (%s)", _provider(cfg.mode), recipient, delivery_id)
        return _result(_record(hub_dir, delivery_id),
                       _MESSAGES["accepted"].format(to=recipient, provider=_provider(cfg.mode)))
    row = _record(hub_dir, delivery_id)
    detail = _clean(last.detail, cfg) if last else "unknown error"
    return _result(row, f"The email to {recipient} was not sent: {detail}.")


MAX_LIST = 50
MAX_LIST_BODY = 2000
MAX_LIST_HTML_TEXT = 5000   # visible text of an html list email; its markup is bounded by MAX_HTML


def list_members(hub_dir, name: str) -> list[str]:
    """The addresses of `email_lists.<name>` in workflows/settings.yaml."""
    from .workflows.events import settings

    lists = (settings(Path(hub_dir)).get("email_lists") or {})
    if not isinstance(lists, dict) or name not in lists:
        raise ValueError(f"There is no email list named {name!r} in workflows/settings.yaml.")
    members = lists[name]
    if not isinstance(members, list) or not all(isinstance(m, str) for m in members):
        raise ValueError(f"Email list {name!r} must be a list of addresses.")
    out = sorted({m.strip().lower() for m in members if m.strip()})
    if len(out) > MAX_LIST:
        raise ValueError(f"Email list {name!r} has more than {MAX_LIST} addresses.")
    return out


def _list_link(hub_dir, art) -> str:
    from . import artifacts
    from .artifacts import series as series_lib

    if art.series_id:
        found = series_lib.get(hub_dir, art.series_id)
        if found is not None:
            token = series_lib.domain_token(hub_dir, found)
            return series_lib.share_url(hub_dir, token) if token else series_lib.latest_url(hub_dir, found)
    return artifacts.viewer_url(art.id, hub_dir)


def _list_footer(list_name: str, hub: str, body_format: str) -> str:
    footer = f"You get this because you're on the {list_name} list for {hub}. To stop, ask the agent's admin."
    if body_format == "markdown":
        import re
        footer = re.sub(r"([\\`*_{}\[\]()#+.!<>|~-])", r"\\\1", " ".join(footer.split()))
    return footer


def send_to_list(hub_dir, *, hub: str, identity, list_name: str, subject: str, body: str,
                 artifact_ids=(), workflow: str | None = None, run_id: str | None = None,
                 idem_key: str | None = None, smtp_factory=None, sleep=time.sleep,
                  body_format: str = "text") -> dict:
    """Email a builder-declared list, one message per address, so nobody sees
    who else is on it. Every address must belong to an account here or to the
    company's share domains. The bounded body is text, opt-in Markdown or html; full
    report content stays behind sign-in, at its link. Returns {status, sent, results, message}."""
    from . import artifacts
    from .access import store_for
    from .artifacts import domains
    from .workflows.identity import IdentityError, require_person

    try:
        require_person(identity, "Sending email")
        members = list_members(hub_dir, list_name)
    except (IdentityError, ValueError) as exc:
        return dict(status="refused", sent=False, results=[], message=str(exc))
    subject = (subject or "").strip()
    if not subject or len(subject) > MAX_SUBJECT or "\n" in subject or "\r" in subject:
        return dict(status="refused", sent=False, results=[],
                    message=f"The subject must be one line of at most {MAX_SUBJECT} characters.")
    if body_format not in FORMATS:
        return dict(status="refused", sent=False, results=[],
                    message="Email body_format must be text, markdown or html.")
    body = body or ""
    too_long = (f"An html list email shows at most {MAX_LIST_HTML_TEXT} characters of text "
                f"in {MAX_HTML} characters of markup. Link the report instead.")
    if body_format == "html":
        if len(body) > MAX_HTML:
            return dict(status="refused", sent=False, results=[], message=too_long)
    elif len(body) > MAX_LIST_BODY:
        return dict(status="refused", sent=False, results=[],
                    message=f"A list email body is at most {MAX_LIST_BODY} characters. Link the report instead.")
    links = []
    for aid in artifact_ids or ():
        art = artifacts.get(hub_dir, aid)
        if art is None or art.owner != identity.subject:
            return dict(status="refused", sent=False, results=[],
                        message=f"Artifact {aid!r} is not a report this run published.")
        links.append((art.title, _list_link(hub_dir, art)))
    if body_format == "html":
        # Measured as sent: the layout's text plus the report links and list footer.
        shown = build_message(sender="list@hubzoid.invalid", recipient="member@hubzoid.invalid", subject=subject,
                              body=body, links=links, message_id="<limit@hubzoid.invalid>", body_format="html",
                              footer=_list_footer(list_name, hub, body_format))
        if len(shown.get_body(preferencelist=("plain",)).get_content().strip()) > MAX_LIST_HTML_TEXT:
            return dict(status="refused", sent=False, results=[], message=too_long)
    gs = store_for(Path(hub_dir))
    share = set(domains.share_domains())
    results = []
    for member in members:
        if not single_mailbox(member):
            # Checked before any account or domain rule: "a@x.org, b@company.com"
            # ends in a company domain but names two people.
            results.append(dict(status="refused", recipient=member, message="Not one plain email address."))
            continue
        known = bool((gs.identity(member) or {}).get("owui_id"))
        if gs.is_suspended(member):
            results.append(dict(status="skipped", recipient=member, message="Blocked account."))
            continue
        if not known and member.rsplit("@", 1)[-1] not in share:
            results.append(dict(status="refused", recipient=member,
                                message="Not an account here and not at a company share domain."))
            continue
        results.append(_deliver(
            hub_dir, hub=hub, owner=identity.subject, recipient=member, subject=subject,
            body=body if body_format == "html" else body + "\n\n" + _list_footer(list_name, hub, body_format),
            links=links, artifact_ids=artifact_ids, workflow=workflow, run_id=run_id,
            idem_key=f"{idem_key}:{member}" if idem_key else None, smtp_factory=smtp_factory,
            sleep=sleep, body_format=body_format,
            footer=_list_footer(list_name, hub, body_format) if body_format == "html" else ""))
    counts = {k: sum(1 for r in results if r.get("status") == k)
              for k in ("accepted", "previewed", "ambiguous", "failed")}
    ok = counts["accepted"] + counts["previewed"]
    # Nothing went: unknown if any send may have landed, failed if sends were
    # tried and refused, refused if nothing was tried.
    status = ("ambiguous" if not ok and counts["ambiguous"] else "failed" if not ok and counts["failed"]
              else "refused" if not ok else "previewed" if not counts["accepted"] else "accepted")
    if ok and ok < len(results):
        status = "partial"
    said = [f"{counts['accepted']} sent", f"{counts['previewed']} previewed (not sent)",
            f"{counts['ambiguous']} unknown (not resent)", f"{counts['failed']} failed"]
    said = [p for p, k in zip(said, counts) if counts[k]] or ["none sent"]
    return dict(status=status, sent=counts["accepted"] > 0, results=results, counts=counts,
                message=f"{', '.join(said)} of {len(results)} on the {list_name} list.")
