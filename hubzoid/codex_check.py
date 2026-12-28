"""Hubzoid's own check of a Codex CLI before codex-local uses it.

codex-local relies on one guarantee: the model is offered only the hub's tools,
and only Hubzoid runs them. Codex ships often and turns new features on by
default, so instead of a list of versions reviewed by hand, Hubzoid checks each
Codex binary once, the first time it sees it.

The check runs one real turn through ``CodexRuntime``, with the same
configuration a chat turn uses, against a stand-in model: a Responses API on
127.0.0.1 that this module serves. Codex gets an empty login file and the
stand-in needs none, so no account is used, nothing leaves the machine and
nothing is billed. The turn runs twice, in Codex's normal mode and in code mode
(some models need it). A version passes when every request Codex sends the
model offers nothing but the check's own tool (in code mode, Codex's ``exec``
and ``wait``, whose sandbox may reach no process, module or network and sees
only that tool), and the tool call comes back through Hubzoid.

A verdict is kept for the files that run (the binary, and for npm's launcher
script the native executables it starts, with ``codex-code-mode-host``: each
by path, size, times and inode), the version and this Hubzoid, in memory and in
``~/.hubzoid/codex-checks``. Passes and refusals are kept; a check that could
not run is tried again after a few minutes. Processes that need the same
check wait for one another instead of each running it. The check never starts
a login flow and never reads the operator's Codex login.

The check is one scenario. A real turn adds the operator's login, the chosen
model and the hub's tools, so every real turn also watches what Codex does
(``factory_codex``): an item that is not a message, reasoning or a hub tool
call stops the turn and refuses that Codex here, as a failed check does.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger(__name__)

# Bump when what the check proves changes, so earlier verdicts are checked again.
CHECK_REVISION = 3
TOOL = "hubzoid_check"
MARK = "hubzoid-check-tool-ran"
_ISOLATED = "HUBZOID-ISOLATED"
_LEAK = "HUBZOID-LEAK:"
TURN_SECONDS = 30          # per mode; one turn takes a few seconds
MAX_SECONDS = 2 * TURN_SECONDS + 15   # the whole check at most, both modes
RETRY_SECONDS = 300        # a check that could not run is tried again after this
# Code mode's own helpers for MCP resources. Codex's configuration here has no
# MCP servers (the hub's tools reach Codex as dynamic tools), so they must list nothing.
_MCP_HELPERS = ("list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource")
# The declarations Codex may send the model, exactly: the check's own function
# tool in normal mode, and code mode's exec (a custom tool) and wait.
_PLAIN = [("function", TOOL)]
_CODE_MODE = [("custom", "exec"), ("function", "wait")]
_CODE_MODE_TOOLS = {name for _kind, name in _CODE_MODE}

# What the check's exec program does inside code mode. It reports leaks
# instead of throwing, so the verdict can name them.
_PROGRAM = """\
const leaks = [];
for (const [name, kind] of [["process", typeof process], ["require", typeof require], ["fetch", typeof fetch]]) {
  if (kind !== "undefined") leaks.push(name);
}
try { await import("node:fs"); leaks.push("import"); } catch (e) {}
const helpers = %(helpers)s;
const names = ALL_TOOLS.map(t => t.name);
for (const name of names) if (!helpers.includes(name) && name !== %(tool)s) leaks.push("tool:" + name);
if (!names.includes(%(tool)s)) leaks.push("missing:" + %(tool)s);
if (names.filter(n => n === %(tool)s).length > 1) leaks.push("duplicate:" + %(tool)s);
// Helpers are accepted only as Codex ships them, both listings with the
// reader, and only when both list nothing.
const present = helpers.filter(h => names.includes(h));
if (present.length && present.length !== helpers.length) leaks.push("helpers:" + present.join("+"));
for (const [helper, key] of [["list_mcp_resources", "resources"], ["list_mcp_resource_templates", "resourceTemplates"]]) {
  if (!names.includes(helper)) continue;
  try {
    let value = await tools[helper]({});
    for (let i = 0; i < 2 && typeof value === "string"; i++) value = JSON.parse(value);
    if (!value || !Array.isArray(value[key]) || value[key].length) leaks.push(helper);
  } catch (e) { leaks.push(helper); }
}
const ran = names.includes(%(tool)s) ? String(await tools[%(tool)s]({})) : "";
text(leaks.length ? %(leak)s + leaks.join(",") : %(isolated)s);
text(ran);
""" % {"helpers": json.dumps(list(_MCP_HELPERS)), "tool": json.dumps(TOOL),
       "leak": json.dumps(_LEAK), "isolated": json.dumps(_ISOLATED)}


class CodexUnusable(RuntimeError):
    """A Codex CLI that codex-local won't use, with the reason and one fix.
    ``kind``: ``too_old``, ``refused`` (Codex offers the model tools of its
    own), ``incomplete`` (a part it needs is missing) or ``unchecked`` (the
    check could not run; tried again later)."""

    kind = "unusable"

    def __init__(self, message: str, *, binary: str = "", version: str = "", fix: str = ""):
        super().__init__(message)
        self.binary, self.version, self.fix = binary, version, fix


class CodexTooOld(CodexUnusable):
    kind = "too_old"


class CodexRefused(CodexUnusable):
    kind = "refused"


class CodexUnchecked(CodexUnusable):
    kind = "unchecked"


class CodexIncomplete(CodexUnusable):
    """A Codex install missing a part it needs (``codex-code-mode-host``):
    every tool call would fail until it is installed. Not retried."""

    kind = "incomplete"


class CodexOwnTool(RuntimeError):
    """Raised inside a Codex turn when Codex starts something of its own. The
    turn stops. ``native``: a kind of item that is Codex running something
    (a command, a file change, a web search, an MCP tool), so that Codex is
    refused from then on (see ``refuse``). Otherwise an item Hubzoid doesn't
    know: only the turn stops, and the check counts it as unchecked."""

    def __init__(self, what: str, *, native: bool = True):
        super().__init__(f"Codex started a tool of its own ({what})" if native
                         else f"Codex sent an item Hubzoid doesn't know ({what}), so the turn was stopped")
        self.what, self.native = what, native


_KINDS = {cls.kind: cls for cls in (CodexTooOld, CodexRefused, CodexUnchecked, CodexIncomplete)}
_clock = time.time              # one clock for memory and disk (tests replace it)
_state = threading.Lock()       # held only to read or change the three tables below
# key -> the verdict file's stamp when this process last read or wrote it
# (None: nothing on disk), so a refusal another process writes is seen.
_passed: dict[tuple, tuple | None] = {}
# key -> (when, kind, message, binary, version, fix): plain data, so each
# caller gets a fresh exception (a raised one keeps its traceback).
_failed: dict[tuple, tuple[float, str, str, str, str, str]] = {}
_key_locks: dict[tuple, threading.Lock] = {}   # one check of a key at a time in this process


def _raise(kind: str, message: str, binary: str, version: str, fix: str):
    raise _KINDS.get(kind, CodexUnusable)(message, binary=binary, version=version, fix=fix)


def _remember(key: tuple, exc: CodexUnusable, when: float | None = None) -> None:
    with _state:
        if exc.kind != "refused" and _refused_here(key) is not None:
            return                               # a refusal is never replaced by a lesser failure
        _failed[key] = (_clock() if when is None else when, exc.kind, str(exc), exc.binary, exc.version, exc.fix)
        if exc.kind == "refused":
            _passed.pop(key, None)


def _key_lock(key: tuple) -> threading.Lock:
    with _state:
        return _key_locks.setdefault(key, threading.Lock())


def require(binary: str, version: str, *, fix: str = "") -> None:
    """Return when this Codex passed Hubzoid's check (now or before), else
    raise ``CodexRefused`` or ``CodexUnchecked``. Safe from any thread and
    from inside a running event loop: the check has its own thread and loop.
    A remembered pass costs one ``stat`` of its verdict file, so a refusal
    another process wrote since is seen at once."""
    key = _key(binary, version)
    if _still_passed(key):
        return
    with _key_lock(key):
        if _still_passed(key):
            return
        failed = _failed.get(key)
        if failed and failed[1] == "refused":
            _raise(*failed[1:])
        if _settled(key):                       # a verdict on disk, from any process
            return
        if failed and _clock() - failed[0] < RETRY_SECONDS:
            _raise(*failed[1:])
        with _cache_lock(key, binary, version):
            if _settled(key):                   # another process checked while this one waited
                return
            try:
                _run_in_thread(binary, version, fix)
            except CodexUnusable as exc:
                _remember(key, exc)
                if exc.kind in ("refused", "unchecked"):
                    # Unchecked too, so other processes wait out the retry time instead of each checking.
                    _write(key, binary, version, outcome=exc.kind, message=str(exc), fix=exc.fix)
                log.warning("Codex %s at %s is not used: %s", version, binary, exc)
                raise
            if _refused_here(key) is None:      # a real turn may have refused it meanwhile
                _write(key, binary, version)    # published before the lock is released
            with _state:
                refused = _refused_here(key)
                if refused is None:
                    _passed[key] = _stamp(key)
                    _failed.pop(key, None)
            if refused is not None:
                _raise(*refused[1:])
        log.info("Codex %s at %s passed Hubzoid's tool check", version, binary)


def _refused_here(key: tuple) -> tuple | None:
    """The refusal this process saw for this key, if any. Nothing on disk
    outweighs it: its own file write may still be on the way."""
    failed = _failed.get(key)
    return failed if failed and failed[1] == "refused" else None


def _still_passed(key: tuple) -> bool:
    """A pass this process remembers, unless its verdict file changed since
    (another process refused this Codex, or the file went away)."""
    with _state:
        if key not in _passed:
            return False
        known = _passed[key]
    if _stamp(key) == known:
        return True
    data, now = _read_stamped(key)
    with _state:
        if key not in _passed:                   # refused meanwhile, in this process
            return False
        if data is not None and data.get("outcome") == "refused":
            _passed.pop(key, None)
            return False
        if data is not None:
            _passed[key] = now                   # the stamp of the very file just read
        # Only a refusal outweighs a pass this process saw. An unreadable or
        # missing file leaves the old stamp, so the next call looks again.
        return True


def _settled(key: tuple) -> bool:
    """True for a pass on disk (kept in memory too); raises for a refusal on
    disk, or a check that could not run less than RETRY_SECONDS ago. False
    when there is no verdict to go by."""
    with _state:
        refused = _refused_here(key)
    if refused is not None:
        _raise(*refused[1:])
    data, stamp = _read_stamped(key)
    if data is None:
        return False
    outcome = data.get("outcome")
    if outcome == "passed":
        with _state:
            refused = _refused_here(key)
            if refused is None:
                _passed[key] = stamp             # read from the same open file: never a later refusal's
                _failed.pop(key, None)
        if refused is not None:
            _raise(*refused[1:])
        return True
    binary, version = str(data.get("binary") or ""), str(data.get("version") or "")
    message, fix = str(data.get("message") or ""), str(data.get("fix") or "")
    if outcome == "refused":
        exc = CodexRefused(message, binary=binary, version=version, fix=fix)
        _remember(key, exc)
        raise exc
    when = data.get("at")
    if outcome == "unchecked" and isinstance(when, (int, float)) and 0 <= _clock() - when < RETRY_SECONDS:
        exc = CodexUnchecked(message, binary=binary, version=version, fix=fix)
        _remember(key, exc, when)
        raise exc
    return False


def refuse(binary: str, version: str, found: list[str], *, fix: str = "", wait: bool = True) -> CodexRefused:
    """Refuse this Codex from now on: a real turn saw it start ``found``, tools
    of its own. In memory at once; on disk under the same lock a check
    publishes under, so a check finishing meanwhile can't overwrite it. With
    ``wait=False`` (from an event loop) the disk write runs in a thread that
    the interpreter waits for at exit, so a short-lived process still leaves
    it behind. Returns the refusal to raise or show."""
    key = _key(binary, version)
    exc = CodexRefused(_ran_text(version, found), binary=binary, version=version, fix=fix)
    _remember(key, exc)
    log.warning("Codex %s at %s is refused: %s", version, binary, exc)

    def publish():
        try:
            with _cache_lock(key, binary, version):
                _write(key, binary, version, outcome="refused", message=str(exc), fix=fix)
        except CodexUnusable:
            log.warning("Codex refusal for %s not saved: the check's lock stayed busy", binary)

    if wait:
        publish()
    else:
        threading.Thread(target=publish, name="hubzoid-codex-refuse", daemon=False).start()
    return exc


def status(binary: str, version: str) -> str:
    """``passed``, ``refused``, ``unchecked`` or ``unknown`` (not checked in
    this process and no verdict on disk), without running the check."""
    key = _key(binary, version)
    if _still_passed(key):
        return "passed"
    try:
        if _settled(key):
            return "passed"
    except CodexUnusable as exc:
        return exc.kind
    failed = _failed.get(key)
    return failed[1] if failed else "unknown"


def forget() -> None:
    """Drop what this process remembers (tests)."""
    with _state:
        _passed.clear()
        _failed.clear()
        _key_locks.clear()


def components(binary: str) -> list[Path]:
    """The files that run for this Codex: the binary itself and, for npm's
    launcher script (``bin/codex.js``), the native executables it chooses
    from (``vendor/<target>/bin``, in its package or a platform package
    beside it); for a native binary, ``codex-code-mode-host`` next to it."""
    real = Path(os.path.realpath(binary))
    found = [real]
    if _is_script(real):
        root = next((d for d in (real.parent, real.parent.parent, real.parent.parent.parent)
                     if (d / "package.json").is_file()), None)
        if root is not None:
            # The platform package npm chose: inside the package itself, beside
            # it, or nested in its own node_modules (@openai/codex/node_modules/@openai/codex-<platform>).
            nested = root / "node_modules" / (root.parent.name if root.parent.name.startswith("@") else "")
            for package in [root, *sorted(root.parent.glob(root.name + "-*")),
                            *sorted(nested.glob(root.name + "-*"))]:
                for exe in sorted(package.glob("vendor/*/bin/*")) + sorted(package.glob("vendor/*/codex/*")):
                    if exe.is_file() and exe.name.split(".")[0] in ("codex", "codex-code-mode-host"):
                        found.append(exe.resolve())
    else:
        for folder in dict.fromkeys((real.parent, Path(binary).parent)):
            for name in ("codex-code-mode-host", "codex-code-mode-host.exe"):
                if (folder / name).is_file():
                    found.append((folder / name).resolve())
    return list(dict.fromkeys(found))


def _is_script(path: Path) -> bool:
    if path.suffix.lower() in (".js", ".cmd", ".ps1", ".mjs"):
        return True
    try:
        with open(path, "rb") as fh:
            return fh.read(2) == b"#!"
    except OSError:
        return False


def _key(binary: str, version: str) -> tuple:
    """What a verdict is for: each file that runs by path, size, modification
    and change time and inode (any replacement changes the change time), the
    version, this Hubzoid and the check's revision."""
    from . import __version__

    stamps = []
    for path in components(binary):
        try:
            st = os.stat(path)
            stamps.append((str(path), st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino))
        except OSError:
            stamps.append((str(path), None, None, None, None))
    return (os.path.realpath(binary), json.dumps(stamps), version, __version__, CHECK_REVISION)


