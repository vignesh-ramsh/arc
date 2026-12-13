"""
arc.events
-----------------
Process-local event bus + process-notification bridge (docs/
arc-kernel-event-process-notification-proposal.md). The fourth Kernel
service module alongside arc.codec/arc.health/arc.settings.

Two deliberately separate things live here, per the proposal:

1. THE EVENT BUS — `on()` / `emit()` / `subscriptions()`. Strictly
   process-local (§5/§15 of the proposal): no cross-process delivery, no
   persistence, no retry, no ordering promises beyond "sequential, in
   subscription order, within this process". Namespaced names
   ("pgdb.schema.changed"); the `system.` prefix is reserved for the
   framework by convention (documented, not hard-enforced — emit-time
   plugin attribution doesn't exist outside register(), §3.1).
   Domain-blind exactly like arc.health: the Kernel dispatches names to
   handlers, it never knows what any event means.

   Handler semantics (the part the proposal left unstated, settled here):
   dispatch is SEQUENTIAL in subscription order (deterministic, matching
   relay's own hook-ordering precedent — never gather(), whose
   interleaving surprises); a handler that raises is logged and skipped,
   never allowed to stop later handlers or propagate to the emitter
   (arc.health.check()'s exact per-capability posture). Corollary: an
   emitter must NEVER depend on a subscriber's outcome — if you need the
   outcome, that's a direct call or a relay hook, not an event.

2. THE PROCESS BRIDGE — `install_process_bridge()`, opt-in and explicitly
   NEVER called by arc.boot() (boot is read-only and runs in CLIs/tests/
   scripts; signal handlers and background tasks are process-global state
   only a long-running entrypoint should claim). Installed by gateway's
   ASGI lifespan and lineup's worker/scheduler CLIs. It provides the two
   cross-process triggers, both funneling into ONE local event,
   `system.reload` ("reconcile your reloadable state with its source of
   truth" — §6 of the proposal; persistent storage is always the truth,
   §9, so a missed/coalesced trigger is harmless):

     * SIGUSR1 — the instant push path (`arc reload`, or any supervisor's
       `kill --signal=SIGUSR1`). Registered defensively: signal handlers
       only work on the main thread, and some server runtimes run worker
       event loops elsewhere — if neither loop.add_signal_handler nor
       signal.signal can be installed, the bridge degrades to poll-only
       with a log line, never a crash.
     * THE RELOAD-STAMP POLL — the automatic path, and the reason no
       optional plugin (redix) is ever needed for correctness (§14): any
       capability MAY expose `async def reload_stamp() -> Any` (duck-typed,
       same shape as health()); the bridge polls every stamp every few
       seconds and emits system.reload when any changes. pgdb's stamp is
       max(applied_at) from _patch_history — meaning every schema apply,
       from ANY process (`arc pgdb migrate`, admin's Apply Now), is
       noticed by every bridge-running process within one poll interval,
       with zero configuration. The Kernel never knows what a stamp means
       — only whether it changed. The first poll records a baseline
       without emitting (boot already read fresh state).

   It also keeps the settings in memory (arc.settings, "How a value is
   read"): installing loads every setting and secret once, and a separate
   watcher (_settings_loop) checks the settings store every half second
   and sends `system.settings_changed` (keys=[...]) when something
   changed, in any process. No signal is involved: the store keeps a
   change counter, and reading it costs about a microsecond, so the
   watcher can look on every tick and never miss a change. That is the
   same half-second latency a SIGUSR1 gets (the flag it sets is only
   looked at on a tick). It is not `system.reload`, which makes pgdb
   re-parse every schema file.

   Installing also registers this process in `.arc/runtime/processes/`
   (pid + role), which is what `arc ps` lists and `arc reload` signals —
   only registered processes ever receive SIGUSR1 from `arc reload`, so a
   process without a handler (default disposition: terminate!) can never
   be hit by it.

Code changes still require a real restart (§12) — nothing here hot-reloads
Python. `arc restart` (cli.py) runs the deployment-supplied
`restart_command` setting; the Kernel itself stays supervisor-blind (§13).
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import logging
import os
import signal as _signal
import subprocess
import sys
import threading
import time
import weakref
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import _state
from .kernel import Kernel, KernelError

_logger = logging.getLogger("arc.events")

RELOAD_EVENT = "system.reload"
#: Sent when settings or secrets change, from any process. See _settings_loop.
SETTINGS_CHANGED_EVENT = "system.settings_changed"
#: The one OS signal the bridge claims. SIGUSR1/SIGUSR2 are the POSIX
#: application-defined signals; SIGHUP is deliberately avoided (Granian's
#: own master already claims it for its --reload feature).
BRIDGE_SIGNAL = getattr(_signal, "SIGUSR1", None)

EventHandler = Callable[..., Awaitable[Any]]


class EventsError(KernelError):
    """arc.events was used before arc.boot() — no active kernel to hold
    the subscription registry."""


# ---------------------------------------------------------------------- #
# Subscription registry — per-Kernel, via WeakKeyDictionary, so a re-boot
# (force=True) or shutdown() naturally starts with a clean registry and a
# stale kernel's subscriptions can never double-fire. Same lifetime story
# as Kernel.advisories, without kernel.py needing to know events exist.
# ---------------------------------------------------------------------- #
_registries: "weakref.WeakKeyDictionary[Kernel, dict[str, list[tuple[str, EventHandler]]]]" = (
    weakref.WeakKeyDictionary()
)


def _registry() -> dict[str, list[tuple[str, EventHandler]]]:
    kernel = _state.get_kernel()
    if kernel is None:
        raise EventsError(
            "arc.events requires arc.boot() first — there is no active kernel "
            "to hold event subscriptions."
        )
    return _registries.setdefault(kernel, {})


def on(name: str, handler: EventHandler) -> EventHandler:
    """Subscribe `handler` (async) to event `name` (exact match — no
    wildcards, deliberately bounded for v1). Returns the handler so it can
    be used as a plain call or a decorator. Typically called from a
    plugin's own register(kernel), where Kernel.current_plugin() still
    attributes the subscription for subscriptions()' introspection."""
    if not asyncio.iscoroutinefunction(handler):
        # "await is never hidden" (docs/arc.MD §3.11) — same async-only
        # convention hooks already enforce by shape.
        raise TypeError(f"event handler for '{name}' must be `async def` — got {handler!r}.")
    kernel = _state.get_kernel()
    plugin = (kernel.current_plugin() if kernel else None) or "<direct>"
    _registry().setdefault(name, []).append((plugin, handler))
    return handler


