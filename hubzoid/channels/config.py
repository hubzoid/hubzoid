"""`channels/<id>.yaml`: load, validate, change and export a connection.

The file is the connection's only configuration and lives in the hub folder,
versioned with the hub. The runtime reads it (``active``/``active_all``,
cached until the file changes); the operational store keeps only the
connection's status, provider state and a revision that counts changes to the
file. The Console and API validate with the same schema and rewrite the same
file.

Errors name the file, the key and its line (``hubzoid.control.yamlfile``).
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ValidationError

from .. import _fs
from ..assertions import hub_key
from ..control import canonical
from ..control.yamlfile import YamlError
from ..control import yamlfile
from ..read_once import per_file, per_request
from . import registry, store
from .errors import ChannelError, not_found
from .models import ChannelConfig

#: reference keys must end in _ref and hold secret: or env: references
_REF_KEY = re.compile(r".*_ref$")


def hub_of(hub_dir) -> str:
    return hub_key(Path(hub_dir))


def channels_dir(hub_dir, *, create: bool = False) -> Path:
    found = _fs.resolve_bucket(Path(hub_dir), "channels")
    if found is not None:
        return found
    path = Path(hub_dir) / "channels"
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def file_for(hub_dir, cid: str) -> Path:
    folder = channels_dir(hub_dir)
    for ext in (".yaml", ".yml"):
        p = folder / f"{cid}{ext}"
        if p.is_file():
            return p
    return folder / f"{cid}.yaml"


def files(hub_dir) -> list[Path]:
    folder = channels_dir(hub_dir)
    if not folder.is_dir():
        return []
    from .legacy import is_legacy

    # 1.x channel files (hubzoid.channels.legacy) start processes; they are not
    # 2.0 connections.
    return sorted(p for p in folder.iterdir()
                  if p.suffix in (".yaml", ".yml") and p.is_file() and not is_legacy(p))


# -- validation -------------------------------------------------------------------

@dataclass
class Validation:
    valid: bool
    errors: list[dict] = field(default_factory=list)
    config: ChannelConfig | None = None
    settings: BaseModel | None = None
    data: dict | None = None
    warnings: list[str] = field(default_factory=list)

    def to_json(self) -> dict:
        out: dict[str, Any] = {"valid": self.valid, "errors": self.errors, "warnings": self.warnings,
                               "network_writes": False}
        if self.config is not None and self.settings is not None:
            adapter = registry.get(self.config.provider)
            out["normalized"] = normalized(self.config, self.settings)
            out["capabilities"] = {"provider": adapter.provider, "title": adapter.title or adapter.provider,
                                   "webhook": adapter.webhook, "secret_keys": list(adapter.secret_keys),
                                   "reply_part_chars": adapter.part_chars, "max_parts": adapter.max_parts,
                                   "uncertain_post": adapter.recovery}
        return out


def _pointer(loc) -> str:
    return "/" + "/".join(str(p) for p in loc)


def _err(code: str, field_path: str, message: str, lines: dict | None = None) -> dict:
    line = None
    if lines:
        probe = field_path
        while probe and probe not in lines:
            probe = probe.rsplit("/", 1)[0]
        line = lines.get(probe or "")
    return {"code": code, "field": field_path, "line": line, "message": message}


def normalized(cfg: ChannelConfig, settings: BaseModel | None) -> dict:
    data = cfg.model_dump()
    if settings is not None:
        data["provider_config"] = settings.model_dump(mode="json")
    return data


def validate(hub_dir, data: dict, *, lines: dict | None = None, path: str | None = None,
             expected_id: str | None = None) -> Validation:
    """Check the file shape, the provider's own settings and every reference.
    Makes no network call and changes nothing."""
    hub_dir = Path(hub_dir)
    errors: list[dict] = []
    if not isinstance(data, dict):
        return Validation(False, [_err("invalid_config", "/", "The file must be a mapping.")])
    try:
        # Everything after this sees full references; `data`, the file's own
        # content, keeps the short form the person wrote.
        cfg = ChannelConfig.model_validate(_expanded(hub_dir, data))
    except ValidationError as exc:
        for e in exc.errors():
            loc = [p for p in e.get("loc", ()) if p != "__root__"]
            msg = e.get("msg", "invalid").removeprefix("Value error, ")
            if e.get("type") == "extra_forbidden":
                msg = f"{loc[-1]!r} is not a channel setting. Provider settings go under provider_config."
            errors.append(_err("invalid_config", _pointer(loc), msg, lines))
        return Validation(False, errors, data=data)
    if expected_id is not None and cfg.id != expected_id:
        errors.append(_err("invalid_config", "/id", f"The file's id is {cfg.id!r}, but this is "
                                                     f"{expected_id!r}. The id never changes.", lines))
    try:
        adapter = registry.get(cfg.provider)
    except ChannelError as exc:
        errors.append(_err(exc.code, "/provider", exc.message, lines))
        return Validation(False, errors, config=cfg, data=data)
    settings = None
    try:
        settings = adapter.validate(cfg.provider_config, hub_dir=hub_dir, connection_id=cfg.id)
    except ValidationError as exc:
        for e in exc.errors():
            loc = ["provider_config", *[p for p in e.get("loc", ()) if p != "__root__"]]
            msg = e.get("msg", "invalid").removeprefix("Value error, ")
            if e.get("type") == "extra_forbidden":
                msg = f"{loc[-1]!r} is not a {cfg.provider} setting."
            errors.append(_err("invalid_config", _pointer(loc), msg, lines))
    except ChannelError as exc:
        errors.append(_err(exc.code, exc.extra.get("field", "/provider_config"), exc.message, lines))
    if settings is not None:
        for field_path, message in adapter.check(cfg, settings):
            errors.append(_err("invalid_config", field_path, message, lines))
    if cfg.feedback:
        where = adapter.feedback_target
        if not where:
            errors.append(_err("invalid_config", "/feedback", f"Rating controls are not available on "
                               f"{adapter.title or cfg.provider} channels (Slack and WhatsApp have them).", lines))
        elif where == "agent" and not cfg.agent:
            errors.append(_err("invalid_config", "/feedback", f"On {adapter.title}, rating controls appear under "
                               "agent answers: set agent.", lines))
        elif where == "workflow" and not cfg.workflow:
            errors.append(_err("invalid_config", "/feedback", f"On {adapter.title}, rating controls appear on a "
                               "workflow's final replies: set workflow.", lines))
    errors.extend(_check_refs(hub_dir, cfg, lines))
    errors.extend(_check_target(hub_dir, cfg, lines))
    return Validation(not errors, errors, config=cfg, settings=settings, data=data)


def _walk_refs(value, path: str):
    if isinstance(value, dict):
        for k, v in value.items():
            p = f"{path}/{k}"
            if isinstance(k, str) and _REF_KEY.match(k) and v is not None:
                yield p, v
            else:
                yield from _walk_refs(v, p)
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _walk_refs(v, f"{path}/{i}")


def _expanded(hub_dir: Path, data: dict) -> dict:
    """``data`` with each short ``secret:channel/<id>/<name>`` reference written
    in full for this hub; a copy, never the caller's mapping."""
    from ..secretstore.refs import expand

    return _refs_rewritten(hub_dir, data, expand)


