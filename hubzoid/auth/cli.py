"""``hubzoid admin``: create administrators and users, reset passwords.

For the server's operator, who has the authority of the machine: these
commands work without signing in, on the deployment's shared account store
(any hub of a gateway reaches the same one). Passwords are typed at a hidden
prompt, never passed as arguments, never printed. By default a new account
and a reset get a one-time sign-in link instead (72 hours, single use).

    hubzoid admin create ana@example.com --name "Ana" --admin
    hubzoid admin create ops@example.com --owner --password
    hubzoid admin create bo@example.com --google-only
    hubzoid admin reset-password ana@example.com
    hubzoid admin set-sign-in bo@example.com --google-only
    hubzoid admin set-role ana@example.com user
    hubzoid admin sign-in-method any
    hubzoid admin list
"""
from __future__ import annotations

import datetime as _dt
import getpass
import os
import socket
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

admin_app = typer.Typer(
    help="Hubzoid accounts: create administrators and users, reset passwords.",
    no_args_is_help=True,
)

console = Console()

_HUB_HELP = "Hub directory (any hub of a gateway). Default: the current directory."


def _operator() -> str:
    """Who ran the command, as recorded in Activity."""
    return f"cli:{getpass.getuser()}@{socket.gethostname()}"


def _fail(message: str, code: int = 1) -> None:
    console.print(f"[red]{message}[/red]")
    raise typer.Exit(code)


def _prepare(hub: Path) -> Path:
    """The hub, with its configuration loaded as ``hubzoid run`` loads it."""
    hub = Path(hub).resolve()
    from ..datadir import state

    if not (hub / "AGENTS.md").is_file() and not (state(hub) / "deployment.json").is_file():
        _fail(f"{hub} is not a hub (no AGENTS.md). Run this in a hub directory or pass one.", 2)
    try:
        from ..cli import _load_settings

        _load_settings(hub)
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001 — never print a configuration value
        _fail(f"The hub's configuration could not be loaded ({type(exc).__name__}).", 2)
    from .. import appmode

    # An Open WebUI (1.x) deployment keeps its accounts there until it is moved.
    problems = appmode.retired_problems(hub)
    if problems:
        _fail("\n".join(problems), 2)
    return hub


def _link_base(hub: Path | None = None) -> str:
    """Where the person opens the link: HUBZOID_PUBLIC_URL, else the public URL
    the gateway recorded for this hub's deployment (``--public-url``), else the
    local default port. Run from a shell, the gateway's own environment is not
    here, so without the record the link pointed at a port nobody serves."""
    from .. import appmode, deployment

    recorded = ""
    if hub is not None:
        try:
            recorded = str((deployment.read(hub) or {}).get("public_url") or "")
        except Exception:  # noqa: BLE001 — an unreadable record means no record
            recorded = ""
    return (appmode.public_url() or recorded.rstrip("/") or _listener(hub)
            or f"http://127.0.0.1:{os.environ.get('PORT') or 3080}")


def _listener(hub: Path | None) -> str:
    """The address `hubzoid run` last served this hub on (``listener.json``,
    kept after it stops), or "". Never a bridge address."""
    import json

    from .. import datadir, deployment

    if hub is None:
        return ""
    folders = [datadir.state(hub)]
    try:
        manifest = deployment.manifest_path(hub)
    except Exception:  # noqa: BLE001
        manifest = None
    if manifest is not None:
        folders.insert(0, manifest.parent)
    for folder in folders:
        try:
            url = str(json.loads((folder / "listener.json").read_text()).get("url") or "")
        except (OSError, ValueError, AttributeError):
            continue
        if url.startswith(("http://", "https://")):
            return url.rstrip("/")
    return ""


def _when(ts: float | None) -> str:
    if not ts:
        return "never"
    return _dt.datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M %Z")