async def emit(name: str, **payload: Any) -> dict[str, str]:
    """Dispatch `name` to every subscribed handler in THIS process, in
    subscription order. Returns {handler description: "ok" | "error: ..."}
    — informational only; failures are logged here and never propagate to
    the emitter (see module docstring for why)."""
    results: dict[str, str] = {}
    event_stats = _stats_registry().setdefault(name, {})
    for plugin, handler in list(_registry().get(name, ())):
        desc = f"{plugin}.{getattr(handler, '__name__', repr(handler))}"
        counters = event_stats.setdefault(
            desc, {"ok": 0, "error": 0, "last_error": None, "last_error_at": None}
        )
        try:
            await handler(**payload)
            results[desc] = "ok"
            counters["ok"] += 1
        except Exception as exc:
            _logger.exception("event '%s': handler %s raised — continuing", name, desc)
            results[desc] = f"error: {type(exc).__name__}: {exc}"
            counters["error"] += 1
            counters["last_error"] = results[desc]
            counters["last_error_at"] = time.time()
    return results


def subscriptions() -> dict[str, list[str]]:
    """Introspection: {event name: ["plugin.handler_name", ...]} — the
    events counterpart of arc.gateway.routes()/arc.relay.whitelisted()."""
    return {
        name: [f"{plugin}.{getattr(h, '__name__', repr(h))}" for plugin, h in handlers]
        for name, handlers in _registry().items()
    }


# ---------------------------------------------------------------------- #
# Declarations — what a plugin SAYS it emits. emit() accepts any name and
# nothing else records that a name exists, so without this the only events
# anyone can list are the ones somebody subscribed to. A declaration is
# documentation the code carries: the name, which plugin emits it, what it
# is for and the payload fields. It changes nothing at emit time (an
# undeclared event is still delivered); `arc events` shows it, and lists a
# subscribed-to name nobody declared as "undeclared".
# ---------------------------------------------------------------------- #
_declarations: "weakref.WeakKeyDictionary[Kernel, dict[str, dict[str, Any]]]" = weakref.WeakKeyDictionary()

