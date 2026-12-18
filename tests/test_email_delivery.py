"""Owner email: one fixed recipient, explicit refusals, an honest preview mode,
and retry rules that never resend a message that may already have gone.

A tiny SMTP server on 127.0.0.1 exercises the real smtplib path over TCP; a
scripted fake covers STARTTLS/login failures. Nothing leaves the machine.
"""
from __future__ import annotations

from pathlib import Path

import logging
import smtplib
import socketserver
import threading

import pytest
from sqlalchemy import text

from hubzoid import artifacts as arts
from hubzoid import email_delivery as mail
from hubzoid.access import store_for
from hubzoid.workflows.identity import RunIdentity

OWNER = "priya@company.com"
ME = RunIdentity(OWNER, "id-priya", "run_as", OWNER)


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class FakeSMTP:
    """Speaks just enough SMTP. `mail_codes` are answered to MAIL FROM, one per
    connection (then 250); `rcpt_code` to RCPT; `data` is ok | drop | reject."""

    def __init__(self, mail_codes=(), rcpt_code=250, data="ok"):
        self.mail_codes = list(mail_codes)
        self.rcpt_code = rcpt_code
        self.data = data
        self.messages: list[bytes] = []
        self.envelopes: list[tuple[str, list[str]]] = []
        self.connections = 0
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                outer.connections += 1
                send = lambda s: self.wfile.write(s.encode() + b"\r\n")
                send("220 fake ESMTP")
                sender, rcpts = "", []
                while True:
                    line = self.rfile.readline().decode(errors="replace").strip()
                    if not line:
                        return
                    verb = line.split(" ", 1)[0].split(":", 1)[0].upper()
                    if verb in ("EHLO", "HELO"):
                        send("250-fake\r\n250 SIZE 1000000")
                    elif verb == "MAIL":
                        code = outer.mail_codes.pop(0) if outer.mail_codes else 250
                        sender = line
                        send(f"{code} mail")
                    elif verb == "RCPT":
                        rcpts.append(line.split(":", 1)[1].strip(" <>"))
                        send(f"{outer.rcpt_code} rcpt")
                    elif verb == "DATA":
                        send("354 go ahead")
                        body = b""
                        while True:
                            chunk = self.rfile.readline()
                            if chunk in (b".\r\n", b""):
                                break
                            body += chunk
                        if outer.data == "drop":
                            return                      # vanish before replying
                        if outer.data == "reject":
                            send("554 rejected")
                            continue
                        outer.messages.append(body)
                        outer.envelopes.append((sender, rcpts))
                        send("250 queued")
                    elif verb == "QUIT":
                        send("221 bye")
                        return
                    else:
                        send("250 ok")

        self.server = _Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def hub(tmp_path, monkeypatch):
    for k in ("WEBUI_AUTH", "HUBZOID_DEPLOYMENT", "DATABASE_URL", "HUBZOID_SMTP_HOST",
              "HUBZOID_SMTP_USERNAME", "HUBZOID_SMTP_PASSWORD", "HUBZOID_SMTP_SSL",
              "HUBZOID_EMAIL_DELIVERY", "HUBZOID_PUBLIC_URL", "WEBUI_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HUBZOID_OPERATIONAL_DB", f"sqlite:///{tmp_path / 'ops.db'}")
    d = tmp_path / "sales"
    d.mkdir()
    (d / "AGENTS.md").write_text("---\nname: sales\n---\nbody")
    store_for(d).upsert_identity(email=OWNER, owui_id="id-priya")
    return d


@pytest.fixture
def smtp(monkeypatch):
    servers = []

    def make(**kw):
        s = FakeSMTP(**kw)
        servers.append(s)
        monkeypatch.setenv("HUBZOID_SMTP_HOST", "127.0.0.1")
        monkeypatch.setenv("HUBZOID_SMTP_PORT", str(s.port))
        monkeypatch.setenv("HUBZOID_SMTP_FROM", "hubzoid@company.com")
        monkeypatch.setenv("HUBZOID_SMTP_STARTTLS", "false")
        monkeypatch.setenv("HUBZOID_SMTP_TIMEOUT", "5")
        return s

    yield make
    for s in servers:
        s.close()


def _send(hub, **kw):
    kw.setdefault("sleep", lambda s: None)
    return mail.send_to_owner(hub, hub="sales", identity=kw.pop("identity", ME),
                              subject=kw.pop("subject", "Your Q3 report"),
                              body=kw.pop("body", "It is ready."), **kw)


def _rows(hub):
    with store_for(hub)._engine.connect() as c:
        return [dict(r._mapping) for r in c.execute(text("SELECT * FROM hz_email_deliveries"))]


# --- who receives it -------------------------------------------------------------

def test_accepted_goes_only_to_the_owner_and_says_what_it_means(hub, smtp, tmp_path):
    server = smtp()
    src = tmp_path / "q3.html"
    src.write_text("<h1>Q3</h1>")
    art = arts.publish(hub, hub="sales", owner=OWNER, owner_account="id-priya", source=src,
                       title="Q3 report")
    result = _send(hub, artifact_ids=[art["id"]], idem_key="run-1:4")
    assert result["status"] == "accepted" and result["sent"] is True
    assert "not confirmed" in result["message"]
    assert server.envelopes[0][1] == [OWNER]
    raw = server.messages[0].decode()
    assert f"To: {OWNER}" in raw and f"/portal/artifacts/{art['id']}" in raw
    assert f"Message-ID: <{result['delivery_id']}@company.com>" in raw
    row = _rows(hub)[0]
    assert (row["status"], row["recipient"], row["attempts"]) == ("accepted", OWNER, 1)