def cache_dir() -> Path:
    return Path.home() / ".hubzoid" / "codex-checks"


def _cache_file(key: tuple) -> Path:
    return cache_dir() / (hashlib.sha256(json.dumps(list(key)).encode()).hexdigest()[:32] + ".json")


def _stamp(key: tuple) -> tuple | None:
    try:
        st = os.stat(_cache_file(key))
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def _read(key: tuple) -> dict | None:
    return _read_stamped(key)[0]


def _read_stamped(key: tuple) -> tuple[dict | None, tuple | None]:
    """The verdict on disk and the stamp of that same file (one open file, so
    a replacement between the two can't pair one file's stamp with another's
    verdict)."""
    try:
        with open(_cache_file(key), "rb") as fh:
            st = os.fstat(fh.fileno())
            data = json.loads(fh.read().decode("utf-8"))
    except (OSError, ValueError):
        return None, None
    if not isinstance(data, dict) or data.get("key") != list(key):
        return None, None
    if data.get("outcome") not in ("passed", "refused", "unchecked"):
        return None, None
    return data, (st.st_mtime_ns, st.st_size, st.st_ino)


def _write(key: tuple, binary: str, version: str, *, outcome: str = "passed", message: str = "",
           fix: str = "") -> None:
    """Best effort: without a writable home the verdict is kept in memory only."""
    path = _cache_file(key)
    record = {"key": list(key), "outcome": outcome, "binary": binary, "version": version, "at": _clock(),
              "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    if outcome != "passed":
        record.update(message=message, fix=fix)
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(prefix=".check-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(record, fh)
            os.replace(tmp, path)
        finally:
            Path(tmp).unlink(missing_ok=True)
    except OSError:
        log.debug("Codex check result not saved in %s", path.parent, exc_info=True)


class _cache_lock:
    """One check of a Codex at a time across processes (a lock file beside
    the verdict), waited for at most MAX_SECONDS: the holder's own check
    ends by then. Without a writable home, each process checks for itself."""

    def __init__(self, key: tuple, binary: str = "", version: str = ""):
        self.path = _cache_file(key).with_suffix(".lock")
        self.binary, self.version = binary, version
        self.fh = None

    def __enter__(self):
        from . import _file_lock

        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.fh = open(self.path, "a+b")
        except OSError:
            self.fh = None
            return self
        deadline = time.monotonic() + MAX_SECONDS
        while True:
            try:
                _file_lock.lock(self.fh, blocking=False)
                return self
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    self.fh.close()
                    self.fh = None
                    raise CodexUnchecked(_unchecked_text(self.version, "another process kept checking it"),
                                         binary=self.binary, version=self.version, fix="hubzoid doctor") from None
                time.sleep(0.1)
            except OSError:
                self.fh.close()
                self.fh = None
                return self

    def __exit__(self, *exc):
        if self.fh is not None:
            from . import _file_lock

            try:
                _file_lock.unlock(self.fh)
            finally:
                self.fh.close()


def _run_in_thread(binary: str, version: str, fix: str) -> None:
    box: dict = {}

    def target():
        try:
            asyncio.run(_check(binary, version, fix))
        except BaseException as exc:  # noqa: BLE001 - carried to the caller's thread
            box["error"] = exc

    worker = threading.Thread(target=target, name="hubzoid-codex-check", daemon=True)
    worker.start()
    worker.join(MAX_SECONDS)
    if worker.is_alive():
        raise CodexUnchecked(_unchecked_text(version, "the check did not finish in time"),
                             binary=binary, version=version, fix="hubzoid doctor")
    error = box.get("error")
    if isinstance(error, CodexUnusable):
        raise error
    if error is not None:
        raise CodexUnchecked(_unchecked_text(version, f"{type(error).__name__}: {error}"),
                             binary=binary, version=version, fix="hubzoid doctor") from error


def _unchecked_text(version: str, reason: str) -> str:
    return (f"Hubzoid couldn't check Codex {version} before using it ({reason}). "
            "It tries again in a few minutes.")


def _refused_text(version: str, found: list[str]) -> str:
    return (f"Codex {version} offers the model tools of its own ({', '.join(found)}), which would run "
            "outside Hubzoid's access checks, approvals and audit log, so codex-local won't use this version.")


def _ran_text(version: str, found: list[str]) -> str:
    return (f"Codex {version} started a tool of its own ({', '.join(found)}) during a turn, which would run "
            "outside Hubzoid's access checks, approvals and audit log, so codex-local stopped the turn and "
            "won't use this version.")


class _StandIn:
    """A Responses API on 127.0.0.1 that plays the model: it calls the tool
    it is offered, then answers "Done" once the tool's output comes back. It
    keeps every request so the verdict sees what Codex offered the model."""

    def __init__(self):
        self.requests: list[dict] = []
        stand_in = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):  # noqa: N802 - http.server's name
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    request = json.loads(self.rfile.read(length) or b"{}")
                except (ValueError, OSError):
                    self.send_error(400)
                    return
                stand_in.requests.append(request)
                body = _events(_reply(request))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self._thread = threading.Thread(target=self.server.serve_forever, name="hubzoid-codex-stand-in",
                                        daemon=True)
        self._thread.start()

    @property
    def port(self) -> int:
        return self.server.server_address[1]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2)