#: Events the kernel itself emits, declared without a plugin's register().
_BUILT_IN: dict[str, dict[str, Any]] = {
    RELOAD_EVENT: {
        "plugin": "kernel",
        "doc": "Reconcile your reloadable state with its source of truth. Sent in every process that runs the "
        "process bridge (gateway, lineup) on SIGUSR1 (`arc reload`) and when a capability's reload stamp changes "
        "(for example after any `arc pgdb migrate`).",
        "payload": ("reason",),
    },
    SETTINGS_CHANGED_EVENT: {
        "plugin": "kernel",
        "doc": "Settings or secrets were changed, from any process (`arc settings set`, the admin console, code). Sent "
        "in every process that runs the process bridge (gateway, lineup), within about half a second; `keys` names "
        "the keys whose value changed, never the values. When it is sent, arc.settings.get already returns the new "
        "values: subscribe only to rebuild something made from a setting.",
        "payload": ("keys",),
    },
}


def declare(name: str, *, doc: str, payload: tuple[str, ...] | list[str] = ()) -> None:
    """Say that the plugin whose register(kernel) is running emits `name`: `doc` is what it means and when it
    fires, `payload` the keyword arguments every handler receives. Declaring the same name again from the same
    plugin replaces the declaration; a name another plugin already declared raises EventsError."""
    if not name or not doc.strip():
        raise EventsError("arc.events.declare() needs an event name and a doc line.")
    kernel = _state.get_kernel()
    if kernel is None:
        raise EventsError("arc.events.declare() requires arc.boot() first.")
    plugin = kernel.current_plugin() or "<direct>"
    registry = _declarations.setdefault(kernel, {})
    existing = registry.get(name) or _BUILT_IN.get(name)
    if existing and existing["plugin"] != plugin:
        raise EventsError(f"event '{name}' is already declared by '{existing['plugin']}'; '{plugin}' cannot declare it too.")
    registry[name] = {"plugin": plugin, "doc": doc.strip(), "payload": tuple(payload)}


def declared() -> dict[str, dict[str, Any]]:
    """{event name: {"plugin", "doc", "payload"}} for every declared event, the kernel's own included."""
    kernel = _state.get_kernel()
    if kernel is None:
        raise EventsError("arc.events requires arc.boot() first — there is no active kernel.")
    return {**_BUILT_IN, **_declarations.get(kernel, {})}


def catalog() -> list[dict[str, Any]]:
    """Every event the system knows, for `arc events`: one row per name that is declared OR has a subscriber,
    [{name, declared, plugin, doc, payload, subscribers: [{plugin, handler}]}] sorted by name. `plugin` is the
    emitter (None for an undeclared name: nobody said who emits it). Introspection only."""
    names = declared()
    subscribed = _registry()
    rows = []
    for name in sorted({*names, *subscribed}):
        info = names.get(name)
        rows.append(
            {
                "name": name,
                "declared": info is not None,
                "plugin": info["plugin"] if info else None,
                "doc": info["doc"] if info else None,
                "payload": list(info["payload"]) if info else [],
                "subscribers": [
                    {"plugin": plugin, "handler": getattr(handler, "__name__", repr(handler))}
                    for plugin, handler in subscribed.get(name, ())
                ],
            }
        )
    return rows


def pushed_signals() -> dict[str, Any]:
    """What pushes events into a long-running process besides code calling emit(): the OS signal the process
    bridge listens on (None where signals are unavailable), the event it turns into, and the capabilities whose
    `reload_stamp()` the bridge polls (a change in any of them also fires that event)."""
    return {
        "signal": getattr(BRIDGE_SIGNAL, "name", None),
        "event": RELOAD_EVENT,
        "sent_by": "arc reload",
        "stamps": sorted(_stamp_capabilities()),
    }


