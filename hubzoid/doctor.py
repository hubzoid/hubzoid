# Hubzoid. Apache-2.0 licensed like the rest of the repository.
"""`hubzoid doctor`: checks a hub and its deployment, for people and for scripts.

Every check has a stable id (`auth.bridge_keys`, `db.operational`, ...) that
scripts and monitoring can key on. Ids are only ever added, never renamed.
Statuses: `ok`, `info` (worth knowing), `warn` (works, but needs attention) and
`fail` (will not work, or is unsafe). `hubzoid doctor` exits 1 when any check
fails.

Doctor reads only. It does not create databases, run migrations or start the
engine, so it is safe against a running deployment. It reads each named AWS
secret once to prove it is reachable (skip with `fetch_secrets=False`, the
`--skip-secret-fetch` flag). It reports key names and sources, never values.
"""
from __future__ import annotations

import os
import time
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from pathlib import Path

FORMAT = 1
_PACKAGES = ("hubzoid", "dbos", "litellm", "openai-agents", "claude-agent-sdk",
             "alembic", "sqlalchemy", "casbin", "fastmcp", "pwdlib", "authlib")
_BACKUP_WARN_DAYS = 7


@dataclass
class Check:
    id: str
    status: str  # ok | info | warn | fail
    summary: str
    detail: dict | list | None = field(default=None)
    fix: str | None = None  # the next step, for a person or their coding assistant


# Folders never searched for a hub: environments, caches and VCS data.
_NOT_HUBS = frozenset({".venv", "venv", "env", ".env", "node_modules", ".git", "__pycache__",
                       ".hubzoid", "site-packages", ".tox", ".mypy_cache", ".pytest_cache", "dist", "build"})


def hubs_near(folder: Path, *, depth: int = 2, limit: int = 5) -> list[Path]:
    """Hub folders (an AGENTS.md at their root) near ``folder``, for a
    doctor run in a folder that is not a hub itself: a hub it sits inside,
    then a hubzoid.yaml's hubs, then hubs below it. Never raises."""
    found: list[Path] = []
    for parent in list(folder.parents)[:3]:
        if _has_agents_md(parent) and parent != Path.home() and parent.parent != parent:
            found.append(parent)
            break
    try:
        from . import deployfile

        path = deployfile.find(folder)
        for hub in deployfile.load(path).hub_dirs() if path else []:
            if _has_agents_md(hub):
                found.append(hub)
    except Exception:  # noqa: BLE001 - a broken deployment file is reported elsewhere
        pass
    level = [folder]
    for _ in range(depth):
        nxt: list[Path] = []
        for parent in level:
            try:
                children = sorted(p for p in parent.iterdir() if _is_dir(p))
            except OSError:
                continue
            for child in children:
                if child.name in _NOT_HUBS or child.name.startswith("."):
                    continue
                if _has_agents_md(child) and child not in found:
                    found.append(child)
                nxt.append(child)
        level = nxt
    return found[:limit]


def _has_agents_md(folder: Path) -> bool:
    """AGENTS.md at the folder's root; False when the folder can't be read."""
    try:
        return (folder / "AGENTS.md").is_file()
    except OSError:
        return False


def _is_dir(path: Path) -> bool:
    """A real folder (not a link); False when it can't be read."""
    try:
        return path.is_dir() and not path.is_symlink()
    except OSError:
        return False


def not_a_hub(folder: Path, *, exists: bool = True) -> Check:
    """The one check for a folder that is not a hub, with the next step."""
    near = hubs_near(folder if exists else Path.cwd())
    shown = [_shown(p) for p in near]
    if near:
        import shlex

        fix = (f"Run `hubzoid doctor {shlex.quote(shown[0])}`: that folder is a hub."
               + (f" Others here: {', '.join(shown[1:])}." if len(shown) > 1 else ""))
    else:
        fix = ("Make a starter hub with `hubzoid init my-hub`, then run `hubzoid doctor my-hub`. "
               "To use an existing folder, add an AGENTS.md that describes the agent's job "
               "(docs/quickstart.md, \"Use an existing project\").")
    name = "This folder" if _shown(folder) == "." else _shown(folder)
    summary = (f"{name} is not a hub: it has no AGENTS.md" if exists
               else f"Hub directory not found: {_shown(folder)}")
    return Check("hub.agents_md" if exists else "hub.dir", "fail", summary,
                 {"hubs_here": shown} if shown else None, fix)


def _shown(path: Path) -> str:
    """A path as a person would type it from here: relative when inside the
    working directory."""
    try:
        rel = Path(path).resolve().relative_to(Path.cwd().resolve())
        return str(rel) if str(rel) != "." else "."
    except (ValueError, OSError):
        return str(path)


def _sqlite_missing(url: str) -> bool:
    return url.startswith("sqlite") and not Path(url.split(":///", 1)[-1]).exists()


def _hub_checks(hub: Path) -> list[Check]:
    out: list[Check] = []
    out.append(Check("hub.agents_md", "ok", "AGENTS.md present") if (hub / "AGENTS.md").is_file()
               else not_a_hub(hub))
    out.append(Check("hub.env", "ok", ".env present") if (hub / ".env").is_file()
               else Check("hub.env", "info", "No .env; settings come from the environment"))
    try:
        from . import runtime as runtime_lib

        rt = runtime_lib.build(hub)
        out.append(Check("runtime.build", "ok", f"Agent builds: {rt.name!r} via {type(rt).__name__}"))
        if type(rt).__name__ == "CodexRuntime":
            from . import logins

            login = _codex_login()
            if login and login.signed_in and not login.problem:
                out.append(Check("runtime.codex_login", "ok", f"Codex CLI login available: {logins.describe(login)}"))
            else:
                out.append(Check("runtime.codex_login", _codex_status(login), _codex_problem(login)))
    except Exception as exc:  # noqa: BLE001
        out.append(Check("runtime.build", "fail", f"Agent does not build: {type(exc).__name__}: {exc}"))
    out.extend(_subagent_checks(hub))
    try:
        from .loaders import tools_local

        tools_local.load_all(hub)
        if tools_local.STRICT_TOOLS:
            out.append(Check("tools.schemas", "warn",
                             f"{len(tools_local.STRICT_TOOLS)} hub tool(s) mark optional arguments as required. "
                             "Use `from hubzoid import tool` and `@tool` instead of `function_tool`",
                             [f"{name} ({where})" for name, where in sorted(tools_local.STRICT_TOOLS.items())]))
    except Exception:  # noqa: BLE001 - a broken tools file is reported by the build check
        pass
    try:
        from . import attachments, db

        # Read only: a hub whose database is not created yet has no files.
        if _sqlite_missing(db.operational_url(hub)) or _sqlite_missing(db.resolve_url(hub)):
            raise LookupError("no database yet")
        held = attachments.service(hub).unreadable_files()
        if held:
            out.append(Check("files.s3", "warn",
                             f"{held} file(s) are stored in S3, which this release does not read. They answer "
                             "'storage unavailable' until S3 storage returns; everything else works"))
    except Exception:  # noqa: BLE001 - no file store yet: nothing to report
        pass

    try:
        from . import scheduling as sch

        tasks, problems = sch.load_tasks(hub)
        enabled = [t.name for t in tasks if t.enabled]
        if problems:
            out.append(Check("schedule.tasks", "fail", f"{len(problems)} schedule file(s) are invalid",
                             [f"schedule/{p}" for p in problems]))
        elif tasks:
            out.append(Check("schedule.tasks", "ok", f"{len(enabled)} enabled task(s)",
                             sorted(t.name for t in tasks)))
    except Exception as exc:  # noqa: BLE001
        out.append(Check("schedule.tasks", "fail", f"Schedules could not be read: {exc}"))

    out.extend(_runner_checks(hub))

    from .workflows.observe import definitions

    defs = definitions(hub)
    broken = [f"{w['source']}: {w['error']}" for w in defs if w["error"]]
    if broken:
        out.append(Check("workflows.definitions", "fail", f"{len(broken)} workflow(s) do not load", broken))
    elif defs:
        out.append(Check("workflows.definitions", "ok", f"{len(defs)} workflow(s)",
                         [f"{w['name']} ({w['schedule'] or 'manual'}, {w['timezone']})" for w in defs]))

    try:
        from .connectors import registry as connectors

        bad = connectors.problems(hub)
        if bad:
            out.append(Check("connectors.files", "warn", f"{len(bad)} connector file(s) did not load", bad))
    except Exception:  # noqa: BLE001 - no connector folder: nothing to report
        pass
    try:
        from . import access

        restricted = access.load_restricted(hub)
        if restricted:
            out.append(Check("access.restricted", "info", f"{len(restricted)} restricted tool(s)",
                             sorted({p for _, p in restricted})))
    except Exception as exc:  # noqa: BLE001
        out.append(Check("access.restricted", "fail", f"Restricted tools do not load: {exc}"))
    try:
        from .access.resolver import hub_roster

        if hub_roster(hub) is not None:
            out.append(Check("identity.resolver", "info", "Roster resolver present (identity/access)"))
    except Exception as exc:  # noqa: BLE001
        out.append(Check("identity.resolver", "fail", f"Identity roster does not load: {exc}"))
    return out


