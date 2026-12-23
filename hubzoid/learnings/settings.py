"""The six on and off switches, and the limits in the hub's files.

Switches are an owner's decision, so they live in the database
(``hz_learning_settings``), not in a file or an environment variable: an
administrator flips them from Settings, Learnings, the API or the CLI, with no
redeploy, and each change is logged with who made it and the value before and
after. One set of defaults for every hub, new or upgraded.

Limits (evidence counts, the schedule, retention, a publish branch, locked
paths) are builder setup: the ``learning:`` block of ``hubzoid.yaml``, reviewed
in Git like the rest of the hub.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from pathlib import Path

import sqlalchemy as sa

from . import log as activity
from .store import ensure, hub_id, now, settings as table

logger = logging.getLogger(__name__)

#: switch -> (default, label, what it does). One set for every hub.
SWITCHES: dict[str, tuple[bool, str, str]] = {
    "memory": (True, "Memory", "Remembers things about each person when they ask."),
    "learnings": (True, "Learnings", "People given Suggest learnings suggest. A reviewer approves."),
    "offers": (True, "Offers in chat", "Asks before remembering something useful."),
    "signals": (True, "Feedback", "Keeps corrections and ratings to improve the agent."),
    "publishing": (True, "Save to files", "Writes approved learnings into the agent's files."),
    "dreaming": (False, "Dreaming", "Once a week, reads chats and suggests learnings. Uses model calls."),
}


class SettingsError(ValueError):
    def __init__(self, message: str, *, code: str = "invalid_setting", status: int = 400, **extra):
        super().__init__(message)
        self.message, self.code, self.status, self.extra = message, code, status, extra


def _seed(hub_dir: Path, key: str) -> bool:
    """The starting value of a switch never set. Signals start from the older
    ``chat.feedback.enabled`` so a hub that turned ratings off stays off."""
    default = SWITCHES[key][0]
    if key == "signals":
        try:
            from ..chat.config import service_for

            fb = service_for(Path(hub_dir)).active().document.get("feedback") or {}
            if fb.get("enabled") is False:
                return False
        except Exception:  # noqa: BLE001 - unreadable chat settings: the default
            pass
    return default


_cache: dict[str, tuple[float, dict[str, bool]]] = {}


def get_all(hub_dir: Path) -> dict[str, bool]:
    import time as _t

    key = str(Path(hub_dir).resolve())
    hit = _cache.get(key)
    if hit and _t.monotonic() - hit[0] < 2.0:
        return dict(hit[1])
    out = _read(hub_dir)
    _cache[key] = (_t.monotonic(), out)
    return dict(out)


def _read(hub_dir: Path) -> dict[str, bool]:
    eng = ensure(hub_dir)
    with eng.connect() as c:
        rows = c.execute(sa.select(table.c.key, table.c.value).where(table.c.hub_id == hub_id(hub_dir))).all()
    stored = {r.key: r.value == "on" for r in rows}
    return {k: stored[k] if k in stored else _seed(hub_dir, k) for k in SWITCHES}


def on(hub_dir: Path, key: str) -> bool:
    """Whether one switch is on. Fails closed (off) when the database can't be read,
    except Memory, which keeps the person's own notes working."""
    try:
        return get_all(hub_dir)[key]
    except Exception:  # noqa: BLE001
        logger.warning("learning settings: could not read %s; treating it as off", key, exc_info=True)
        return False


def detail(hub_dir: Path) -> list[dict]:
    eng = ensure(hub_dir)
    with eng.connect() as c:
        rows = {r.key: r for r in c.execute(sa.select(table).where(table.c.hub_id == hub_id(hub_dir))).all()}
    values = _read(hub_dir)
    out = []
    for key, (default, label, help_) in SWITCHES.items():
        r = rows.get(key)
        out.append({"key": key, "label": label, "help": help_, "on": values[key], "default": default,
                    "updated_by": r.updated_by if r else None, "updated_at": r.updated_at if r else None})
    return out


def set_(hub_dir: Path, key: str, value: bool, *, actor: str, via: str, credential: str = "") -> dict:
    """Set one switch. The caller has checked that ``actor`` is the owner."""
    if key not in SWITCHES:
        raise SettingsError(f"There is no setting called {key!r}. Settings: {', '.join(SWITCHES)}.",
                            code="unknown_setting")
    before = _read(hub_dir)[key]
    eng = ensure(hub_dir)
    hid = hub_id(hub_dir)
    with eng.begin() as c:
        c.execute(table.delete().where(table.c.hub_id == hid, table.c.key == key))
        c.execute(table.insert().values(hub_id=hid, key=key, value="on" if value else "off",
                                        updated_by=actor, updated_at=now()))
    _cache.pop(str(Path(hub_dir).resolve()), None)
    activity.record(hub_dir, actor=actor, via=via, credential=credential, action="setting_changed",
                    kind="setting", target=key, detail={"before": before, "after": bool(value)})
    return {"key": key, "on": bool(value), "before": before}


