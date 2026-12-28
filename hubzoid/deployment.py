"""Local deployment discovery shared by gateway, bridges and operator commands.

The gateway owns one manifest; hub pointers contain no credentials. Environment
URLs must agree with registered deployment values. No manifest is required for standalone hubs.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from . import datadir
from .read_once import per_file


def _validate_hub_keys(hubs: list[dict]) -> None:
    keys = [h["key"].strip().lower() for h in hubs]
    if len(keys) != len(set(keys)) or any(not key or key == "*" for key in keys):
        raise ValueError(
            "Each hub needs a unique non-reserved access name; rename duplicate hub directories before starting the gateway"
        )


@per_file
def file_text(path: Path) -> str:
    """A manifest's or pointer's text, read again only when the file changes:
    every database engine and sign-in check of a request reads the deployment
    (hubzoid#207). Each caller parses its own copy."""
    return Path(path).read_text()


def read(hub_dir: Path, env=None, *, require_hub: bool = True) -> dict:
    env = os.environ if env is None else env
    manifest = env.get("HUBZOID_DEPLOYMENT")
    pointer = datadir.state(hub_dir, env) / "deployment.json"
    if not manifest and pointer.exists():
        manifest = _pointed(pointer)
    if not manifest:
        return {}
    data = json.loads(file_text(Path(manifest)))
    if data.get("version") != 1:
        raise ValueError(f"Unsupported deployment manifest: {manifest}")
    if require_hub and not any(
        Path(h["path"]).resolve() == Path(hub_dir).resolve()
        for h in data.get("hubs", [])
    ):
        raise ValueError(f"Hub is not registered in deployment manifest: {hub_dir}")
    _validate_hub_keys(data.get("hubs", []))
    return data


def manifest_path(hub_dir: Path, env=None) -> Path | None:
    """Where this hub's deployment manifest lives (the gateway's data folder
    holds it), or None for a standalone hub."""
    env = os.environ if env is None else env
    manifest = env.get("HUBZOID_DEPLOYMENT")
    pointer = datadir.state(hub_dir, env) / "deployment.json"
    if not manifest and pointer.exists():
        try:
            manifest = _pointed(pointer)
        except (OSError, ValueError):
            manifest = None
    return Path(manifest) if manifest else None


def _pointed(pointer: Path) -> str | None:
    """The manifest a hub's pointer names. In the deployment's own data folder
    the file is the manifest itself (it has ``hubs``, not ``manifest``)."""
    data = json.loads(file_text(pointer))
    if "manifest" in data:
        return data["manifest"]
    return str(pointer) if "hubs" in data else None


def _write(path: Path, data: dict) -> None:
    """Replace ``path`` whole. The temporary file has a name of its own: two
    containers on one shared volume can have the same process id."""
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)  # 0600
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(data, indent=2) + "\n")
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


#: Every key this version writes in a manifest. A manifest from a newer
#: version can hold others: they are kept when this version writes it again.
KNOWN_KEYS = ("version", "hubs", "operational_url", "owui_db", "owui_database_url",
              "owui_database_schema", "owner", "public_url", "workflow_user", "ui_mode", "auth",
              "allowed_origins", "name", "branding_dir", "deployment_secret")


def save(path: Path, **fields) -> None:
    """Write the manifest (`build`) and each hub's pointer to it. Keys this
    version doesn't know, written by a newer one, are kept."""
    write(path, build(**fields))


def write(path: Path, data: dict) -> None:
    """Write a manifest `build` made, and each hub's pointer to it."""
    path = Path(path).resolve()
    try:
        prior = json.loads(path.read_text())
    except (OSError, ValueError):
        prior = {}
    if isinstance(prior, dict):
        data = {**{k: v for k, v in prior.items() if k not in KNOWN_KEYS}, **data}
    _write(path, data)
    for hub in data["hubs"]:
        _write(datadir.state(Path(hub["path"])) / "deployment.json", {"manifest": str(path)})


def changes(path: Path, data: dict) -> list[str]:
    """How the manifest `build` made differs from the one at ``path``, in
    plain words ([] when they are the same). Keys this version doesn't know
    are not compared. A missing or unreadable manifest is a change."""
    try:
        prior = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return ["there is no deployment manifest yet"]
    if not isinstance(prior, dict):
        return ["the deployment manifest is not readable"]
    out: list[str] = []
    before = {str(h.get("key")): h for h in prior.get("hubs") or [] if isinstance(h, dict)}
    after = {str(h.get("key")): h for h in data.get("hubs") or []}
    added = [k for k in after if k not in before]
    removed = [k for k in before if k not in after]
    if added:
        out.append("agents added: " + ", ".join(added))
    if removed:
        out.append("agents removed: " + ", ".join(removed))
    for key in after:
        if key in before and before[key] != after[key]:
            what = sorted(f for f in set(before[key]) | set(after[key])
                          if before[key].get(f) != after[key].get(f))
            out.append(f"agent {key} changed ({', '.join(what)})")
    if not added and not removed and list(before) != list(after):
        out.append("the order of the agents changed")
    for key in KNOWN_KEYS:
        if key != "hubs" and prior.get(key) != data.get(key):
            out.append(f"{key} changed")
    return out