def _runner_checks(hub: Path) -> list[Check]:
    """With HUBZOID_RUNNER=agentcore: the runner's settings, and that no
    scheduled task may outlast AgentCore's 60-minute stream (Hubzoid caps a
    turn at 55). Nothing when turns run here. The live check (`hubzoid runner
    hello`, Diagnostics) asks the runner itself."""
    from . import settings as settingslib

    try:
        settings = settingslib.load(hub, secrets=False)
    except Exception:  # noqa: BLE001 - other checks report configuration problems
        return []
    if settings.runner == "local":
        return []
    if settings.runner != "agentcore":
        return [Check("runner.config", "fail", f"HUBZOID_RUNNER={settings.runner!r}: use local or agentcore")]
    out: list[Check] = []
    if not settings.agentcore_runtime_arn and not settings.agentcore_endpoint:
        out.append(Check("runner.config", "fail", "HUBZOID_RUNNER=agentcore needs HUBZOID_AGENTCORE_RUNTIME_ARN"))
    else:
        out.append(Check("runner.config", "ok", "Agent turns run on AWS AgentCore",
                         {"runtime": settings.agentcore_runtime_arn or settings.agentcore_endpoint,
                          "qualifier": settings.agentcore_qualifier}))
    try:
        from . import scheduling as sch
        from .runner.protocol import MAX_STREAM_SECONDS

        tasks, _ = sch.load_tasks(hub)
        long = [t.name for t in tasks if (t.timeout or 0) > MAX_STREAM_SECONDS]
        if long:
            out.append(Check("runner.timeouts", "fail",
                             f"{len(long)} scheduled task(s) allow more than {MAX_STREAM_SECONDS // 60} minutes a "
                             "round, longer than an AgentCore stream", long))
    except Exception:  # noqa: BLE001 - schedule.tasks reports unreadable schedules
        pass
    return out


def _subagent_checks(hub: Path) -> list[Check]:
    """`agents.mode`: how each sub-agent runs, and why its model: or tools: is ignored."""
    try:
        from . import handover, model as modellib, settings as settingslib
        from .loaders import agents as agents_loader
        from .runtime import _resolve_model_id

        hub_model = _resolve_model_id(hub, settingslib.load(hub))
        subs = [a.spec for a in agents_loader.load_subagents(hub) if not a.spec.isolated]
    except Exception:  # noqa: BLE001 - a broken agent file fails runtime.build
        return []
    rows, ignored = [], False
    for spec in subs:
        why = handover.skill_reason(spec.model, hub_model)
        followed = handover.follow(spec.model, hub_model)
        if not why and handover.engine(followed) == "litellm":
            try:
                modellib.build(spec.model)   # the OpenAI factory makes a delegate it can't build a skill
            except Exception as exc:  # noqa: BLE001
                why = f"its model could not be built ({exc})"[:200]
        if not why:
            rows.append(f"{spec.name}: runs on its own, on {followed}")
            continue
        ignored = ignored or bool(spec.model or spec.tools)
        rows.append(f"{spec.name}: instructions for the main agent, because {why}; its model: and tools: don't apply")
    if not rows:
        return []
    if ignored:
        return [Check("agents.mode", "warn", "Some sub-agents don't run on their own, so their model: and tools: "
                      f"are ignored (the agent uses {hub_model})", rows)]
    return [Check("agents.mode", "ok", f"{len(rows)} sub-agent(s)", rows)]


_SECRET_CHECK_IDS = {"deployment": "secrets.deployment", "hub": "secrets.hub", "restricted": "secrets.restricted"}


def _config_checks(hub: Path, *, fetch_secrets: bool) -> tuple[list[Check], dict[str, str], bool]:
    """Configuration layers and AWS secrets, before anything loads the hub.

    Returns (checks, the unfiltered deployment secret, whether a named secret
    could not be read). Names, sources and AWS error classes only."""
    from . import config_secrets as cs

    out: list[Check] = []
    deployment_values: dict[str, str] = {}
    unreadable = False
    for p in cs.pointers(hub):
        check_id = _SECRET_CHECK_IDS[p.layer]
        where = p.name + (f" ({p.region})" if p.region else "")
        detail = {"name": p.name, "region": p.region, "source": p.source}
        if not fetch_secrets:
            out.append(Check(check_id, "info", f"The {p.layer} secret {where} was not read (--skip-secret-fetch)",
                             detail))
            continue
        try:
            values = cs.load_secret(p.name, region=p.region, layer=p.layer)
        except cs.SecretFetchError as exc:
            unreadable = True
            out.append(Check(check_id, "fail", str(exc), detail))
            continue
        detail["keys"] = len(values)
        if p.layer == cs.DEPLOYMENT:
            deployment_values = values
            if p.filtered:
                detail["gateway_only"] = sorted(k for k in values if not cs.bridge_deployment_key(k))
        out.append(Check(check_id, "ok", f"The {p.layer} secret {where} is readable: {len(values)} key(s)", detail))

    from dotenv import dotenv_values

    hub_file = dotenv_values(hub / ".env") if (hub / ".env").is_file() else {}
    restricted_file = (dotenv_values(hub / "restricted" / ".env")
                       if (hub / "restricted" / ".env").is_file() else {})
    ignored = []
    if hub_file.get("AWS_SECRET_NAME") and cs.registered(hub, os.environ, hub_file):
        ignored.append("AWS_SECRET_NAME in the hub .env is ignored for a gateway hub. The gateway's "
                       "environment names the deployment secret. Use HUBZOID_HUB_SECRET_NAME for a hub secret.")
    if not hub_file.get("HUBZOID_HUB_SECRET_NAME") and (
            os.environ.get("HUBZOID_HUB_SECRET_NAME") or restricted_file.get("HUBZOID_HUB_SECRET_NAME")):
        ignored.append("HUBZOID_HUB_SECRET_NAME is read from the hub .env only. It is set elsewhere and ignored.")
    if not restricted_file.get("HUBZOID_RESTRICTED_SECRET_NAME") and (
            os.environ.get("HUBZOID_RESTRICTED_SECRET_NAME") or hub_file.get("HUBZOID_RESTRICTED_SECRET_NAME")):
        ignored.append("HUBZOID_RESTRICTED_SECRET_NAME is read from restricted/.env only. It is set elsewhere "
                       "and ignored.")
    if ignored:
        out.append(Check("secrets.names", "warn", f"{len(ignored)} secret name(s) are set where they are ignored",
                         ignored))

    rows = cs.layer_report(hub, fetch_secrets=fetch_secrets and not unreadable)
    if rows:
        by_layer: dict[str, int] = {}
        for row in rows:
            by_layer[row["layer"]] = by_layer.get(row["layer"], 0) + 1
        summary = ", ".join(f"{n} from the {layer}" for layer, n in by_layer.items())
        out.append(Check("config.layers", "info", f"{len(rows)} configured key(s): {summary}", rows))
    return out, deployment_values, unreadable


def _google_merge(deployment_values: dict[str, str]) -> Check | None:
    """Google sign-in onto an account created in Settings needs merge by email."""
    def value(key: str) -> str:
        return (os.environ.get(key) or deployment_values.get(key) or "").strip()

    if not value("GOOGLE_CLIENT_ID"):
        return None
    if value("OAUTH_MERGE_ACCOUNTS_BY_EMAIL").lower() == "true":
        return Check("auth.google_merge", "ok", "Google sign-in merges onto existing accounts by email")
    return Check("auth.google_merge", "warn",
                 "GOOGLE_CLIENT_ID is set without OAUTH_MERGE_ACCOUNTS_BY_EMAIL=true, so people with a "
                 "account created in Settings cannot sign in with Google (see docs/auth.md)")


# boto3 credential providers whose keys are stored and never rotate on their own.
_STORED_AWS_KEYS = frozenset({"env", "shared-credentials-file", "config-file", "boto-config"})


