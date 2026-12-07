"""The publisher: writes approved learnings (and approved hub changes) into
the hub's files, with no model call.

One attempt:

1. Take a snapshot of exactly what is approved: each learning's id, revision
   and digest, each queued hub change's id and digest.
2. Clone the hub's repository into a scratch folder (never the hub's own
   working folder), at the branch it publishes to.
3. Apply the snapshot to the files there, through the same combined view the
   agent reads. A learning that needs review is left out and reported.
4. Check the diff: only the snapshot's paths changed, only bodies for a
   learning, run settings untouched, exactly the approved text for a hub change.
5. Check the snapshot is still what is approved, then commit as Hubzoid (no
   person's name) with the attempt id, ids, revisions and digests as trailers.
6. Push normally. Never a rebase, never a force push. If another commit landed
   in between, start again from step 2. With a protected branch, push the
   hub's own publish branch instead (always main plus what is waiting, as a
   normal merge) and open the pull request when there is none.
7. Fast-forward the hub's own folder when it is clean, so a laptop sees the
   files too. A folder with local changes is left alone.

``learning.publish`` in hubzoid.yaml picks the way: ``auto`` (push, and a
pull request when the push is refused), ``push`` or ``pull_request``. In a
repository that holds several hubs each hub has its own publish branch, so one
hub never drops what another has waiting.

A repository with no remote gets a local commit of only those files in the hub
folder, when they have no local changes. With no repository at all, or with no
Git installed, the attempt is Blocked with the reason, and the learnings keep
working from the database.

Git runs with no hooks, no system or global configuration, no credential
helpers, no prompts and a time limit. A push key (``HUBZOID_LEARNINGS_TOKEN``,
an operator setting) reaches Git through a one-time askpass helper that reads
it from the environment, never on a command line or in a file, and Git's output
is scrubbed before it is stored.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath

import sqlalchemy as sa

from . import log as activity, settings as switches, view
from .store import ensure, hub_id, learnings, now, publishes

logger = logging.getLogger(__name__)

GIT_TIMEOUT = 120
AUTHOR = ("Hubzoid", "learnings@hubzoid.invalid")
TRAILER = "Hubzoid-Publish"
PUBLISH_BRANCH = "hubzoid/publish"
PR_LABEL = "hubzoid"
# A running attempt notes the time before every clone. One with no note for
# this long has no process behind it, and a restart may take it over.
ABANDONED_AFTER = 15 * 60


class GitFailed(Exception):
    def __init__(self, command: str, code: int, output: str):
        super().__init__(f"git {command} failed ({code}): {output}")
        self.command, self.code, self.output = command, code, output

    @property
    def auth(self) -> bool:
        o = self.output.lower()
        return any(s in o for s in ("permission denied", "authentication failed", "could not read username",
                                    "could not read password", "unable to get password", "terminal prompts disabled",
                                    "403", "401", "access denied", "not allowed", "protected branch",
                                    "pre-receive hook declined", "denied"))

    @property
    def stale(self) -> bool:
        o = self.output.lower()
        return any(s in o for s in ("non-fast-forward", "fetch first", "rejected", "stale info"))


# -- where it publishes ------------------------------------------------------------------
def target(hub_dir: Path, *, cached: bool = False) -> dict:
    """Where learnings publish. Builder or operator setup, never a reviewer's choice:
    the hub's own checkout, or on a hub built into an image the deployment settings
    ``HUBZOID_LEARNINGS_REPO`` (and ``_BRANCH``, ``_SUBDIR``).

    ``login`` says how Git signs in: ``token`` (``HUBZOID_LEARNINGS_TOKEN``),
    ``machine`` (no token, publishing to the hub's own checkout: this machine's own
    Git login, as a plain ``git push`` from that folder would) or None.

    ``cached`` is for display only (lists call this per row). Anything that writes
    or chooses where to write asks again."""
    hub_dir = Path(hub_dir).resolve()
    if cached:
        key = (str(hub_dir), *(os.environ.get(k) or "" for k in _TARGET_ENV))
        hit = _target_cache.get(key)
        if hit and hit[0] > time.monotonic():
            return dict(hit[1])
        out = target(hub_dir)
        _target_cache[key] = (time.monotonic() + TARGET_CACHE_SECONDS, dict(out))
        return out
    lim = switches.limits(hub_dir)
    url = (os.environ.get("HUBZOID_LEARNINGS_REPO") or "").strip()
    token = bool(os.environ.get("HUBZOID_LEARNINGS_TOKEN"))
    out = {"mode": "none", "url": None, "branch": None, "subdir": "", "repo": None, "hub": hub_id(hub_dir),
           "publish": lim.publish, "publish_branch": lim.publish_branch or None,
           "token": token, "login": "token" if token else None}
    top = _toplevel(hub_dir)
    if top is not None:
        out["repo"] = str(top)
        out["subdir"] = hub_dir.relative_to(top).as_posix() if hub_dir != top else ""
    if url:
        out.update(mode="push", url=_https_for_token(url) if token else url,
                   branch=(os.environ.get("HUBZOID_LEARNINGS_BRANCH") or "main").strip(),
                   subdir=(os.environ.get("HUBZOID_LEARNINGS_SUBDIR") or out["subdir"]).strip().strip("/"))
        return out
    if top is None:
        return out
    branch = _plain(top, "symbolic-ref", "-q", "--short", "HEAD")
    remote = _plain(top, "config", f"branch.{branch}.remote") if branch else ""
    remote = remote or ("origin" if _plain(top, "remote") and "origin" in _plain(top, "remote").split() else "")
    if remote:
        remote_url = _plain(top, "remote", "get-url", remote)
        merge = _plain(top, "config", f"branch.{branch}.merge") or f"refs/heads/{branch}"
        out.update(mode="push", url=_https_for_token(remote_url) if token else remote_url, remote=remote,
                   branch=merge.removeprefix("refs/heads/") or branch,
                   # No token: the hub's own checkout pushes with this machine's own
                   # Git login. A hub built into an image (HUBZOID_LEARNINGS_REPO) never does.
                   login="token" if token else "machine")
    else:
        out.update(mode="local", branch=branch or None, login=None)
    return out


TARGET_CACHE_SECONDS = 10
_TARGET_ENV = ("HUBZOID_LEARNINGS_REPO", "HUBZOID_LEARNINGS_BRANCH", "HUBZOID_LEARNINGS_SUBDIR",
               "HUBZOID_LEARNINGS_TOKEN")
_target_cache: dict[tuple, tuple[float, dict]] = {}


def _https_for_token(url: str) -> str:
    """A token signs in over HTTPS only: a GitHub SSH address becomes its HTTPS one."""
    if not _remote_address(url):
        return url
    repo = _github_repo(url)
    return f"https://github.com/{repo}.git" if repo else url


def destination(t: dict) -> str:
    """What one attempt reached: the address, the hub's folder and the base branch.
    Evidence that a learning was saved counts only for the same destination."""
    if t["mode"] == "local":
        return f"local:{t.get('repo')}|{t.get('subdir') or ''}|{t.get('branch') or ''}"
    return f"{_safe_url(t.get('url'))}|{t.get('subdir') or ''}|{t.get('branch') or 'main'}"


def publish_branch(t: dict) -> str:
    """The hub's own publish branch. In a repository that holds several hubs the
    hub's folder is part of the name: an attempt writes main plus this hub's
    waiting changes, so a shared branch would drop every other hub's."""
    name = t.get("publish_branch")
    sub = "/".join(_ref_part(p) for p in (t.get("subdir") or "").split("/") if p)
    if sub:
        return f"{name or PUBLISH_BRANCH}/{sub}"
    return name or f"{PUBLISH_BRANCH}/{_ref_part(t.get('hub') or 'hub')}"