# ---------------------------------------------------------------------- #
# File loader — the on()/emit() counterpart of relay.register_hooks()/
# register_api() and pgdb.register_model()/register_patches(): every one
# of those takes an arbitrary Path, no-ops if it doesn't exist, and loads
# whatever's there under a synthetic module name via
# importlib.util.spec_from_file_location — never a real Python package
# import. register_from() lets a plugin keep its `arc.events.on(...)`
# subscriptions in their own file (e.g. events.py) at the plugin's own
# root, right alongside api/hooks/schemas, without that file needing to
# sit inside the plugin's importable package. Purely mechanical, same as
# its siblings — it never knows or cares what the loaded module's
# register(kernel) actually subscribes to. No manual plugin-attribution
# bookkeeping needed here: register_from() is only ever called from
# within a plugin's own top-level register(kernel), so
# Kernel.current_plugin() (which on() already reads internally) is
# already correct for the whole nested call, exactly like every other
# helper a plugin's register() calls.
# ---------------------------------------------------------------------- #
def register_from(path: str | Path) -> None:
    """Load a single Python file by path and call its own `register(kernel)`
    — e.g. `arc.events.register_from(Path(__file__).parent.parent /
    "events.py")` from a plugin's register(kernel). No-ops if `path`
    doesn't exist, matching every other directory/file-based loader in
    ARC. Raises EventsError if the file exists but defines no callable
    `register(kernel)` — an authoring mistake worth failing loudly on,
    the same posture a plugin's own missing entry point would get."""
    path = Path(path)
    if not path.exists():
        return
    kernel = _state.get_kernel()
    if kernel is None:
        raise EventsError("arc.events.register_from() requires arc.boot() first.")
    plugin = kernel.current_plugin() or "<direct>"
    module_name = f"_arc_events_{plugin}_{path.stem}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    register_fn = getattr(module, "register", None)
    if not callable(register_fn):
        raise EventsError(
            f"'{path}' was loaded via arc.events.register_from() but defines no "
            f"register(kernel) function — every module loaded this way must define one."
        )
    register_fn(kernel)


# ---------------------------------------------------------------------- #
# Failure counters — per-Kernel, same WeakKeyDictionary lifetime as the
# subscription registry above, so a re-boot starts at zero. Cumulative
# THIS PROCESS's own in-memory counts since it booted — never persisted,
# never shared across processes. That's precisely why `arc doctor` (a
# separate, short-lived CLI process — see doctor.py) never reads this: a
# fresh doctor invocation boots its own fresh kernel with an empty
# registry, so it would only ever be able to report "zero failures",
# forever, regardless of what the real running application has actually
# seen. stats() exists to be read from WITHIN a live process instead —
# wire it into your own health endpoint or admin page if you want
# visibility into it, the same way subscriptions() already works.
# ---------------------------------------------------------------------- #
_stats: weakref.WeakKeyDictionary[Kernel, dict[str, dict[str, dict[str, Any]]]] = (
    weakref.WeakKeyDictionary()
)


def _stats_registry() -> dict[str, dict[str, dict[str, Any]]]:
    kernel = _state.get_kernel()
    if kernel is None:
        raise EventsError("arc.events requires arc.boot() first — there is no active kernel.")
    return _stats.setdefault(kernel, {})


def stats() -> dict[str, dict[str, dict[str, Any]]]:
    """Cumulative emit() outcomes for THIS process's kernel, since it
    booted: {event name: {"plugin.handler": {"ok": n, "error": n,
    "last_error": str | None, "last_error_at": float | None}}}. In-memory
    only — see the block comment above for why `arc doctor` deliberately
    never calls this."""
    return {
        name: {desc: dict(counters) for desc, counters in handlers.items()}
        for name, handlers in _stats_registry().items()
    }


# ---------------------------------------------------------------------- #
# Process registry — `.arc/runtime/processes/<pid>.json`. What `arc ps`
# lists and `arc reload` signals. Pure bookkeeping files; liveness is
# always re-checked with kill(pid, 0) at read time, so a crash that never
# removed its file only ever leaves a stale entry that the next reader
# prunes — never a wrong signal target.
# ---------------------------------------------------------------------- #
def _processes_dir(project_root: Path) -> Path:
    return project_root / ".arc" / "runtime" / "processes"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:  # alive, someone else's — shouldn't happen for .arc-local pids
        return True


