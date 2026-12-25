"""
arc.runtime
------------------
`arc.boot()` — the runtime counterpart to the CLI tooling. The CLI mutates the
project (install/build/enable); boot() only ever reads it.

Boot contract (Architecture §3.6):
  * runs at EVERY process start,
  * read-only — never mutates plugins.lock, settings, or anything on disk,
  * fully offline — no git, no PyPI,
  * safe to run on every replica simultaneously,
  * idempotent within a process — a second boot() is a no-op returning the
    same Kernel; pass force=True to rebuild (tests, embedding).

Sequence:
  1. locate the project root: explicit argument > $ARC_PROJECT_ROOT > walk up
     from cwd looking for .arc/arc.toml;
  2. read .arc/plugins.lock (source of truth for what is enabled) and the
     installed `arc.plugins` entry points;
  3. resolve a BootPlan (arc.resolver — pure; the same function powers
     `arc doctor` as a dry run);
  4. bind this project's SettingsManager onto the Kernel, making the
     module-level arc.settings API live (§3.5);
  5. call each plugin's register(kernel) in topological order — the active
     kernel is published *before* execution, so a plugin may use
     arc.<earlier_capability> and arc.settings inside register();
  6. every exported capability becomes reachable as arc.<name> via the
     package's PEP 562 __getattr__.
"""

from __future__ import annotations

import asyncio
import os
import threading
import warnings
from pathlib import Path
from typing import Any, Awaitable, Callable, Coroutine, Iterable

from . import _state
from .kernel import ArcAdvisory, Kernel, KernelError
from .registry import RegistryError, load_lock
from .resolver import PluginSpec, discover_entry_points, resolve
from .settings import SettingsError, SettingsManager


class BootError(KernelError):
    """arc.boot() could not start the process."""


_boot_lock = threading.Lock()


def find_project_root(start: Path | None = None) -> Path | None:
    """
    Locate the ARC project root. $ARC_PROJECT_ROOT wins when set (and is
    validated loudly — explicit configuration that is wrong should never be
    silently ignored); otherwise walk up from `start`/cwd looking for
    .arc/arc.toml. Returns None when no project is found.
    """
    env_root = os.environ.get("ARC_PROJECT_ROOT")
    if env_root:
        root = Path(env_root).expanduser().resolve()
        if not (root / ".arc" / "arc.toml").exists():
            raise BootError(
                f"$ARC_PROJECT_ROOT is set to '{root}', but no .arc/arc.toml "
                f"exists there — fix or unset the variable."
            )
        return root

    current = (start or Path.cwd()).resolve()
    for candidate in (current, *current.parents):
        if (candidate / ".arc" / "arc.toml").exists():
            return candidate
    return None