def _email(raw: str) -> str:
    from .users import EMAIL_PATTERN, is_local_address, normalize_email

    email = normalize_email(raw)
    if not EMAIL_PATTERN.match(email) or len(email) > 320:
        _fail("Enter a valid email address.", 2)
    if is_local_address(email):
        _fail("A localhost address can't sign in. Use a real email address.", 2)
    return email


def _ask_password() -> str:
    from . import passwords

    value = typer.prompt("Password", hide_input=True, confirmation_prompt=True)
    try:
        return passwords.check(value)
    except passwords.PasswordRejected as exc:
        _fail(exc.message, 2)
    raise AssertionError  # unreachable


def _print_link(token: str, expires: float, hub: Path | None = None) -> None:
    from . import links

    console.print("One-time sign-in link (share it with them directly; it works once):")
    console.print(f"  {links.url(token, _link_base(hub))}", soft_wrap=True, highlight=False)
    console.print(f"Expires {_when(expires)}.")


def _store_url(hub: Path) -> str:
    from sqlalchemy.engine import make_url

    from ..db import operational_url

    return make_url(operational_url(hub)).render_as_string(hide_password=True)


@admin_app.command("create")
def create(
    email: str = typer.Argument(..., help="Their email address. They sign in with it."),
    hub: Path = typer.Argument(Path("."), help=_HUB_HELP),
    name: str = typer.Option("", "--name", help="Their name. Default: the part before @."),
    admin: bool = typer.Option(False, "--admin", help="Make them an Administrator."),
    owner: bool = typer.Option(
        False, "--owner",
        help="Give them the owner's access on every hub of the deployment (implies --admin)."),
    password: bool = typer.Option(
        False, "--password/--link",
        help="Type their password now, or print a one-time sign-in link (the default)."),
    google_only: bool = typer.Option(
        False, "--google-only", help="They sign in with Google only: no password, no link."),
) -> None:
    """Create an account, optionally an Administrator or the deployment's owner."""
    from ..access import store_for
    from ..access.service import GOOGLE_ONLY_PREFIX, SIGN_IN_PREFIX, google_only_token
    from ..access.store import MANAGE_ACCESS, ORG, USE_HUB
    from . import links, oidc, users

    hub = _prepare(hub)
    email = _email(email)
    if google_only and password:
        _fail("Choose --google-only or --password, not both.", 2)
    console.print(f"Account store: {_store_url(hub)}")
    gs = store_for(hub)
    with gs.engine.connect() as conn:
        blocked = gs._meta_get(conn, "suspended:" + email) == "1"  # noqa: SLF001
    if blocked:
        _fail(f"{email} is blocked. Reactivate them in Settings, People, first.")
    st = users.store(hub)
    if st.find_by_email(email) is not None:
        _fail(f"An account for {email} already exists. Use `hubzoid admin reset-password` or "
              "`hubzoid admin set-role` to change it.")
    from . import settings as auth_settings

    everyone_google = auth_settings.google_sign_in(hub)
    if everyone_google and not password:
        google_only = True
    if everyone_google and password:
        console.print("[yellow]People here sign in with Google, so this password works only after "
                      "`hubzoid admin sign-in-method any`.[/yellow]")
    if google_only and not everyone_google and not (oidc.provider("google") and oidc.merge_by_email()):
        console.print("[yellow]Google sign-in isn't set up here with "
                      "OAUTH_MERGE_ACCOUNTS_BY_EMAIL=true, so this account can't sign in until "
                      "it is.[/yellow]")
    secret = _ask_password() if password else None
    role = "admin" if (admin or owner) else "user"
    display = name.strip() or email.split("@", 1)[0]
    new_id = None
    if google_only:
        import uuid

        new_id = str(uuid.uuid4())
        try:  # before it exists, so it is never unrestricted (auth.oidc.google_only)
            gs.set_metadata(GOOGLE_ONLY_PREFIX + new_id, google_only_token())
        except Exception:  # noqa: BLE001
            _fail("Google sign-in only could not be saved, so the account was not created. "
                  "Try again.")
    try:
        user = st.create(email=email, name=display, role=role, status="active",
                         password=secret, password_enabled=not google_only, source="admin",
                         id=new_id)
    except users.AccountExists:
        _fail(f"An account for {email} already exists.")
    except users.InvalidAccount as exc:
        _fail(exc.message, 2)
    secret = None  # noqa: F841 — not kept past the hash
    try:  # how it signs in, as People shows it
        gs.set_metadata(SIGN_IN_PREFIX + email, "google" if google_only else "password")
    except Exception:  # noqa: BLE001
        pass
    operator = _operator()
    recorded = (gs.identity(email) or {}).get("owui_id")
    replaced = bool(recorded and recorded != user["id"])
    try:
        gs.bind_new_account(email, owui_id=user["id"], display=display, grants={},
                            actor=operator, replace=replaced, surface=None)
    except ValueError as exc:
        _fail(f"The account was created, but it could not be recorded for access: {exc}")
    if replaced:
        console.print("[yellow]This email belonged to an earlier account. Its access was "
                      "removed; give access again in Settings.[/yellow]")
    if role == "admin":
        gs.grant(email, ORG, MANAGE_ACCESS, actor=operator)
    kind = "administrator" if role == "admin" else "user"
    console.print(f"[green]Created[/green] {kind} {email}.")
    if owner:
        provisioned = set(users.provision_owner(hub, email))
        from .. import deployment

        for h in deployment.hubs(hub):
            if h["key"] not in provisioned:
                store_for(Path(h["path"])).grant(email, h["key"], USE_HUB, actor=operator)
        hubs = ", ".join(sorted(h["key"] for h in deployment.hubs(hub)))
        console.print(f"Owner access on: {hubs}.")
    if google_only:
        console.print(f"They sign in with Google as {email}.")
    elif not password:
        token, expires = links.create(hub, user["id"], purpose="set_password",
                                      created_by=operator)
        _print_link(token, expires, hub)
    else:
        console.print("They sign in with the password you typed.")