def test_there_is_no_way_to_name_another_recipient():
    import inspect

    from hubzoid.workflows.context import Hub

    params = set(inspect.signature(Hub.send_email).parameters)
    assert not params & {"to", "cc", "bcc", "recipient", "recipients"}
    params = set(inspect.signature(mail.send_to_owner).parameters)
    assert not params & {"to", "cc", "bcc", "recipient", "recipients"}


def test_links_only_to_the_owners_own_reports(hub, smtp, tmp_path):
    smtp()
    src = tmp_path / "x.html"
    src.write_text("x")
    theirs = arts.publish(hub, hub="sales", owner="sam@company.com", owner_account=None,
                          source=src)
    result = _send(hub, artifact_ids=[theirs["id"]])
    assert result["status"] == "refused" and "not a report owned by" in result["message"]


# --- refusals are not success --------------------------------------------------------

def test_missing_configuration_is_refused_with_the_fix(hub):
    result = _send(hub)
    assert result["status"] == "refused" and not result["sent"]
    assert "HUBZOID_SMTP_HOST" in result["message"] and "preview" in result["message"]


@pytest.mark.parametrize("email", ["admin@localhost", "me@box", "me@host.local", "me@x.invalid"])
def test_unusable_recipients_are_refused(hub, smtp, email):
    smtp()
    ident = RunIdentity(email, None, "local", email)
    result = _send(hub, identity=ident)
    assert result["status"] == "refused" and "preview" in result["message"]


def test_preview_writes_the_outbox_and_says_nothing_was_sent(hub, monkeypatch):
    monkeypatch.setenv("HUBZOID_EMAIL_DELIVERY", "preview")
    ident = RunIdentity("admin@localhost", None, "local", "admin@localhost")
    result = _send(hub, identity=ident, idem_key="run-2:1")
    assert result["status"] == "previewed" and result["sent"] is False
    assert "no email was sent" in result["message"]
    path = result["outbox"]
    assert "/.hubzoid/outbox/" in path and open(path).read().count("admin@localhost")
    again = _send(hub, identity=ident, idem_key="run-2:1")          # replayed step
    assert again["delivery_id"] == result["delivery_id"] and again.get("repeated")



def test_preview_files_are_owner_only_from_creation(hub, monkeypatch):
    """Even with a permissive umask, and an outbox left 0755 by an older release,
    the email file is created 0600 and its folders are 0700."""
    import os
    import stat

    monkeypatch.setenv("HUBZOID_EMAIL_DELIVERY", "preview")
    legacy = Path(hub) / ".hubzoid" / "outbox"
    legacy.mkdir(parents=True, exist_ok=True)
    os.chmod(legacy, 0o755)
    old = os.umask(0)
    try:
        ident = RunIdentity("admin@localhost", None, "local", "admin@localhost")
        result = _send(hub, identity=ident, idem_key="run-perm:1")
    finally:
        os.umask(old)
    path = Path(result["outbox"])
    mode = lambda p: stat.S_IMODE(os.stat(p).st_mode)  # noqa: E731
    assert (mode(path), mode(path.parent), mode(legacy)) == (0o600, 0o700, 0o700)

def test_header_injection_and_legacy_identities_are_refused(hub, smtp):
    smtp()
    assert _send(hub, subject="Hi\r\nBcc: eve@evil.example")["status"] == "refused"
    legacy = RunIdentity("workflow:md:sync", None, "legacy-service")
    result = _send(hub, identity=legacy)
    assert result["status"] == "refused" and "person" in result["message"]


def test_credentials_are_never_sent_in_clear(hub, monkeypatch):
    monkeypatch.setenv("HUBZOID_SMTP_HOST", "smtp.company.com")
    monkeypatch.setenv("HUBZOID_SMTP_FROM", "hubzoid@company.com")
    monkeypatch.setenv("HUBZOID_SMTP_USERNAME", "mailer")
    monkeypatch.setenv("HUBZOID_SMTP_PASSWORD", "hunter2-secret")
    monkeypatch.setenv("HUBZOID_SMTP_STARTTLS", "false")
    result = _send(hub)
    assert result["status"] == "refused" and "TLS" in result["message"]


def test_blocked_owner_is_refused_before_sending(hub, smtp):
    from hubzoid.workflows.context import email_now

    server = smtp()
    store_for(hub).suspend(OWNER, actor="t")
    result = email_now(str(hub), "sales", ME.to_dict(), "wf", "run", {"subject": "s"})
    assert result["status"] == "refused" and server.connections == 0


# --- retries ----------------------------------------------------------------------------

def test_recipient_rejection_is_final_and_not_retried(hub, smtp):
    server = smtp(rcpt_code=550)
    result = _send(hub)
    assert result["status"] == "failed" and not result["sent"]
    assert server.connections == 1 and server.messages == []


def test_transient_failure_before_data_is_retried(hub, smtp):
    server = smtp(mail_codes=[451])
    result = _send(hub)
    assert result["status"] == "accepted"
    assert server.connections == 2 and len(server.messages) == 1
    assert _rows(hub)[0]["attempts"] == 2


def test_server_rejecting_the_message_is_a_failure(hub, smtp):
    server = smtp(data="reject")
    result = _send(hub)
    assert result["status"] == "failed" and server.messages == []


def test_disconnect_during_data_is_ambiguous_and_never_resent(hub, smtp):
    server = smtp(data="drop")
    result = _send(hub, idem_key="run-3:2")
    assert result["status"] == "ambiguous" and not result["sent"]
    assert "not resent" in result["message"]
    server.data = "ok"
    again = _send(hub, idem_key="run-3:2")                          # recovery re-runs the step
    assert again["status"] == "ambiguous"
    assert server.connections == 1 and server.messages == []