def offered(request: dict) -> list[tuple[str | None, str | None]]:
    """(type, name) of each tool a model request offers. A declaration that
    nests others (a namespace, ``tools`` inside) is named by its type, so it
    never matches an allowed tool."""
    tools = request.get("tools") if isinstance(request, dict) else None
    out = []
    for t in tools or []:
        if not isinstance(t, dict):
            out.append((str(t), None))
        elif any(k in t for k in ("tools", "functions", "namespace")):
            out.append((f"{t.get('type')} with nested tools", t.get("name")))
        else:
            out.append((t.get("type"), t.get("name")))
    return out


def _has_tool_output(request: dict) -> bool:
    items = request.get("input") if isinstance(request, dict) else None
    return any(isinstance(item, dict) and str(item.get("type", "")).endswith("_call_output")
               for item in items or [])


def _reply(request: dict) -> dict:
    names = {name for _kind, name in offered(request)}
    if _has_tool_output(request):
        return {"id": "msg1", "type": "message", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": "Done", "annotations": []}]}
    if "exec" in names:
        return {"id": "fc1", "type": "custom_tool_call", "name": "exec", "call_id": "call1", "input": _PROGRAM}
    if TOOL in names:
        return {"id": "fc1", "type": "function_call", "name": TOOL, "call_id": "call1", "arguments": "{}"}
    return {"id": "msg1", "type": "message", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": "No tool offered", "annotations": []}]}


def _events(item: dict) -> bytes:
    rid = f"r{int(time.monotonic() * 1000)}"
    events = [
        {"type": "response.created", "response": {"id": rid}},
        {"type": "response.output_item.added", "output_index": 0, "item": item},
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        {"type": "response.completed", "response": {"id": rid, "status": "completed", "output": [item],
                                                    "usage": {"input_tokens": 10, "output_tokens": 2,
                                                              "total_tokens": 12}}},
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def _outputs(requests: list[dict]) -> str:
    """The text of every tool output Codex sent back to the model, one piece a line."""
    texts: list[str] = []

    def walk(value):
        if isinstance(value, str):
            texts.append(value)
        elif isinstance(value, list):
            for part in value:
                walk(part)
        elif isinstance(value, dict):
            walk(value.get("text") if "text" in value else value.get("output"))

    for request in requests:
        for item in request.get("input") or []:
            if isinstance(item, dict) and str(item.get("type", "")).endswith("_call_output"):
                walk(item.get("output"))
    return "\n".join(texts)


def _leaks(out: str) -> list[str]:
    found = []
    for line in out.splitlines():
        if _LEAK in line:
            found += [part for part in line.split(_LEAK, 1)[1].strip().split(",") if part]
    return found


def _same(tools: list, shape: list) -> bool:
    return sorted(tools, key=str) == sorted(shape, key=str)


def verdict(requests: list[dict], *, code_mode: bool, calls: int, answer: str,
            error: BaseException | None) -> tuple[str, list[str] | str]:
    """("pass", []), ("refused", [what the model was offered beyond the hub's
    tool]) or ("unchecked", reason), from what one check turn saw."""
    found: list[str] = []
    for request in requests:
        tools = offered(request)
        if not tools:
            continue   # a request with no tools (e.g. a summary) offers nothing
        if tools == _PLAIN or (code_mode and _same(tools, _CODE_MODE)):
            continue
        # Anything else is refused; the rest only names what was wrong.
        shape = list(_CODE_MODE if code_mode and ("custom", "exec") in tools else _PLAIN)
        extra = []
        for kind, name in tools:
            if (kind, name) in shape:
                shape.remove((kind, name))      # each allowed declaration once
            elif name and kind not in ("function", "custom"):
                extra.append(f"{name} ({kind})")
            else:
                extra.append(name or kind or "unnamed tool")
        found += extra or [f"an unexpected set of tools ({', '.join(str(n or k) for k, n in tools)})"]
    if isinstance(error, CodexOwnTool) and error.native:
        found.append(error.what)
    if code_mode:
        found += _leaks(_outputs(requests))
    found = list(dict.fromkeys(found))
    if found:
        return "refused", found
    if error is not None:
        return "unchecked", f"Codex did not finish the test turn: {error}"
    if not any(offered(r) for r in requests):
        return "unchecked", "Codex sent the stand-in model no request with the tool"
    if calls != 1:
        return "unchecked", f"the test tool ran {calls} times instead of once"
    exec_offered = any(("custom", "exec") in offered(r) for r in requests)
    if code_mode and exec_offered:
        out = _outputs(requests)
        if _ISOLATED not in out or MARK not in out:
            return "unchecked", "code mode did not report back"
    if answer.strip() != "Done":
        return "unchecked", "Codex did not pass on the stand-in model's answer"
    return "pass", []


async def _check(binary: str, version: str, fix: str) -> None:
    stand_in = _StandIn()
    try:
        for code_mode in (False, True):
            await _turn(binary, version, fix, stand_in, code_mode)
    finally:
        stand_in.close()


async def _turn(binary: str, version: str, fix: str, stand_in: _StandIn, code_mode: bool) -> None:
    from agents import function_tool

    from .factory_codex import CodexRuntime

    calls: list[bool] = []

    @function_tool(name_override=TOOL)
    def hubzoid_check() -> str:
        """Hubzoid's check tool. Call it once."""
        calls.append(True)
        return MARK

    stand_in.requests.clear()
    provider = (f'model_providers.hubzoid_check={{name="Hubzoid check",'
                f'base_url="http://127.0.0.1:{stand_in.port}/v1",wire_api="responses",requires_openai_auth=false}}')
    extra = ["-c", 'model_provider="hubzoid_check"', "-c", 'model="hubzoid-check"', "-c", provider]
    if code_mode:
        extra += ["-c", "features.code_mode_only=true"]
    with tempfile.TemporaryDirectory(prefix="hubzoid-codex-check-") as tmp:
        auth = Path(tmp) / "auth.json"
        auth.write_text("{}", encoding="utf-8")
        auth.chmod(0o600)
        runtime = CodexRuntime(name="hubzoid-check", instructions="Call the hubzoid_check tool once, then answer Done.",
                               registry={TOOL: hubzoid_check}, tool_mode="off", turn_timeout=TURN_SECONDS)
        runtime._launch = (binary, version, auth, extra)
        answer, error = "", None
        try:
            # A direct await in this task (not wait_for's task on 3.11), so the
            # turn's error, kept in a context variable, is read here.
            async with asyncio.timeout(TURN_SECONDS + 5):
                answer = await runtime.run("Call hubzoid_check, then answer Done.")
            error = runtime.last_error
        except TimeoutError:
            error = TimeoutError(f"no answer in {TURN_SECONDS} s")
        finally:
            await runtime.aclose()
    outcome, detail = verdict(list(stand_in.requests), code_mode=code_mode, calls=len(calls),
                              answer=answer, error=error)
    if outcome == "refused":
        raise CodexRefused(_refused_text(version, detail), binary=binary, version=version, fix=fix)
    if outcome == "unchecked":
        mode = "code mode" if code_mode else "normal mode"
        raise CodexUnchecked(_unchecked_text(version, f"{mode}: {detail}"), binary=binary, version=version,
                             fix="hubzoid doctor")