@admin_app.command("reset-password")
def reset_password(
    email: str = typer.Argument(..., help="Their email address."),
    hub: Path = typer.Argument(Path("."), help=_HUB_HELP),
    password: bool = typer.Option(
        False, "--password", help="Type the new password now instead of printing a link."),
) -> None:
    """Reset a password. By default the current password stops working, their
    sessions end, and a one-time link to set a new one is printed."""
    from ..access import store_for
    from ..access.store import ORG
    from . import links, users

    hub = _prepare(hub)
    email = _email(email)
    st = users.store(hub)
    user = st.find_by_email(email)
    if user is None:
        _fail(f"No account uses {email}.")
    if not user["password_enabled"]:
        _fail(f"{email} signs in with Google only, so there is no password to reset.")
    from . import settings as auth_settings

    if auth_settings.google_sign_in(hub):
        _fail("People here sign in with Google, so a password or link would not work. Run "
              "`hubzoid admin sign-in-method any` first to let people use passwords.")
    operator = _operator()
    if password:
        st.set_password(user["id"], _ask_password())
        console.print(f"[green]Password set[/green] for {email}. Their sessions were signed out.")
    else:
        st.set_password(user["id"], None)
        token, expires = links.create(hub, user["id"], purpose="reset_password",
                                      created_by=operator)
        console.print(f"[green]Password reset[/green] for {email}. Their sessions were signed "
                      "out and the old password no longer works.")
        _print_link(token, expires, hub)
    store_for(hub).audit_event(operator, "account_password_reset", subject=email, hub=ORG)