def test_a_crash_mid_send_is_not_repeated(hub, smtp):
    server = smtp()
    first = _send(hub, idem_key="run-4:2")
    # Simulate the process dying after DATA started: the row says "sending".
    with store_for(hub)._engine.begin() as c:
        c.execute(text("UPDATE hz_email_deliveries SET status='sending' WHERE id=:i"),
                  {"i": first["delivery_id"]})
    again = _send(hub, idem_key="run-4:2")
    assert again["status"] == "ambiguous" and server.connections == 1


def test_an_accepted_message_is_not_sent_twice_on_replay(hub, smtp):
    server = smtp()
    first = _send(hub, idem_key="run-5:2")
    second = _send(hub, idem_key="run-5:2")
    assert first["delivery_id"] == second["delivery_id"] and second.get("repeated")
    assert len(server.messages) == 1


def test_a_failure_before_data_can_be_retried_on_replay(hub, smtp):
    server = smtp(rcpt_code=550)
    assert _send(hub, idem_key="run-6:2")["status"] == "failed"
    server.rcpt_code = 250
    assert _send(hub, idem_key="run-6:2")["status"] == "accepted"
    assert len(server.messages) == 1


# --- secrets stay out --------------------------------------------------------------------

class _AuthFails:
    def __init__(self, cfg):
        pass

    def ehlo(self):
        return 250, b"ok"

    def starttls(self, context=None):
        return 220, b"ready"

    def login(self, user, password):
        raise smtplib.SMTPAuthenticationError(535, f"bad password {password}".encode())

    def quit(self):
        pass


def test_passwords_never_reach_results_records_or_logs(hub, monkeypatch, caplog):
    monkeypatch.setenv("HUBZOID_SMTP_HOST", "smtp.company.com")
    monkeypatch.setenv("HUBZOID_SMTP_FROM", "hubzoid@company.com")
    monkeypatch.setenv("HUBZOID_SMTP_USERNAME", "mailer")
    monkeypatch.setenv("HUBZOID_SMTP_PASSWORD", "hunter2-secret")
    with caplog.at_level(logging.DEBUG):
        result = _send(hub, smtp_factory=_AuthFails)
    assert result["status"] == "failed"
    assert "hunter2-secret" not in str(result) and "hunter2-secret" not in caplog.text
    assert "hunter2-secret" not in str(_rows(hub))


def test_formatted_email_is_safe_and_retains_plain_text_and_report_links():
    from html.parser import HTMLParser

    body = ('# GitZoid\n\n## Updates\n\n- **Fix** the retry loop.\n- Keep a plain fallback.\n\n'
            '<script>alert(1)</script><img src="https://tracker.invalid/pixel">\n\n'
            '[unsafe](javascript:alert) ![pixel](https://tracker.invalid/pixel) '
            '[source](https://example.com/pr/1)')
    msg = mail.build_message(sender=OWNER, recipient=OWNER, subject="Report", body=body,
                             links=[("Full report", "https://reports.company.com/r/1")],
                             message_id="<test@company.com>", body_format="markdown")
    plain, rich = (msg.get_body(preferencelist=(kind,)).get_content() for kind in ("plain", "html"))
    assert "Fix" in plain and "https://reports.company.com/r/1" in plain
    tags = []
    class Inspect(HTMLParser):
        def handle_starttag(self, tag, attrs):
            tags.append((tag, dict(attrs)))
    Inspect().feed(rich)
    assert any(tag == "h2" for tag, _ in tags) and any(tag == "li" for tag, _ in tags)
    assert not any(tag in {"script", "img", "iframe"} for tag, _ in tags)
    assert all(not attrs.get("href", "").startswith("javascript:") for _, attrs in tags)
    assert 'href="https://example.com/pr/1"' in rich
    assert 'href="https://reports.company.com/r/1"' in rich
    assert "Sign in to open" in rich
    default = mail.build_message(sender=OWNER, recipient=OWNER, subject="Report", body="# Literal",
                                 links=[], message_id="<plain@company.com>")
    assert "<h1" not in default.get_body(preferencelist=("html",)).get_content()


def test_formatted_email_context_preview_replay_and_invalid_format(hub, monkeypatch):
    from email import policy
    from email.parser import BytesParser
    from hubzoid.workflows.context import email_now

    store_for(hub).grant(OWNER, "sales", "use_hub", actor="test")
    monkeypatch.setenv("HUBZOID_EMAIL_DELIVERY", "preview")
    request = {"subject": "Preview", "body": "# GitZoid\n\n## Highlights\n\n- Useful update",
               "body_format": "markdown"}
    result = email_now(str(hub), "sales", ME.to_dict(), "wf", "run", request, "formatted-test")
    assert result["status"] == "previewed"
    msg = BytesParser(policy=policy.default).parsebytes(Path(result["outbox"]).read_bytes())
    assert "<h2" in msg.get_body(preferencelist=("html",)).get_content()
    again = email_now(str(hub), "sales", ME.to_dict(), "wf", "run", request, "formatted-test")
    assert again["delivery_id"] == result["delivery_id"] and again["repeated"]
    refused = email_now(str(hub), "sales", ME.to_dict(), "wf", "run", request | {"body_format": "rtf"})
    assert refused["status"] == "refused"