def _shortened(hub_dir: Path, data: dict) -> dict:
    """``data`` with this connection's own full references in the short form a
    channel file uses, so a file Hubzoid writes never names the agent's folder."""
    from ..secretstore.refs import shorten

    return _refs_rewritten(hub_dir, data, shorten)


def _refs_rewritten(hub_dir: Path, data: dict, rewrite) -> dict:
    cid, pc = data.get("id"), data.get("provider_config")
    if not isinstance(cid, str) or not isinstance(pc, dict):
        return data
    hub = hub_of(hub_dir)

    def walk(value):
        if isinstance(value, dict):
            return {k: (rewrite(v, hub=hub, channel=cid) if isinstance(k, str) and _REF_KEY.match(k)
                        and isinstance(v, str) else walk(v)) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v) for v in value]
        return value

    return {**data, "provider_config": walk(pc)}


def _own_slot(hub: str, cid: str) -> str:
    """A channel's own secrets, the short form first."""
    return f"secret:channel/{cid}/<name> (or secret:channel/{hub}/{cid}/<name>)"


def _check_refs(hub_dir: Path, cfg: ChannelConfig, lines) -> list[dict]:
    from ..secretstore import RefError, parse

    out = []
    hub = hub_of(hub_dir)
    for path, value in _walk_refs(cfg.provider_config, "/provider_config"):
        if not isinstance(value, str):
            out.append(_err("invalid_config", path, "A reference is a string like "
                                                    f"secret:channel/{hub}/{cfg.id}/<name> or env:NAME.", lines))
            continue
        try:
            ref = parse(value)
        except RefError as exc:
            out.append(_err("invalid_config", path, str(exc), lines))
            continue
        if ref.provider == "secret" and ref.scope in ("hub", "channel") and ref.hub != hub:
            out.append(_err("invalid_config", path, f"A channel can use only this agent's secrets: write "
                                                    f"{_own_slot(hub, cfg.id)}.", lines))
        if ref.provider == "secret" and ref.scope == "channel" and ref.channel != cfg.id:
            out.append(_err("invalid_config", path, f"This channel's secrets are under {_own_slot(hub, cfg.id)}.",
                            lines))
    # a literal credential in a non-reference key is a mistake worth catching
    for key in ("token", "secret", "password", "private_key", "client_secret", "api_key"):
        if key in cfg.provider_config and cfg.provider_config[key]:
            out.append(_err("invalid_config", f"/provider_config/{key}",
                            f"Never put a credential in the file. Use {key}_ref with a secret: or env: "
                            "reference.", lines))
    return out