def _pid_start_time(pid: int) -> int | None:
    """This pid's process start time, in clock ticks since boot
    (/proc/<pid>/stat field 22 — see `man 5 proc`) — None if unreadable
    (the pid is gone, or a non-Linux platform with no /proc at all).

    Monotonically increasing for the life of the machine and never
    reused: the kernel DOES reuse pid NUMBERS once the pid space wraps,
    but never hands out the same (pid, start_time) pair to two different
    processes. Recording this alongside a bare pid at acquire/register
    time — and checking it again later — is what actually tells "the
    process I originally recorded" apart from "some unrelated process
    the OS has since handed this same pid number to", which a bare
    kill(pid, 0) genuinely cannot (verified directly: a stopped `arc run`
    left pid 1582 in the lock file; the OS later reused 1582 for an
    unrelated fuse helper process, and the old kill(pid, 0)-only check
    read that as "still alive", permanently refusing every future
    `arc run` for this project with no real conflict at all)."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return _pid_start_time_from_ps(pid) if sys.platform == "darwin" else None
    # comm (field 2) is parenthesized and may itself contain ')' — split
    # on the LAST ')' (the standard /proc/stat parsing rule) so a comm
    # like "some)thing" can never misalign every field after it.
    fields_after_comm = raw.rsplit(")", 1)[-1].split()
    try:
        return int(fields_after_comm[19])  # starttime: 22nd field overall, 20th after comm
    except (IndexError, ValueError):
        return None


def _pid_start_time_from_ps(pid: int) -> int | None:
    """The same identity check for macOS, which has no /proc: the process's start time from
    `ps -o lstart=` (e.g. `Tue Dec  9 12:10:03 2026`) as whole seconds since the epoch. A different unit
    from the Linux value, which is fine: a recorded value is only ever compared with one read on the same
    machine. None if `ps` cannot answer (the pid is gone, or `ps` is missing)."""
    try:
        result = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True, text=True, timeout=5, env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = " ".join(result.stdout.split())
    if result.returncode != 0 or not text:
        return None
    try:
        return int(time.mktime(time.strptime(text, "%a %b %d %H:%M:%S %Y")))
    except ValueError:
        return None


def _process_matches(pid: int, recorded_start_time: int | None) -> bool:
    """True if `pid` is both alive right now AND — whenever we have a
    start time recorded for it to check against — still the SAME
    process, not a different one the OS has since reused this pid
    number for. `recorded_start_time=None` (a lock/registration file
    written before this field existed, or a platform _pid_start_time
    can't answer for) falls back to the bare alive-check alone: no
    worse than before, just not hardened against reuse for that one
    record."""
    if not _pid_alive(pid):
        return False
    if recorded_start_time is None:
        return True
    current = _pid_start_time(pid)
    # current is None: /proc raced the process's own exit, or this
    # platform has none — can't verify either way, so don't falsely
    # declare a process kill(pid, 0) just confirmed is alive to be dead.
    return current is None or current == recorded_start_time


def register_process(project_root: Path, *, role: str, settings_at_start: dict[str, str] | None = None) -> Path:
    """`settings_at_start`: a fingerprint of each `restart` value this process started with
    (SettingsManager.boot_fingerprints), never the value: arc.settings.waiting_for_restart() compares them with
    the store to say which saved settings this process does not use yet."""
    directory = _processes_dir(project_root)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{os.getpid()}.json"
    entry: dict[str, Any] = {
        "pid": os.getpid(),
        "role": role,
        "started_at": time.time(),
        "start_time": _pid_start_time(os.getpid()),
    }
    if settings_at_start is not None:
        entry["settings_at_start"] = settings_at_start
    path.write_text(json.dumps(entry))
    return path


def unregister_process(project_root: Path) -> None:
    with contextlib.suppress(OSError):
        (_processes_dir(project_root) / f"{os.getpid()}.json").unlink(missing_ok=True)


def list_processes(project_root: Path, *, prune: bool = True) -> list[dict]:
    """Live registered processes. `prune=True` (default) also deletes
    entries whose pid is gone — self-healing after any hard kill."""
    directory = _processes_dir(project_root)
    if not directory.is_dir():
        return []
    out: list[dict] = []
    for path in sorted(directory.glob("*.json")):
        try:
            info = json.loads(path.read_text())
            pid = int(info["pid"])
        except (ValueError, KeyError, json.JSONDecodeError):
            if prune:
                with contextlib.suppress(OSError):
                    path.unlink()
            continue
        if not _process_matches(pid, info.get("start_time")):
            if prune:
                with contextlib.suppress(OSError):
                    path.unlink()
            continue
        out.append(info)
    return out


# ---------------------------------------------------------------------- #
# arc run singleton lock — `.arc/runtime/arc_run.lock`. Distinct from the
# process registry above (which tracks EVERY long-running process: one
# entry per gateway worker, per lineup worker, plus the scheduler) — this
# is ONE lock for the ORCHESTRATOR itself (`arc run`, cli.py's own
# module), so a second `arc run` invocation against the same project can
# never start alongside a first one that's still alive — competing for
# the same port, double-consuming the same lineup queues, or (the actual
# incident this closes) a stuck/stopped first instance silently squatting
# on the port while a second one is launched on top of it. Same self-
# healing posture as the process registry above: liveness is re-checked
# with kill(pid, 0) at acquire time, so a crash that left the lock file
# behind is never mistaken for a real conflict — only a genuinely live
# holder blocks a new acquire.
# ---------------------------------------------------------------------- #
class RunLockError(KernelError):
    """Another `arc run` is already active for this project."""


def _run_lock_path(project_root: Path) -> Path:
    return project_root / ".arc" / "runtime" / "arc_run.lock"


def acquire_run_lock(project_root: Path) -> Path:
    """Claim the one-`arc run`-per-project lock, or raise RunLockError
    naming the live holder's pid. A stale lock (holder's pid no longer
    alive — or alive but a DIFFERENT process the OS has since reused that
    pid number for, _process_matches's own docstring — e.g. a crash that
    skipped release_run_lock) is silently reclaimed — never treated as a
    conflict, the same posture list_processes()'s own pruning already
    takes."""
    path = _run_lock_path(project_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        try:
            info = json.loads(path.read_text())
            pid = int(info["pid"])
        except (OSError, ValueError, KeyError, json.JSONDecodeError):
            pid = None
        if pid is not None and pid != os.getpid() and _process_matches(pid, info.get("start_time")):
            raise RunLockError(
                f"another `arc run` is already active for this project (pid {pid}). "
                f"Stop it first (Ctrl-C in its terminal, or `kill {pid}`), then try "
                f"again — or delete '{path}' directly if you're certain it's stale."
            )
    path.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "started_at": time.time(),
                "start_time": _pid_start_time(os.getpid()),
            }
        )
    )
    return path


def release_run_lock(project_root: Path) -> None:
    """Safe to call even if acquire_run_lock never ran (nothing to
    remove) or another process already reclaimed a stale lock."""
    with contextlib.suppress(OSError):
        _run_lock_path(project_root).unlink(missing_ok=True)


# ---------------------------------------------------------------------- #
# The process bridge. Module-level state, not per-Kernel: OS signal
# dispositions and the watcher task are process-global no matter what;
# the watcher reads the CURRENT kernel through _state on every tick, so a
# re-boot under it is harmless.
# ---------------------------------------------------------------------- #
_SIGNAL_TICK_SECONDS = 0.5  # how often the watcher notices a pending SIGUSR1

_SETTINGS_TICK_SECONDS = 0.5  # how often the settings watcher checks the store for a change

_bridge_task: asyncio.Task | None = None
_settings_task: asyncio.Task | None = None
_bridge_signal_flag = threading.Event()
_bridge_signal_installed = False
_bridge_pidfile: Path | None = None
_bridge_role: str | None = None  # what this process registered as (re-registered on a re-boot)


_dispatching: set[asyncio.Task] = set()  # events the watcher is delivering: kept so they are not collected


async def _settings_loop() -> None:
    """Keep this process's in-memory settings current (arc.settings, "How a value is read"), and receive
    broadcasts (broadcast()). Every half second it asks the store whether anything changed, which costs about a
    microsecond and never touches the database. On a settings change the manager loads everything again and this
    sends SETTINGS_CHANGED_EVENT with the changed keys; each broadcast received is sent as its own event.

    Its own task, not a step of _bridge_loop: that loop awaits every capability's reload_stamp(), and pgdb's is a
    database query, which waits as long as the database does when it is frozen. A setting changed then (turning on
    maintenance mode during a database outage, say) must still be in use within half a second. For the same reason
    the events are delivered in tasks of their own: a handler that waits does not hold up the next look."""
    while True:
        await asyncio.sleep(_SETTINGS_TICK_SECONDS)
        try:
            kernel = _state.get_kernel()
            manager = getattr(kernel, "settings", None) if kernel is not None else None
            if manager is None:
                continue
            if not manager.serving_from_memory:  # a re-boot under the bridge made a new manager
                manager.serve_from_memory()
                _register_again(kernel)  # with the values this boot holds
                continue
            changed = manager.refresh()
            if changed:
                _logger.info("settings changed: %s", ", ".join(changed), extra={"keys": changed})
                _dispatch(SETTINGS_CHANGED_EVENT, keys=changed)
            saved = manager.saved_for_restart()
            if saved:
                _logger.info(
                    "settings saved that apply after a restart (this process keeps the values it started with): %s",
                    ", ".join(saved), extra={"keys": saved},
                )
            for name in manager.broadcasts_received():
                _logger.debug("broadcast received: %s", name)
                _dispatch(name)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the watcher must outlive any one failure; the next tick tries again
            _logger.exception("the settings watcher failed this tick; trying again in %ss", _SETTINGS_TICK_SECONDS)


def _settings_at_start(kernel: Any) -> dict[str, str] | None:
    manager = getattr(kernel, "settings", None)
    if manager is None or not manager.serving_from_memory:
        return None
    return manager.boot_fingerprints()


def _register_again(kernel: Any) -> None:
    if _bridge_pidfile is not None and kernel.project_root is not None and _bridge_role is not None:
        register_process(kernel.project_root, role=_bridge_role, settings_at_start=_settings_at_start(kernel))


def _dispatch(name: str, **payload: Any) -> None:
    async def deliver() -> None:
        try:
            await emit(name, **payload)
        except EventsError:
            pass  # no kernel right now (mid re-boot)

    task = asyncio.get_running_loop().create_task(deliver())
    _dispatching.add(task)
    task.add_done_callback(_dispatching.discard)


def broadcast(name: str) -> None:
    """Send event `name`, with no payload, to every process on this server that runs the process bridge (every
    gateway and lineup worker), this one included, within about half a second. Callable from any process,
    the CLI too (a process without the bridge sends but does not receive).

    For "this changed, read it again" news, which is what a plugin's copy of a table needs after a write
    (arc.inmemory.InMemoryCopy). It is not a queue: two sends between two looks arrive as one, and nothing carries
    a payload, so the receiver reads the source of truth again rather than trusting the message. Only this
    server's processes hear it (it travels through this server's settings store). Raises EventsError before
    arc.boot()."""
    if not name or name.startswith("system."):
        raise ValueError(f"broadcast({name!r}): give a namespaced event name; `system.` is the kernel's")
    kernel = _state.get_kernel()
    if kernel is None or kernel.settings is None:
        raise EventsError("arc.events.broadcast() requires arc.boot() first.")
    kernel.settings.broadcast(name)


def _stamp_capabilities() -> dict[str, Any]:
    """Duck-typed sweep, exactly like arc.health.check(): any capability
    exposing `reload_stamp` participates; everything else is skipped."""
    kernel = _state.get_kernel()
    if kernel is None:
        return {}
    return {
        name: cap.instance
        for name, cap in kernel.capabilities().items()
        if callable(getattr(cap.instance, "reload_stamp", None))
    }


async def _read_stamps() -> dict[str, Any]:
    stamps: dict[str, Any] = {}
    for name, instance in _stamp_capabilities().items():
        try:
            stamps[name] = await instance.reload_stamp()
        except Exception as exc:
            # A capability that can't answer right now (pool not open yet,
            # table not bootstrapped) simply doesn't vote this tick.
            _logger.debug("reload_stamp on '%s' failed (%s) — skipping this tick", name, exc)
    return stamps


async def _bridge_loop(poll_interval: float) -> None:
    # Baseline WITHOUT emitting: this process just booted, so it already
    # read every source of truth fresh — an emit here would be a pointless
    # reload storm on every worker start.
    baseline = await _read_stamps()
    last_poll = time.monotonic()
    while True:
        await asyncio.sleep(_SIGNAL_TICK_SECONDS)
        fire = False
        reason = ""

        if _bridge_signal_flag.is_set():
            _bridge_signal_flag.clear()
            fire, reason = True, "signal"

        if not fire and (time.monotonic() - last_poll) >= poll_interval:
            last_poll = time.monotonic()
            current = await _read_stamps()
            # Only keys present in BOTH vote for change-detection; a
            # capability appearing/disappearing (opened late, errored this
            # tick) re-baselines silently rather than false-firing.
            changed = [k for k in current if k in baseline and current[k] != baseline[k]]
            baseline = current
            if changed:
                fire, reason = True, f"stamp change: {', '.join(changed)}"

        if fire:
            _logger.info("system.reload (%s)", reason)
            try:
                results = await emit(RELOAD_EVENT, reason=reason)
                _logger.info("system.reload dispatched: %s", results or "no subscribers")
            except EventsError:
                pass  # no kernel right now (mid re-boot) — next trigger retries
            # After a reconcile the stamps have, by definition, been caught
            # up with — re-baseline so the poll doesn't immediately re-fire
            # on the very change we just handled.
            baseline = await _read_stamps()


def _install_signal_handler() -> str:
    """Best-effort SIGUSR1 → flag. Returns how (for the log line):
    'loop' | 'signal' | 'unavailable'. The watcher tick reacts to the flag
    either way, so all three outcomes share one reaction path."""
    if BRIDGE_SIGNAL is None:
        return "unavailable"  # e.g. Windows — poll-only, still fully functional
    loop = asyncio.get_running_loop()
    try:
        loop.add_signal_handler(BRIDGE_SIGNAL, _bridge_signal_flag.set)
        return "loop"
    except (NotImplementedError, RuntimeError, ValueError):
        pass
    try:
        _signal.signal(BRIDGE_SIGNAL, lambda signum, frame: _bridge_signal_flag.set())
        return "signal"
    except ValueError:  # not the main thread — poll-only
        return "unavailable"


def install_process_bridge(*, role: str, poll_interval: float = 3.0) -> None:
    """Claim this process as a long-running ARC process: register it in
    .arc/runtime/processes/, install the SIGUSR1 handler (best-effort),
    and start the reload-stamp watcher. Requires a running event loop and
    an active kernel. Idempotent — a second call is a no-op.

    Also switches the kernel's settings to serve from memory (settings and
    secrets loaded once, here) and starts the settings watcher
    (_settings_loop) that keeps them current. A store that can't be read
    raises here: a process that can't read its settings should not start.

    Deliberately NOT called by arc.boot() — see module docstring."""
    global _bridge_task, _settings_task, _bridge_signal_installed, _bridge_pidfile, _bridge_role
    if _bridge_task is not None and not _bridge_task.done():
        return
    kernel = _state.get_kernel()
    if kernel is None:
        raise EventsError("install_process_bridge() requires arc.boot() first.")
    loop = asyncio.get_running_loop()
    if kernel.settings is not None:
        kernel.settings.serve_from_memory()
        _settings_task = loop.create_task(_settings_loop())

    how = _install_signal_handler()
    _bridge_signal_installed = how != "unavailable"
    _bridge_role = role
    if kernel.project_root is not None:
        _bridge_pidfile = register_process(
            kernel.project_root, role=role, settings_at_start=_settings_at_start(kernel)
        )
    _bridge_task = loop.create_task(_bridge_loop(poll_interval))
    _logger.info(
        "%s ready (pid=%s)",
        role,
        os.getpid(),
        extra={
            "role": role, "pid": os.getpid(), "signal": how, "poll_interval": poll_interval,
            "settings": "memory" if _settings_task is not None else "none",
        },
    )


async def uninstall_process_bridge() -> None:
    """Tear the bridge down: cancel the watcher, restore SIGUSR1's default
    disposition, remove this process's registry entry, and put the
    settings back to reading the store on every call. Safe to call even
    if install never ran."""
    global _bridge_task, _settings_task, _bridge_signal_installed, _bridge_pidfile
    tasks = [t for t in (_bridge_task, _settings_task) if t is not None]
    _bridge_task = _settings_task = None
    loop = asyncio.get_running_loop()
    for task in [*tasks, *(t for t in list(_dispatching) if t.get_loop() is loop)]:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    kernel = _state.get_kernel()
    if tasks and kernel is not None and kernel.settings is not None:
        kernel.settings.serve_from_store()
    if _bridge_signal_installed and BRIDGE_SIGNAL is not None:
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
            asyncio.get_running_loop().remove_signal_handler(BRIDGE_SIGNAL)
        with contextlib.suppress(ValueError):
            _signal.signal(BRIDGE_SIGNAL, _signal.SIG_DFL)
        _bridge_signal_installed = False
    if _bridge_pidfile is not None:
        with contextlib.suppress(OSError):
            _bridge_pidfile.unlink(missing_ok=True)
        _bridge_pidfile = None