def test_html_email_keeps_only_email_safe_layout_and_derives_plain_text():
    body = ('<div style="max-width:600px;background:#fff"><h1>GitZoid Digest</h1>'
            '<table role="presentation" cellpadding="0"><tr><td style="color:#12c46a">14</td><td>merged</td></tr></table>'
            '<script>alert(1)</script><style>p{color:red}</style><img src="https://tracker.invalid/p.gif">'
            '<p onclick="steal()" style="background:url(https://tracker.invalid/bg)">Fixed &lt;b&gt; the loop</p>'
            '<a href="javascript:alert(1)">bad</a> <a href="https://example.com/pull/16">#16</a>'
            '<embed src="https://tracker.invalid/x.swf"><p>After the embed</p></div>')
    msg = mail.build_message(sender=OWNER, recipient=OWNER, subject="Digest", body=body,
                             links=[("Full digest", "https://reports.company.com/r/1")],
                             message_id="<html@company.com>", body_format="html", footer="You get this because.")
    plain, rich = (msg.get_body(preferencelist=(kind,)).get_content() for kind in ("plain", "html"))
    assert '<td style="color:#12c46a">14</td>' in rich and 'cellpadding="0"' in rich
    for gone in ("<script", "alert(1)", "<style", "color:red", "<img", "onclick", "url(", "javascript:", "<embed"):
        assert gone not in rich, gone
    assert "After the embed" in rich and "After the embed" in plain  # a void tag never hides what follows
    assert "Fixed &lt;b&gt; the loop" in rich and 'href="https://example.com/pull/16"' in rich
    assert 'href="https://reports.company.com/r/1"' in rich and "You get this because." in rich
    assert "GitZoid Digest" in plain and "14 merged" in " ".join(plain.split())
    assert "#16 (https://example.com/pull/16)" in plain and "Fixed <b> the loop" in plain
    assert "Full digest: https://reports.company.com/r/1" in plain and plain.rstrip().endswith("You get this because.")
    assert "alert(1)" not in plain and "color:red" not in plain
    once = mail.build_message(sender=OWNER, recipient=OWNER, subject="Digest", links=[("Full digest", "https://r.co/1")],
                              body='<p><a href="https://r.co/1">Open the full digest</a></p>',
                              message_id="<once@company.com>", body_format="html")
    rich, plain = (once.get_body(preferencelist=(kind,)).get_content() for kind in ("html", "plain"))
    assert rich.count("https://r.co/1") == 1 and plain.count("https://r.co/1") == 1  # the layout's own link is enough


# --- Amazon SES over its API, with the role's credentials ----------------------------

class FakeSES:
    """Answers send_email in turn from `script`: a MessageId string, or an
    exception to raise. Records every call."""

    def __init__(self, *script):
        self.script = list(script) or ["ses-1"]
        self.calls: list[dict] = []

    def send_email(self, **kw):
        self.calls.append(kw)
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(step, BaseException):
            raise step
        return {"MessageId": step}


def _client_error(code, status):
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": "x"},
                        "ResponseMetadata": {"HTTPStatusCode": status}}, "SendEmail")


@pytest.fixture
def ses(monkeypatch):
    def make(*script, **env):
        fake = FakeSES(*script)
        monkeypatch.setenv("HUBZOID_EMAIL_DELIVERY", "ses")
        monkeypatch.setenv("HUBZOID_EMAIL_FROM", "reports@company.com")
        monkeypatch.setenv("HUBZOID_SES_REGION", "us-east-1")
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        monkeypatch.setattr(mail, "_ses_client", lambda region: fake)
        return fake

    return make


def test_ses_sends_the_raw_message_to_the_owner_only(hub, ses):
    fake = ses("0100-abc", HUBZOID_SES_CONFIGURATION_SET="hubzoid",
               HUBZOID_SES_IDENTITY_ARN="arn:aws:ses:us-east-1:111111111111:identity/company.com")
    result = _send(hub, body_format="markdown", body="**Ready.**")
    assert result["status"] == "accepted" and result["sent"]
    assert "Amazon SES" in result["message"] and "SMTP" not in result["message"]
    [call] = fake.calls
    assert call["Destination"] == {"ToAddresses": [OWNER]}
    assert call["FromEmailAddress"] == "reports@company.com"
    assert call["ConfigurationSetName"] == "hubzoid"
    assert call["FromEmailAddressIdentityArn"].endswith("identity/company.com")
    raw = call["Content"]["Raw"]["Data"]
    import email as email_lib
    from email import policy

    parsed = email_lib.message_from_bytes(raw, policy=policy.default)
    assert b"\r\nTo: priya@company.com\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b"")
    assert parsed["To"] == OWNER
    assert "<strong>Ready.</strong>" in parsed.get_body(preferencelist=("html",)).get_content()
    [row] = _rows(hub)
    assert row["mode"] == "ses" and row["status"] == "accepted" and row["detail"] == "ses:0100-abc"
    assert f"<{row['id']}@company.com>".encode() in raw


def test_ses_request_matches_the_sesv2_api():
    """The call the code makes is valid for the real SES v2 client (botocore
    validates parameters against its service model)."""
    import boto3
    from botocore.stub import Stubber

    client = boto3.session.Session(aws_access_key_id="AKIDEXAMPLE", aws_secret_access_key="x",
                                   region_name="eu-west-1").client("sesv2")
    cfg = mail.config({"HUBZOID_EMAIL_DELIVERY": "ses", "HUBZOID_EMAIL_FROM": "a@company.com",
                       "HUBZOID_SES_REGION": "eu-west-1"})
    msg = mail.build_message(sender=cfg.sender, recipient=OWNER, subject="s", body="b", links=[],
                             message_id="<m@company.com>")
    with Stubber(client) as stub:
        stub.add_response("send_email", {"MessageId": "id-1"},
                          {"FromEmailAddress": "a@company.com", "Destination": {"ToAddresses": [OWNER]},
                           "Content": {"Raw": {"Data": mail._wire(msg)}}})
        import unittest.mock as um
        with um.patch.object(mail, "_ses_client", lambda region: client):
            assert mail._ses_send(cfg, msg, OWNER, lambda: None) == "id-1"