def _check_target(hub_dir: Path, cfg: ChannelConfig, lines) -> list[dict]:
    out = []
    if cfg.agent is not None and not agent_matches(hub_dir, cfg.agent):
        out.append(_err("unknown_agent", "/agent",
                        f"This hub answers as one agent. Use agent: main (or {_main_name(hub_dir)!r}).", lines))
    if cfg.workflow is not None:
        try:
            from ..workflows.runtime import definition

            wf = definition(hub_dir, cfg.workflow)
        except Exception:  # noqa: BLE001 - a broken workflow folder is reported, not raised
            wf = None
        if wf is None:
            out.append(_err("unknown_workflow", "/workflow",
                            f"There is no workflow {cfg.workflow!r} in this hub's workflows folder.", lines))
        elif not (wf.extra or {}).get("work_items"):
            out.append(_err("unknown_workflow", "/workflow",
                            f"Workflow {cfg.workflow!r} must run work items to take channel requests. Add "
                            "work_items=True (or routes) to its @workflow declaration.", lines))
    return out


@per_request
def _main_name(hub_dir: Path) -> str:
    try:
        from ..loaders import agents as agents_loader

        return agents_loader.load_main(hub_dir).spec.name
    except Exception:  # noqa: BLE001
        return Path(hub_dir).name


def agent_matches(hub_dir: Path, name: str) -> bool:
    """A channel answers with the hub's main agent: `main`, the hub key or the
    main agent's name all name it."""
    want = name.strip().lower()
    candidates = {"main", hub_of(hub_dir), _main_name(hub_dir).strip().lower(),
                  re.sub(r"[^a-z0-9]+", "-", _main_name(hub_dir).lower()).strip("-")}
    return want in candidates


# -- loading files ------------------------------------------------------------------

def load_text(hub_dir, text: str, *, path: str | None = None, expected_id: str | None = None) -> Validation:
    try:
        loaded = yamlfile.loads(text, path=path)
    except YamlError as exc:
        return Validation(False, [{"code": "invalid_config", "field": exc.path or "/", "line": exc.line,
                                   "message": exc.message}])
    return validate(hub_dir, loaded.data, lines=loaded.lines, path=path, expected_id=expected_id)


@per_file
def _text(path: str) -> str:
    """A channel file's text, read again only when it changes: every
    capabilities list and channels page reads all of them."""
    return Path(path).read_text(encoding="utf-8")


def load_file(hub_dir, path: Path, *, expected_id: str | None = None) -> Validation:
    try:
        text = _text(str(path))
    except OSError as exc:
        return Validation(False, [{"code": "invalid_config", "field": "/", "line": None,
                                   "message": f"Cannot read {path}: {exc.strerror}."}])
    return load_text(hub_dir, text, path=str(path), expected_id=expected_id)


def file_config(hub_dir, cid: str) -> dict | None:
    """The hub's own ``channels/<cid>.yaml`` as written, applied or not. None
    when there is no file or it cannot be read as a mapping. A file that reads
    but does not validate yet (for example it is enabled before its App is
    installed) is still returned: the caller changes what it must and ``apply``
    validates the result, so the file's workflow, rules and routes are never
    dropped for a bare default."""
    path = file_for(hub_dir, cid)
    if not path.is_file():
        return None
    data = load_file(hub_dir, path, expected_id=cid).data
    return json.loads(json.dumps(data)) if isinstance(data, dict) else None