def boot(
    project_root: str | Path | None = None,
    *,
    force: bool = False,
    entry_points: Iterable[Any] | None = None,
) -> Kernel:
    """
    Boot the ARC runtime for this process and return the Kernel.

    `entry_points` overrides installed-entry-point discovery — for tests and
    embedding; production callers never pass it.
    """
    with _boot_lock:
        existing = _state.get_kernel()
        if existing is not None:
            if not force:
                return existing
            _state.set_kernel(None)

        if project_root is not None:
            root = Path(project_root).expanduser().resolve()
            if not (root / ".arc" / "arc.toml").exists():
                raise BootError(
                    f"project_root was given as '{root}', but no .arc/arc.toml "
                    f"exists there — is this really an ARC project? "
                    f"Run `arc init` first."
                )
        else:
            root = find_project_root()
            if root is None:
                raise BootError(
                    "Not inside an ARC project — no .arc/arc.toml found in the "
                    "current directory or any parent. Run from within a project, "
                    "pass boot(project_root=...), or set $ARC_PROJECT_ROOT."
                )

        try:
            lock_doc = load_lock(root / ".arc" / "plugins.lock")
        except RegistryError as exc:
            raise BootError(str(exc)) from exc
        eps = tuple(entry_points) if entry_points is not None else discover_entry_points()
        plan = resolve(root, lock_doc=lock_doc, entry_points=eps)

        settings_manager = SettingsManager(root / ".arc")
        kernel = Kernel(project_root=root, settings=settings_manager, plan=plan)

        # Before anything else, including the plugin registration loop below
        # — so any logging.getLogger(...) call a plugin's own register()
        # makes is already captured. (kernel.advise() itself is a separate,
        # existing mechanism — Python's warnings module, not logging — and
        # is untouched by this.) See arc.log's own docstring for why root-
        # logger configuration lives here rather than in each plugin/CLI
        # entrypoint separately.
        from . import deploy_settings as _deploy_settings
        from . import errors as _errors
        from . import guard as _guard
        from . import log as _log
        from . import tracing as _tracing
        from . import tz as _tz

        _log.configure(kernel)
        # Declared before the plugin loop below (not inside it) so every
        # plugin's own register() — pgdb's connection setup, relay's
        # kwarg coercion — can already call arc.tz.server_timezone(),
        # regardless of load order.
        _tz.declare(kernel)
        # Same reasoning: pgdb's own register()/open() may need to know
        # whether tracing is configured (its query-logger registration),
        # so these must be declared before the plugin loop too.
        _tracing.declare(kernel)
        # Error tracking's settings (the tracker's DSN and so on) for the same reason: any plugin may
        # call arc.errors.capture() from its own register() or from the first request.
        _errors.declare(kernel)
        # How the project is run (restart command, job queues): declared so the admin Settings page lists them.
        _deploy_settings.declare(kernel)
        # Which connections may be opened, and to where (arc.http, the connection guard).
        _guard.declare(kernel)

        for warning in plan.warnings:
            kernel.advise(warning)
        try:
            secrets_provider = settings_manager.secrets_provider()
        except SettingsError as exc:
            raise BootError(str(exc)) from exc
        if secrets_provider == "local_file":
            # §3.5: fully supported tier for dev/self-hosted — advisory, never an error.
            kernel.advise(
                "local-file secrets provider in use (.arc/arc.store.db, encrypted "
                "with .arc/arc.mkey) — a supported tier for dev and self-hosted "
                "deployments. Where a platform injects secrets (containers, a secrets "
                "manager, CI), set [secrets].provider = \"env\" in .arc/arc.toml and give "
                "each process ARC_SECRET_<KEY> variables instead. Advisory only; "
                "startup is never blocked."
            )

        # Publish BEFORE executing registers: topological order means a plugin
        # may legitimately use arc.<earlier_capability> and arc.settings inside
        # its own register(). Any failure below tears this back down.
        _state.set_kernel(kernel)
        try:
            _guard.start(kernel)  # before the plugins: each tells it the addresses in its own settings
            for spec in plan.load_order:
                register = _load_register(spec)
                kernel._begin_plugin(spec)
                try:
                    register(kernel)
                except KernelError:
                    raise
                except Exception as exc:
                    raise BootError(
                        f"plugin '{spec.name}' raised during register(): "
                        f"{exc.__class__.__name__}: {exc}"
                    ) from exc
                kernel._finish_plugin(spec)
        except BaseException:
            _state.set_kernel(None)
            raise

        # Every plugin has now register()'d, so every declare(type=...) call
        # has happened — validate every typed key's CURRENT value once here
        # (§1 P0: "boot-time failure beats first-use failure") rather than
        # leaving a bad value to surface the first time something calls
        # get() for it, possibly mid-request.
        try:
            settings_manager.validate_declared()
            _tz.server_timezone()  # eager IANA-name check — same "fail at boot" reasoning
            _tracing.validate_sample_rate(kernel)  # eager range checks (sample rate, exporter timeouts), same reasoning
            _guard.validate(kernel)
        except SettingsError as exc:
            _state.set_kernel(None)
            raise BootError(str(exc)) from exc

        # Every key is declared by now: copy the descriptions the code gives them into the settings store, where
        # the admin Settings page reads (and lets an administrator rewrite) them. Writes nothing when nothing
        # changed, so the processes that start together do not queue up on the file.
        settings_manager.sync_descriptions()
        # ...and when a change to each is used (live / restart / deploy), so `arc settings set` can say so
        # without booting the plugins. After the descriptions: it labels only rows that exist.
        settings_manager.sync_applies()
        # ...and each key's type and format check, so `arc settings set` can refuse a value of the wrong type without
        # booting the plugins, and knows which keys it must boot for. Also after the descriptions (rows must exist).
        settings_manager.sync_types()

        missing_sdk = _errors.sentry_missing_notice(kernel)
        if missing_sdk:
            kernel.advise(missing_sdk)

        on_default = settings_manager.secrets_on_default()
        if on_default:
            kernel.advise(
                f"secret(s) {', '.join(on_default)} have no stored value and are using "
                "the default declared in code — fine for development, not for production. "
                "Set each with `arc settings set <key> <value> --secret`. Advisory only; "
                "startup is never blocked."
            )

        return kernel