def _email(hub: Path) -> Check | None:
    """Email delivery: whether it can send, and for Amazon SES which kind of
    credential the default chain found (never the key itself)."""
    from . import email_delivery as ed

    cfg = ed.config()
    if cfg.mode == "smtp" and not (cfg.host or cfg.sender):
        return None  # email is not set up; nothing sends it
    problem = ed.config_problem(cfg) or ed.mailbox_problem(hub, cfg, read_only=True)
    if problem:
        return Check("email.delivery", "fail", problem)
    if cfg.mode == "preview":
        return Check("email.delivery", "info", "Email is previewed to the outbox; nothing is sent")
    if cfg.mode == "mailbox":
        settings = ed._mailbox(hub, cfg, read_only=True)
        sender = settings.mailbox.strip()
        state = _channel_state(hub, cfg.mailbox)
        if state is None:
            return Check("email.delivery", "info", f"Email is sent from the mailbox {sender} (channel "
                         f"{cfg.mailbox}) with its OAuth token; its consent could not be read here")
        try:
            ed._consent_problem(cfg, settings, state)
        except ed._NotSent as exc:
            return Check("email.delivery", "fail", f"Email cannot be sent from the mailbox {sender}: "
                         f"{exc.detail}")
        return Check("email.delivery", "ok", f"Email is sent from the mailbox {sender} (channel "
                     f"{cfg.mailbox}) with its OAuth token")
    if cfg.mode == "smtp":
        status = "info" if cfg.password else "ok"
        return Check("email.delivery", status, f"Email is sent over SMTP via {cfg.host}:{cfg.port}"
                     + (" with a stored password" if cfg.password else ""),
                     fix=("On AWS, HUBZOID_EMAIL_DELIVERY=ses sends with the task or instance role "
                          "instead of an SES SMTP password") if cfg.password and "amazonaws.com" in cfg.host
                     else None)
    try:
        import boto3

        creds = boto3.session.Session().get_credentials()
    except Exception as exc:  # noqa: BLE001 - a broken profile or credential endpoint
        return Check("email.delivery", "fail", f"Amazon SES: AWS credentials could not be resolved "
                     f"({type(exc).__name__})")
    if creds is None:
        return Check("email.delivery", "fail", "Amazon SES: no AWS credentials found",
                     fix="Give the ECS task or EC2 instance a role allowed ses:SendRawEmail")
    method = getattr(creds, "method", "unknown")
    detail = {"region": cfg.ses_region, "from": cfg.sender, "credentials": method}
    if method in _STORED_AWS_KEYS:
        return Check("email.delivery", "warn", f"Amazon SES in {cfg.ses_region} with stored AWS keys "
                     f"({method})", detail,
                     fix="Use the task, instance or pod role instead of access keys")
    account = _ses_account(cfg)
    detail["account"] = account
    if account.get("sending") is False:
        return Check("email.delivery", "fail", f"Amazon SES in {cfg.ses_region}: sending is paused for "
                     "this account", detail, fix="Check the account's status in the SES console")
    sandbox = (" The SES account is in the sandbox: it sends only to verified addresses."
               if account.get("production") is False else "")
    unverified = ("" if account.get("checked") else
                  f" The account's sending status was not checked ({account.get('reason')}).")
    model = (os.environ.get("MODEL") or "").strip().lower()
    if (os.environ.get("CLAUDE_CODE_USE_BEDROCK") or "").strip().lower() in ("1", "true", "yes", "on") \
            or model.startswith("bedrock/"):
        return Check("email.delivery", "warn", f"Amazon SES in {cfg.ses_region} with {method} credentials, "
                     "which agent processes on Bedrock share." + sandbox, detail,
                     fix="Agents on Bedrock keep the role, so they could call SES too: limit the role with "
                         "ses:FromAddress and ses:Recipients conditions, or send from a separate role")
    return Check("email.delivery", "warn" if sandbox else "ok",
                 f"Amazon SES in {cfg.ses_region} as {cfg.sender}, with {method} credentials." + sandbox
                 + unverified, detail)


def _channel_state(hub: Path, cid: str) -> dict | None:
    """A channel's stored state (its consent), read without writing anything;
    None when the store or the row is not there."""
    import json

    from sqlalchemy import create_engine, inspect, text

    from . import db

    try:
        url = db.operational_url(hub)
        if _sqlite_missing(url):
            return None
        engine = create_engine(db.sqlalchemy_url(url))
        try:
            if not inspect(engine).has_table("hz_channel_connections"):
                return None
            with engine.connect() as c:
                row = c.execute(text("SELECT state_json FROM hz_channel_connections WHERE id=:i"),
                                {"i": cid}).fetchone()
        finally:
            engine.dispose()
    except Exception:  # noqa: BLE001 - reported by the store checks
        return None
    if row is None:
        return {}
    raw = row[0]
    try:
        return (json.loads(raw) if isinstance(raw, str) else raw) or {}
    except ValueError:
        return None


def _ses_account(cfg) -> dict:
    """SES GetAccount: whether this account may send, and whether it is in
    the sandbox. A role without ses:GetAccount, or no network, leaves it unchecked."""
    try:
        import boto3
        from botocore.config import Config

        client = boto3.session.Session().client(
            "sesv2", region_name=cfg.ses_region,
            config=Config(retries={"total_max_attempts": 1}, connect_timeout=3, read_timeout=5))
        resp = client.get_account()
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "response", {}).get("Error", {}).get("Code") if hasattr(exc, "response") else None
        return {"checked": False, "reason": code or type(exc).__name__}
    return {"checked": True, "sending": bool(resp.get("SendingEnabled", True)),
            "production": bool(resp.get("ProductionAccessEnabled", True))}


def _versions() -> Check:
    from importlib.metadata import PackageNotFoundError, version

    found = {}
    for name in _PACKAGES:
        try:
            found[name] = version(name)
        except PackageNotFoundError:
            found[name] = None
    return Check("deps.versions", "info", f"hubzoid {found.get('hubzoid')}", found)


def _data_dir(hub: Path) -> Check | None:
    """Where this hub's state lives, when HUBZOID_DATA_DIR keeps it apart from
    the hub folder. Nothing for a hub that keeps its state in its own folder."""
    import os

    from . import datadir

    data = datadir.configured()
    if data is None or data == hub.resolve():
        return None
    fix = {"recovery": f"Set {datadir.ENV} to a folder on a durable volume (for example /data) that this "
                       "process can write."}
    if not data.is_dir() or not os.access(data, os.W_OK):
        return Check("data.dir", "fail", f"{datadir.ENV}={data} is not a folder this process can write", fix)
    if (hub / datadir.STATE / "hub.db").is_file():
        return Check("data.dir", "warn",
                     f"State lives in {data}, but {hub / datadir.STATE} still holds an older copy. Move it into "
                     f"{data} or remove it, so only one copy is used.",
                     {"recovery": f"Stop the hub, move {hub / datadir.STATE} to {data / datadir.STATE}, start it."})
    return Check("data.dir", "info",
                 f"State lives in {data} ({datadir.ENV}). This hub's own files are read from {hub} "
                 "and are read-only in Settings: change them in Git and redeploy.")


def _sqlite(hub: Path) -> Check | None:
    import sqlite3

    from . import db
    from .workflows.runtime import sqlite_problem

    try:
        url = db.dbos_url(hub)
    except Exception:  # noqa: BLE001 — reported by the db checks
        return None
    problem = sqlite_problem(url)
    if problem:
        return Check("deps.sqlite", "fail", problem[0].upper() + problem[1:], {"sqlite": sqlite3.sqlite_version})
    if url.startswith("sqlite"):
        return Check("deps.sqlite", "ok", f"SQLite {sqlite3.sqlite_version}", {"sqlite": sqlite3.sqlite_version})
    return None


_NETWORK_FS = ("nfs", "nfs4", "efs", "cifs", "smbfs", "smb3", "9p", "fuse.sshfs")


def network_filesystem(path: Path, mounts: str | None = None) -> str | None:
    """The network filesystem type ``path`` sits on (Linux mount table), or None."""
    if mounts is None:
        try:
            mounts = Path("/proc/mounts").read_text()
        except OSError:
            return None
    target = str(Path(path).resolve())
    best, kind = "", None
    for line in mounts.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        point = parts[1].replace("\\040", " ")
        if (target == point or target.startswith(point.rstrip("/") + "/")) and len(point) > len(best):
            best, kind = point, parts[2]
    return kind if kind in _NETWORK_FS else None


def _sqlite_on_network(hub: Path) -> Check | None:
    """SQLite's locking is unsafe on NFS (EFS): its database files must sit on
    local disk, or the deployment must use Postgres (docs/DEPLOYING.md)."""
    from . import db

    for label, getter in (("operational", db.operational_url), ("workflow", db.dbos_url)):
        try:
            url = getter(hub)
        except Exception:  # noqa: BLE001 — reported by the db checks
            continue
        if not url.startswith("sqlite:///"):
            continue
        path = Path(url[len("sqlite:///"):]).parent
        kind = network_filesystem(path)
        if kind:
            return Check("db.network_fs", "fail",
                         f"The {label} database is SQLite on a network filesystem ({kind}, {path}). SQLite's "
                         "locks are not safe there: data can be lost.",
                         {"recovery": "Use Postgres (DATABASE_URL) for a hosted deployment, or keep the SQLite "
                                      "files on local disk."})
    return None