def render(data: dict) -> str:
    """The canonical YAML for a configuration, version first."""
    order = ["version", "id", "provider", "enabled", "agent", "workflow", "run_as", "allowed_groups",
             "queue_limit", "subscriptions", "progress", "provider_config"]
    ordered = {k: data[k] for k in order if k in data and data[k] is not None}
    ordered.update({k: v for k, v in data.items() if k not in ordered and v is not None})
    return yaml.safe_dump(ordered, sort_keys=False, allow_unicode=True, default_flow_style=False)


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# -- the active connection ------------------------------------------------------------

@dataclass
class Connection:
    """An applied connection as the runtime uses it."""

    hub_dir: Path
    hub: str
    config: ChannelConfig
    settings: BaseModel
    revision: int
    status: str
    digest: str
    state: dict

    @property
    def id(self) -> str:
        return self.config.id

    @property
    def provider(self) -> str:
        return self.config.provider

    @property
    def enabled(self) -> bool:
        return bool(self.config.enabled)

    @property
    def adapter(self):
        return registry.get(self.config.provider)

    def secret(self, field_name: str, *, required: bool = True) -> str | None:
        """The value of a `<field>_ref` setting, resolved on the host only."""
        from ..secretstore import resolve

        ref = getattr(self.settings, field_name, None)
        if not ref:
            if required:
                raise ChannelError("credential_missing", f"{self.id} has no {field_name} reference. Add it to "
                                   f"channels/{self.id}.yaml.", status=503, field=field_name)
            return None
        try:
            return resolve(ref, self.hub_dir)
        except Exception as exc:  # noqa: BLE001 - SecretError and friends
            if not required:
                return None
            code = getattr(exc, "code", "credential_missing")
            raise ChannelError("credential_missing" if code == "secret_unavailable" else code,
                               f"The secret {ref} for {self.id} is not set. Fill it with "
                               f"hubzoid secrets set {self.hub_dir.name} --ref {ref} --stdin.", status=503,
                               field=field_name) from None


def _connection(hub_dir: Path, row: dict) -> Connection:
    data = row["config_json"]
    cfg = ChannelConfig.model_validate(data)
    adapter = registry.get(cfg.provider)
    settings = adapter.validate(cfg.provider_config, hub_dir=hub_dir, connection_id=cfg.id)
    if getattr(adapter, "draft", None) is None:
        # A provider with no real draft (a chat message): draft mode is refused for it.
        from ..work_items import config as work_config

        work_config.NO_DRAFT_CHANNELS.add(cfg.id)
    return Connection(hub_dir=Path(hub_dir), hub=row["hub"], config=cfg, settings=settings,
                      revision=row["revision"], status=row["status"], digest=row["digest"],
                      state=row.get("state_json") or {})


_loaded: dict[str, tuple] = {}


def _from_file(hub_dir: Path, path: Path):
    """A channel file's validation, cached until the file changes."""
    try:
        st = path.stat()
    except OSError:
        return None
    stamp = (st.st_mtime_ns, st.st_size)
    hit = _loaded.get(str(path))
    if hit is not None and hit[0] == stamp:
        return hit[1]
    v = load_file(hub_dir, path, expected_id=path.stem)
    if not v.valid and hit is not None and hit[1].valid:
        # An edit that breaks the file changes nothing while the hub runs: the
        # last good configuration stays until the file is fixed.
        import logging

        logging.getLogger("hubzoid.channels").warning(
            "channels: %s is not valid now; keeping its last good configuration", path)
        _loaded[str(path)] = (stamp, hit[1])
        return hit[1]
    _loaded[str(path)] = (stamp, v)
    return v


def _synced(hub_dir: Path, v) -> dict:
    """The connection's row (status, provider state, a revision that counts
    changes to its file), brought up to date with the file: the file is the
    only configuration, the row only records what was loaded."""
    hub = hub_of(hub_dir)
    norm = normalized(v.config, v.settings)
    digest = canonical.digest(norm)
    row = store.get_connection(hub_dir, hub, v.config.id)
    status = "enabled" if v.config.enabled else "disabled"
    if row is not None and row["digest"] == digest and row["status"] == status:
        return row
    path = file_for(hub_dir, v.config.id)
    with store.locked(hub_dir, f"channel:{hub}:{v.config.id}") as conn:
        current = store.get_connection(hub_dir, hub, v.config.id, conn=conn)
        if current is None or current["digest"] != digest or current["status"] != status:
            store.put_connection(conn, hub=hub, cid=v.config.id, provider=v.config.provider, config=norm,
                                 digest=digest, expected_revision=current["revision"] if current else "absent",
                                 status=status, file_path=str(path.relative_to(hub_dir))
                                 if path.is_relative_to(hub_dir) else str(path), actor="file")
    return store.get_connection(hub_dir, hub, v.config.id)