# -- limits in the hub's files ------------------------------------------------------------
@dataclass
class Limits:
    suggest: str = "granted"             # granted (Suggest learnings) | everyone
    publish: str = "auto"                # auto | push | pull_request
    publish_branch: str = ""
    locked: list[str] = field(default_factory=list)
    expire_days: int = 30
    retention_days: int = 180
    max_text: int = 2000
    exclude_channels: list[str] = field(default_factory=list)
    offers_per_chat: int = 3
    dreaming_schedule: str = "weekly"    # weekly | daily
    suggest_after: int = 10
    review_chats: bool = True
    max_chats: int = 100
    max_pending: int = 20
    evidence_days: int = 30
    min_score: float = 0.70              # evidence strength a topic needs (0 to 1), see dreaming.score()
    min_incidents: int = 1               # optional floors under the score; older hubs set 3 and 2
    min_people: int = 1
    max_model_calls: int = 40
    model: str = ""


def _merge(base: dict, over: dict) -> dict:
    """``over`` on top of ``base``; the ``dreaming`` and ``signals`` blocks merge key by key."""
    out = dict(base)
    for k, v in over.items():
        if k in ("dreaming", "signals") and isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = {**out[k], **v}
        else:
            out[k] = v
    return out


def _block(hub_dir: Path) -> dict:
    """The ``learning:`` block that applies to one hub: the one in its deployment's
    ``hubzoid.yaml`` (``deployfile.owning``: the hub's own folder, else the parent or
    grandparent that lists it), with ``learning.hubs.<hub>`` on top in a
    deployment of several hubs."""
    from .. import deployfile

    hub_dir = Path(hub_dir).resolve()
    path = deployfile.owning(hub_dir) or hub_dir / deployfile.FILE
    if not path.is_file():
        return {}
    try:
        import yaml

        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        block = doc.get("learning") or {}
    except Exception:  # noqa: BLE001
        logger.warning("learning: could not read the learning block of %s", path, exc_info=True)
        return {}
    if not isinstance(block, dict):
        return {}
    per_hub = block.get("hubs")
    block = {k: v for k, v in block.items() if k != "hubs"}
    if isinstance(per_hub, dict):
        for name, over in per_hub.items():
            if isinstance(name, str) and isinstance(over, dict) \
                    and (path.parent / name.strip()).resolve() == hub_dir:
                block = _merge(block, over)
    return block


def limits(hub_dir: Path) -> Limits:
    """The ``learning:`` block of the hub's deployment file (see ``_block``);
    defaults for anything missing or malformed (a bad value never turns a guard off)."""
    lim = Limits()
    block = _block(hub_dir)
    if not block:
        return lim

    def num(v, default, lo, hi):
        try:
            v = int(v)
        except (TypeError, ValueError):
            return default
        return max(lo, min(hi, v))

    if block.get("suggest") in ("everyone", "granted"):
        lim.suggest = block["suggest"]
    if block.get("publish") in ("auto", "push", "pull_request"):
        lim.publish = block["publish"]
    if isinstance(block.get("publish_branch"), str):
        lim.publish_branch = block["publish_branch"].strip()
    if isinstance(block.get("locked"), list):
        lim.locked = [str(p).strip().strip("/") for p in block["locked"] if str(p).strip()]
    lim.expire_days = num(block.get("expire_days"), lim.expire_days, 1, 365)
    lim.retention_days = num(block.get("retention_days"), lim.retention_days, 7, 3650)
    lim.offers_per_chat = num(block.get("offers_per_chat"), lim.offers_per_chat, 0, 10)
    sig = block.get("signals") or {}
    if isinstance(sig, dict) and isinstance(sig.get("exclude_channels"), list):
        lim.exclude_channels = [str(x) for x in sig["exclude_channels"]]
    dr = block.get("dreaming") or {}
    if isinstance(dr, dict):
        if dr.get("schedule") in ("weekly", "daily"):
            lim.dreaming_schedule = dr["schedule"]
        elif isinstance(dr.get("schedule"), str) and len(dr["schedule"].split()) == 5:
            from .. import scheduling

            try:   # a cron line also works
                scheduling.parse_cron(dr["schedule"])
                lim.dreaming_schedule = dr["schedule"].strip()
            except ValueError:
                pass
        lim.suggest_after = num(dr.get("suggest_after"), lim.suggest_after, 1, 1000)
        if isinstance(dr.get("review_chats"), bool):
            lim.review_chats = dr["review_chats"]
        lim.max_chats = num(dr.get("max_chats"), lim.max_chats, 1, 1000)
        lim.max_pending = num(dr.get("max_pending"), lim.max_pending, 1, 200)
        lim.evidence_days = num(dr.get("evidence_days"), lim.evidence_days, 1, 365)
        try:
            if dr.get("min_score") is not None and not isinstance(dr.get("min_score"), bool):
                v = float(dr["min_score"])
                if math.isfinite(v):     # .nan or .inf keeps the default, never a weaker bar
                    lim.min_score = min(1.0, max(0.1, v))
        except (TypeError, ValueError):
            pass
        lim.min_incidents = num(dr.get("min_incidents"), lim.min_incidents, 1, 50)
        lim.min_people = num(dr.get("min_people"), lim.min_people, 1, 50)
        lim.max_model_calls = num(dr.get("max_model_calls"), lim.max_model_calls, 1, 500)
        if isinstance(dr.get("model"), str):
            lim.model = dr["model"].strip()
    return lim