def build(
    *, hubs: list[dict], operational_url: str, owui_db: str = "",
    owui_database_url: str | None = None, owui_database_schema: str | None = None,
    deployment_secret: dict | None = None, owner: str | None = None,
    public_url: str | None = None, workflow_user: str | None = None,
    ui_mode: str | None = None, auth: bool | None = None,
    allowed_origins: list[str] | None = None, name: str | None = None,
    branding_dir: str | None = None,
) -> dict:
    """The manifest, without writing it.

    `owner` (the configured initial owner's email), `public_url` (the site
    root people open) and `workflow_user` (the gateway's HUBZOID_WORKFLOW_USER)
    let bridges and CLI commands that did not inherit the gateway's environment
    act the same as the gateway. Omitted when unset.

    `owui_db`, `owui_database_url` and `owui_database_schema` say where a
    gateway that ran Open WebUI on 1.x kept its database, for
    `hubzoid migrate openwebui` and the upgrade checks only. Omitted when empty.

    `deployment_secret` ({"name", "region"}) names the gateway's AWS secret so
    external bridges can fetch it. Only the name and region are stored, never a
    value. The key is omitted when there is no deployment secret.

    `ui_mode` ("hubzoid"), `auth` (sign-in on) and
    `allowed_origins` record how the whole deployment runs, so bridges started
    separately (`gateway --no-bridges`) behave like the gateway
    (`hubzoid.appmode`). `name` is the deployment's display name and
    `branding_dir` the folder its page chrome comes from (the web app serves
    it at /branding/*). Each is omitted when None."""
    _validate_hub_keys(hubs)
    data = dict(
        version=1,
        hubs=hubs,
        operational_url=operational_url,
    )
    for key, value in (("owui_db", owui_db), ("owui_database_url", owui_database_url),
                       ("owui_database_schema", owui_database_schema)):
        if value:
            data[key] = value
    if owner:
        data["owner"] = owner.strip().lower()
    if public_url:
        data["public_url"] = public_url.rstrip("/")
    if workflow_user and workflow_user.strip():
        data["workflow_user"] = workflow_user.strip().lower()
    if ui_mode is not None:
        data["ui_mode"] = str(ui_mode)
    if auth is not None:
        data["auth"] = bool(auth)
    if allowed_origins is not None:
        data["allowed_origins"] = [str(o) for o in allowed_origins]
    if name:
        data["name"] = str(name)
    if branding_dir:
        data["branding_dir"] = str(branding_dir)
    if deployment_secret and deployment_secret.get("name"):
        data["deployment_secret"] = {"name": str(deployment_secret["name"]),
                                     "region": deployment_secret.get("region") or None}
    return data


def deployment_secret(hub_dir: Path, env=None) -> dict | None:
    """The manifest's {"name", "region"} for the deployment secret, if any."""
    pointer = read(hub_dir, env).get("deployment_secret")
    return pointer if isinstance(pointer, dict) and pointer.get("name") else None


def hubs(hub_dir: Path) -> list[dict]:
    registered = read(hub_dir).get("hubs")
    if registered:
        return registered
    from dotenv import dotenv_values
    from .loaders.agents import load_main

    values = dotenv_values(Path(hub_dir) / ".env")
    try:
        name = load_main(hub_dir).spec.name or Path(hub_dir).name
    except (FileNotFoundError, ValueError):
        name = Path(hub_dir).name
    label = values.get("MODEL_LABEL") or os.environ.get("MODEL_LABEL")
    slug = "".join(c if c.isalnum() else "-" for c in name.strip().lower())
    while "--" in slug:
        slug = slug.replace("--", "-")
    return [dict(key=Path(hub_dir).name.lower(), name=name,
                 path=str(Path(hub_dir).resolve()),
                 model_id=label or slug.strip("-") or "agent")]


def hub_path(hub_dir: Path, key: str) -> Path:
    for h in hubs(hub_dir):
        if h["key"] == key:
            return Path(h["path"])
    raise KeyError(key)


def permission_catalog(hub_dir: Path) -> list[dict]:
    """Every capability this hub offers, from `capabilities.catalog`.

    Restricted names are discovered without executing restricted tool code.
    Optional identity/permissions.yaml labels custom restricted capabilities.
    Each entry keeps the original fields (permission, label, description,
    sensitive) and adds group, surfaces, status, available, default,
    delegate_grantable and obsolete. Built-ins register in the module that
    enforces them (`capabilities.register`), not here.
    """
    from . import capabilities

    return capabilities.catalog(hub_dir)