def _schema(hub: Path) -> list[Check]:
    from sqlalchemy import create_engine

    from . import db, migrations

    out = []
    for check_id, store, url_fn in (("db.operational", "operational", db.operational_url),
                                    ("db.hub", "hub", db.resolve_url)):
        try:
            url = url_fn(hub)
        except Exception as exc:  # noqa: BLE001 — e.g. a manifest disagreeing with the env
            out.append(Check(check_id, "fail", f"Database is misconfigured: {exc}"))
            continue
        if _sqlite_missing(url):
            out.append(Check(check_id, "info", "Not created yet; created at first start"))
            continue
        engine = create_engine(db.sqlalchemy_url(url))
        try:
            cur, head = migrations.current(engine, store), migrations.head(store)
            state = migrations.state(engine, store)
        except Exception as exc:  # noqa: BLE001
            out.append(Check(check_id, "fail", f"Database unreachable: {type(exc).__name__}: {exc}"))
            continue
        finally:
            engine.dispose()
        if state == "current":
            out.append(Check(check_id, "ok", f"Schema at {head}"))
        elif cur is None:
            out.append(Check(check_id, "info", f"Unversioned; upgraded to {head} at next start"))
        elif state == "newer":
            out.append(Check(check_id, "ok", f"Schema at {cur}, newer than this Hubzoid ({head}). The newer "
                                             "Hubzoid says this one keeps working on it: finish the upgrade"))
        elif state == "incompatible":
            out.append(Check(check_id, "fail", f"Schema at unknown revision {cur}: written by a newer "
                                               "Hubzoid that this one can't run with. Upgrade Hubzoid or "
                                               "restore a backup."))
        else:
            out.append(Check(check_id, "warn", f"Schema at {cur}; upgraded to {head} at next start"))
    return out


def _auth(hub: Path | None = None) -> list[Check]:
    out = []
    keys = [k.strip() for k in os.environ.get("BRIDGE_API_KEYS", "").split(",") if k.strip()]
    if not keys:
        out.append(Check("auth.bridge_keys", "ok", "A random bridge key is made by hubzoid run")
                   if _run_key_exists(hub) else
                   Check("auth.bridge_keys", "info",
                         "hubzoid run makes a random bridge key on first start"))
    elif "dev" in keys:
        out.append(Check("auth.bridge_keys", "fail", "BRIDGE_API_KEYS includes the public key 'dev'"))
    elif any(len(k) < 16 for k in keys):
        out.append(Check("auth.bridge_keys", "warn", "A bridge key is shorter than 16 characters"))
    else:
        out.append(Check("auth.bridge_keys", "ok", f"{len(keys)} bridge key(s) set"))

    out.append(_web_app_signin(hub))
    return out


def _run_key_exists(hub: Path | None) -> bool:
    """Whether `hubzoid run` already made its bridge key: in the deployment's
    state folder when the hub belongs to a hubzoid.yaml, else the hub's own.
    Only reads: the key is made by `hubzoid run`, never by doctor."""
    from . import datadir, deployfile

    if hub is None:
        return False
    found = deployfile.owning(hub)
    try:
        if found is not None:
            from .cli import _deployment_state_dir

            state = _deployment_state_dir(deployfile.load(found))
        else:
            state = datadir.state(hub)
        return bool((state / "bridge.key").read_text().strip())
    except (OSError, deployfile.DeployFileError):
        return False


def _web_app_signin(hub: Path | None) -> Check:
    """Sign-in for the Hubzoid web app (HUBZOID_AUTH).
    Exposure without sign-in is the `exposure.local_mode` check."""
    from . import appmode, upgrade

    if not appmode.auth_enabled(hub):
        return Check("auth.chat_signin", "info",
                     "Sign-in is off: local mode, whoever opens the web app is the hub's owner "
                     "(admin@localhost). Fine on this machine.", {"mode": "local"})
    try:
        accounts = upgrade.hubzoid_accounts(hub) if hub is not None else 0
    except upgrade.AccountsUnreadable as exc:
        return Check("auth.chat_signin", "warn",
                     f"Sign-in is on, but the Hubzoid accounts could not be read ({exc}). "
                     "See the db.operational check.", {"mode": "accounts", "accounts": None})
    bootstrap = any((os.environ.get(k) or "").strip()
                    for k in ("HUBZOID_ADMIN_EMAIL",))
    detail = {"mode": "accounts", "accounts": accounts, "first_admin_configured": bootstrap}
    if not accounts and not bootstrap:
        return Check("auth.chat_signin", "warn",
                     "Sign-in is on but there is no Hubzoid account yet and no first administrator "
                     "configured: set HUBZOID_ADMIN_EMAIL and HUBZOID_ADMIN_PASSWORD for the first "
                     "start (see `hubzoid admin --help`)", detail)
    return Check("auth.chat_signin", "ok", "Sign-in is on: people sign in with Hubzoid accounts", detail)


def _exposed() -> bool:
    return os.environ.get("HUBZOID_HOST", "127.0.0.1").strip() in ("0.0.0.0", "::", "")


def _usage_telemetry(hub: Path) -> Check:
    """Hubzoid's own anonymous usage counts (docs/telemetry.md). Information only."""
    try:
        from . import telemetry
        from .telemetry import state

        current = telemetry.status(hub, store=state.hosted())
    except Exception as exc:  # noqa: BLE001
        return Check("telemetry.usage", "info", f"Usage telemetry state unknown ({type(exc).__name__})")
    if current.mode == "on":
        return Check("telemetry.usage", "info",
                     "Anonymous usage data is on. See what is sent: hubzoid telemetry show. "
                     "Turn off: hubzoid telemetry off", {"mode": "on"})
    if current.mode == "log":
        return Check("telemetry.usage", "info", "Usage data is in log mode: printed, never sent.",
                     {"mode": "log"})
    return Check("telemetry.usage", "info", f"Anonymous usage data is off ({current.reason}).",
                 {"mode": "off"})


def _exposure() -> Check:
    host = os.environ.get("HUBZOID_HOST", "127.0.0.1").strip() or "0.0.0.0"
    if _exposed():
        return Check("exposure.bind", "warn",
                     f"The public port listens on {host} (all interfaces). Put TLS in front of it.",
                     {"host": host, "bridge": "127.0.0.1"})
    return Check("exposure.bind", "ok", f"The public port listens on {host}; bridges stay on 127.0.0.1",
                 {"host": host, "bridge": "127.0.0.1"})


def _app_checks(hub: Path) -> list[Check]:
    """The web experience, Open WebUI settings still present, and what an
    upgrade from Open WebUI still has to do. Read-only like every check."""
    from . import appmode

    summary = appmode.mode_summary(hub)
    out = [Check("ui.mode", "info", "Chat UI: Hubzoid web app", summary)]
    out += [Check("ui.retired_setting", "fail" if r.fatal else "warn",
                  f"{r.name} is an Open WebUI setting Hubzoid 2.0 no longer uses. {r.advice}",
                  {"setting": r.name, "blocks_start": r.fatal})
            for r in appmode.retired_settings(hub)]
    found = _openwebui_data(hub, auth_on=summary["auth"])
    if found:
        out.append(found)
    out.append(_local_mode_guard(auth_on=summary["auth"], hub=hub))
    out.append(_deployment_key(hub))
    return [c for c in out if c is not None]


def _openwebui_data(hub: Path, *, auth_on: bool) -> Check | None:
    """An Open WebUI install (1.0.x) whose people are not in Hubzoid yet."""
    from . import upgrade

    found = upgrade.openwebui_accounts(hub)
    if found is None:
        return None
    where, people = found
    detail = {"where": where, "openwebui_accounts": people}
    try:
        if upgrade.hubzoid_accounts(hub):
            return None
    except upgrade.AccountsUnreadable as exc:
        # Unknown, not zero: say so rather than send a moved install back to
        # the migration. `hubzoid run` stops in this case with sign-in on.
        detail["hubzoid_accounts"] = None
        unread = f"Open WebUI has {people} account(s) ({where}) and the Hubzoid accounts could not be read ({exc})"
        if auth_on:
            return Check("ui.openwebui_data", "fail",
                         f"{unread}: hubzoid run stops until the operational database can be read", detail)
        return Check("ui.openwebui_data", "warn",
                     f"{unread}: whether its chats were imported is unknown", detail)
    if auth_on:
        return Check("ui.openwebui_data", "fail",
                     f"Open WebUI has {people} account(s) ({where}) and Hubzoid has none: hubzoid run "
                     "stops until you run `hubzoid migrate openwebui`, or stay on Hubzoid 1.x", detail)
    return Check("ui.openwebui_data", "info",
                 f"Chats from Open WebUI ({where}) can be imported with `hubzoid migrate openwebui`", detail)