def _ref_part(text: str) -> str:
    """One folder name as part of a branch name. A name that had to be changed
    carries a short mark of the original, so two folders (``price.agent`` and
    ``price-agent``) never share a branch."""
    import hashlib
    import re

    clean = re.sub(r"[^A-Za-z0-9_-]+", "-", text).strip("-") or "hub"
    return clean if clean == text else f"{clean}-{hashlib.sha256(text.encode()).hexdigest()[:6]}"


def _by_pull_request(t: dict) -> bool:
    """Naming a publish branch has always meant "publish there"; it still does."""
    return t["publish"] == "pull_request" or (t["publish"] == "auto" and bool(t.get("publish_branch")))


def describe(hub_dir: Path, t: dict | None = None) -> str:
    t = t or target(hub_dir)
    if t["mode"] == "push":
        where = _safe_url(t["url"])
        b = publish_branch(t) if _by_pull_request(t) else t["branch"]
        login = ", with this machine's Git login" if t.get("login") == "machine" else (
            ", with HUBZOID_LEARNINGS_TOKEN" if t.get("login") == "token" else "")
        return f"{where}, branch {b}" + (f", folder {t['subdir']}" if t["subdir"] else "") + login
    if t["mode"] == "local":
        return f"a local commit in {t['repo']} (no remote)"
    return "nowhere yet: the hub folder is not a Git repository (learnings still work from the database)"


def _safe_url(url: str | None) -> str:
    if not url:
        return ""
    import re

    return re.sub(r"//[^/@]*@", "//", url)


# -- git ---------------------------------------------------------------------------------
def _plain(cwd: Path, *args) -> str:
    try:
        r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=30,
                           env=_env(None, local=True))
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def _toplevel(path: Path) -> Path | None:
    out = _plain(path, "rev-parse", "--show-toplevel")
    return Path(out).resolve() if out else None


def _env(askpass: str | None, *, local: bool, machine: list[tuple[str, str]] | None = None) -> dict:
    """Git's environment: no hooks, no system or global configuration, no prompts.

    ``machine`` is this machine's own sign-in, for the hub's own checkout with no
    token: only its ``credential.*`` settings (read from the machine's Git
    configuration) and the SSH agent. Nothing else from that configuration
    applies, so no filters, hooks or aliases from it run."""
    keep = ("PATH", "LANG", "TMPDIR", "SYSTEMROOT")
    if machine is not None:
        keep += ("SSH_AUTH_SOCK", "XDG_CONFIG_HOME", "GH_CONFIG_DIR", "USER", "LOGNAME")
    env = {k: v for k, v in os.environ.items() if k in keep}
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                "HOME": os.environ.get("HOME", "/"), "GIT_ASKPASS": askpass or "", "SSH_ASKPASS": "",
                "GIT_AUTHOR_NAME": AUTHOR[0], "GIT_AUTHOR_EMAIL": AUTHOR[1],
                "GIT_COMMITTER_NAME": AUTHOR[0], "GIT_COMMITTER_EMAIL": AUTHOR[1]})
    pairs = [("core.hooksPath", os.devnull), ("core.fsmonitor", "false"), ("commit.gpgSign", "false"),
             ("protocol.file.allow", "always" if local else "user"),
             ("protocol.ext.allow", "never"), ("protocol.git.allow", "never"),
             ("http.followRedirects", "false")]
    if machine is None:
        pairs += [("credential.helper", ""), ("protocol.ssh.allow", "never")]
    else:
        # SSH never asks: an unknown host or a locked key fails instead of waiting.
        env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes"
        # Never a sign-in window (Git Credential Manager and others): fail instead.
        pairs += [("protocol.ssh.allow", "always"), *machine, ("credential.interactive", "false")]
        env["HZ_MACHINE_LOGIN"] = "1"
    env["GIT_CONFIG_COUNT"] = str(len(pairs))
    for i, (k, v) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
    return env


def _machine_credentials(top: str | Path | None) -> list[tuple[str, str]]:
    """This machine's ``credential.*`` settings, in order, as a plain ``git push``
    from the hub's folder would use them. Only read, never run here."""
    try:
        r = subprocess.run(["git", "-C", str(top or "."), "config", "--null", "--get-regexp", r"^credential\."],
                           capture_output=True, text=True, timeout=10,
                           env={k: v for k, v in os.environ.items()
                                if k in ("PATH", "HOME", "XDG_CONFIG_HOME", "GIT_CONFIG_NOSYSTEM",
                                         "GIT_CONFIG_SYSTEM", "GIT_CONFIG_GLOBAL")})
    except (OSError, subprocess.TimeoutExpired):
        return []
    out = []
    for entry in r.stdout.split("\0"):
        key, _, value = entry.partition("\n")
        if key:
            out.append((key, value))
    return out


@contextlib.contextmanager
def _git_session(url: str | None, t: dict | None = None):
    """A Git environment for one attempt, with a one-time askpass helper when a
    key is set. The helper reads the key from its environment and is deleted after.
    With no key, the hub's own checkout signs in as this machine (``login``
    ``machine`` in ``target``)."""
    token = os.environ.get("HUBZOID_LEARNINGS_TOKEN") or ""
    local = bool(url) and not str(url).startswith(("https://", "http://")) and not _remote_address(url)
    tmp = tempfile.mkdtemp(prefix="hz-askpass-")
    helper = None
    try:
        if token and not local:
            helper = os.path.join(tmp, "askpass.sh")
            with open(helper, "w") as fh:
                fh.write('#!/bin/sh\ncase "$1" in *sername*) echo "x-access-token";; *) echo "$HZ_PUSH_KEY";; esac\n')
            os.chmod(helper, 0o700)
        machine = None
        if not token and not local and t is not None and t.get("login") == "machine":
            machine = _machine_credentials(t.get("repo"))
        env = _env(helper, local=local, machine=machine)
        if helper:
            env["HZ_PUSH_KEY"] = token
        yield env, [token] if token else []
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _remote_address(url: str | None) -> bool:
    """An SSH address (``git@host:owner/name`` or ``ssh://``), not a folder."""
    import re

    u = str(url or "")
    return u.startswith("ssh://") or bool(re.match(r"^[\w.-]+@[\w.-]+:", u))