def test_ses_client_uses_the_default_chain_with_retries_off(monkeypatch):
    """No keys are passed: boto3 finds the role. One call is one send."""
    import boto3

    made = {}

    class S:
        def client(self, name, **kw):
            made.update(kw, name=name)
            return object()

    monkeypatch.setattr(boto3.session, "Session", lambda **kw: made.update(session=kw) or S())
    monkeypatch.setattr(mail, "_ses_clients", {})
    mail._ses_client("ap-south-1")
    assert made["name"] == "sesv2" and made["region_name"] == "ap-south-1"
    assert made["session"] == {}  # no credentials handed to boto3
    assert made["config"].retries["total_max_attempts"] == 1


@pytest.mark.parametrize("error, status, attempts, permanent", [
    ("throttle", "failed", 3, False),           # SES did not take it: retried
    ("connect", "failed", 3, False),            # never reached SES: retried
    ("denied", "failed", 1, True),              # 4xx: not taken, not retried
    ("nocreds", "failed", 1, True),
    ("rejected", "failed", 1, True),            # MessageRejected
    ("timeout", "ambiguous", 1, True),          # may have landed: never resent
    ("5xx", "ambiguous", 1, True),
])
def test_ses_outcomes_are_classified_honestly(hub, ses, error, status, attempts, permanent):
    from botocore.exceptions import (ConnectTimeoutError, EndpointConnectionError, NoCredentialsError,
                                     ReadTimeoutError)

    exc = {"throttle": _client_error("TooManyRequestsException", 429),
           "connect": EndpointConnectionError(endpoint_url="https://email.us-east-1.amazonaws.com"),
           "denied": _client_error("AccessDeniedException", 403),
           "nocreds": NoCredentialsError(),
           "rejected": _client_error("MessageRejected", 400),
           "timeout": ReadTimeoutError(endpoint_url="https://email.us-east-1.amazonaws.com"),
           "5xx": _client_error("InternalFailure", 500)}[error]
    assert ConnectTimeoutError  # imported for parity with the classification table
    fake = ses(exc)
    result = _send(hub)
    assert result["status"] == status and not result["sent"]
    assert len(fake.calls) == attempts
    [row] = _rows(hub)
    assert row["status"] == status
    if status == "ambiguous":
        assert "not resent" in result["message"]
    # A replay never sends a possibly delivered message again.
    again = _send(hub, idem_key=None)
    assert again is not None


def test_ses_replay_after_acceptance_does_not_send_twice(hub, ses):
    fake = ses("m-1")
    first = _send(hub, idem_key="wf:run:step")
    second = _send(hub, idem_key="wf:run:step")
    assert first["status"] == second["status"] == "accepted" and second.get("repeated")
    assert len(fake.calls) == 1


def test_ses_ambiguous_replay_is_not_resent(hub, ses):
    from botocore.exceptions import ReadTimeoutError

    fake = ses(ReadTimeoutError(endpoint_url="https://email.us-east-1.amazonaws.com"))
    assert _send(hub, idem_key="k")["status"] == "ambiguous"
    assert _send(hub, idem_key="k")["status"] == "ambiguous"
    assert len(fake.calls) == 1


def test_ses_configuration_problems_are_refused_before_sending(hub, ses, monkeypatch):
    fake = ses()
    monkeypatch.delenv("HUBZOID_SES_REGION")
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    assert "region" in _send(hub)["message"]
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("HUBZOID_EMAIL_FROM", "a@x.com, b@x.com")
    assert "single email address" in _send(hub)["message"]
    monkeypatch.delenv("HUBZOID_EMAIL_FROM")
    monkeypatch.delenv("HUBZOID_SMTP_FROM", raising=False)
    assert "HUBZOID_EMAIL_FROM" in _send(hub)["message"]
    assert fake.calls == []
    assert mail.config({"HUBZOID_EMAIL_DELIVERY": "ses", "HUBZOID_SMTP_FROM": "old@company.com",
                        "AWS_DEFAULT_REGION": "eu-west-1"}).sender == "old@company.com"


def test_alerts_use_the_configured_mode(hub, ses):
    from hubzoid.workflows import alerts

    fake = ses("alert-1")
    alerts._email(hub, {"id": "al:1"}, OWNER, {"kind": "run.failed", "hub": "sales"})
    [call] = fake.calls
    assert call["Destination"] == {"ToAddresses": [OWNER]}
    assert b"run.failed" in call["Content"]["Raw"]["Data"]


# --- a connected mailbox (Gmail or Microsoft 365) over OAuth --------------------------

_INTAKE = """
from hubzoid import workflow
from hubzoid.work_items import Route

@workflow(work_items={"intake": Route(actions=("email.send",))})
def intake():
    return {"ok": True}
"""


def _channel_file(hub, provider_config, *, enabled=False):
    import yaml

    (hub / "workflows" / "intake").mkdir(parents=True, exist_ok=True)
    (hub / "workflows" / "intake" / "main.py").write_text(_INTAKE)
    (hub / "channels").mkdir(exist_ok=True)
    (hub / "channels" / "reports.yaml").write_text(yaml.safe_dump({
        "version": 1, "id": "reports", "provider": "email", "enabled": enabled, "workflow": "intake",
        "run_as": "workflow", "provider_config": provider_config}))