@admin_app.command("set-sign-in")
def set_sign_in(
    email: str = typer.Argument(..., help="Their email address."),
    hub: Path = typer.Argument(Path("."), help=_HUB_HELP),
    google_only: bool = typer.Option(False, "--google-only", help="Google sign-in only: the password is cleared."),
    password: bool = typer.Option(False, "--password", help="Password sign-in again: prints a one-time link to set it."),
) -> None:
    """Switch an existing account to Google sign-in only, or back to a password.

    --google-only clears the password and ends their sessions and API keys. If
    they have used the account and never linked Google, they can't sign in with
    Google: switch them back with --password and send them the link."""
    from ..access.service import AccessService, Denied
    from . import users

    if google_only == password:
        _fail("Choose --google-only or --password.", 2)
    hub = _prepare(hub)
    email = _email(email)
    user = users.store(hub).find_by_email(email)
    if user is None or user.get("status") == "deleted":
        _fail(f"No account uses {email}.")
    try:
        result = AccessService(hub).switch_sign_in(
            _operator(), {"subject": email, "owui_id": user["id"]},
            "google" if google_only else "password")
    except Denied as exc:
        _fail(exc.message, 2 if exc.status == 422 else 1)
    if not result.get("changed"):
        console.print(f"{email} already signs in with {'Google only' if google_only else 'a password'}.")
        return
    if google_only:
        console.print(f"[green]{email} now signs in with Google only.[/green] Their password was "
                      "cleared, and their sessions and API keys were signed out.")
        if result.get("needs_link"):
            console.print("[yellow]They have used this account and haven't linked Google, so Google "
                          "won't sign them in yet. If they can't sign in, run "
                          f"`hubzoid admin set-sign-in {email} --password` and send them the link.[/yellow]")
        return
    console.print(f"[green]{email} signs in with a password again.[/green]")
    link = result.get("link")
    if link:
        if not link.startswith(("http://", "https://")):
            link = _link_base(hub).rstrip("/") + link  # no HUBZOID_PUBLIC_URL here
        console.print("One-time link to set their password (share it with them directly; it works once):")
        console.print(f"  {link}", soft_wrap=True, highlight=False)
        if result.get("expires_at"):
            console.print(f"Expires {_when(result['expires_at'])}.")


@admin_app.command("sign-in-method")
def sign_in_method(
    method: str = typer.Argument("", help="any or google. Left out: show the current one."),
    hub: Path = typer.Argument(Path("."), help=_HUB_HELP),
) -> None:
    """Show or set how people sign in: each their own way (any), or everyone
    who would use a password with Google (google).

    The way back in when Google sign-in stops working: `sign-in-method any`
    brings password sign-in back at once."""
    from ..access import store_for
    from ..access.store import ORG
    from . import oidc
    from . import settings as auth_settings

    if method and method not in auth_settings.SIGN_IN_METHODS:
        _fail("Choose any or google.", 2)
    hub = _prepare(hub)
    if not method:
        console.print("google" if auth_settings.google_sign_in(hub) else "any")
        return
    if method == "google" and oidc.provider("google") is None:
        _fail("Google sign-in isn't set up here (GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET).")
    if method == "google":
        from . import users

        gs = store_for(hub)
        if all(gs.is_suspended(email) for email in users.store(hub).google_administrators()):
            _fail("No administrator has signed in with Google yet, so everyone could be locked "
                  "out. An administrator links Google in Settings, Security, signs in with it "
                  "once, and then you can run this again.")
    operator = _operator()
    auth_settings.set_sign_in_method(hub, method, actor=operator)
    store_for(hub).audit_event(operator, "sign_in_method_changed", hub=ORG,
                               permission=method)
    if method == "google":
        console.print("[green]People now sign in with Google.[/green] To go back, run "
                      "`hubzoid admin sign-in-method any`.")
    else:
        console.print("[green]People sign in each their own way again.[/green] Someone who already "
                      "moved to Google keeps using it, or gets a password with "
                      "`hubzoid admin set-sign-in <email> --password`.")