def _git(cwd: Path, env: dict, secrets: list[str], *args, timeout: int = GIT_TIMEOUT) -> str:
    from .. import redaction

    try:
        r = subprocess.run(["git", *args], cwd=str(cwd), env=env, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise GitFailed(args[0], -1, f"timed out after {timeout}s")
    if r.returncode != 0:
        failed = GitFailed(args[0], r.returncode,
                           redaction.scrub_text((r.stdout[-400:] + r.stderr)[-1200:], secrets=secrets)[-800:])
        refused = any(w in failed.output.lower() for w in ("protected branch", "pre-receive", "hook declined"))
        if env.get("HZ_MACHINE_LOGIN") and failed.auth and not refused:
            # This machine's credential helper may echo what it holds, and that
            # cannot be scrubbed by value: keep only what happened.
            failed = GitFailed(args[0], r.returncode,
                               "Git could not sign in with this machine's login (authentication failed).")
        raise failed
    return r.stdout


# -- snapshot ----------------------------------------------------------------------------
def snapshot(hub_dir: Path) -> dict:
    """Exactly what is approved now: learnings by path, and queued hub changes."""
    hid = hub_id(hub_dir)
    with ensure(hub_dir).connect() as c:
        rows = c.execute(sa.select(learnings).where(learnings.c.hub_id == hid, learnings.c.status == "approved",
                                                    learnings.c.joined_into.is_(None))
                         .order_by(learnings.c.id)).all()
    items: dict[str, list[view.Item]] = {}
    meta = []
    for r in rows:
        items.setdefault(r.path, []).append(view.Item(r.id, r.path, r.kind, r.find_text, r.new_text, r.revision,
                                                      r.title))
        meta.append({"kind": "learning", "id": r.id, "revision": r.revision, "digest": r.digest, "path": r.path})
    changes = []
    try:
        from ..hub_changes import service as hc

        for ch in hc.list_(hub_dir, status="queued", limit=None):
            changes.append(ch)
            meta.append({"kind": "hub_change", "id": ch["id"], "revision": ch["revision"], "digest": ch["digest"],
                         "path": ",".join(ch["paths"])})
    except Exception:  # noqa: BLE001 - learnings still publish
        logger.warning("publisher: could not read queued hub changes", exc_info=True)
    return {"learnings": items, "changes": changes, "meta": meta}


def _still_current(hub_dir: Path, snap: dict) -> bool:
    fresh = snapshot(hub_dir)
    key = lambda m: (m["kind"], m["id"], m["revision"], m["digest"])  # noqa: E731
    return sorted(map(key, fresh["meta"])) == sorted(map(key, snap["meta"]))


def _new_from_adds(rel: str, items: list) -> tuple[str | None, dict[int, str]]:
    """A new knowledge file made of the approved additions for a topic with no
    file, or None when there is nothing to write."""
    adds = [i for i in items if i.kind == "add"]
    body, st = view.apply("", adds)
    if not rel.startswith("knowledge/") or not body.strip():
        return None, st
    title = next((i.title for i in adds), PurePosixPath(rel).stem)
    return view.new_file_text(rel, title.removeprefix("Learned: "), body), st


def _holds(cur: bytes | None, text: str | None, items: list) -> bool:
    """The file holds ``text``, give or take the approved learnings for it. A
    file published with learnings on top of a change's text still holds that
    change. Whenever this is true, writing the learnings on the file and on
    ``text`` gives the same file, so nothing is lost by treating them as one."""
    from ..hub_changes.service import _sha

    if _sha(cur) == _sha(None if text is None else text.encode()):
        return True
    if cur is None or text is None or not items:
        return False
    try:
        have = cur.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return view.full_file(have, items)[0] == view.full_file(text, items)[0]


def compose(root: Path, snap: dict) -> tuple[dict[str, str | None], list[dict], list[dict]]:
    """The files to write under ``root`` (path -> text, None to delete), what was
    left out (needs review) and what changed.

    Approved hub changes go first, since each replaces whole files. The
    approved learnings are then written on top of that text, so one publish
    carries both."""
    from ..hub_changes.service import _sha

    learned: dict[str, list] = snap["learnings"]
    left_out, written = [], []
    # Oldest first, each on top of the one before: a second change to a file
    # was made on the first one's text, which the repository may not have yet.
    staged: dict[str, str | None] = {}
    approved: dict[str, list[tuple[int, str | None]]] = {}
    for ch in snap["changes"]:
        for f in ch.get("files") or []:
            approved.setdefault(f["path"], []).append((ch["id"], f.get("text")))
    for ch in sorted(snap["changes"], key=lambda c: c["id"]):
        ok = True
        planned: dict[str, str | None] = {}
        rides = False       # some file has its text only because an earlier waiting change writes it
        for f in ch.get("files") or []:
            items = learned.get(f["path"]) or []
            in_repo = f["path"] not in staged
            if in_repo:
                p = root / f["path"]
                cur = p.read_bytes() if p.is_file() else None
            else:
                text = staged[f["path"]]
                cur = None if text is None else text.encode()
            if _holds(cur, f.get("text"), items):       # this file already has the approved text
                rides = rides or not in_repo
                continue
            if _sha(cur) == f.get("base_sha") or (
                    in_repo and f.get("base_text") is not None and _holds(cur, f["base_text"], items)):
                planned[f["path"]] = f.get("text")
                continue
            # Not the text it was made on. The repository may already hold a
            # later approved change, made on top of this one: then this one is in.
            if in_repo and any(cid > ch["id"] and _holds(cur, text, items) for cid, text in approved[f["path"]]):
                continue
            ok = False
            break
        if not ok:
            left_out.append({"hub_change": ch["id"], "reason": "the file changed since it was approved"})
            continue
        staged.update(planned)
        # Nothing left to write and nothing waiting on an earlier change: it is
        # in the repository already (its pull request merged, or an earlier
        # attempt pushed it).
        written.append({"hub_change": ch["id"], "paths": [f["path"] for f in ch.get("files") or []],
                        "landed": not planned and not rides})
    # A file a change writes is exactly its approved text, unless a learning
    # changes it below.
    files: dict[str, str | None] = dict(staged)
    for rel, items in learned.items():
        if rel in staged:
            raw = staged[rel]
        else:
            p = root / rel
            raw = p.read_text(encoding="utf-8") if p.is_file() else None
        if raw is None:
            if not rel.startswith("knowledge/"):
                left_out.extend({"id": i.id, "reason": "the file is gone"} for i in items)
                continue
            text, st = _new_from_adds(rel, items)
            for i in items:
                if i.kind != "add":
                    left_out.append({"id": i.id, "reason": "the file is gone"})
            if text is not None:
                files[rel] = text
                written.extend({"id": i.id, "path": rel} for i in items if i.kind == "add" and st.get(i.id) == view.LIVE)
            continue
        new, st = view.full_file(raw, items)
        for i in items:
            if st.get(i.id) == view.NEEDS_REVIEW:
                left_out.append({"id": i.id, "reason": "the passage it changes is gone or appears more than once"})
            elif st.get(i.id) == view.LIVE:
                written.append({"id": i.id, "path": rel})
        if new != raw.replace("\r\n", "\n"):
            files[rel] = new
    return files, left_out, written


def check_diff(root: Path, files: dict[str, str | None], snap: dict, landed: frozenset[int] = frozenset()) -> None:
    """Only the snapshot's paths, and for a learning only the body changes.
    ``landed`` are hub changes whose text the files already hold: they write
    nothing now, so a learning may change their files again."""
    allowed_learning = set(snap["learnings"])
    # Several approved changes may name one file (a second made on top of the
    # first): what is written must be the exact text of one of them, or that
    # text with the approved learnings for the file on top.
    allowed_change: dict[str, list[str | None]] = {}
    for ch in snap["changes"]:
        if ch["id"] in landed:
            continue
        for f in ch.get("files") or []:
            allowed_change.setdefault(f["path"], []).append(f.get("text"))
    for rel, text in files.items():
        if rel in allowed_change:
            ok = text in allowed_change[rel]
            items = snap["learnings"].get(rel) or []
            if not ok and items:
                for t in allowed_change[rel]:
                    on_top = _new_from_adds(rel, items)[0] if t is None else view.full_file(t, items)[0]
                    if on_top is not None and text == on_top:
                        ok = True
                        break
            if not ok:
                raise ValueError(f"{rel}: not the approved text")
            continue
        if rel not in allowed_learning:
            raise ValueError(f"{rel}: not part of what was approved")
        p = root / rel
        if p.is_file() and text is not None:
            before = view.split_frontmatter(p.read_text(encoding="utf-8"))[0]
            after = view.split_frontmatter(text)[0]
            if before != after:
                raise ValueError(f"{rel}: the settings block would change")


def _message(snap: dict, attempt: int, written: list[dict]) -> str:
    n_l = sum(1 for w in written if "id" in w)
    n_c = sum(1 for w in written if "hub_change" in w and not w.get("landed"))
    parts = []
    if n_l:
        parts.append(f"{n_l} approved learning{'s' if n_l != 1 else ''}")
    if n_c:
        parts.append(f"{n_c} approved hub change{'s' if n_c != 1 else ''}")
    head = "Hubzoid: publish " + " and ".join(parts or ["approved learnings"])
    lines = [head, ""]
    for m in snap["meta"]:
        tag = "Learning" if m["kind"] == "learning" else "Hub-change"
        lines.append(f"Hubzoid-{tag}: {m['id']}@{m['revision']} {m['digest'][:23]}")
    lines.append(f"{TRAILER}: {hub_id_of(snap)}-{attempt}")
    return "\n".join(lines) + "\n"


def hub_id_of(snap: dict) -> str:
    return snap.get("hub", "hub")


def _write(root: Path, files: dict[str, str | None]) -> list[str]:
    paths = []
    for rel, text in files.items():
        p = root / rel
        if text is None:
            if p.exists():
                p.unlink()
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(f".{p.name}.hz-tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, p)
        paths.append(rel)
    return paths


# -- attempts ----------------------------------------------------------------------------
_running: set[str] = set()
_run_lock = threading.Lock()


def queue(hub_dir: Path, *, requested_by: str = "") -> int | None:
    """Ask for a publish. One waiting attempt at most; it runs in the background."""
    if not switches.on(hub_dir, "publishing"):
        return None
    if target(hub_dir)["mode"] == "none":
        # No Git folder: learnings are kept in the agent, which is fine. Nothing
        # to attempt, so nothing is recorded as Blocked (``run_now`` still says why).
        return None
    hid = hub_id(hub_dir)
    with ensure(hub_dir).begin() as c:
        row = c.execute(sa.select(publishes.c.id).where(publishes.c.hub_id == hid,
                                                        publishes.c.state == "queued")).first()
        pid = row.id if row else c.execute(publishes.insert().values(
            hub_id=hid, state="queued", requested_by=requested_by or None, created_at=now())).inserted_primary_key[0]
    _kick(hub_dir)
    return pid


def _kick(hub_dir: Path) -> None:
    if os.environ.get("HUBZOID_LEARNINGS_PUBLISH_SYNC") == "1":
        run_queued(hub_dir)
        return
    key = str(Path(hub_dir).resolve())
    with _run_lock:
        if key in _running:
            return
        _running.add(key)

    def go():
        try:
            run_queued(hub_dir)
        except Exception:  # noqa: BLE001
            logger.exception("publisher: background run failed")
        finally:
            with _run_lock:
                _running.discard(key)

    threading.Thread(target=go, name="hz-learnings-publish", daemon=True).start()


def run_queued(hub_dir: Path) -> dict | None:
    hid = hub_id(hub_dir)
    out = None
    for _ in range(5):
        with ensure(hub_dir).begin() as c:
            row = c.execute(sa.select(publishes).where(publishes.c.hub_id == hid, publishes.c.state == "queued")
                            .order_by(publishes.c.id).limit(1)).first()
            if row is None:
                return out
            n = c.execute(publishes.update().where(publishes.c.id == row.id, publishes.c.state == "queued")
                          .values(state="running", started_at=now())).rowcount
            if n != 1:
                continue
        out = _attempt(hub_dir, row.id, requested_by=row.requested_by or "")
    return out


def run_now(hub_dir: Path, *, actor: str, dry_run: bool = False) -> dict:
    """``hubzoid learnings publish``: run one attempt now (or show what it would write)."""
    if dry_run:
        snap = snapshot(hub_dir)
        snap["hub"] = hub_id(hub_dir)
        t = target(hub_dir)
        root = Path(hub_dir)
        files, left_out, written = compose(root, snap)
        return {"dry_run": True, "target": describe(hub_dir), "mode": t["mode"], "files": sorted(files),
                "left_out": left_out, "written": written}
    with ensure(hub_dir).begin() as c:
        pid = c.execute(publishes.insert().values(hub_id=hub_id(hub_dir), state="running", requested_by=actor,
                                                  created_at=now(), started_at=now())).inserted_primary_key[0]
    return _attempt(hub_dir, pid, requested_by=actor)


def _items(snap: dict, t: dict, left_out: list[dict], *, reached: bool) -> str:
    """What one attempt covered. When it reached the base branch (pushed there,
    committed, or nothing left to write) each learning it holds, apart from those
    left out, is marked saved for that destination: evidence ``is_saved`` reads."""
    left = {x["id"] for x in left_out if "id" in x}
    dest = destination(t)
    out = []
    for m in snap["meta"]:
        m = dict(m)
        if reached and m["kind"] == "learning":
            # Left out (the passage changed there): a newer "not saved" that
            # overrides an older save (saved_keys reads the newest).
            m.update(saved=m["id"] not in left, dest=dest)
        out.append(m)
    return json.dumps(out)


def _finish(hub_dir: Path, pid: int, state: str, *, branch_only: bool = False, **values) -> dict:
    _saved_cache.pop(str(Path(hub_dir).resolve()), None)
    with ensure(hub_dir).begin() as c:
        c.execute(publishes.update().where(publishes.c.id == pid).values(state=state, finished_at=now(), **values))
        r = c.execute(sa.select(publishes).where(publishes.c.id == pid)).first()
    detail = {"state": state}
    if values.get("commit_sha"):
        detail["commit"] = values["commit_sha"]
    if values.get("problem"):
        detail["problem"] = values["problem"][:300]
    # A push to the publish branch is out for review, not in the files yet.
    action = "publish_branch" if state == "pushed" and branch_only else f"publish_{state}"
    sha = values.get("commit_sha")
    if state == "pushed" and branch_only and sha and sha in _unchanged:
        _unchanged.discard(sha)
        return public(r)      # the branch already held all of this: nothing new to tell
    activity.record(hub_dir, actor="hubzoid", via="publisher", action=action, kind="publish",
                    target=pid, detail=detail)
    return public(r)


def public(r) -> dict:
    return {"id": r.id, "state": r.state, "target": r.target, "branch": r.branch, "commit_sha": r.commit_sha,
            "items": json.loads(r.items_json) if r.items_json else [], "problem": r.problem,
            "requested_by": r.requested_by, "started_at": r.started_at, "finished_at": r.finished_at,
            "created_at": r.created_at}


def _attempt(hub_dir: Path, pid: int, *, requested_by: str) -> dict:
    hub_dir = Path(hub_dir).resolve()
    t = target(hub_dir)
    try:
        if shutil.which("git") is None:
            return _finish(hub_dir, pid, "blocked", target="none",
                           problem="Git is not installed where this hub runs, so nothing can be published. "
                                   "Approved learnings keep working from the database. Install git "
                                   "(the Hubzoid image has it from 2.2.0).")
        if t["mode"] == "none":
            return _finish(hub_dir, pid, "blocked", target="none",
                           problem="The hub folder is not a Git repository, so there is nowhere to publish. "
                                   "Approved learnings keep working from the database. Run git init in the hub "
                                   "folder, or set HUBZOID_LEARNINGS_REPO on a hub built into an image.")
        if t["mode"] == "local":
            return _local(hub_dir, pid, t)
        return _push(hub_dir, pid, t)
    except _TakenOver:
        logger.warning("publisher: attempt %s was closed as abandoned while it ran; it stops here", pid)
        with ensure(hub_dir).connect() as c:
            return public(c.execute(sa.select(publishes).where(publishes.c.id == pid)).first())
    except GitFailed as exc:
        state = "blocked" if exc.auth else "failed"
        problem = ("Hubzoid may not push to this repository: " if exc.auth else "") + str(exc)[:900]
        if "cannot lock ref" in exc.output or "directory file conflict" in exc.output:
            # Git keeps branch names like folders: `a` and `a/b` can't both exist.
            state = "blocked"
            problem = (f"The repository already has a branch whose name is in the way of {publish_branch(t)} "
                       "(Git can't have both `a` and `a/b`). Delete or rename that branch, or set another "
                       "learning.publish_branch in hubzoid.yaml.")
        return _finish(hub_dir, pid, state, target=_safe_url(t.get("url")) or t["mode"], problem=problem)
    except Exception as exc:  # noqa: BLE001
        logger.exception("publisher: attempt %s failed", pid)
        return _finish(hub_dir, pid, "failed", target=_safe_url(t.get("url")) or t["mode"], problem=str(exc)[:900])


def _local(hub_dir: Path, pid: int, t: dict) -> dict:
    """No remote: a local commit of only these files, when they have no local changes."""
    from ..hub_changes.service import write_lock

    top = Path(t["repo"])
    sub = t["subdir"]
    with write_lock(hub_dir), _repo_lock(top), _git_session(None) as (env, secrets):
        _beat(hub_dir, pid)      # the wait for the locks may have been long
        snap = snapshot(hub_dir)
        snap["hub"] = hub_id(hub_dir)
        files, left_out, written = compose(hub_dir, snap)
        done = [w for w in written if w.get("landed")]     # already in the files: marked once this attempt ends
        landed = frozenset(w["hub_change"] for w in done)
        written = [w for w in written if not w.get("landed")]
        if not files:
            _mark_changes_applied(hub_dir, snap, done, None)
            return _finish(hub_dir, pid, "nothing", target="local", items_json=_items(snap, t, left_out, reached=True),
                           problem=_left(left_out))
        rels = [f"{sub}/{r}" if sub else r for r in files]
        dirty = _git(top, env, secrets, "status", "--porcelain", "--", *rels).strip()
        if dirty:
            return _finish(hub_dir, pid, "blocked", target="local",
                           problem="These files have local changes that are not committed: "
                                   + ", ".join(sorted(files)) + ". Commit or discard them, then publish again.")
        check_diff(hub_dir, files, snap, landed)
        if not _still_current(hub_dir, snap):
            return _requeue(hub_dir, pid)
        _write(hub_dir, files)
        _git(top, env, secrets, "add", "-A", "--", *rels)
        _git(top, env, secrets, "commit", "-q", "-m", _message(snap, pid, written), "--", *rels)
        sha = _git(top, env, secrets, "rev-parse", "HEAD").strip()
    _mark_changes_applied(hub_dir, snap, done, None)
    _mark_changes_applied(hub_dir, snap, written, sha)
    view.invalidate(hub_dir)
    return _finish(hub_dir, pid, "committed", target="local", branch=t.get("branch"), commit_sha=sha,
                   items_json=_items(snap, t, left_out, reached=True), problem=_left(left_out))


def _push(hub_dir: Path, pid: int, t: dict) -> dict:
    url, branch, sub = t["url"], t["branch"] or "main", t["subdir"]
    pub = publish_branch(t) if _by_pull_request(t) else None
    tmp = Path(tempfile.mkdtemp(prefix="hz-publish-"))
    try:
        with _git_session(url, t) as (env, secrets):
            for attempt in range(5):
                _beat(hub_dir, pid)
                snap = snapshot(hub_dir)
                snap["hub"] = hub_id(hub_dir)
                work = tmp / f"w{attempt}"
                _git(tmp, env, secrets, "clone", "-q", "--no-tags", "--single-branch", "--branch", branch, url,
                     str(work))
                root = work / sub if sub else work
                if not (root / "AGENTS.md").is_file():
                    where = f"folder {sub}" if sub else "the top folder"
                    return _finish(hub_dir, pid, "blocked", target=_safe_url(url),
                                   problem=f"{where[0].upper() + where[1:]} of the repository is not this agent (it has "
                                           "no AGENTS.md), so nothing was written. Set HUBZOID_LEARNINGS_SUBDIR "
                                           "to the agent's folder in the repository.")
                # With a publish branch: always main plus what is waiting, worked
                # out fresh each run, so a retire or a change merged meanwhile is
                # reflected there too.
                files, left_out, written = compose(root, snap)
                # A change the branch already holds (its pull request merged) is
                # done. It is marked once this attempt ends, so the snapshot
                # stays what was approved until then.
                done = [w for w in written if w.get("landed")]
                landed = frozenset(w["hub_change"] for w in done)
                written = [w for w in written if not w.get("landed")]
                if not files:
                    _mark_changes_applied(hub_dir, snap, done, None)
                    sha = None
                    if pub:
                        # Nothing differs from main: the publish branch follows main
                        # (a learning retired before its merge leaves it).
                        sha = _push_publish_branch(work, env, secrets, pub, only_if_exists=True)
                    # Nothing differs from the base branch: what is approved is there
                    # (a pull request merged, or an earlier push whose follow was
                    # skipped). The hub's own folder follows it.
                    ff = _fast_forward(hub_dir, t)
                    return _finish(hub_dir, pid, "nothing", target=_safe_url(url), branch=pub or branch,
                                   commit_sha=sha, items_json=_items(snap, t, left_out, reached=True),
                                   problem="; ".join(x for x in (_left(left_out), ff) if x) or None)
                check_diff(root, files, snap, landed)
                rels = _write(root, files)
                rels = [f"{sub}/{r}" if sub else r for r in rels]
                _git(work, env, secrets, "add", "-A", "--", *rels)
                message = _message(snap, pid, written)
                _git(work, env, secrets, "commit", "-q", "-m", message)
                if not _still_current(hub_dir, snap):
                    return _requeue(hub_dir, pid)
                _beat(hub_dir, pid)      # still this worker's attempt, right before it pushes
                try:
                    if pub:
                        sha = _push_publish_branch(work, env, secrets, pub)
                    else:
                        _git(work, env, secrets, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
                        sha = _git(work, env, secrets, "rev-parse", "HEAD").strip()
                except GitFailed as exc:
                    if exc.auth and not pub and t["publish"] == "auto" and attempt < 4:
                        # The branch does not take a push from Hubzoid (a protected
                        # branch): publish through a pull request instead. If Hubzoid
                        # may not push at all, that push is refused too and the
                        # attempt is Blocked.
                        pub = publish_branch(t)
                        continue
                    if exc.stale and not exc.auth and attempt < 4:
                        continue   # another commit landed: start again from a fresh clone
                    raise
                break
        _mark_changes_applied(hub_dir, snap, done, None)
        problem = _left(left_out)
        where = _safe_url(url)
        if pub:
            # With a publish branch the changes are not in main until the pull
            # request merges: they stay queued, and every attempt includes them again.
            link, note = _pull_request(t, pub, branch, message, env=env)
            where = link or where
            problem = "; ".join(x for x in (problem, note) if x)
        else:
            _mark_changes_applied(hub_dir, snap, written, sha)
            ff = _fast_forward(hub_dir, t)
            if ff:
                problem = "; ".join(x for x in (problem, ff) if x)
        view.invalidate(hub_dir)
        return _finish(hub_dir, pid, "pushed", target=where, branch=pub or branch, commit_sha=sha,
                       items_json=_items(snap, t, left_out, reached=not pub), problem=problem or None,
                       branch_only=bool(pub))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class _TakenOver(Exception):
    """The attempt is no longer this worker's: ``recover`` closed it."""


def _beat(hub_dir: Path, pid: int) -> None:
    """Note that this attempt is still being worked on (see ``recover``). Raises
    when the attempt is no longer running: it was closed as abandoned, and the
    attempt queued in its place does the work."""
    with ensure(hub_dir).begin() as c:
        n = c.execute(publishes.update().where(publishes.c.id == pid, publishes.c.state == "running")
                      .values(started_at=now())).rowcount
    if n != 1:
        raise _TakenOver(pid)


# -- the pull request ----------------------------------------------------------------------
def _github_repo(url: str | None) -> str | None:
    """``owner/name`` for a github.com address (HTTPS or SSH), else None."""
    import re

    u = (url or "").strip()
    m = (re.match(r"https://(?:[^/@]*@)?github\.com/([^/]+)/([^/]+?)(?:\.git)?/?$", u)
         or re.match(r"(?:ssh://)?[\w.-]+@github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$", u))
    return f"{m.group(1)}/{m.group(2)}" if m else None


def _api_url() -> str:
    return (os.environ.get("HUBZOID_GITHUB_API_URL") or "https://api.github.com").rstrip("/")


def _machine_token(repo: str, env: dict | None) -> str:
    """The key this machine's own Git login holds for github.com, asked from its
    credential helper for exactly this repository. Only for the real GitHub API
    (or a test one on this machine), never logged, never kept."""
    from urllib.parse import urlparse

    api = urlparse(_api_url())
    if not env or not (api.hostname == "api.github.com" or api.hostname in ("127.0.0.1", "localhost", "::1")):
        return ""
    host = "github.com" if api.hostname == "api.github.com" else f"{api.hostname}:{api.port}" if api.port else api.hostname
    proto = "https" if api.hostname == "api.github.com" else api.scheme
    try:
        # From the file system's root: no repository's own settings apply.
        r = subprocess.run(["git", "credential", "fill"], capture_output=True, text=True, timeout=20, env=env,
                           cwd=os.path.abspath(os.sep),
                           input=f"protocol={proto}\nhost={host}\npath={repo}.git\n\n")
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if r.returncode != 0:
        return ""
    for line in r.stdout.splitlines():
        if line.startswith("password="):
            return line.split("=", 1)[1].strip()
    return ""


def _pull_request(t: dict, pub: str, base: str, message: str, *, env: dict | None = None
                  ) -> tuple[str | None, str | None]:
    """Open the pull request for the publish branch when there is none, and label
    it so the repository's own automation can recognise it. GitHub only, with the
    push key or, on the hub's own checkout, this machine's own Git login. Returns
    its link, or a note saying what a person does. Never raises: the branch is
    pushed either way. Merging is the repository's job."""
    repo = _github_repo(t.get("url"))
    if not repo:
        return None, None      # another host: the branch is ready for a person
    token = os.environ.get("HUBZOID_LEARNINGS_TOKEN") or ""
    if not token and t.get("login") == "machine":
        token = _machine_token(repo, env)
    if not token:
        return None, (f"Branch {pub} is pushed. Open the pull request: "
                      f"https://github.com/{repo}/compare/{base}...{pub}?expand=1")
    import httpx

    api = _api_url()
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "hubzoid"}
    owner = repo.split("/")[0]
    title = message.splitlines()[0]
    if t.get("subdir"):
        title += f" ({t['subdir']})"
    body = ("Hubzoid opened this pull request. It holds what was approved in the agent and is waiting to "
            f"reach `{base}`: approved learnings, approved hub changes and files written by scheduled tasks.\n\n"
            "Hubzoid keeps the branch up to date, so there is nothing to edit here. Merge it, then deploy.\n")
    try:
        with httpx.Client(base_url=api, headers=headers, timeout=20) as c:
            r = c.get(f"/repos/{repo}/pulls", params={"head": f"{owner}:{pub}", "base": base, "state": "open"})
            r.raise_for_status()
            found = r.json()
            if found:
                return found[0].get("html_url"), None
            r = c.post(f"/repos/{repo}/pulls", json={"title": title, "head": pub, "base": base, "body": body})
            r.raise_for_status()
            pr = r.json()
            try:
                c.post(f"/repos/{repo}/issues/{pr['number']}/labels", json={"labels": [PR_LABEL]}).raise_for_status()
            except Exception:  # noqa: BLE001 - the pull request is open; the label is a convenience
                logger.warning("publisher: could not label pull request %s", pr.get("html_url"))
            return pr.get("html_url"), None
    except Exception as exc:  # noqa: BLE001
        from .. import redaction

        why = redaction.scrub_text(str(exc), secrets=[token])[:200]
        logger.warning("publisher: could not open the pull request for %s: %s", pub, why)
        return None, f"Branch {pub} is pushed, but the pull request could not be opened ({why}). Open it by hand."


# Commits a publish-branch push found already in place, so the attempt is not
# told again in History (a check every few hours while a pull request waits).
_unchanged: set[str] = set()


def _push_publish_branch(work: Path, env: dict, secrets: list[str], pub: str, *,
                         only_if_exists: bool = False) -> str | None:
    """The publish branch holds main plus what is waiting. When it already exists,
    the new tree is committed on top of it as a normal merge, so the push never
    needs force; a person merges it into main. Nothing is pushed when the
    branch already holds that tree."""
    new = _git(work, env, secrets, "rev-parse", "HEAD").strip()
    try:
        _git(work, env, secrets, "fetch", "-q", "origin", f"refs/heads/{pub}:refs/remotes/origin/{pub}")
        old = _git(work, env, secrets, "rev-parse", f"refs/remotes/origin/{pub}").strip()
    except GitFailed:
        old = ""
    if not old and only_if_exists:
        return None
    if old:
        tree = _git(work, env, secrets, "rev-parse", "HEAD^{tree}").strip()
        if _git(work, env, secrets, "rev-parse", f"{old}^{{tree}}").strip() == tree:
            _unchanged.add(old)       # already held: nothing new went out for review
            return old
        msg = _git(work, env, secrets, "log", "-1", "--format=%B", "HEAD")
        new = _git(work, env, secrets, "commit-tree", tree, "-p", old, "-p", new, "-m", msg).strip()
    _git(work, env, secrets, "push", "-q", "origin", f"{new}:refs/heads/{pub}")
    return new


def _fast_forward(hub_dir: Path, t: dict) -> str | None:
    """Move the hub's own folder to the published commit, only by a plain
    fast-forward and only when its worktree is clean."""
    if not t.get("repo") or not t.get("remote"):
        return None
    from ..hub_changes.service import write_lock

    top = Path(t["repo"])
    with write_lock(hub_dir), _repo_lock(top), _git_session(t["url"], t) as (env, secrets):
        try:
            if _git(top, env, secrets, "status", "--porcelain", "--untracked-files=no").strip():
                return "The hub folder has local changes, so it was not moved to the published commit."
            # The address this attempt pushed to (with a token, the HTTPS form of
            # an SSH remote), not the remote's name.
            _git(top, env, secrets, "fetch", "-q", t["url"], t["branch"])
            _git(top, env, secrets, "merge", "-q", "--ff-only", "FETCH_HEAD")
        except GitFailed as exc:
            return f"The hub folder was not moved to the published commit: {exc.output[:200]}"
    return None


def _requeue(hub_dir: Path, pid: int) -> dict:
    out = _finish(hub_dir, pid, "failed", problem="What is approved changed during the attempt. It runs again.")
    queue(hub_dir, requested_by="hubzoid")
    return out


def _left(left_out: list[dict]) -> str | None:
    if not left_out:
        return None
    return "Left out, needs review: " + ", ".join(
        (f"#{x['id']}" if "id" in x else f"hub change #{x['hub_change']}") + f" ({x['reason']})" for x in left_out)


def _mark_changes_applied(hub_dir: Path, snap: dict, written: list[dict], sha: str | None) -> None:
    done = {w["hub_change"] for w in written if "hub_change" in w}
    if not done:
        return
    try:
        from ..hub_changes import service as hc

        for cid in done:
            hc.mark_published(hub_dir, cid, sha)
    except Exception:  # noqa: BLE001
        logger.exception("publisher: could not mark hub changes applied")


@contextlib.contextmanager
def _repo_lock(top: Path):
    from .. import _file_lock

    git_dir = Path(_plain(top, "rev-parse", "--absolute-git-dir") or (top / ".git"))
    path = git_dir / "hubzoid-publish.lock"
    with open(path, "a+b") as fh:
        _file_lock.lock(fh)
        try:
            yield
        finally:
            _file_lock.unlock(fh)


# -- status and recovery -----------------------------------------------------------------
def attempts(hub_dir: Path, limit: int = 20) -> list[dict]:
    with ensure(hub_dir).connect() as c:
        rows = c.execute(sa.select(publishes).where(publishes.c.hub_id == hub_id(hub_dir))
                         .order_by(publishes.c.id.desc()).limit(limit)).all()
    return [public(r) for r in rows]


def last_finished(hub_dir: Path) -> dict | None:
    with ensure(hub_dir).connect() as c:
        r = c.execute(sa.select(publishes).where(publishes.c.hub_id == hub_id(hub_dir),
                                                 publishes.c.state.notin_(("queued", "running")))
                      .order_by(publishes.c.id.desc()).limit(1)).first()
    return public(r) if r else None


def hosted(t: dict) -> bool:
    """Publishing goes to a repository this copy is not a checkout of (a hub built
    into an image, ``HUBZOID_LEARNINGS_REPO``): the files here lag behind it."""
    return t["mode"] == "push" and not t.get("remote")


def kept(hub_dir: Path, t: dict | None = None) -> bool:
    """Learnings stay in the agent only: publishing is off, or the hub folder is
    not a Git repository. That is a choice, not a problem."""
    if not switches.on(hub_dir, "publishing"):
        return True
    return (t or target(hub_dir, cached=True))["mode"] == "none"


def blocked(hub_dir: Path) -> bool:
    """The last attempt could not save. Never when there is nowhere to save to."""
    try:
        if kept(hub_dir):
            return False
        last = last_finished(hub_dir)
    except Exception:  # noqa: BLE001
        return False
    return bool(last and last["state"] in ("blocked", "failed"))


SAVED_CACHE_SECONDS = 5
SAVED_LOOKBACK = 200
_saved_cache: dict[str, tuple[float, str, frozenset]] = {}


def saved_keys(hub_dir: Path, *, fresh: bool = False) -> frozenset:
    """``(id, revision, digest)`` of every learning a recent attempt saved to the
    destination publishing goes to now: recorded per item by ``_items``. Rows from
    before 2.2.1 carry no such mark and never count."""
    key = str(Path(hub_dir).resolve())
    t = target(hub_dir, cached=not fresh)
    if not hosted(t):
        # The copy here is the hub's own checkout: its files say what is saved.
        return frozenset()
    dest = destination(t)
    hit = _saved_cache.get(key)
    if not fresh and hit and hit[0] > time.monotonic() and hit[1] == dest:
        return hit[2]
    out = set()
    with ensure(hub_dir).connect() as c:
        rows = c.execute(sa.select(publishes.c.items_json).where(
            publishes.c.hub_id == hub_id(hub_dir), publishes.c.state.in_(("pushed", "committed", "nothing")),
            publishes.c.items_json.is_not(None)).order_by(publishes.c.id.desc()).limit(SAVED_LOOKBACK)).all()
    seen = set()
    for (raw,) in rows:          # newest first: the newest observation of each learning counts
        try:
            items = json.loads(raw)
        except ValueError:
            continue
        for m in items:
            if m.get("dest") != dest or m.get("kind") != "learning" or "saved" not in m:
                continue
            k = (m["id"], m.get("revision"), m.get("digest"))
            if k in seen:
                continue
            seen.add(k)
            if m["saved"] is True:
                out.add(k)
    got = frozenset(out)
    _saved_cache[key] = (time.monotonic() + SAVED_CACHE_SECONDS, dest, got)
    return got


def is_saved(hub_dir: Path, ch: dict, *, fresh: bool = False) -> bool:
    """This revision of the learning reached the files publishing writes to, even
    when the copy this process reads (a hub built into an image) does not show it yet."""
    try:
        return (ch["id"], ch.get("revision"), ch.get("digest")) in saved_keys(hub_dir, fresh=fresh)
    except Exception:  # noqa: BLE001 - a status line, never an error
        logger.debug("publisher: could not read saved evidence", exc_info=True)
        return False


def status(hub_dir: Path) -> dict:
    t = target(hub_dir)
    waiting = 0
    saved = saved_keys(hub_dir)
    for rel, items in view.all_approved(hub_dir).items():
        try:
            from .service import file_body

            body = file_body(hub_dir, rel)
            st = view.apply(body or "", items)[1] if body is not None else {i.id: view.LIVE for i in items}
            meta = {i.id: i for i in items}
            for iid, s in st.items():
                if s != view.LIVE:
                    continue
                i = meta.get(iid)
                if i is not None and any(k[0] == iid and k[1] == i.revision for k in saved):
                    continue
                waiting += 1
        except Exception:  # noqa: BLE001
            continue
    changes = 0
    if t["mode"] != "none" and switches.on(hub_dir, "publishing"):
        try:
            from ..hub_changes import service as hc

            changes = len(hc.list_(hub_dir, status="queued", limit=None))
        except Exception:  # noqa: BLE001
            changes = 0
    last = last_finished(hub_dir)
    # What is approved sits on a publish branch until someone (or the
    # repository's own automation) merges it: say so, with the pull request.
    merge = None
    if t["mode"] == "push" and last and last["state"] == "pushed" and last.get("branch") \
            and last["branch"] != (t.get("branch") or "main"):
        link = last.get("target") or ""
        merge = {"branch": last["branch"], "into": t.get("branch") or "main",
                 "pull_request": link if "/pull/" in link else None}
    is_kept = kept(hub_dir, t)
    return {"on": switches.on(hub_dir, "publishing"), "where": describe(hub_dir, t), "mode": t["mode"],
            "login": t.get("login"), "kept": is_kept,
            "branch": (publish_branch(t) if t["mode"] == "push" and _by_pull_request(t) else t.get("branch")),
            "waiting": waiting + changes, "waiting_learnings": waiting, "waiting_changes": changes,
            "waiting_for_merge": merge, "stuck": (not is_kept) and bool(last and last["state"] in ("blocked", "failed")),
            "last": last, "push_setting_ignored": bool(os.environ.get("HUBZOID_HUB_CHANGES_PUSH"))
            and switches.on(hub_dir, "publishing")}


def outcome_line(o: dict) -> str:
    """One plain line for a finished attempt (the CLI, logs)."""
    state, branch, where = o.get("state"), o.get("branch"), o.get("target") or ""
    problem = f" Note: {o['problem']}" if o.get("problem") else ""
    if state == "pushed" and "/pull/" in where:
        return f"Pushed to branch {branch}. It reaches the files when this pull request is merged: {where}{problem}"
    if state == "pushed":
        return f"Pushed to {where}, branch {branch} ({(o.get('commit_sha') or '')[:10]}).{problem}"
    if state == "committed":
        return f"Committed here ({(o.get('commit_sha') or '')[:10]}).{problem}"
    if state == "nothing":
        return f"Nothing new to write.{problem}"
    if state == "blocked":
        return f"Blocked: {o.get('problem') or 'no reason recorded'}"
    return f"{state}: {o.get('problem') or ''}".strip()


def retry_waiting(hub_dir: Path, *, every: float = 6 * 3600) -> int | None:
    """Queue an attempt when a hub change is still waiting and nothing has run
    for a while. Nothing watches the repository, so this is how a change whose
    pull request merged is marked done, and how one made on top of it follows."""
    if not switches.on(hub_dir, "publishing") or target(hub_dir)["mode"] != "push":
        return None
    hid = hub_id(hub_dir)
    with ensure(hub_dir).connect() as c:
        last = c.execute(sa.select(publishes).where(publishes.c.hub_id == hid)
                         .order_by(publishes.c.id.desc()).limit(1)).first()
    if last is None or last.state not in ("pushed", "nothing") or (last.finished_at or 0) > now() - every:
        return None
    from ..hub_changes import service as hc

    # Something waits on a pull request: a queued hub change, or learnings on the
    # publish branch. The next attempt sees whether it merged and marks it saved.
    on_branch = last.state == "pushed" and last.branch and last.branch != (target(hub_dir)["branch"] or "main")
    if not on_branch and not hc.list_(hub_dir, status="queued", limit=1) \
            and not status(hub_dir)["waiting_learnings"]:
        # Nothing waits. (Learnings still waiting after a save that worked: the
        # hub's folder did not follow, or they were saved before 2.2.1 marked
        # saves. Another try writes them or confirms they are there.)
        return None
    return queue(hub_dir, requested_by="hubzoid")


def recover(hub_dir: Path, *, abandoned_after: float = ABANDONED_AFTER) -> None:
    """An attempt left running with no process behind it is checked against the
    remote by its trailer, so a push that landed is recorded once and never
    repeated. Only an abandoned attempt is taken: one this process is running,
    or another copy of the hub noted as live in the last 15 minutes, is left alone."""
    hid = hub_id(hub_dir)
    with ensure(hub_dir).connect() as c:
        rows = c.execute(sa.select(publishes).where(
            publishes.c.hub_id == hid, publishes.c.state == "running",
            sa.or_(publishes.c.started_at.is_(None), publishes.c.started_at < now() - abandoned_after))).all()
    for r in rows:
        # Take it only if nobody noted progress since it was read.
        with ensure(hub_dir).begin() as c:
            took = c.execute(publishes.update().where(
                publishes.c.id == r.id, publishes.c.state == "running",
                publishes.c.started_at.is_(None) if r.started_at is None else publishes.c.started_at == r.started_at)
                .values(started_at=now())).rowcount
        if took != 1:
            continue
        found, on_branch = None, False
        t = target(hub_dir)
        if t["mode"] == "push":
            tmp = Path(tempfile.mkdtemp(prefix="hz-recover-"))
            try:
                with _git_session(t["url"], t) as (env, secrets):
                    # The commit is on the branch itself, or on the publish branch
                    # (set, or fallen back to when the push was refused).
                    for n, b in enumerate((t["branch"] or "main", publish_branch(t))):
                        try:
                            _git(tmp, env, secrets, "clone", "-q", "--bare", "--single-branch", "--branch", b,
                                 t["url"], str(tmp / f"r{n}"))
                            found = _git(tmp / f"r{n}", env, secrets, "log", "-1", "--format=%H",
                                         f"--grep={TRAILER}: {hid}-{r.id}", b).strip() or None
                        except GitFailed:
                            found = None
                        if found:
                            on_branch = n == 1
                            break
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        elif t["mode"] == "local":
            found = _plain(Path(t["repo"]), "log", "-1", "--format=%H", f"--grep={TRAILER}: {hid}-{r.id}") or None
        if found:
            _finish(hub_dir, r.id, "pushed" if t["mode"] == "push" else "committed", commit_sha=found,
                    problem="Recorded after a restart: the commit had landed.",
                    **({"branch": publish_branch(t)} if on_branch else {}), branch_only=on_branch)
        else:
            _finish(hub_dir, r.id, "failed", problem="Interrupted by a restart. It runs again.")
            queue(hub_dir, requested_by="hubzoid")
    if switches.on(hub_dir, "publishing"):
        with ensure(hub_dir).connect() as c:
            q = c.execute(sa.select(publishes.c.id).where(publishes.c.hub_id == hid,
                                                          publishes.c.state == "queued")).first()
        if q:
            _kick(hub_dir)