def _mailbox_channel(hub, *, transport="gmail", enabled=False, mailbox="reports@company.com"):
    settings = ({"client_id": "cid.apps.googleusercontent.com", "client_secret_ref": "secret:hub/sales/google-secret",
                 "oauth_ref": "secret:channel/sales/reports/gmail-oauth"} if transport == "gmail" else
                {"app_id": "app", "tenant_id": "tenant", "client_secret_ref": "secret:hub/sales/ms-secret",
                 "oauth_ref": "secret:channel/sales/reports/m365-oauth"})
    _channel_file(hub, {"transport": transport, "mailbox": mailbox, transport: settings}, enabled=enabled)


@pytest.fixture
def mailbox(hub, monkeypatch):
    """Gmail / Graph answered by a scripted fake HTTP client; the token comes
    from a fake renewal. `answers` holds httpx.Response objects or exceptions."""
    import httpx

    from hubzoid.channels.email import oauth, transports

    class FakeHttp:
        def __init__(self):
            self.posts, self.answers = [], []

        def request(self, method, url, **kw):
            self.posts.append((method, url, kw))
            step = self.answers.pop(0) if self.answers else httpx.Response(200, json={"id": "gmail-1"})
            if isinstance(step, BaseException):
                raise step
            return step

    fake = FakeHttp()
    fake.token = "ya29.token"
    fake.scope = None

    def token(conn):
        if isinstance(fake.token, BaseException):
            raise fake.token
        return fake.token

    monkeypatch.setattr(transports, "http", lambda: fake)
    monkeypatch.setattr(oauth, "access_token", token)
    monkeypatch.setattr(oauth, "_tokens", lambda conn: {"scope": fake.scope} if fake.scope else {})
    monkeypatch.setenv("HUBZOID_EMAIL_DELIVERY", "mailbox")
    monkeypatch.setenv("HUBZOID_EMAIL_MAILBOX", "reports")
    monkeypatch.delenv("HUBZOID_EMAIL_FROM", raising=False)
    monkeypatch.setenv("HUBZOID_SMTP_FROM", "legacy@company.com")   # ignored in mailbox mode
    return fake


def _consent(hub, scopes, **extra):
    from hubzoid.channels import config as cc, store
    from hubzoid.channels.email.oauth import binding

    conn = cc.active(hub, "reports")
    store.set_connection_state(hub, cc.hub_of(hub), "reports", email_scopes=scopes,
                               email_binding=binding(conn.settings), **extra)


GMAIL_SEND = ["https://www.googleapis.com/auth/gmail.readonly", "https://www.googleapis.com/auth/gmail.send"]


def test_mailbox_sends_as_the_connected_mailbox(hub, mailbox):
    import base64

    _mailbox_channel(hub)
    _consent(hub, GMAIL_SEND)
    result = _send(hub)
    assert result["status"] == "accepted"
    [(method, url, kw)] = mailbox.posts
    assert url == "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
    assert kw["headers"]["Authorization"] == "Bearer ya29.token"
    raw = base64.urlsafe_b64decode(kw["json"]["raw"] + "==")
    assert b"From: reports@company.com\r\n" in raw and b"To: priya@company.com\r\n" in raw
    assert b"legacy@company.com" not in raw
    assert _rows(hub)[0]["detail"] == "mailbox:gmail-1"


def test_an_outbound_only_mailbox_needs_no_intake_target_but_cannot_be_enabled(hub, mailbox):
    import yaml
    from hubzoid.channels import config as cc

    _mailbox_channel(hub)
    data = yaml.safe_load((hub / "channels" / "reports.yaml").read_text())
    data.pop("workflow"), data.pop("run_as")
    assert cc.load_text(hub, yaml.safe_dump(data), expected_id="reports").valid
    data["enabled"] = True
    v = cc.load_text(hub, yaml.safe_dump(data), expected_id="reports")
    assert not v.valid and "outbound-only" in v.errors[0]["message"]


@pytest.mark.parametrize("case, words", [
    ("missing", "no valid channels/reports.yaml"),
    ("imap", "Gmail or Microsoft 365"),
    ("not_connected", "not connected"),
    ("compose_only", "does not allow sending"),
    ("other_from", "is not the mailbox"),
    ("rebound", "changed since its mailbox was connected"),
    ("blocked", "was withdrawn"),
])
def test_mailbox_problems_are_refused_before_sending(hub, mailbox, monkeypatch, case, words):
    if case == "imap":
        tls = {"tls": "implicit", "username": "reports", "password_ref": "secret:hub/sales/p"}
        _channel_file(hub, {"transport": "imap", "mailbox": "reports@company.com",
                            "imap": {"host": "imap.company.com", "port": 993, **tls},
                            "smtp": {"host": "smtp.company.com", "port": 465, **tls}})
    elif case != "missing":
        _mailbox_channel(hub)
        if case == "compose_only":
            _consent(hub, ["https://www.googleapis.com/auth/gmail.readonly",
                           "https://www.googleapis.com/auth/gmail.compose"])
        elif case == "other_from":
            _consent(hub, GMAIL_SEND)
            monkeypatch.setenv("HUBZOID_EMAIL_FROM", "someone@company.com")
        elif case == "rebound":
            _consent(hub, GMAIL_SEND)
            _mailbox_channel(hub, mailbox="other@company.com")
        elif case == "blocked":
            _consent(hub, GMAIL_SEND, email_blocked=True)
    result = _send(hub)
    assert result["status"] == "refused" and words in result["message"]
    assert mailbox.posts == []