def active(hub_dir, cid: str) -> Connection:
    """The connection as its file says now (``channels/<id>.yaml``)."""
    hub_dir = Path(hub_dir)
    path = file_for(hub_dir, cid)
    v = _from_file(hub_dir, path) if path.is_file() else None
    if v is None or not v.valid:
        raise not_found("channel")
    return _connection(hub_dir, _synced(hub_dir, v))


def active_all(hub_dir) -> list[Connection]:
    """Every valid connection file of the hub. An invalid file leaves only its
    own connection off (doctor and `hubzoid channels list` say why)."""
    hub_dir = Path(hub_dir)
    out = []
    for path in files(hub_dir):
        try:
            v = _from_file(hub_dir, path)
            if v is None or not v.valid:
                continue
            out.append(_connection(hub_dir, _synced(hub_dir, v)))
        except Exception:  # noqa: BLE001 - one broken file never hides the others
            continue
    return out


def _foreign_refs(hub: str, cid: str, provider_config: dict) -> list[str]:
    """Paths of the references that name something other than this
    connection's own secrets (``secret:channel/<hub>/<id>/...``): an ``env:``
    variable, a deployment secret or a hub secret."""
    from ..secretstore import RefError, parse

    out = []
    for path, value in _walk_refs(provider_config or {}, "/provider_config"):
        try:
            ref = parse(value)
        except (RefError, TypeError):
            continue  # validate() already refused it
        if not (ref.provider == "secret" and ref.scope == "channel" and ref.hub == hub and ref.channel == cid):
            out.append(path)
    return out


def apply(hub_dir, data: dict, *, expected_revision, actor: str, text: str | None = None,
          lines: dict | None = None, expected_id: str | None = None, any_secret: bool = True) -> dict:
    """Validate, write `channels/<id>.yaml` and record the new active revision,
    as one step. `expected_revision` is an int or "absent". Returns
    `{id, revision, status, created, file}`.

    ``any_secret`` is the operator's (the CLI, this library) and an
    organization administrator's; a request from a hub administrator passes
    False. Then a connection whose references name anything but its own
    secrets keeps its provider settings exactly as they are: a reference
    decides which value the connection sends, and its settings decide to
    which host. Pausing it, or its agent and groups, can still change."""
    hub_dir = Path(hub_dir)
    result = validate(hub_dir, data, lines=lines, expected_id=expected_id)
    if not result.valid:
        raise ChannelError("validation_failed", "The channel configuration is not valid. Fix the listed "
                           "fields and apply again.", status=422, fields=result.errors)
    cfg, settings = result.config, result.settings
    hub = hub_of(hub_dir)
    current = store.get_connection(hub_dir, hub, cfg.id)
    if current is not None and current["provider"] != cfg.provider:
        raise ChannelError("invalid_config", "A connection's provider never changes. Create a new connection "
                           "with another id.", status=422, fields=[_err("invalid_config", "/provider",
                                                                         "provider is fixed")])
    norm = normalized(cfg, settings)
    if not any_secret:
        foreign = _foreign_refs(hub, cfg.id, norm.get("provider_config") or {})
        before = (current["config_json"] or {}).get("provider_config") if current else None
        if foreign and norm.get("provider_config") != before:
            raise ChannelError("permission_denied", f"Only organization administrators set or change a connection "
                               f"that uses a secret other than its own (secret:channel/{cfg.id}/<name>).", status=403,
                               fields=[_err("permission_denied", f, f"Use {_own_slot(hub, cfg.id)}, or ask an "
                                                                    "organization administrator.", lines)
                                       for f in foreign])
    digest = canonical.digest(norm)
    path = file_for(hub_dir, cfg.id)
    body = text if text is not None else render(data)
    from .. import datadir

    # The file is the connection's only configuration. A hub whose files come
    # from its image (HUBZOID_DATA_DIR) changes it in Git, never here.
    if datadir.hub_read_only(hub_dir):
        raise ChannelError("hub_read_only", f"This agent's files come from its Git repository: change "
                           f"channels/{cfg.id}.yaml there and redeploy.", status=409)
    status = "enabled" if cfg.enabled else "disabled"
    with store.locked(hub_dir, f"channel:{hub}:{cfg.id}") as conn:
        out = store.put_connection(conn, hub=hub, cid=cfg.id, provider=cfg.provider, config=norm,
                                   digest=digest, expected_revision=expected_revision, status=status,
                                   file_path=str(path.relative_to(hub_dir)) if path.is_relative_to(hub_dir)
                                   else str(path), actor=actor)
        try:
            _write_atomic(path, body)
        except OSError as exc:
            raise ChannelError("hub_read_only", f"Cannot write {path}: {exc.strerror}. The hub folder must "
                               "be writable to change a channel.", status=503) from exc
    _from_file(hub_dir, path)  # what was written is what runs, until the file changes
    audit(hub_dir, actor, "channel_apply", f"{cfg.id}@{out['revision']}")
    return {"id": cfg.id, "revision": out["revision"], "status": status, "created": out["created"],
            "file": str(path), "digest": digest, "file_written": True}