def _local_mode_guard(*, auth_on: bool, hub: Path | None = None) -> Check | None:
    """`hubzoid run` keeps local mode (sign-in off) on loopback."""
    from . import appmode, settings as settingslib

    recorded = appmode._manifest(hub, None).get("public_url")

    if auth_on:
        return None
    host = os.environ.get("HUBZOID_HOST", "127.0.0.1").strip()
    detail = {"host": host}
    if appmode.is_loopback_host(host):
        remote = appmode.non_local_origins(extra=recorded)
        if remote and appmode.unauthenticated_network_allowed():
            return Check("exposure.local_mode", "warn",
                         f"Sign-in is off and HUBZOID_ALLOW_UNAUTHENTICATED_NETWORK=true: visitors through "
                         f"{', '.join(remote)} act as the hub's owner. Turn sign-in on (HUBZOID_AUTH=true) "
                         "unless only people you trust can reach that address", {**detail, "public": remote})
        if remote:
            return Check("exposure.local_mode", "warn",
                         f"Sign-in is off: only this computer is the owner. Visitors through {', '.join(remote)} "
                         "get no access (signed webhooks still arrive). Turn sign-in on (HUBZOID_AUTH=true) "
                         "to open the web app there", {**detail, "public": remote})
        return Check("exposure.local_mode", "ok", f"Local mode: the web app stays on {host}", detail)
    if settingslib.truthy(os.environ.get("HUBZOID_ALLOW_UNAUTHENTICATED_NETWORK")):
        return Check("exposure.local_mode", "warn",
                     f"Sign-in is off and the web app listens on {host}: anyone who can reach it acts "
                     "as the hub's owner (HUBZOID_ALLOW_UNAUTHENTICATED_NETWORK=true)", detail)
    return Check("exposure.local_mode", "fail",
                 f"Sign-in is off and HUBZOID_HOST={host}: hubzoid run refuses to start. Turn sign-in on "
                 "(HUBZOID_AUTH=true) or bind 127.0.0.1", detail)


def _deployment_key(hub: Path) -> Check:
    """The key that encrypts stored credentials and signs assertions. Reported
    by fingerprint only, and never created here."""
    from . import secretbox

    if (os.environ.get("HUBZOID_SECRET_KEY") or "").strip():
        try:
            count, fingerprint = len(secretbox.keys(hub)), secretbox.fingerprint(hub)
        except secretbox.SecretKeyError as exc:
            return Check("deployment.key", "fail", str(exc), {"source": "HUBZOID_SECRET_KEY"})
        return Check("deployment.key", "ok", f"Deployment key from HUBZOID_SECRET_KEY, fingerprint {fingerprint}",
                     {"source": "HUBZOID_SECRET_KEY", "fingerprint": fingerprint, "keys": count})
    path = secretbox.key_path(hub)
    if not path.exists():
        return Check("deployment.key", "info",
                     f"No deployment key yet; one is created in {path} when first needed. "
                     "Back it up apart from the data.",
                     {"source": "file", "path": str(path)})
    try:
        count, fingerprint = len(secretbox.keys(hub)), secretbox.fingerprint(hub)
    except (secretbox.SecretKeyError, OSError) as exc:
        return Check("deployment.key", "fail", f"The deployment key in {path} cannot be read: {exc}",
                     {"source": "file", "path": str(path)})
    detail = {"source": "file", "path": str(path), "fingerprint": fingerprint, "keys": count}
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        return Check("deployment.key", "warn",
                     f"Deployment key {path} (fingerprint {fingerprint}) is readable by others: chmod 600 it",
                     {**detail, "mode": oct(mode)})
    return Check("deployment.key", "ok", f"Deployment key in {path}, fingerprint {fingerprint}", detail)