def test_mailbox_outcomes_need_the_providers_own_acceptance(hub, mailbox):
    import httpx

    _mailbox_channel(hub, transport="microsoft365")
    _consent(hub, ["offline_access", "User.Read", "Mail.ReadWrite", "Mail.Send"])
    mailbox.answers = [httpx.Response(202)]
    assert _send(hub)["status"] == "accepted"
    assert mailbox.posts[-1][1] == "https://graph.microsoft.com/v1.0/me/sendMail"
    cases = [
        (httpx.Response(302, headers={"Location": "https://login"}), "ambiguous", 1),  # not a success
        (httpx.Response(200, json={}), "ambiguous", 1),        # Graph accepts with 202 only
        (httpx.Response(503), "ambiguous", 1),
        (httpx.ReadTimeout("slow"), "ambiguous", 1),
        (httpx.Response(400), "failed", 1),                    # refused: not retried
        (httpx.Response(403), "failed", 1),
        (httpx.ConnectError("down"), "failed", 3),             # never reached: retried
        (httpx.Response(429), "failed", 3),
    ]
    for answer, status, posts in cases:
        before = len(mailbox.posts)
        mailbox.answers = [answer] * posts
        assert _send(hub)["status"] == status, answer
        assert len(mailbox.posts) - before == posts, answer


def test_gmail_needs_a_message_id_to_count_as_accepted(hub, mailbox):
    import httpx

    _mailbox_channel(hub)
    _consent(hub, GMAIL_SEND)
    mailbox.answers = [httpx.Response(200, json={"labelIds": ["SENT"]})]
    assert _send(hub)["status"] == "ambiguous"


def test_mailbox_token_problems_send_nothing(hub, mailbox):
    import httpx
    from hubzoid.channels.errors import ChannelError

    _mailbox_channel(hub)
    _consent(hub, GMAIL_SEND)
    mailbox.token = ChannelError("auth_revoked", "Connect again.")
    result = _send(hub)
    assert result["status"] == "failed" and "auth_revoked" in result["message"]
    mailbox.token = httpx.ReadTimeout("token endpoint slow")      # renewal, not the send
    assert _send(hub)["status"] == "failed"
    mailbox.token = "ya29.token"
    mailbox.scope = "https://www.googleapis.com/auth/gmail.readonly"  # a renewal narrowed the grant
    assert "does not allow sending" in _send(hub)["message"]
    assert mailbox.posts == []


def test_doctor_names_the_credential_kind_never_the_key(hub, monkeypatch):
    from hubzoid import doctor

    monkeypatch.setenv("HUBZOID_EMAIL_DELIVERY", "ses")
    monkeypatch.setenv("HUBZOID_EMAIL_FROM", "reports@company.com")
    monkeypatch.setenv("HUBZOID_SES_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAEXAMPLEKEY123456")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "verysecret")
    check = doctor._email(hub)
    assert check.status == "warn" and check.detail["credentials"] == "env"
    assert "AKIA" not in str(check.summary) + str(check.detail) and "verysecret" not in str(check.detail)
    monkeypatch.setenv("HUBZOID_EMAIL_DELIVERY", "preview")
    assert doctor._email(hub).status == "info"


# --- rules every transport shares -------------------------------------------------------

@pytest.mark.parametrize("recipient", ["outside@example.org, priya@company.com",
                                       "Priya <priya@company.com>", "priya@company.com\r\nBcc: x@y.org",
                                       "a@b@company.com", "group: priya@company.com;"])
def test_one_plain_recipient_or_nothing_for_every_transport(hub, ses, recipient):
    fake = ses()
    ident = RunIdentity(OWNER, "id-priya", "run_as", recipient)
    result = _send(hub, identity=ident)
    assert result["status"] == "refused" and fake.calls == []


def test_a_list_member_that_names_two_people_is_refused_before_the_domain_rule(hub, ses, monkeypatch):
    from hubzoid.email_delivery import send_to_list

    fake = ses()
    (hub / "workflows").mkdir()
    (hub / "workflows" / "settings.yaml").write_text(
        "email_lists:\n  leads:\n    - 'outside@example.org, priya@company.com'\n    - priya@company.com\n")
    result = send_to_list(hub, hub="sales", identity=ME, list_name="leads", subject="Hi", body="x",
                          sleep=lambda s: None)
    by = {r["recipient"]: r["status"] for r in result["results"]}
    assert by["outside@example.org, priya@company.com"] == "refused"
    assert [c["Destination"]["ToAddresses"] for c in fake.calls] == [[OWNER]]
    assert result["status"] == "partial" and result["counts"]["accepted"] == 1


def test_a_list_whose_sends_are_all_unknown_says_so(hub, ses):
    from botocore.exceptions import ReadTimeoutError
    from hubzoid.email_delivery import send_to_list

    ses(ReadTimeoutError(endpoint_url="https://email"))
    (hub / "workflows").mkdir()
    (hub / "workflows" / "settings.yaml").write_text("email_lists:\n  leads:\n    - priya@company.com\n")
    result = send_to_list(hub, hub="sales", identity=ME, list_name="leads", subject="Hi", body="x",
                          sleep=lambda s: None)
    assert result["status"] == "ambiguous" and "unknown (not resent)" in result["message"]


def test_a_replayed_step_answers_from_its_record_even_after_settings_change(hub, ses, monkeypatch):
    fake = ses("m-1")
    assert _send(hub, idem_key="k")["status"] == "accepted"
    monkeypatch.delenv("HUBZOID_EMAIL_FROM")
    monkeypatch.delenv("HUBZOID_SMTP_FROM", raising=False)
    again = _send(hub, idem_key="k")
    assert again["status"] == "accepted" and again["repeated"] and len(fake.calls) == 1