def export(hub_dir, cid: str) -> dict:
    """The active configuration with references, never values."""
    hub_dir = Path(hub_dir)
    row = store.get_connection(hub_dir, hub_of(hub_dir), cid)
    if row is None:
        raise not_found("channel")
    path = file_for(hub_dir, cid)
    on_disk = None
    if path.is_file():
        v = load_file(hub_dir, path, expected_id=cid)
        on_disk = canonical.digest(normalized(v.config, v.settings)) if v.valid else "invalid"
    return {"id": cid, "provider": row["provider"], "revision": row["revision"], "status": row["status"],
            "config": row["config_json"], "digest": row["digest"], "file": row["file_path"],
            "file_matches": on_disk == row["digest"] if on_disk else None,
            "applied_by": row["applied_by"], "updated": row["updated"]}


def _shown(hub_dir: Path, path: Path) -> str:
    return str(path.relative_to(hub_dir)) if path.is_relative_to(hub_dir) else str(path)


def _stored(hub_dir: Path, cid: str) -> dict:
    """The stored configuration, with its own references in the file's short form."""
    return _shortened(hub_dir, json.loads(json.dumps(export(hub_dir, cid)["config"])))


def applied_base(hub_dir, cid: str) -> dict:
    """The configuration a change starts from. The file is the configuration, so
    it is the file as written (short secret references, edits made since the
    last sync) whenever it exists and is valid; the stored configuration only
    when there is no file. A file that is there but not valid is refused,
    naming it: nothing replaces a file the person has to fix."""
    hub_dir = Path(hub_dir)
    path = file_for(hub_dir, cid)
    if not path.is_file():
        return _stored(hub_dir, cid)
    v = load_file(hub_dir, path, expected_id=cid)
    if not v.valid or not isinstance(v.data, dict):
        raise ChannelError("validation_failed", f"{_shown(hub_dir, path)} is not valid. Fix it, then try again.",
                           status=422, fields=v.errors)
    return json.loads(json.dumps(v.data))


def set_enabled(hub_dir, cid: str, enabled: bool, *, expected_revision: int, actor: str) -> dict:
    """Pause or resume: rewrite `enabled` in the file and apply it. The one
    disable rule for every adapter. A file that is not valid stops a resume.
    A pause replaces it with the stored configuration instead, because
    stopping intake must always work; the result's message says so."""
    hub_dir = Path(hub_dir)
    replaced = False
    try:
        data = applied_base(hub_dir, cid)
    except ChannelError as exc:
        if enabled or exc.code != "validation_failed":
            raise
        data, replaced = _stored(hub_dir, cid), True
    data["enabled"] = bool(enabled)
    out = apply(hub_dir, data, expected_revision=expected_revision, actor=actor, expected_id=cid)
    if replaced:
        out["message"] = (f"{_shown(hub_dir, file_for(hub_dir, cid))} could not be read, so it was replaced "
                          "with the last applied configuration to pause intake.")
    return out


def audit(hub_dir, actor: str, action: str, subject: str, *, request_id: str | None = None) -> None:
    """One access-audit row (conventions section 12). Best effort: the row it
    describes is the record."""
    try:
        from ..access import store_for

        store_for(Path(hub_dir)).audit_event(actor or "system", action, subject=subject,
                                             hub=hub_of(hub_dir), surface="channels", request_id=request_id)
    except Exception:  # noqa: BLE001 - the audit log never blocks a change
        pass