def _model(hub: Path, model: str | None = None) -> Check:
    """``model.credentials``: whether the hub's model (or ``model``) has a
    sign-in or key."""
    from . import runtime as runtime_lib, settings as settingslib

    model = model or runtime_lib._resolve_model_id(hub, settingslib.load(hub))
    from . import bedrock

    if bedrock.is_bedrock(model):
        return _bedrock_model(hub, model)
    if runtime_lib.classify(model).engine == "codex":
        return _codex_model(model)   # the Codex login, as runtime.codex_login, not a key
    if model == "claude-local" or model.startswith("claude-local/"):
        from . import factory_claude, logins

        login = factory_claude.claude_login()   # first: a plan login means an inherited key is ignored
        if login and login.signed_in:
            note = factory_claude.ignored_key_note(login)
            return Check("model.credentials", "ok",
                         f"{model}: signed in ({logins.describe(login)})" + (f". {note}" if note else ""))
        if any(os.environ.get(k) for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")):
            return Check("model.credentials", "ok", f"{model}: Anthropic credentials set")
        import shutil

        how = ("Sign in with `claude auth login` in your own terminal" if shutil.which("claude")
               else "Install Claude Code and sign in with `claude auth login`")
        return Check("model.credentials", "fail",
                     f"{model}: no ANTHROPIC_API_KEY, CLAUDE_CODE_OAUTH_TOKEN or `claude` login "
                     "(run `claude auth login`)", None,
                     f"{how}, then run doctor again. Or use a model API key instead: set MODEL and the "
                     f"provider's key in {_shown(hub / '.env')} yourself, never in a chat (docs/providers.md).")
    import contextlib
    import sys

    env_file = _shown(hub / ".env")
    provider = None
    try:
        import litellm

        # LiteLLM prints a banner on stdout for a provider it does not know,
        # which would break `doctor --json`.
        with contextlib.redirect_stdout(sys.stderr):
            try:
                if runtime_lib.classify(model).engine == "litellm":  # codex-local has its own check
                    provider = litellm.get_llm_provider(model)[1]
            except Exception:  # noqa: BLE001 - LiteLLM cannot route this model at all
                return Check("model.credentials", "fail",
                             f"{model}: LiteLLM does not know this model's provider, so chat cannot reach it",
                             None, f"Set MODEL in {env_file} to a provider-prefixed id such as "
                                   "openrouter/anthropic/claude-haiku-4.5 or openai/gpt-4o-mini "
                                   "(docs/providers.md), then run doctor again.")
            status = litellm.validate_environment(model=model)
    except Exception as exc:  # noqa: BLE001
        return Check("model.credentials", "warn", f"{model}: could not check credentials ({exc})")
    if status.get("keys_in_environment"):
        return Check("model.credentials", "ok", f"{model}: credentials set")
    missing = list(status.get("missing_keys") or [])
    if provider in ("ollama", "ollama_chat") and missing == ["OLLAMA_API_BASE"]:
        # Ollama needs no key, and LiteLLM falls back to its default address.
        return Check("model.credentials", "ok",
                     f"{model}: Ollama at http://localhost:11434 (set OLLAMA_API_BASE for another address)")
    if {"GEMINI_API_KEY", "GOOGLE_API_KEY"} <= set(missing):
        need = "GEMINI_API_KEY (or GOOGLE_API_KEY)"
        missing = [k for k in missing if k not in ("GEMINI_API_KEY", "GOOGLE_API_KEY")] + ["GEMINI_API_KEY"]
    else:
        need = ", ".join(missing) or "the provider's credentials"
    return Check("model.credentials", "fail", f"{model}: missing {need}", missing,
                 f"Add {need} to {env_file} yourself (never paste a key into a chat), "
                 "or change MODEL there. Then run doctor again. docs/providers.md lists each provider.")


ANSWER_SECONDS = 45   # as `hubzoid run`'s start-up check


def _model_answers(hub: Path) -> Check:
    """``model.answers``: the hub's model answers the one-word test question
    `hubzoid run` asks as it starts. A real call (a few tokens): a key or
    login that is there but refused fails here, in the CLI's own words. It
    holds no budget and writes no usage row, so doctor still never opens the
    hub's database."""
    import contextlib
    import sys

    from . import runtime as runtime_lib, settings as settingslib

    model = runtime_lib._resolve_model_id(hub, settingslib.load(hub))
    if runtime_lib.remote_enabled(hub):
        return Check("model.answers", "info",
                     f"{model}: not asked here, since this hub's turns run on the AgentCore runner, "
                     "which checks its own sign-in")
    if model.lower().startswith("claude-local"):
        from .claude_credentials import TOKEN_KEYS

        if any(os.environ.get(k, "").strip() for k in TOKEN_KEYS[1:]):
            # The backup sign-ins keep their turn in the hub's database.
            return Check("model.answers", "info",
                         f"{model}: not asked here, since backup Claude sign-ins are set "
                         "and a test call could change which one is in use")
    # LiteLLM can print a provider's error on stdout, which would break --json.
    with contextlib.redirect_stdout(sys.stderr):
        ok, reason = runtime_lib.reply_check(hub, timeout=ANSWER_SECONDS, record=False)
    if ok:
        return Check("model.answers", "ok", f"{model} answered a test question")
    low = model.lower()
    if low.startswith("claude-local"):
        from . import factory_claude

        login = factory_claude.claude_login()
        if login and login.signed_in and login.method == "subscription":
            fix = "Sign in again with `claude auth login` in your own terminal, then run doctor again."
        else:
            keys = " or ".join(factory_claude.api_key_vars()) or "ANTHROPIC_API_KEY"
            fix = (f"Check {keys} (set it in {_shown(hub / '.env')} yourself, never in a chat), "
                   "or sign in with `claude auth login`. Then run doctor again.")
    elif low.startswith("codex-local"):
        from .factory_codex import LOGIN_FIX

        fix = f"Sign in again with `{LOGIN_FIX}` as the service user, then run doctor again."
    else:
        fix = (f"Check the provider's key and MODEL in {_shown(hub / '.env')} (set them yourself, never in a "
               "chat), then run doctor again. docs/providers.md lists each provider.")
    return Check("model.answers", "fail", f"{model} did not answer a test question: {reason}", None, fix)


_UNSURE = ("codex_unchecked", "login_unknown")


def _codex_status(login) -> str:
    """A Codex Hubzoid could not check yet, or whose login status gave no
    clear answer, is a warning (asked again next time), as in the admin
    report; every other Codex problem fails."""
    return "warn" if login and login.problem in _UNSURE else "fail"


def _codex_login():
    """One Codex login for every row of a doctor run, so they agree."""
    from .factory_codex import codex_login

    seen = _codex_seen.get()
    if seen is None:                # outside run(): ask each time
        return codex_login()
    if "login" not in seen:
        seen["login"] = codex_login()
    return seen["login"]


_codex_seen: ContextVar[dict | None] = ContextVar("hubzoid_doctor_codex_login", default=None)


def _codex_problem(login) -> str:
    """Why a Codex login can't be used, with its fix, in one line."""
    from . import logins
    from .factory_codex import LOGIN_FIX, MIN_CODEX_VERSION, install_fix

    if login and login.problem in _UNSURE:
        return f"{logins.problem(login) or 'Hubzoid could not check this Codex yet.'} Run doctor again then"
    if login and login.problem:
        text = (logins.problem(login) or "This Codex login cannot be used.").rstrip(".")
        return text if not login.fix or login.fix in text else f"{text}. Run `{login.fix}`"
    if login and not login.signed_in:
        return (f"Codex {login.version} is installed but not signed in. Run `{LOGIN_FIX}` as the service user")
    return (f"Install Codex CLI {MIN_CODEX_VERSION} or newer (`{install_fix()}`, or set HUBZOID_CODEX_BIN) "
            "and complete file-backed codex login as the service user")


def _codex_model(model: str) -> Check:
    """``model.credentials`` for a ``codex-local`` model: the same login checks
    as ``runtime.codex_login``, not a LiteLLM key."""
    from . import logins

    login = _codex_login()
    if login and login.signed_in and not login.problem:
        return Check("model.credentials", "ok", f"{model}: signed in ({logins.describe(login)})")
    return Check("model.credentials", _codex_status(login), f"{model}: {_codex_problem(login)}")


def _guardrail_model(hub: Path) -> Check | None:
    """``guardrails.model``: whether the model that runs the prompt injection
    and moderation checks has a key. None when no model check is on, or the
    checks use the hub's own sign-in, which ``model.credentials`` covers (a
    Bedrock tier through `bedrock_used_tiers`). A bad setting is the
    ``runtime.build`` row."""
    import dataclasses

    from . import guardrails, runtime as runtime_lib

    try:
        cfg = guardrails.load(hub)
    except Exception:  # noqa: BLE001 - runtime.build reports it; a missing Jev key is this row
        cfg = None
        jev_row = _guardrail_jev(hub, None)
        if jev_row:
            return jev_row
    if cfg is None or not cfg.model_checks:
        return None
    jev_row = _guardrail_jev(hub, cfg)
    if jev_row:
        return jev_row
    from . import bedrock

    model = guardrails.checker_model_id(hub, cfg)
    mine, hubs = runtime_lib.classify(model), runtime_lib.effective_model(hub)
    covered = (model == hubs.model
               # the same Claude sign-in
               or (mine.engine == hubs.engine == "claude" and mine.provider == hubs.provider == "subscription")
               # a Bedrock tier, checked with the hub's tiers (`bedrock_used_tiers`)
               or (mine.provider == hubs.provider == "bedrock" and mine.engine == hubs.engine == "claude"
                   and bedrock.inner(model).lower() in bedrock.TIERS)
               # the same Codex login, which runtime.codex_login checks
               or mine.engine == hubs.engine == "codex")
    if covered:
        return None
    check = _codex_model(model) if mine.engine == "codex" else _model(hub, model)
    return dataclasses.replace(check, id="guardrails.model", summary=f"Guardrail checks run on {check.summary}")


def _guardrail_jev(hub: Path, cfg) -> Check | None:
    """The ``guardrails.model`` row for ``model: jev``: its own key, and no
    other, or None when the checks do not run on Jev. With no ``cfg`` (the
    setting was refused) it reads the main agent's value itself."""
    from . import guardrails, jev

    if cfg is None:
        from .loaders.agents import load_main

        try:
            cfg = guardrails.parse(load_main(hub).spec.guardrails)
        except Exception:  # noqa: BLE001 - runtime.build reports it
            return None
        if cfg is None or not cfg.model_checks:
            return None
    model = guardrails.jev_model(cfg.model)
    if not model:
        return None
    try:
        found = guardrails.jev_key_set(hub)
    except Exception as exc:  # noqa: BLE001 - a secret that cannot be read
        return Check("guardrails.model", "warn", f"Guardrail checks run on Jev ({model}): could not read "
                     f"{jev.KEY_ENV} ({type(exc).__name__})")
    if found:
        return Check("guardrails.model", "ok", f"Guardrail checks run on Jev ({model}): {jev.KEY_ENV} set")
    return Check("guardrails.model", "fail", f"Guardrail checks run on Jev ({model}): {jev.KEY_ENV} is missing",
                 None, f"Set {jev.KEY_ENV}, a dedicated OpenRouter key, in {_shown(hub / '.env')} yourself, "
                 "never in a chat. OPENROUTER_API_KEY is never used for Jev.")


def bedrock_used_tiers(hub: Path) -> set[str]:
    """The Claude tiers a Bedrock hub's tasks, sub-agents, stations and chat
    models ask for. Doctor checks only these strictly."""
    from . import bedrock, runtime as runtime_lib

    names: list[str] = []
    try:
        from .loaders import agents as agents_loader

        for a in agents_loader.load_subagents(hub):
            engine = (getattr(a.spec, "engine", None) or "").strip()
            if engine and engine != "bedrock":
                continue            # a station that names another engine does not use Bedrock
            if a.spec.model:
                names.append(f"bedrock/{a.spec.model}" if engine == "bedrock" else a.spec.model)
    except Exception:  # noqa: BLE001 - the agents check reports a broken file
        pass
    try:
        from . import scheduling

        names += [t.model for t in scheduling.load_tasks(hub)[0] if getattr(t, "model", None)]
    except Exception:  # noqa: BLE001
        pass
    try:
        from .chat.config import service_for

        names += [e["model"] for e in service_for(hub).active().document["models"]["catalog"].values()]
    except Exception:  # noqa: BLE001
        pass
    try:
        from . import guardrails

        cfg = guardrails.load(hub)
        checker = guardrails.checker_model(hub, cfg) if cfg is not None and cfg.model_checks else None
        if checker:
            names.append(checker)            # Haiku by default on a Bedrock hub
    except Exception:  # noqa: BLE001 - runtime.build reports a bad setting
        pass
    used = set()
    for name in names:
        followed = runtime_lib.follow_hub(hub, name)
        if bedrock.is_bedrock(followed) and bedrock.inner(followed).lower() in bedrock.TIERS:
            used.add(bedrock.inner(followed).lower())
    return used


def _bedrock_model(hub: Path, model: str) -> Check:
    """Region, AWS identity and the model's lookup (`bedrock.check`). Inference
    access is proven by the active reply check, not here."""
    from . import bedrock, factory_claude

    results = bedrock.check(model, used_tiers=bedrock_used_tiers(hub))
    note = factory_claude.ignored_key_note(None, bedrock=True)
    if note:
        results.append(("ok", note))
    try:
        from .chat.config import service_for

        web = service_for(hub).active().document["retrieval"]["web"]
        if web.get("enabled") and web.get("search") == "native" and bedrock.is_claude(model, resolve=False):
            results.append(("warn", "retrieval.web.search is native, but Bedrock has no web search tool, "
                                    "so chat offers none."))
    except Exception:  # noqa: BLE001
        pass
    rank = {"ok": 0, "warn": 1, "fail": 2}
    worst = max((r[0] for r in results), key=lambda x: rank.get(x, 0), default="ok")
    lines = [text for _status, text in results]
    head = next((t for st, t in results if st == worst), lines[0] if lines else model)
    return Check("model.credentials", worst, f"{model}: {head}", lines)


def _backup_age(last: dict | None, failed: dict | None) -> Check:
    """The last verified backup, or why the last one failed."""
    from . import backup_schedule

    try:
        every = backup_schedule.interval()
        schedule = "Scheduled backups are off (HUBZOID_BACKUPS=off)." if every is None else \
            f"Scheduled backups run {'weekly' if every > 86400 else 'daily'}."
    except backup_schedule.ScheduleError as exc:
        return Check("backup.age", "fail", str(exc), {"recovery": "Set HUBZOID_BACKUPS to weekly, daily or off."})
    if failed and float(failed.get("at") or 0) > float((last or {}).get("at") or 0):
        days = (time.time() - float(failed["at"])) / 86400
        return Check("backup.age", "warn", f"The last backup failed {days:.1f} days ago: {failed.get('error', '')}"[:400],
                     {**failed, "recovery": "Fix the cause, then run `hubzoid backup`."})
    if not last:
        return Check("backup.age", "warn", f"No backup recorded. {schedule} Run `hubzoid backup` now.")
    days = (time.time() - float(last.get("at", 0))) / 86400
    verified = "" if last.get("verified") else " (not verified: made by an earlier release)"
    return Check("backup.age", "warn" if days > _BACKUP_WARN_DAYS else "ok",
                 f"Last backup {days:.1f} days ago{verified}. {schedule}", last)


def _meta(engine, key: str, default=None):
    import json

    from sqlalchemy import text

    with engine.connect() as c:
        row = c.execute(text("SELECT v FROM hz_meta WHERE k=:k"), {"k": key}).fetchone()
    return json.loads(row[0]) if row and row[0] else default


def _meta_text(engine, key: str) -> str | None:
    from sqlalchemy import text

    with engine.connect() as c:
        row = c.execute(text("SELECT v FROM hz_meta WHERE k=:k"), {"k": key}).fetchone()
    return row[0] if row else None


def _store_checks(hub: Path) -> list[Check]:
    """Checks that read the operational store. Skipped when it does not exist yet."""
    from sqlalchemy import create_engine, inspect

    from . import db

    try:
        url = db.operational_url(hub)
    except Exception:  # noqa: BLE001 — reported by db.operational
        return []
    if _sqlite_missing(url):
        return []
    engine = create_engine(db.sqlalchemy_url(url))
    out: list[Check | None] = []
    try:
        if not inspect(engine).has_table("hz_meta"):
            return []
        out.append(_backup_age(_meta(engine, "backup:last"), _meta(engine, "backup:failed")))
        out.append(_scheduler(hub, engine))
        if inspect(engine).has_table("hz_grants"):
            out.append(_who_may_use(hub, engine))
        if inspect(engine).has_table("hz_learnings"):
            out.append(_learning_store(hub))
    finally:
        engine.dispose()
    return [c for c in out if c is not None]


def _learning_store(hub: Path) -> Check | None:
    """Where learnings and memory live, the switches, and where learnings publish."""
    try:
        from .learnings import publisher, settings as switches
        from .learnings.routes import _database

        on = [k for k, v in switches.get_all(hub).items() if v]
        pub = publisher.status(hub)
    except Exception:  # noqa: BLE001
        return None
    level = "warn" if pub["on"] and pub["mode"] == "none" else "info"
    note = ""
    if pub["on"] and pub["mode"] != "none":
        import shutil

        last = pub.get("last") or {}
        merge = pub.get("waiting_for_merge")
        if shutil.which("git") is None:
            level, note = "warn", (" Git is not installed here, so nothing can be published: install git "
                                   "(the Hubzoid image has it from 2.2.0).")
        elif last.get("state") in ("blocked", "failed"):
            level, note = "warn", f" The last attempt did not go through: {last.get('problem') or last['state']}"
        elif merge:
            note = (f" Waiting for branch {merge['branch']} to be merged into {merge['into']}"
                    + (f": {merge['pull_request']}" if merge.get("pull_request") else "") + ".")
    return Check("learning.store", level,
                 f"Learnings and memory are kept in {_database(hub)}. On: {', '.join(on) or 'nothing'}. "
                 f"Learnings publish {pub['where']}.{note}", {"switches_on": on, "publish_mode": pub["mode"]})


def _who_may_use(hub: Path, engine) -> Check:
    """Access is decided only by grants in Settings. An agent nobody may use
    (or only its owner) is usually an access setup still to do."""
    from sqlalchemy import text

    from .access.identity import normalize

    key = normalize(hub.name)
    with engine.connect() as conn:
        holders = sorted({s for (s,) in conn.execute(text(
            "SELECT subject FROM hz_grants WHERE (hub=:h OR hub='*') "
            "AND (permission='use_hub' OR permission='*')"), {"h": key})})
    owner = _meta_text(engine, "initial_owner:" + key)
    if not holders:
        from . import appmode

        if not appmode.auth_enabled(hub):
            return Check("access.who", "info", f"You are the owner of {key}. "
                         "Access is set up the first time you run `hubzoid run`.")
        return Check("access.who", "warn", f"Nobody may use {key}. Grant \"Use this agent\" "
                     "in Settings, on the agent's Access tab, or sign in once as the configured owner.")
    if "*" in holders:
        return Check("access.who", "ok", f"Everyone signed in may use {key}")
    if holders == [owner]:
        return Check("access.who", "info", f"Only the owner ({owner}) may use {key} so far. "
                     "Add people in Settings, on the agent's Access tab.")
    return Check("access.who", "ok", f"{len(holders)} people may use {key}")


def _scheduler(hub: Path, engine) -> Check | None:
    from . import scheduling as sch
    from .access.identity import normalize
    from .workflows.observe import _stale, definitions

    tasks, _ = sch.load_tasks(hub)
    defs = definitions(hub)
    if not tasks and not defs:
        return None
    detail = {"paused": sorted(_meta(engine, "workflow_paused:" + normalize(hub.name), []))}
    hold = _meta(engine, "maintenance:hold")
    if hold and float(hold.get("until", 0)) > time.time():
        return Check("scheduler.health", "warn", "New scheduled runs are held by a backup in progress", hold)
    health = _meta(engine, "workflow_health:" + normalize(hub.name), {})
    if defs and health:
        detail["heartbeat"] = health.get("heartbeat")
        if health.get("error"):
            return Check("scheduler.health", "fail", f"Workflow dispatch failed: {health['error']}", detail)
        if health.get("enabled") and _stale(health.get("heartbeat")):
            return Check("scheduler.health", "warn",
                         "No dispatcher heartbeat recently: the hub is not running or has stopped", detail)
    if detail["paused"]:
        return Check("scheduler.health", "info", f"{len(detail['paused'])} paused", detail)
    return Check("scheduler.health", "ok", "Scheduled work is not held or paused", detail)


def _mcp_access_group() -> Check | None:
    """MCP_ACCESS_GROUP gated /mcp by an Open WebUI group. It is no longer read."""
    if not (os.environ.get("MCP_ACCESS_GROUP") or "").strip():
        return None
    return Check("mcp.access_group", "warn",
                 "MCP_ACCESS_GROUP is no longer read: who may use an agent over MCP is its "
                 "\"Use this agent\" grant in Settings. Remove the setting.")


def _legacy_management_flag() -> Check | None:
    """`HUBZOID_MANAGEMENT_TOOLS=true` still gives every manager the access tools
    without the `access_tools` grant (1.0.x behaviour, this release only)."""
    from .settings import truthy

    if not truthy(os.environ.get("HUBZOID_MANAGEMENT_TOOLS")):
        return None
    return Check("tools.legacy_management_flag", "warn",
                 "HUBZOID_MANAGEMENT_TOOLS=true gives every manager the access tools without a "
                 "grant. It is deprecated: grant \"Manage access from chat\" (access_tools) in "
                 "Settings to the managers who use them, then remove the setting.")


def _reasoning_effort() -> Check | None:
    """REASONING_EFFORT, when set: a value that isn't a level is not applied
    (the model's own default runs), so it fails here rather than go unnoticed."""
    from . import reasoning

    raw = os.environ.get("REASONING_EFFORT")
    if not raw or not raw.strip():
        return None
    try:
        level = reasoning.parse(raw)
    except reasoning.InvalidEffort as exc:
        return Check("model.reasoning_effort", "fail",
                     f"{exc} It is not applied, so the model's own default runs.",
                     fix=f"Set REASONING_EFFORT to one of {', '.join(reasoning.EFFORTS)}, or remove it.")
    return Check("model.reasoning_effort", "ok", f"Reasoning effort: {level}")


def _eval_checks(hub: Path) -> list[Check]:
    """The evals the hub requires in quality/manifest.yaml: one row each, ok,
    fail or pending (never run, or the case or the hub changed since).
    Nothing for a hub without the manifest."""
    from .evals import quality

    try:
        rows = quality.evidence(hub)
    except quality.QualityError as exc:
        return [Check("evals.quality", "fail", str(exc))]
    except Exception as exc:  # noqa: BLE001 - one unreadable report never hides the rest of doctor
        # The hub requires evals; results that cannot be read do not show them passing.
        return [Check("evals.quality", "fail", f"Eval results could not be read ({type(exc).__name__})")]
    return [Check(f"eval.{r.case_id}", r.status, r.summary, {"fix": r.fix}, r.fix) for r in rows]


def _secret_checks(hub: Path, *, fetch_secrets: bool, deployment_values: dict[str, str],
                   base_env: dict[str, str]) -> list[Check]:
    """Stored secrets and the secrets the hub expects: names and status only.

    secrets.store      what the store holds and whether each is used
    secrets.missing    names the hub expects that nothing sets
    secrets.blank      names a file sets to an empty value
    secrets.overrides  hub files that set a different value than the deployment
    """
    from . import config_secrets as cs
    from .secretstore import layer as secret_layer
    from .secretstore import report as secret_report

    out: list[Check] = []
    rows = secret_report.rows(hub, env=base_env, fetch_secrets=fetch_secrets)
    stored = [r for r in rows if r["stored"]]
    if stored:
        unused = [r["name"] for r in stored if r["stored_status"] == secret_layer.OVERRIDDEN]
        broken = [r["name"] for r in stored
                  if r["stored_status"] in (secret_layer.UNREADABLE, secret_layer.REBIND)]
        detail = [{"name": r["name"], "scope": r["stored"]["scope"], "level": r["level"],
                   "status": r["stored_status"]} for r in stored]
        if broken:
            out.append(Check("secrets.store", "warn",
                             f"{len(broken)} stored secret(s) cannot be used: {', '.join(broken)}. Set them "
                             "again with hubzoid secrets set (the deployment key or their destination "
                             "changed).", detail))
        elif unused:
            out.append(Check("secrets.store", "warn",
                             f"Stored but unused, because an operator source sets them: {', '.join(unused)}. "
                             "Remove one of the two.", detail))
        else:
            out.append(Check("secrets.store", "ok",
                             f"{len(stored)} stored secret(s), in use from the next bridge start", detail))
    missing = [r for r in rows if r["status"] == "missing" and r["expected"]]
    if missing:
        out.append(Check("secrets.missing", "warn",
                         f"{len(missing)} expected secret(s) not set: {', '.join(r['name'] for r in missing)}",
                         [{"name": r["name"], "level": r["level"], "why": r["expected"],
                           "fix": f"hubzoid secrets set {hub} --name {r['name']}"
                                  + (" --restricted" if r["level"] == "restricted" else "")}
                          for r in missing]))
    blank = [r["name"] for r in rows if r["status"] == "blank"]
    if blank:
        out.append(Check("secrets.blank", "warn",
                         f"Set to an empty value: {', '.join(blank)}. Give each a value or remove the line.",
                         blank))
    files = {**cs._read_file(hub / ".env"), **cs._read_file(hub / "restricted" / ".env")}
    deployment = {**base_env, **deployment_values}
    differs = sorted(k for k, v in files.items()
                     if v.strip() and (deployment.get(k) or "").strip() and deployment[k] != v)
    if differs:
        out.append(Check("secrets.overrides", "warn",
                         f"The hub files set a different value than the deployment for: {', '.join(differs)}. "
                         "Keep shared values in one place.", differs))
    return out


def _hub_setup_checks(hub: Path) -> list[Check]:
    """The hub's own declarations, only when it has them (hubzoid.hubs):

    settings.files   settings.yaml, hub.settings.yaml and hub.manifest.yaml parse
    settings.values  every declared setting has a valid value or reference
    get_started      only when get-started.yaml is invalid
    probe.<id>       each check the hub declares in hub.manifest.yaml
    """
    from .hubs import get_started
    from .hubs import probes as probes_lib
    from .hubs import settings as hub_settings
    from .hubs.yamlfile import HubFileError

    def cards() -> list[Check]:
        try:
            get_started.load(hub)
        except HubFileError as exc:
            return [Check("get_started", "fail", str(exc), {"recovery": f"Fix {get_started.FILE} or remove it."})]
        return []

    present = [n for n in (hub_settings.DECLARATIONS, hub_settings.VALUES, probes_lib.MANIFEST)
               if (hub / n).is_file()]
    if not present:
        return cards()
    out: list[Check] = []
    try:
        resolved, problems = hub_settings.validate(hub)
        probes_lib.manifest(hub)
    except HubFileError as exc:
        return [Check("settings.files", "fail", str(exc))]
    out.append(Check("settings.files", "ok", f"Read {', '.join(present)}"))
    if resolved or problems:
        if problems:
            out.append(Check("settings.values", "fail",
                             f"{len(problems)} setting problem(s): " + "; ".join(p.message for p in problems[:5]),
                             [p.public() for p in problems]))
        else:
            filled = sum(1 for r in resolved if r.is_set)
            out.append(Check("settings.values", "ok", f"{len(resolved)} declared, {filled} set",
                             [{"name": r.decl.name, "source": r.source, "secret": r.decl.secret} for r in resolved]))
    out += cards()
    for result in probes_lib.run(hub):
        detail = {"recovery": result.recovery, "details": result.details} if (result.recovery or result.details) \
            else None
        out.append(Check(f"probe.{result.id}", result.status, result.summary, detail))
    return out


def run(hub: Path, *, fetch_secrets: bool = True, model_call: bool = False) -> list[Check]:
    """All checks. `fetch_secrets=False` never calls AWS: named secrets are
    listed, not read, and the hub loads from its files alone. `model_call`
    asks the hub's model one test question once its sign-in or key is there
    (`model.answers`): a key that is set but refused fails there."""
    hub = Path(hub).resolve()
    seen = _codex_seen.set({})              # one Codex login per run, read when first needed
    try:
        return _run(hub, fetch_secrets=fetch_secrets, model_call=model_call)
    finally:
        _codex_seen.reset(seen)


def _run(hub: Path, *, fetch_secrets: bool, model_call: bool) -> list[Check]:
    from . import config_secrets
    from . import settings as settingslib

    base_env = config_secrets._start_env()  # before the hub's layers load below
    config, deployment_values, unreadable = _config_checks(hub, fetch_secrets=fetch_secrets)
    # Past an unreadable secret, check the rest from the files alone.
    files_only = config_secrets.fetching_disabled() if (unreadable or not fetch_secrets) else nullcontext()
    with files_only:
        checks = _hub_checks(hub)  # loads the hub's .env through runtime.build
        checks[2:2] = config
        settingslib.load(hub)
        checks.append(_versions())
        data_check = _data_dir(hub)
        if data_check:
            checks.append(data_check)
        sqlite_check = _sqlite(hub)
        if sqlite_check:
            checks.append(sqlite_check)
        network = _sqlite_on_network(hub)
        if network:
            checks.append(network)
        checks += _schema(hub)
        checks += _eval_checks(hub)
        checks += _auth(hub)
        checks += _app_checks(hub)
        google = _google_merge(deployment_values)
        if google:
            checks.append(google)
        checks.append(_exposure())
        checks.append(_usage_telemetry(hub))
        email = _email(hub)
        if email is not None:
            checks.append(email)
        for optional in (_legacy_management_flag(), _mcp_access_group(), _reasoning_effort()):
            if optional:
                checks.append(optional)
        try:
            checks.append(_model(hub))
        except Exception as exc:  # noqa: BLE001
            checks.append(Check("model.credentials", "warn", f"Could not check the model: {exc}"))
        if model_call:
            blocked = {"runtime.build", "runtime.codex_login", "model.credentials"}
            if not any(c.id in blocked and c.status in ("fail", "warn") for c in checks):
                try:
                    checks.append(_model_answers(hub))
                except Exception as exc:  # noqa: BLE001 - one broken check never hides the rest
                    checks.append(Check("model.answers", "warn",
                                        f"Could not ask the model a test question ({type(exc).__name__})"))
        try:
            guard = _guardrail_model(hub)
            if guard:
                checks.append(guard)
        except Exception as exc:  # noqa: BLE001
            checks.append(Check("guardrails.model", "warn", f"Could not check the guardrail model: {exc}"))
        try:
            checks += _store_checks(hub)
        except Exception as exc:  # noqa: BLE001
            checks.append(Check("db.read", "fail", f"Operational store unreadable: {type(exc).__name__}: {exc}"))
        try:
            checks += _hub_setup_checks(hub)
        except Exception as exc:  # noqa: BLE001 - one broken check never hides the rest
            checks.append(Check("settings.files", "fail", f"Hub settings could not be checked ({type(exc).__name__})"))
        try:
            checks += _secret_checks(hub, fetch_secrets=fetch_secrets and not unreadable,
                                     deployment_values=deployment_values, base_env=base_env)
        except Exception as exc:  # noqa: BLE001 - reported by class only, never a value
            checks.append(Check("secrets.store", "warn",
                                f"Stored secrets could not be checked ({type(exc).__name__})"))
    return checks


def failed(checks: list[Check]) -> list[str]:
    """The ids of the checks that stop the hub being ready (fail or pending)."""
    return list(dict.fromkeys(c.id for c in checks if c.status in ("fail", "pending")))


def report(hub: Path, checks: list[Check]) -> dict:
    from . import __version__

    return {"format": FORMAT, "hub": str(Path(hub).resolve()), "hubzoid": __version__,
            # A pending required eval has not passed yet: the hub is not ready.
            "ok": not any(c.status in ("fail", "pending") for c in checks),
            "checks": [asdict(c) for c in checks]}