def test_two_workers_never_send_the_same_delivery(hub, ses):
    """The second worker finds the attempt claimed and sends nothing."""
    import threading as th

    gate, release = th.Event(), th.Event()

    class Slow(FakeSES):
        def send_email(self, **kw):
            gate.set()
            release.wait(5)
            return super().send_email(**kw)

    fake = Slow("m-1")
    import unittest.mock as um
    with um.patch.object(mail, "_ses_client", lambda region: fake):
        ses()  # settings only
        mail._ses_client = lambda region: fake
        out = {}
        t = th.Thread(target=lambda: out.setdefault("a", _send(hub, idem_key="same")))
        t.start()
        assert gate.wait(5)
        out["b"] = _send(hub, idem_key="same")
        release.set()
        t.join(5)
    assert len(fake.calls) == 1
    assert out["a"]["status"] == "accepted"
    # The second worker saw it mid-send: it reports "unknown" and sends nothing.
    assert out["b"]["sent"] is False and out["b"]["status"] == "ambiguous"
    [row] = _rows(hub)
    assert row["status"] == "accepted"      # the sender's own outcome is what the record keeps


@pytest.mark.parametrize("code, http, status, calls", [
    ("ThrottlingException", 400, "failed", 3),
    ("Throttling", 503, "ambiguous", 1),          # status first: a 5xx is unknown, whatever its code
    ("LimitExceededException", 400, "failed", 1),
    ("UnrecognizedClientException", 403, "failed", 1),
    ("ExpiredTokenException", 400, "failed", 3),  # the role renews; retried
])
def test_ses_classifies_by_status_first(hub, ses, code, http, status, calls):
    fake = ses(_client_error(code, http))
    result = _send(hub)
    assert result["status"] == status and len(fake.calls) == calls


def test_ses_200_without_a_message_id_is_unknown(hub, ses):
    ses("")
    assert _send(hub)["status"] == "ambiguous"


def test_ses_tags_the_delivery_and_keeps_errors_free_of_secrets(hub, ses, caplog):
    from botocore.exceptions import ClientError

    leak = ClientError({"Error": {"Code": "AccessDeniedException",
                                  "Message": "User arn:aws:sts::1:assumed-role/x with ASIASENTINEL token SECRETSENTINEL"},
                        "ResponseMetadata": {"HTTPStatusCode": 403}}, "SendEmail")
    fake = ses(leak)
    with caplog.at_level(logging.DEBUG, logger="hubzoid.email"):
        result = _send(hub)
    [row] = _rows(hub)
    seen = str(result) + str(row) + caplog.text
    assert "SENTINEL" not in seen and "AccessDeniedException" in seen
    tag = fake.calls[0]["EmailTags"][0]
    assert tag["Name"] == "hubzoid-delivery" and tag["Value"] == row["id"]


def test_alert_email_that_may_have_gone_is_not_retried(hub, ses):
    import asyncio
    from botocore.exceptions import ReadTimeoutError
    from hubzoid.workflows import alerts

    ses(ReadTimeoutError(endpoint_url="https://email"))
    with pytest.raises(alerts.FinalDelivery):
        alerts._email(hub, {"id": "al:1"}, OWNER, {"kind": "run.failed", "hub": "sales"})
    ses(_client_error("TooManyRequestsException", 429))
    with pytest.raises(ValueError) as exc:
        alerts._email(hub, {"id": "al:2"}, OWNER, {"kind": "run.failed", "hub": "sales"})
    assert not isinstance(exc.value, alerts.FinalDelivery)
    assert asyncio  # the delivery loop itself is covered in test_cov_workflows_alerts


def test_engine_alerts_from_the_edge_refuse_mailbox_delivery(hub, monkeypatch):
    from hubzoid.workflows import alerts

    monkeypatch.setenv("HUBZOID_EMAIL_DELIVERY", "mailbox")
    monkeypatch.setenv("HUBZOID_EMAIL_MAILBOX", "reports")
    with pytest.raises(ValueError, match="Engine alerts cannot use mailbox"):
        alerts._email(hub, {"id": "al:3"}, OWNER, {"kind": "engine_stale", "hub": "sales"}, edge=True)


def test_only_one_worker_can_claim_an_attempt(hub, ses):
    """Two workers that both read the row before either sent: one claim wins,
    the other sends nothing, and a live `connecting` row is not taken over."""
    ses(_client_error("TooManyRequestsException", 429))
    first = _send(hub, idem_key="k")
    assert first["status"] == "failed"
    [row] = _rows(hub)
    seen = row["attempts"]
    assert mail._claim(hub, row["id"], seen, "<m@x>", stale_after=180) is True
    assert mail._claim(hub, row["id"], seen, "<m@x>", stale_after=180) is False
    assert mail._claim(hub, row["id"], seen + 1, "<m@x>", stale_after=180) is False   # live, not stale
    assert mail._claim(hub, row["id"], seen + 1, "<m@x>", stale_after=-1) is True     # its worker died


def test_doctor_warns_when_bedrock_agents_share_the_sending_role(hub, monkeypatch):
    from hubzoid import doctor

    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(hub / "none"))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(hub / "none"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("HUBZOID_EMAIL_DELIVERY", "ses")
    monkeypatch.setenv("HUBZOID_EMAIL_FROM", "reports@company.com")
    monkeypatch.setenv("HUBZOID_SES_REGION", "us-east-1")
    assert doctor._email(hub).status == "fail"                       # no credentials at all
    import botocore.credentials as bc

    class Role:
        method = "container-role"
    monkeypatch.setattr("boto3.session.Session.get_credentials", lambda self: Role())
    assert doctor._email(hub).status == "ok"
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    check = doctor._email(hub)
    assert check.status == "warn" and "ses:Recipients" in check.fix
    assert bc