@admin_app.command("list")
def list_accounts(hub: Path = typer.Argument(Path("."), help=_HUB_HELP),
                  as_json: bool = typer.Option(False, "--json", help="Print the accounts as JSON.")) -> None:
    """List every account: role, status, how they sign in, last sign-in."""
    from ..access import store_for
    from . import users

    hub = _prepare(hub)
    gs = store_for(hub)
    people = users.list_users(hub)
    if as_json:
        import json as _json

        rows = []
        for u in people:
            with gs.engine.connect() as conn:
                blocked = gs._meta_get(conn, "suspended:" + u["email"]) == "1"  # noqa: SLF001
            rows.append({"id": u["id"], "email": u["email"], "name": u["name"], "role": u["role"],
                         "status": "blocked" if blocked else u["status"],
                         "sign_in": users.sign_in_of(u) if u["source"] != "local" else "local",
                         "last_login_at": u["last_login_at"]})
        print(_json.dumps({"accounts": rows}, indent=2, default=str))
        return
    table = Table(show_header=True, header_style="bold")
    for column in ("Email", "Name", "Role", "Status", "Signs in with", "Last sign-in"):
        table.add_column(column, overflow="fold")
    for u in people:
        with gs.engine.connect() as conn:
            blocked = gs._meta_get(conn, "suspended:" + u["email"]) == "1"  # noqa: SLF001
        status = "blocked" if blocked else u["status"]
        how = users.sign_in_of(u) if u["source"] != "local" else "(local owner)"
        if how == "password" and not u["has_password"]:
            how = "password (not set yet)"
        table.add_row(u["email"], u["name"], "Administrator" if u["role"] == "admin" else "User",
                      status, how, _when(u["last_login_at"]))
    console.print(table)
    console.print(f"{len(people)} account{'s' if len(people) != 1 else ''}.")


@admin_app.command("set-role")
def set_role(
    email: str = typer.Argument(..., help="Their email address."),
    role: str = typer.Argument(..., help="admin or user."),
    hub: Path = typer.Argument(Path("."), help=_HUB_HELP),
) -> None:
    """Make someone an Administrator (admin) or a User (user). Sets Hubzoid
    administration and the web app's admin role together, and signs them out
    so the change applies at once. Approves an account awaiting approval."""
    from ..access import store_for
    from ..access.store import MANAGE_ACCESS, ORG, LastAdminError
    from . import users

    role = role.strip().lower()
    if role not in users.ROLES:
        _fail("Choose admin or user.", 2)
    hub = _prepare(hub)
    email = _email(email)
    st = users.store(hub)
    user = st.find_by_email(email)
    if user is None:
        _fail(f"No account uses {email}.")
    gs = store_for(hub)
    console_admin = any(s == email and p == MANAGE_ACCESS for (s, _h, p) in gs.list_grants(ORG))
    operator = _operator()
    if role == "admin":
        with gs.engine.connect() as conn:
            blocked = gs._meta_get(conn, "suspended:" + email) == "1"  # noqa: SLF001
        if blocked:
            _fail(f"{email} is blocked, so they can't be made an administrator.")
    else:
        others = [a for a in users.admins(hub) if a["email"] != email]
        org_others = [s for (s, _h, p) in gs.list_grants(ORG)
                      if p == MANAGE_ACCESS and s not in (email, "*")]
        if (user["role"] == "admin" and not others) or (console_admin and not org_others):
            _fail("This is the last administrator. Make someone else an administrator first.")
    signed_out = st.set_role(user["id"], role)
    changed = signed_out
    if user["status"] == "pending":
        st.set_status(user["id"], "active")
        users.sync_identity(hub, st.get(user["id"]) or user)
        changed = True
        console.print(f"Approved {email}.")
    try:
        if role == "admin" and not console_admin:
            gs.grant(email, ORG, MANAGE_ACCESS, actor=operator)
            changed = True
        elif role == "user" and console_admin:
            gs.revoke(email, ORG, MANAGE_ACCESS, actor=operator)
            changed = True
    except LastAdminError:
        _fail("This is the last administrator. Make someone else an administrator first.")
    label = "an Administrator" if role == "admin" else "a User"
    if not changed:
        console.print(f"{email} is already {label}.")
        return
    gs.audit_event(operator, "account_role", subject=email, hub=ORG, permission=role)
    console.print(f"[green]{email}[/green] is now {label}."
                  + (" Their sessions were signed out." if signed_out else ""))