def shutdown() -> None:
    """
    Clear the process-wide kernel so the next boot() starts fresh. Primarily
    for tests and embedding. No lifecycle/teardown hooks are invoked — that
    surface belongs to the future arc.health/lifecycle design, not here.
    """
    _state.set_kernel(None)


def _ended_well(exc: BaseException) -> bool:
    """A command leaving early on purpose: typer.Exit() / sys.exit() with code 0."""
    if isinstance(exc, SystemExit):
        return exc.code in (None, 0)
    return getattr(exc, "exit_code", None) == 0


async def as_one_transaction(kernel: Kernel, work: Callable[[], Awaitable[Any]]) -> Any:
    """`await work()` with everything it writes through arc.relay in one transaction: saved together when it
    returns (or exits with code 0), undone together when it raises. Then waits until the jobs it queued are
    handed over, since the process usually ends next. Without relay it is just `await work()`."""
    relay = kernel.get("relay") if kernel.has("relay") else None
    in_transaction = getattr(relay, "run_in_transaction", None)
    if in_transaction is None:
        return await work()
    left_early: BaseException | None = None

    async def call() -> Any:
        nonlocal left_early
        try:
            return await work()
        except BaseException as exc:
            if not _ended_well(exc):
                raise
            left_early = exc
            return None

    result = await in_transaction(call)
    await relay.wait_for_enqueued()
    if left_early is not None:
        raise left_early
    return result


def run_async(
    coro: Coroutine[Any, Any, Any],
    *,
    open: Iterable[str] = (),  # noqa: A002 - deliberate API name, matches the Improvement Doc's own proposal
    project_root: str | Path | None = None,
    entry_points: Iterable[Any] | None = None,
) -> Any:
    """
    Boot, open the named capabilities, run `coro`, close them again in
    reverse order, and return whatever `coro` returned — the one shared
    replacement for the boot-then-open dance every CLI entrypoint used to
    hand-roll separately (authn/cli.py, lineup/cli.py, pgdb/cli.py — §1
    P0). Each was subtly different and none tore anything down on error;
    this always closes what it opened, even when `coro` raises.

        arc.runtime.run_async(do_the_thing(), open=("pgdb", "redix"))

    What `coro` writes through arc.relay is one transaction (as_one_transaction): a command that fails
    half-way leaves nothing half-done. A command that never ends (a listener), or that must keep each step,
    saves with `new_transaction=True`.

    A name in `open` that isn't actually registered this boot (e.g. an
    optional capability like redix) is silently skipped — same posture as
    authn's own `hasattr(arc, "redix")` check before opening it, just
    generalized. A registered capability with no open()/close() method
    (duck-typed, same convention Gateway's lifespan sweep already uses) is
    skipped too, not an error.

    `coro` is an already-constructed coroutine object (the result of
    calling an async function, not the function itself) — safe to build
    outside this function and hand in, since a bare coroutine object isn't
    bound to any event loop until something actually awaits it.

    `entry_points` overrides installed-entry-point discovery, same as
    boot()'s own parameter of the same name — for tests and embedding;
    production callers never pass it.
    """

    async def _main() -> Any:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ArcAdvisory)
            kernel = boot(project_root=project_root, entry_points=entry_points)

        opened: list[Any] = []
        try:
            for name in open:
                if not kernel.has(name):
                    continue
                cap = kernel.get(name)
                open_fn = getattr(cap, "open", None)
                if callable(open_fn):
                    await open_fn()
                    opened.append(cap)

            async def work() -> Any:
                return await coro

            return await as_one_transaction(kernel, work)
        finally:
            for cap in reversed(opened):
                close_fn = getattr(cap, "close", None)
                if callable(close_fn):
                    await close_fn()

    return asyncio.run(_main())


def _load_register(spec: PluginSpec) -> Any:
    """Import the plugin's entry point and return its register(kernel) callable."""
    ep = spec.entry_point
    if ep is None:  # defensive: resolve() always attaches one for enabled specs
        raise BootError(
            f"plugin '{spec.name}' has no entry point attached — internal resolution error."
        )
    try:
        target = ep.load()
    except Exception as exc:
        raise BootError(
            f"could not import plugin '{spec.name}' "
            f"(entry point '{getattr(ep, 'value', '?')}'): "
            f"{exc.__class__.__name__}: {exc}"
        ) from exc
    if callable(target):
        return target
    register = getattr(target, "register", None)
    if callable(register):
        return register
    raise BootError(
        f"the entry point for plugin '{spec.name}' must reference a callable "
        f"register(kernel) function (e.g. \"{spec.name} = 'yourpkg:register'\") "
        f"or a module defining one — got {type(target).__name__}."
    )
