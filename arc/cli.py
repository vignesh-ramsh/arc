"""
arc.cli
--------------
The `arc` command. Subcommands implemented here:

    arc init [project_name] [--env dev|staging|prod] [--master-key-file PATH|-]
    arc backup [--db] [--files] [--settings] [--logs] [--out DIR] [--no-encrypt] [--keep N]
    arc backup schedule [--at HH:MM] [--keep N] | --off
    arc backup nightly
    arc restore [DB_FILE] [--files FILE] [--settings FILE] [--secrets] [--exclude KEY] [--force] [--check]
    arc master-key rotate [--key-file PATH|-] [--old-key-file PATH] [--yes]
    arc build [-p/--plugin NAME] [--no-lock] [--fe-cmd "npm run build"] [--no-fe]
    arc settings get <key> [--reveal]
    arc settings list [--secrets]
    arc settings set <key> <value> [--secret]
    arc settings delete <key>
    arc settings access-log [--key K] [--limit N]
    arc plugin enable <name> [<name> ...]
    arc plugin disable <name> [<name> ...] [--wipe]
    arc plugin list
    arc doctor [--json]
    arc events [--kind hooks|events] [--table T] [--plugin P] [--json]
    arc stubs
    arc perform <target> [--args '[...]'] [--kwargs '{...}']
    arc console
"""

from __future__ import annotations

import asyncio
import enum
import importlib
import importlib.util
import inspect
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import warnings
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlparse

import tomlkit
import typer
from rich.console import Console
from rich.table import Table

from . import deploy, nightly, permissions, registry, sizing, store, update as update_module
from .backup import add_lines
from .backupcmd import backup_app as _backup_app, restore_command as _restore_command
from .deploy_settings import GATEWAY_WORKERS_KEY, LINEUP_QUEUES_KEY, LINEUP_WORKERS_KEY, RESTART_COMMAND_KEY
from .doctor import doctor as _doctor_command
from .eventscmd import events as _events_command
from .errorscmd import errors_command as _errors_command
from .healthcmd import health as _health_command
from .masterkeycmd import app as _master_key_app, choose_master_key
from .plugin_cli import mount_plugin_clis
from .runtime import as_one_transaction
from .secrets import SecretsError
from .settings import REDACTED, SettingsError, SettingsManager, cli_actor, set_process_actor
from .status import status as _status_command
from .stubs import stubs as _stubs_command
from .supervision import Supervisor, stop_seconds

app = typer.Typer(name="arc", help="ARC kernel CLI", no_args_is_help=True)


@app.callback()
def _record_cli_actor() -> None:
    """Every write made by an `arc ...` command (a plugin's own subcommands and routines included) is
    recorded as cli:<os user>@<host> unless a job it runs says otherwise."""
    set_process_actor(cli_actor())
settings_app = typer.Typer(help="Get, set, or delete a setting.", no_args_is_help=True)
plugin_app = typer.Typer(help="Enable, disable, or list plugins.", no_args_is_help=True)
deploy_app = typer.Typer(
    help="Generate/manage this project's process-supervisor integration.", no_args_is_help=True
)
disable_app = typer.Typer(help="Turn off something arc deploy turned on.", no_args_is_help=True)
logs_app = typer.Typer(help="The log collector: the one writer of logs/*.jsonl.", no_args_is_help=True)
app.add_typer(settings_app, name="settings")
app.add_typer(logs_app, name="logs")
app.add_typer(_backup_app, name="backup")
app.command(name="restore")(_restore_command)
app.add_typer(_master_key_app, name="master-key")
app.add_typer(plugin_app, name="plugin")
app.add_typer(deploy_app, name="deploy")
app.add_typer(disable_app, name="disable")
app.command(name="doctor")(_doctor_command)
app.command(name="events")(_events_command)
app.command(name="errors")(_errors_command)
app.command(name="health")(_health_command)
app.command(name="status")(_status_command)
app.command(name="stubs")(_stubs_command)
mount_plugin_clis(app)


def _find_arc_bin() -> str | None:
    """Same resolution `arc run`'s own launch of granian/arc already uses
    (see that command's own comment): the venv's own bin/ next to THIS
    interpreter first — matters under a minimal-PATH invoker like systemd
    — falling back to a bare PATH lookup."""
    candidate = str(Path(sys.executable).parent / "arc")
    if Path(candidate).is_file():
        return candidate
    return shutil.which("arc")


def _regenerate_stubs_best_effort(root: Path) -> None:
    """Called after anything that changes what `arc.<capability>` should
    resolve to for THIS project (a plugin installed/scaffolded/enabled/
    disabled, or a full rebuild) — keeps arc/__init__.pyi (arc stubs, see
    that module's own docstring) from silently going stale.

    Deliberately best-effort: a broken plugin mid-edit failing to import
    must not also fail the command that triggered this — build/install/
    restart/etc. all have a more important job than regenerating IDE
    stubs. Run `arc stubs` directly for the full error if this warns."""
    arc_bin = _find_arc_bin()
    if arc_bin is None:
        console.print(
            "[yellow]Warning: could not locate `arc` to regenerate IDE stubs — "
            "run `arc stubs` manually.[/yellow]"
        )
        return
    result = subprocess.run([arc_bin, "stubs"], cwd=root, capture_output=True, text=True)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        console.print(
            f"[yellow]Warning: `arc stubs` failed to regenerate IDE stubs "
            f"({detail[-1] if detail else 'unknown error'}) — run `arc stubs` "
            f"directly for the full error.[/yellow]"
        )
    else:
        console.print("[dim]IDE stubs (arc/__init__.pyi) refreshed.[/dim]")

console = Console()
err_console = Console(stderr=True, style="bold red")


# --------------------------------------------------------------------------- #
# Shared helpers
# --------------------------------------------------------------------------- #
def find_project_root(start: Path | None = None) -> Path:
    """Walk upward from `start` (default: cwd) looking for a .arc/arc.toml."""
    current = (start or Path.cwd()).resolve()
    for candidate in [current, *current.parents]:
        if (candidate / ".arc" / "arc.toml").exists():
            return candidate
    err_console.print(
        "Not an ARC project (no .arc/arc.toml found in this directory or any parent). "
        "Run `arc init` first."
    )
    raise typer.Exit(code=1)


def run(cmd: list[str], cwd: Path) -> None:
    console.print(f"[dim]$ {' '.join(cmd)}[/dim]")
    result = subprocess.run(cmd, cwd=cwd)
    if result.returncode != 0:
        err_console.print(f"Command failed: {' '.join(cmd)}")
        raise typer.Exit(code=result.returncode)


# --------------------------------------------------------------------------- #
# arc init
# --------------------------------------------------------------------------- #
@app.command()
def init(
    project_name: str = typer.Argument(
        None, help="Directory to create. Defaults to the current directory."
    ),
    kernel_repo: str = typer.Option(
        os.environ.get("ARC_KERNEL_REPO", ""),
        "--kernel-repo",
        help="Git URL (or local path) to clone the kernel from into arc/. "
        "Can also be set via the ARC_KERNEL_REPO env var.",
    ),
    kernel_branch: str = typer.Option("main", "--kernel-branch", help="Branch/tag to clone."),
    master_key_file: Path = typer.Option(
        None,
        "--master-key-file",
        help="Use the master key in this file (64 hex characters; '-' reads standard input) instead of "
        "generating one. Without it, a terminal is asked for a key and pressing Enter generates one.",
    ),
) -> None:
    """
    Scaffold a new ARC instance: arc/ (kernel, git-cloned), plugins/, .arc/,
    logs/, backups/ — and wire it all up as a single uv workspace. The project is
    backed up every night at 00:01, by this machine's cron (`arc backup schedule`).
    """
    root = Path(project_name).resolve() if project_name else Path.cwd()
    root.mkdir(parents=True, exist_ok=True)

    arc_dir = root / ".arc"
    permissions.create_private_dir(arc_dir)  # 0700; a project that already has one keeps its mode
    (arc_dir / "runtime").mkdir(parents=True, exist_ok=True)

    (root / "plugins").mkdir(parents=True, exist_ok=True)
    # logs hold client addresses and tracebacks; backups hold database dumps (every password hash).
    # Neither is for other users on the machine. An existing folder keeps its mode (`arc doctor --fix`).
    permissions.create_private_dir(root / "logs", permissions.SHARED_DIR_MODE)
    permissions.create_private_dir(root / "backups")
    for keep in ["logs", "backups"]:
        (root / keep / ".gitkeep").touch(exist_ok=True)

    # --- kernel source: clone arc/ if it doesn't already exist -------------
    kernel_dir = root / "arc"
    if kernel_dir.exists():
        console.print(f"[yellow]{kernel_dir} already exists — leaving untouched.[/yellow]")
    elif kernel_repo:
        run(["git", "clone", "--branch", kernel_branch, kernel_repo, str(kernel_dir)], cwd=root)
    else:
        err_console.print(
            "No --kernel-repo given and ARC_KERNEL_REPO is not set. "
            "The kernel source has nothing to clone from.\n"
            "Pass --kernel-repo <git-url-or-path>, or set ARC_KERNEL_REPO once "
            "in your shell profile so every `arc init` picks it up automatically."
        )
        raise typer.Exit(code=1)

    # --- master key ----------------------------------------------------
    mkey_path = arc_dir / "arc.mkey"
    if mkey_path.exists():
        console.print(f"[yellow]{mkey_path} already exists — leaving untouched.[/yellow]")
        if master_key_file is not None:
            console.print(
                "[yellow]--master-key-file ignored: an existing master key is never overwritten "
                "(use `arc master-key rotate` to change it).[/yellow]"
            )
    else:
        # A key you choose is what lets a new project open a backup made by an old one without swapping keys
        # later. Never taken from the command line itself (shell history, `ps`): a file, the hidden prompt, or
        # generated as before.
        try:
            master_key, generated = choose_master_key(master_key_file)
        except SecretsError as exc:
            err_console.print(str(exc))
            raise typer.Exit(code=1) from exc
        permissions.write_private_file(mkey_path, master_key)
        console.print(
            f"[green]{'Generated master key' if generated else 'Wrote the master key you provided'}: {mkey_path}[/green]"
        )

    # --- arc.toml --------------------------------------------------------
    # [project]/[logging]/[secrets].provider only — structural/bootstrap
    # config, still plain text and git-tracked. Per-key settings/secrets
    # values themselves live in arc.store.db (SQLite, seeded just below),
    # never here — see arc/arc/settings.py's own module docstring.
    toml_path = arc_dir / "arc.toml"
    if toml_path.exists():
        console.print(f"[yellow]{toml_path} already exists — leaving untouched.[/yellow]")
    else:
        doc = tomlkit.document()

        project_table = tomlkit.table()
        project_table["name"] = root.name
        doc["project"] = project_table

        secrets_section = tomlkit.table()
        secrets_section["provider"] = "local_file"
        doc["secrets"] = secrets_section

        toml_path.write_text(tomlkit.dumps(doc))
        console.print(f"[green]Wrote default {toml_path}[/green]")

    # --- settings/secrets store -------------------------------------------
    # Constructing SettingsManager is enough to create an empty
    # arc.store.db with its schema (or migrate a pre-existing
    # arc.toml [settings]/arc.secrets pair, for `arc init` re-run against
    # an old project directory that predates this store).
    SettingsManager(arc_dir)
    console.print(f"[green]Settings/secrets store ready: {arc_dir / 'arc.store.db'}[/green]")

    # --- plugins.lock skeleton --------------------------------------------
    lock_path = arc_dir / "plugins.lock"
    if not lock_path.exists():
        registry.save_lock(lock_path, _load_lock(lock_path))
        console.print(f"[green]Created empty {lock_path}[/green]")

    # --- .gitignore --------------------------------------------------------
    # --- config/services.toml: which other servers plugins may call; all comments to begin with ---
    from . import _services_file

    services_path = root / _services_file.FILE
    if not services_path.exists():
        services_path.parent.mkdir(exist_ok=True)
        services_path.write_text(_services_file.TEMPLATE, encoding="utf-8")
        console.print(f"[green]Wrote {services_path}[/green]")

    # arc/ and plugins/*/ are each their OWN independent git repos. If this
    # project root is also a git repo, git would otherwise treat them as
    # "embedded repositories" (silently skipped or added as a dangling
    # gitlink, not real tracked files) — so the outer repo ignores their
    # contents entirely and each is managed via its own remote instead.
    gitignore_entries = [
        ".arc/arc.mkey",
        ".arc/arc.rkey",
        ".arc/arc.store.db",
        ".arc/arc.store.db-wal",
        ".arc/arc.store.db-shm",
        ".arc/arc.secrets*",  # legacy pre-SQLite store + its migration backup, if present
        ".arc/runtime/",
        "logs/*.log",
        "backups/*",  # `arc backup`: business data, never for git
        "!backups/.gitkeep",
        ".venv/",
        "__pycache__/",
        "/arc/",
        "/plugins/*/",
    ]
    gitignore_path = root / ".gitignore"
    existing = gitignore_path.read_text().splitlines() if gitignore_path.exists() else []
    add_lines(gitignore_path, [entry for entry in gitignore_entries if entry not in existing])

    # --- .vscode/settings.json: type checking, so arc.relay's generated
    # overload stubs (arc stubs, see stubs.py's own docstring) actually show
    # up as red-underline editor errors. Pylance's completions/hover work
    # off the same stubs regardless of this setting — only diagnostics are
    # gated by it — so without this a typo'd table/field name autocompletes
    # fine and silently never gets flagged, which is exactly the confusing
    # half-working state this exists to avoid.
    #
    # Merges into an existing settings.json rather than overwriting it
    # (same posture as pgdb's own _write_local_schemas, which later adds
    # its json.schemas entries to this same file) and never overrides a key
    # a developer already set on purpose — setdefault, not assignment.
    vscode_dir = root / ".vscode"
    vscode_dir.mkdir(exist_ok=True)
    settings_path = vscode_dir / "settings.json"
    try:
        vscode_settings = json.loads(settings_path.read_text()) if settings_path.exists() else {}
    except json.JSONDecodeError:
        console.print(
            f"[yellow]warning:[/yellow] {settings_path} is not valid JSON — leaving it "
            f'untouched. Add "python.analysis.typeCheckingMode": "basic" by hand if you '
            f"want arc.relay's generated field-name checks to show as editor errors."
        )
    else:
        vscode_settings.setdefault(
            "python.defaultInterpreterPath", "${workspaceFolder}/.venv/bin/python"
        )
        vscode_settings.setdefault("python.analysis.typeCheckingMode", "basic")
        settings_path.write_text(json.dumps(vscode_settings, indent=2) + "\n")
        console.print(f"[green]Wrote {settings_path}[/green]")

    # --- root pyproject.toml: a uv WORKSPACE, not a single package ---------
    # arc/ and every plugins/* are independent packages with their own
    # pyproject.toml; the root just aggregates them into one shared venv
    # and one shared lock file. The root itself ships no code, hence
    # tool.uv.package = false.
    pyproject = root / "pyproject.toml"
    if not pyproject.exists():
        doc = tomlkit.document()
        project_table = tomlkit.table()
        project_table["name"] = root.name
        project_table["version"] = "0.1.0"
        project_table["requires-python"] = ">=3.12"
        project_table["dependencies"] = tomlkit.array()
        doc["project"] = project_table

        uv_table = tomlkit.table()
        uv_table["package"] = False
        doc["tool"] = tomlkit.table()
        doc["tool"]["uv"] = uv_table

        workspace_table = tomlkit.table()
        workspace_table["members"] = ["arc", "plugins/*"]
        doc["tool"]["uv"]["workspace"] = workspace_table

        pyproject.write_text(tomlkit.dumps(doc))
        console.print(f"[green]Wrote workspace {pyproject}[/green]")

    run(["uv", "sync", "--all-packages"], cwd=root)

    nightly.set_up(root)

    console.print(f"\n[bold green]ARC instance scaffolded at: {root}[/bold green]")
    console.print(
        "[yellow]Using local-file secrets — fine for dev/self-hosted. "
        "Set provider = \"env\" under \\[secrets] in .arc/arc.toml to take secrets from "
        "ARC_SECRET_<KEY> environment variables instead.[/yellow]"
    )


def _infer_plugin_name(github_url: str) -> str:
    """github.com/org/foo-plugin(.git) -> foo-plugin"""
    path = urlparse(github_url).path if "://" in github_url else github_url
    stem = path.rstrip("/").rsplit("/", 1)[-1]
    return stem[:-4] if stem.endswith(".git") else stem


@app.command()
def install(
    github_url: str = typer.Argument(..., help="Git URL of the plugin repo to clone."),
    branch: str = typer.Option(
        None, "--branch", help="Branch/tag to clone. Defaults to the repo's default branch."
    ),
    name: str = typer.Option(
        None, "--name", help="Directory name under plugins/. Inferred from the URL if omitted."
    ),
) -> None:
    """
    Clone a plugin's git repo into plugins/<name> and register it —
    analogous to `bench get-app`. Installs the plugin's own declared
    Python dependencies via the uv workspace; no network dependency
    resolution beyond the clone itself and a single `uv sync`.
    """
    root = find_project_root()
    plugin_name = name or _infer_plugin_name(github_url)
    target = root / "plugins" / plugin_name

    if target.exists():
        err_console.print(
            f"plugins/{plugin_name} already exists. "
            f"Pass --name to install under a different directory, or remove it first."
        )
        raise typer.Exit(code=1)

    clone_cmd = ["git", "clone"]
    if branch:
        clone_cmd += ["--branch", branch]
    clone_cmd += [github_url, str(target)]
    run(clone_cmd, cwd=root)

    manifest_path = target / "plugin.toml"
    if not manifest_path.exists():
        err_console.print(
            f"{github_url} was cloned into plugins/{plugin_name}, but it has no "
            f"plugin.toml at its root — this doesn't look like an ARC plugin. "
            f"Removing the clone."
        )
        shutil.rmtree(target, ignore_errors=True)
        raise typer.Exit(code=1)

    console.print("Installing dependencies via the workspace...")
    run(["uv", "sync", "--all-packages"], cwd=root)

    manifest = registry.read_manifest(manifest_path)
    lock_path = root / ".arc" / "plugins.lock"
    lock_doc = _load_lock(lock_path)
    lock_doc = registry.merge_manifests_into_lock(lock_doc, [manifest])
    registry.save_lock(lock_path, lock_doc)

    console.print(
        f"[bold green]Installed '{plugin_name}' "
        f"(capability: {manifest.capability}) and enabled it.[/bold green]"
    )

    all_manifests = registry.discover_plugins(root / "plugins")
    for w in registry.validate_requires(all_manifests):
        console.print(f"[yellow]Warning: {w}[/yellow]")

    _regenerate_stubs_best_effort(root)


_PLUGIN_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def _toml_text(value: str) -> str:
    """`value` as a TOML basic string, quotes included."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _plugin_template_files(name: str, title: str | None = None, description: str = "") -> dict[str, str]:
    """Every file `arc new-plugin` writes, keyed by path relative to
    plugins/<name>/. schemas/patches/routines/hooks/api/tasks/events.py sit
    directly at that level, siblings of the <name>/ package dir (and of
    migrations/, plugin.toml, pyproject.toml) — none of them are loaded
    via a real Python import (register_model/register_hooks/register_api/
    register_tasks/arc.events.register_from all take an arbitrary Path
    and load it directly), so there's no reason to nest them inside the
    importable package itself. Only <name>/__init__.py, <name>/py.typed,
    and <name>/ui/ stay nested — those genuinely are (or belong next to)
    real package code.

    hooks/api/tasks get real .py files with the whole example commented
    out line-by-line — loaded for real via register_hooks/register_api/
    register_tasks the moment the plugin boots, so an uncommented
    decorator would immediately do something (register a live hook, a
    real HTTP-reachable endpoint, a real background job) — not what a
    starter file should do by default. schemas/patches get a README
    instead of a same-shape sample .json: JSON has no comment syntax, so
    a real .json file there would be loaded as an ACTUAL schema by
    pgdb.register_model() the moment this plugin boots, silently
    creating a real table nobody asked for.

    events.py gets the same commented-out-example treatment as hooks/api/
    tasks, but — unlike those — arc.events.register_from() requires the
    loaded module to define a callable register(kernel) (an authoring
    mistake worth failing loudly on for a real plugin's real events.py),
    so the scaffold's register(kernel) itself stays a real, uncommented
    no-op: harmless on a fresh boot, and the one line to uncomment once
    you add a real subscription above it."""
    return {
        ".gitignore": "__pycache__/\n",
        "plugin.toml": (
            "[plugin]\n"
            f'name = "{name}"\n'
            f"title = {_toml_text(title or registry.default_title(name))}\n"
            f"description = {_toml_text(description)}\n"
            'version = "0.1.0"\n'
            f'capability = "{name}"\n'
            'requires = ["pgdb", "relay"]\n'
            'optional_requires = ["gateway"]\n'
        ),
        "pyproject.toml": (
            "[project]\n"
            f'name = "{name}"\n'
            'version = "0.1.0"\n'
            f'description = "ARC business plugin: {name}"\n'
            'requires-python = ">=3.12"\n'
            "dependencies = []\n"
            "\n"
            '[project.entry-points."arc.plugins"]\n'
            f'{name} = "{name}:register"\n'
            "\n"
            "[build-system]\n"
            'requires = ["hatchling"]\n'
            'build-backend = "hatchling.build"\n'
            "\n"
            "[tool.hatch.build.targets.wheel]\n"
            f'packages = ["{name}"]\n'
        ),
        f"{name}/__init__.py": (
            f'"""{name} — an ARC business plugin.\n'
            "\n"
            "Scaffolded by `arc new-plugin`. docs/arc.MD §3.9 (schemas/patches),\n"
            "§3.11 (hooks/api/tasks), §3.18 (events.py), §3.7 (directory\n"
            'conventions) cover how each of the files/directories below gets\n'
            'loaded.\n"""\n'
            "\n"
            "from pathlib import Path\n"
            "from typing import Any\n"
            "\n"
            "import arc\n"
            "\n"
            f'CAPABILITY = "{name}"\n'
            "\n"
            "\n"
            "def register(kernel: Any) -> None:\n"
            '    pgdb = kernel.get("pgdb")\n'
            '    pgdb.register_model(Path(__file__).parent.parent / "schemas")\n'
            '    pgdb.register_patches(Path(__file__).parent.parent / "patches")\n'
            '    pgdb.register_routines(Path(__file__).parent.parent / "routines")\n'
            "\n"
            '    relay = kernel.get("relay")\n'
            '    relay.register_hooks(Path(__file__).parent.parent / "hooks")\n'
            '    relay.register_api(Path(__file__).parent.parent / "api")\n'
            '    relay.register_tasks(Path(__file__).parent.parent / "tasks")\n'
            "\n"
            "    # This plugin's own arc.events.on(...) subscriptions, if any —\n"
            "    # see events.py's own module docstring.\n"
            '    arc.events.register_from(Path(__file__).parent.parent / "events.py")\n'
            "\n"
            "    # Serve this plugin's own UI, once you've built one — see ui/README.md.\n"
            '    # if kernel.has("gateway"):\n'
            '    #     ui_dist = Path(__file__).parent / "ui" / "dist"\n'
            "    #     if ui_dist.is_dir():\n"
            f'    #         kernel.get("gateway").mount_spa(ui_dist, prefix="{name}_desk")\n'
            "\n"
            "    kernel.export(\n"
            f'        CAPABILITY, object(), requires=["pgdb", "relay"], optional_requires=["gateway"]\n'
            "    )\n"
        ),
        # PEP 561 marker — every real plugin in this repo already ships one
        # (arc itself included) so type checkers/IDEs treat `import <name>`
        # as typed rather than falling back to Any everywhere; an empty
        # file is the entire spec, hatchling bundles it into the wheel for
        # free since it already lives inside packages=["<name>"].
        f"{name}/py.typed": "",
        "schemas/README.md": (
            "# schemas/\n\n"
            "One JSON file per table this plugin OWNS (creates). Loaded via "
            "`pgdb.register_model(...)` in `__init__.py`. The filename (minus "
            "`.json`) is the table's name, and what a REFERENCE/TABLE field's "
            "`target` elsewhere says: small letters, digits and `_`, no spaces "
            "(docs/arc.MD §3.9).\n\n"
            "Example — `department.json`:\n\n"
            "```json\n"
            "{\n"
            '  "system": false,\n'
            '  "audit": false,\n'
            '  "child": false,\n'
            '  "fields": [\n'
            '    {"id": "AA01", "name": "code", "type": "STRING", "unique": true, "required": true, "length": 8},\n'
            '    {"id": "AA02", "name": "dept_name", "type": "STRING", "required": true, "length": 100}\n'
            "  ],\n"
            '  "index": [{"key": "idx_dept_name", "fields": ["dept_name"]}]\n'
            "}\n"
            "```\n\n"
            "After adding or changing a schema file:\n"
            "1. `arc pgdb plan` — preview the diff, never touches the DB.\n"
            "2. `arc pgdb migrate` — apply it (run this yourself).\n"
        ),
        "patches/README.md": (
            "# patches/\n\n"
            "Add or modify fields YOU own on a table ANOTHER installed plugin "
            "owns. Same JSON shape as `schemas/`, minus `system`/`audit`/`child`. "
            "Never create a table here — that's `schemas/`'s job.\n\n"
            "**Never patch a table your own plugin owns.** Its fields and indexes "
            "belong in its schema file (`schemas/<table>.json`); `arc pgdb "
            "plan`/`migrate` refuse a patch on your own table, and say which "
            "schema to move it into (keep the field ids, so nothing changes in the "
            "database).\n\n"
            'A patch can\'t target a `"system": true` table (skipped with a '
            "warning at plan/migrate time — docs/arc.MD §3.9).\n\n"
            "Example — `Employee.json` (adding a field to a table some other "
            "installed plugin owns):\n\n"
            "```json\n"
            "{\n"
            '  "fields": [\n'
            '    {"id": "AB01", "name": "emergency_contact", "type": "STRING", "length": 100}\n'
            "  ]\n"
            "}\n"
            "```\n"
        ),
        "routines/001_routines.py": (
            '"""routines/*.py — run-once setup/seed work for this plugin: create the '
            "roles it needs, seed reference rows, backfill a new column. Loaded via "
            "pgdb.register_routines(...); applied by `arc pgdb migrate` (after the schema "
            "step) or on its own with `arc pgdb routines`. Never on boot or build.\n\n"
            "Each file is one routine: an `async def run()` with no arguments, run ONCE "
            "and then recorded in `_routines_history` (an edit to a file that already "
            "ran is reported, not re-run — add a new file for a new change). Use any "
            "plugin from inside it: arc.relay.save(...), arc.relay.sql(...), "
            "arc.lineup.enqueue(...), ...\n\n"
            "Order: files run in filename order within this plugin (prefix `001_`, "
            "`002_`, ... when one depends on another — optional), and plugins run in "
            "`requires` order. The first failure stops the run; later routines stay "
            "pending.\n\n"
            "Everything run() writes through arc.relay is saved together at the end, or not "
            "at all if it fails; it then runs again from the top next time. Backfilling a "
            "large table? Save each batch with new_transaction=True, so its rows are not "
            "locked for the whole run, and make the routine safe to run twice.\n\n"
            "This file defines no `run` yet, so it is inactive. Delete it, or rename it "
            'and uncomment what you need.\n"""\n'
            "\n"
            "# import arc\n"
            "#\n"
            "#\n"
            "# async def run() -> None:\n"
            '#     for role in ("HR Manager", "HR Executive"):\n'
            '#         # match_on makes save() an upsert, so a second run is a no-op.\n'
            '#         await arc.relay.save("Role", {"role_name": role}, match_on=["role_name"])\n'
        ),
        "hooks/example.py": (
            '"""hooks/<Table Name>.py — one file per table, named exactly after '
            "its schema (docs/arc.MD §3.11). Loaded via relay.register_hooks(...).\n\n"
            "Delete this file, or rename it to a real table and uncomment what "
            'you need. Nothing below runs until you do.\n"""\n'
            "\n"
            "# import arc\n"
            "#\n"
            "# @arc.relay.validate\n"
            "# async def check_something(ctx) -> None:\n"
            "#     if ctx.doc.some_field is None:\n"
            '#         arc.relay.throw("some_field is required", code="missing_field")\n'
            "#\n"
            "# @arc.relay.after_save\n"
            "# async def on_saved(ctx) -> None:\n"
            "#     if ctx.doc._is_new:\n"
            "#         arc.relay.log(f\"created {ctx.new['id']}\")\n"
        ),
        "api/example.py": (
            '"""api/*.py — whitelisted functions, not table-named (docs/arc.MD '
            "§3.11). Loaded via relay.register_api(...). Always callable directly "
            "via arc.relay.call(...); additionally reachable over HTTP at "
            "/api/v1/<plugin>.<function_name> when gateway is installed.\n\n"
            "Delete this file, or rename it and uncomment what you need.\n"
            '"""\n'
            "\n"
            "# import arc\n"
            "#\n"
            '# @arc.relay.whitelist(methods=["GET"], roles=["Guest"])\n'
            "# async def ping() -> dict:\n"
            '#     return {"ok": True}\n'
        ),
        "tasks/example.py": (
            '"""tasks/*.py — background/scheduled jobs (docs/arc.MD §3.11/'
            "§3.15). Loaded via relay.register_tasks(...). Durable + schedulable "
            "when the `lineup` plugin is installed; still runs in-process (just "
            "not durably) if it isn't — never depend on `lineup` directly, "
            "arc.relay.task/enqueue handle that automatically.\n\n"
            "Delete this file, or rename it and uncomment what you need.\n"
            '"""\n'
            "\n"
            "# import arc\n"
            "#\n"
            '# @arc.relay.task(queue="default")\n'
            "# async def send_something(employee_code: str) -> None:\n"
            "#     ...\n"
            "#\n"
            '# @arc.relay.task(queue="low", cron="0 2 * * *")\n'
            "# async def nightly_cleanup() -> None:\n"
            "#     ...\n"
        ),
        "events.py": (
            '"""events.py — this plugin\'s own `arc.events.on(...)` subscriptions '
            "(docs/arc.MD §3.18). Loaded by path via arc.events.register_from(...) "
            "in __init__.py's own register(kernel) — same mechanism as hooks/api/"
            "tasks, so this file has no real package identity of its own (a plain "
            f"`from {name} import ...` won't reach it; keep any constant a hook "
            "file also needs, e.g. an event name, in a real importable module "
            f"under {name}/ instead — see arc's own hrms._events for the pattern).\n\n"
            "Uncomment the example below once you have a real subscription. "
            "register(kernel) itself must stay defined — arc.events."
            "register_from() calls it unconditionally, and raises if it's "
            'missing.\n"""\n'
            "\n"
            "# import arc\n"
            "#\n"
            f'# SOME_EVENT = "{name}.something.happened"\n'
            "#\n"
            "# async def on_something(**payload) -> None:\n"
            '#     arc.relay.log(f"something happened: {payload}")\n'
            "\n"
            "\n"
            "def register(kernel) -> None:\n"
            "    pass\n"
            "    # arc.events.on(SOME_EVENT, on_something)\n"
        ),
        f"{name}/ui/README.md": (
            "# ui/\n\n"
            "Most plugins don't need their own UI — this is a placeholder, not "
            "a requirement. If you want to serve one (following admin's own "
            "`/admin-desk` pattern, docs/arc.MD §3.14/§6):\n\n"
            "1. `npm create vite@latest . -- --template react-ts` in this directory.\n"
            "2. Build it, then in `__init__.py`'s `register()`, uncomment the "
            "`mount_spa` block and point it at your own build's `dist/`.\n"
            "3. Pick a route prefix that isn't your plugin's own name if you "
            f'don\'t want the two coupled — e.g. `"{name}_desk"` (already the '
            "default in the commented-out sample above).\n\n"
            "See `plugins/admin/admin/ui/` for a complete, working reference.\n"
        ),
    }


@app.command(name="new-plugin")
def new_plugin(
    name: str = typer.Argument(
        ..., help="Plugin name — becomes plugins/<name>/ and its capability name."
    ),
    title: str = typer.Option(
        None,
        "--title",
        help=f"What people see instead of the name, at most {registry.TITLE_MAX_LENGTH} characters. "
        "Asked for when left out; empty keeps the one made from the name (payroll_management -> Payroll Management).",
    ),
    description: str = typer.Option(
        None,
        "--description",
        help="One line about what the plugin is for, shown under the title. Asked for when left out; empty is fine.",
    ),
) -> None:
    """Scaffolds a new plugin directory: plugin.toml, pyproject.toml, and
    the standard schemas/patches/routines/hooks/api/tasks/ui layout (docs/arc.MD
    §3.7/§3.9/§3.11), each with a README or a fully commented-out example
    showing the convention — nothing in it is live until you uncomment
    and adapt it. Initializes its own git repo (main branch, matching
    every other plugin — §3.6) but does not commit anything; runs `uv
    sync --all-packages` and registers it in plugins.lock (enabled by
    default), the same way `arc install` finishes a clone."""
    if not _PLUGIN_NAME_RE.match(name):
        err_console.print(
            f"'{name}' isn't a valid plugin name — must start with a lowercase letter "
            f"and contain only lowercase letters, digits, and underscores (no leading "
            f"underscore either — uv's own packaging tooling rejects distribution names "
            f"that start with one, docs/arc.MD §3.7)."
        )
        raise typer.Exit(code=1)

    root = find_project_root()
    target = root / "plugins" / name
    if target.exists():
        err_console.print(f"plugins/{name} already exists.")
        raise typer.Exit(code=1)

    if title is None:
        suggested = registry.default_title(name)
        while True:
            title = typer.prompt("Title (shown instead of the name)", default=suggested).strip()
            if len(title) <= registry.TITLE_MAX_LENGTH:
                break
            err_console.print(f"A title is at most {registry.TITLE_MAX_LENGTH} characters (that one is {len(title)}).")
    elif len(title.strip()) > registry.TITLE_MAX_LENGTH:
        err_console.print(f"A title is at most {registry.TITLE_MAX_LENGTH} characters (that one is {len(title.strip())}).")
        raise typer.Exit(code=1)
    if description is None:
        description = typer.prompt("Description (one line, may be empty)", default="", show_default=False)
    title = registry.clean_title(title, name)
    description = registry.clean_description(description)

    for rel_path, content in _plugin_template_files(name, title, description).items():
        full_path = target / rel_path
        full_path.parent.mkdir(parents=True, exist_ok=True)
        full_path.write_text(content)

    run(["git", "init", "-b", "main"], cwd=target)
    console.print(
        f"[dim]Initialized a new git repo at plugins/{name} — nothing committed yet.[/dim]"
    )

    console.print("Installing dependencies via the workspace...")
    run(["uv", "sync", "--all-packages"], cwd=root)

    manifest = registry.read_manifest(target / "plugin.toml")
    lock_path = root / ".arc" / "plugins.lock"
    lock_doc = _load_lock(lock_path)
    lock_doc = registry.merge_manifests_into_lock(lock_doc, [manifest])
    registry.save_lock(lock_path, lock_doc)

    console.print(f"[bold green]Scaffolded '{name}' at plugins/{name} and enabled it.[/bold green]")
    console.print(
        f"[dim]Next: add a schema (see plugins/{name}/schemas/README.md), "
        f"then `arc pgdb plan` / `arc pgdb migrate` when you're ready to create tables. "
        f"Review and commit plugins/{name} yourself when you're happy with it.[/dim]"
    )

    _regenerate_stubs_best_effort(root)


@app.command()
def build(
    plugin: str = typer.Option(
        None,
        "-p",
        "--plugin",
        help="Build only this plugin (BE lock refresh + its FE, if it has one).",
    ),
    no_lock: bool = typer.Option(
        False, "--no-lock", help="Skip the `uv lock` step (just sync from the existing lock)."
    ),
    fe_cmd: str = typer.Option(
        "npm run build",
        "--fe-cmd",
        help="Command run inside each plugin's ui/ folder (e.g. 'yarn build', 'pnpm build').",
    ),
    no_fe: bool = typer.Option(False, "--no-fe", help="Skip the frontend build step entirely."),
) -> None:
    """
    Re-resolve and re-install everything currently on disk under arc/ and
    plugins/*, refresh .arc/plugins.lock to match, and (unless --no-fe)
    build the FE of every plugin that has a real ui/ folder (one with its
    own package.json — the scaffolded ui/README.md placeholder doesn't
    count).

    This does NOT fetch anything from git — that's `arc install`'s job.
    `arc build` is what you run after a fresh clone of the whole project
    (CI, a new machine, restoring from backup), or after hand-editing a
    plugin's own pyproject.toml dependencies or its ui/ source.

    `-p/--plugin` narrows both halves to one plugin: only its
    plugins.lock entry is refreshed, and only its own ui/ (if any) is
    built — everything else on disk is left untouched.

    Unversioned or satisfied `requires`/`optional_requires` are silent, as
    always. An unsatisfied HARD `requires` now stops the build outright
    (previously just a warning, with the build proceeding anyway) — a
    global `arc build` fails if ANY currently-enabled plugin's requires
    isn't met; a scoped `arc build -p <plugin>` only fails over THAT
    plugin's own requires, not an unrelated plugin's. Either way, the
    message says exactly what to do: upgrade the plugin that's too old,
    or `arc plugin disable` the one whose requirement can't be met.

    Always finishes by running `arc restart` (the `restart_command`
    setting verbatim) — deliberately unconditional, not just on success.
    A build is worthless left un-applied: without this, a requirement
    bump that the running instance can't actually satisfy would leave
    that instance silently serving the OLD code indefinitely, with
    nothing on screen forcing anyone to notice — the code on disk and the
    code actually running would quietly disagree. Restarting immediately
    makes that failure loud and immediate instead: the restart itself
    fails, right here, in the same terminal, with the resolver's own
    upgrade-or-disable guidance in its output — never a stale process
    nobody thought to check on.
    """
    root = find_project_root()
    plugins_dir = root / "plugins"
    lock_path = root / ".arc" / "plugins.lock"

    all_manifests = registry.discover_plugins(plugins_dir)
    if not all_manifests:
        console.print("[yellow]No plugins found under plugins/ — nothing to build.[/yellow]")
        to_refresh: list[registry.PluginManifest] = []
    else:
        lock_plugins = _load_lock(lock_path).get("plugins", {}) or {}

        def _is_enabled(name: str) -> bool:
            # Not yet in the lock at all == a brand-new plugin THIS build is
            # about to add — merge_manifests_into_lock() defaults it to
            # enabled=true, so it's checked as if it already were.
            entry = lock_plugins.get(name)
            return bool(entry.get("enabled", True)) if entry else True

        enabled_manifests = [m for m in all_manifests if _is_enabled(m.name)]

        if plugin:
            to_refresh = [m for m in all_manifests if m.name == plugin]
            if not to_refresh:
                available = ", ".join(m.name for m in all_manifests) or "none"
                err_console.print(f"No plugin named '{plugin}' found. Available: {available}")
                raise typer.Exit(code=1)
            # Check only the scoped plugin's own requires — but resolve
            # against every ENABLED plugin (plus itself), so a requirement
            # pointing outside the scope still sees its real version rather
            # than a false "not among the plugins being built".
            check_subjects = to_refresh
            universe = enabled_manifests if to_refresh[0] in enabled_manifests else [
                *enabled_manifests,
                *to_refresh,
            ]
        else:
            to_refresh = all_manifests
            check_subjects = enabled_manifests
            universe = enabled_manifests

        errors = registry.validate_requires(check_subjects, universe=universe)
        if errors:
            err_console.print("\n\n".join(errors))
            err_console.print()
            err_console.print("[bold red]Build failed: plugin requirements are not satisfied.[/bold red]")
            raise typer.Exit(code=1)

    if not no_lock:
        run(["uv", "lock"], cwd=root)
    run(["uv", "sync", "--all-packages"], cwd=root)

    if to_refresh:
        lock_doc = _load_lock(lock_path)
        lock_doc = registry.merge_manifests_into_lock(lock_doc, to_refresh)
        registry.save_lock(lock_path, lock_doc)
        console.print(
            f"[bold green]Backend build complete. Refreshed: "
            f"{', '.join(m.name for m in to_refresh)}[/bold green]"
        )

    if not no_fe:
        _build_frontends(to_refresh, fe_cmd)

    _regenerate_stubs_best_effort(root)

    console.print("[dim]Restarting so the running instance matches what was just built...[/dim]")
    # required=False: an unconfigured restart_command is "nothing to restart",
    # not a failed build — see _run_restart_command's own docstring. A
    # configured command that exits non-zero still fails the build below.
    restart_code = _run_restart_command(root, required=False)
    if restart_code != 0:
        err_console.print(
            "Build finished, but the restart failed — see the error above. If "
            "it's a plugin requirement mismatch, either upgrade the plugin "
            "that's too old, or run `arc plugin disable <name>` on the one "
            "that can't be satisfied, then `arc restart` again."
        )
        raise typer.Exit(code=restart_code)


def _build_frontends(manifests: list[registry.PluginManifest], fe_cmd: str) -> None:
    """Runs `fe_cmd` (default `npm run build`) inside every given plugin's
    ui/ folder that actually has a package.json — the ui/README.md
    scaffold placeholder (arc new-plugin's default) doesn't count as a
    real frontend, so plugins without one are silently skipped rather
    than erroring."""
    cmd_parts = fe_cmd.split()
    if not cmd_parts:
        err_console.print(f"--fe-cmd is empty.")
        raise typer.Exit(code=1)

    built = []
    for manifest in manifests:
        ui_dir = manifest.source_dir / manifest.name / "ui"
        if not (ui_dir / "package.json").exists():
            continue
        console.print(f"[bold]Building {manifest.name}'s frontend ({ui_dir})...[/bold]")
        run(cmd_parts, cwd=ui_dir)
        built.append(manifest.name)

    if built:
        console.print(
            f"[bold green]Frontend build complete. Built: {', '.join(built)}[/bold green]"
        )
    else:
        console.print("[dim]No plugin frontends to build (no ui/package.json found).[/dim]")


_UPDATE_STYLES: dict[str, str] = {
    "updated": "green",
    "up_to_date": "dim",
    "skipped_dirty": "yellow",
    "skipped_detached": "yellow",
    "skipped_no_remote": "yellow",
    "skipped_no_git": "yellow",
    "failed": "bold red",
}


@app.command(name="update")
def update(
    plugin: str = typer.Option(
        None,
        "-p",
        "--plugin",
        help="Update only this target ('arc' for the kernel itself, or one enabled plugin's "
        "name) instead of everything enabled.",
    ),
) -> None:
    """Pulls the latest code (`git pull --ff-only`) for the arc kernel and
    every ENABLED plugin — never a disabled one, and never one with
    uncommitted changes, a detached HEAD, or no configured remote; those
    are reported, not silently skipped-and-forgotten. Each target is
    independent — one failing doesn't stop the rest.

    Re-syncs dependencies once at the end if anything actually changed.
    Does NOT touch the database or the running process: review `arc
    pgdb plan` for any schema change that came along, and run `arc
    restart` yourself once you're ready for the new code to take effect —
    a plain git pull to disk doesn't change what an already-running
    process does on its own."""
    root = find_project_root()

    lock_doc = _load_lock(root / ".arc" / "plugins.lock")
    enabled_plugins = [name for name, entry in registry.list_plugins(lock_doc) if entry.get("enabled", True)]

    if plugin:
        if plugin == "arc":
            targets = [("arc", root / "arc")]
        elif plugin in enabled_plugins:
            targets = [(plugin, root / "plugins" / plugin)]
        else:
            available = ", ".join(["arc", *enabled_plugins])
            err_console.print(f"'{plugin}' isn't 'arc' or an enabled plugin. Available: {available}")
            raise typer.Exit(code=1)
    else:
        targets = [("arc", root / "arc")] + [(name, root / "plugins" / name) for name in enabled_plugins]

    table = Table("Target", "Result", "Detail")
    any_changed = False
    any_failed = False
    for name, repo in targets:
        # Printed BEFORE update_one() runs, not after — a real `git pull`
        # over the network can take a visible moment per target, and
        # otherwise the whole command looks hung until every last one
        # finishes. no newline yet (end=""); the very next console.print
        # completes this same line once the outcome is known.
        console.print(f"[bold]{name}[/bold]: ", end="")
        outcome = update_module.update_one(name, repo)
        if outcome.status == "updated":
            any_changed = True
        elif outcome.status == "failed":
            any_failed = True
        style = _UPDATE_STYLES.get(outcome.status, "")
        label = f"[{style}]{outcome.status}[/{style}]" if style else outcome.status
        console.print(label + (f" — {outcome.detail}" if outcome.detail else ""))
        table.add_row(name, label, outcome.detail)

    console.print()
    console.print(table)

    if any_changed:
        console.print("[dim]Re-syncing dependencies...[/dim]")
        run(["uv", "sync", "--all-packages"], cwd=root)
        console.print(
            "[bold green]Done.[/bold green] New code is on disk, not yet loaded — review "
            "`arc pgdb plan` for schema changes, then `arc restart` when you're ready."
        )
    else:
        console.print("[dim]Nothing changed.[/dim]")

    if any_failed:
        raise typer.Exit(code=1)


# --------------------------------------------------------------------------- #
# arc clear-cache
# --------------------------------------------------------------------------- #
@app.command(name="clear-cache")
def clear_cache() -> None:
    """Clears everything genuinely cache-like: relay's generic cache
    (cache_get/cache_set/cache_delete) and authn's session/access-key
    cache. Deliberately does NOT touch lineup's job queues or redix's
    rate-limit counters, which live in the same Redis instance under
    their own prefixes — clearing those would drop pending work or reset
    brute-force protection, neither of which "clear the cache" should do.

    A narrow, acknowledged exception to the kernel's own domain-blindness
    (§3.1): this needs to know redix's/authn's own key-prefix conventions
    by name (hardcoded below), which the kernel doesn't otherwise know or
    care about. Kept here anyway because "clear the cache" is a
    cross-cutting operational concern no single plugin owns — the same
    reasoning `arc doctor`/`arc health` already lean on."""
    import arc

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", arc.ArcAdvisory)
        try:
            kernel = arc.boot()
        except arc.BootError as exc:
            err_console.print(str(exc))
            raise typer.Exit(code=1)

    if not kernel.has("redix"):
        console.print("[dim]redix isn't installed — there's no cache to clear.[/dim]")
        return

    # relay's own generic cache: "cache:*". authn's session/access-key
    # cache: "session:*" / "access_key:*" (docs/arc.MD §3.13). Never
    # "lineup:*" (job queues, §3.15) or "ratelimit:*" (redix.rate_limit()).
    _CACHE_KEY_PATTERNS = ("cache:*", "session:*", "access_key:*")

    async def _run() -> int:
        await arc.redix.open()
        try:
            total = 0
            for pattern in _CACHE_KEY_PATTERNS:
                total += await arc.redix.scan_delete(pattern)
            return total
        finally:
            await arc.redix.close()

    total = asyncio.run(_run())
    console.print(
        f"[bold green]Cleared {total} cache key(s)[/bold green] "
        f"(relay's generic cache + authn's session/access-key cache)."
    )


# --------------------------------------------------------------------------- #
# arc ps / reload / restart — process lifecycle (docs/
# arc-kernel-event-process-notification-proposal.md §6/§12/§13).
#
#   ps      — list long-running ARC processes that installed the reload
#             bridge (arc.events.install_process_bridge writes a pid entry
#             under .arc/runtime/processes/; liveness re-checked on read).
#   reload  — push a system.reload NOW: SIGUSR1 to every registered live
#             process. Only ever signals processes that registered — i.e.
#             ones that actually installed a handler — so the "unhandled
#             SIGUSR1 terminates" footgun is unreachable by construction.
#             Even without this, bridge-running processes reconcile on
#             their own within the reload-stamp poll interval (~3s); this
#             is the make-it-instant path, not the correctness path.
#   restart — code changes need a REAL restart (proposal §12), and the
#             kernel stays supervisor-blind (§13): this runs whatever the
#             deployment-supplied `restart_command` setting says (e.g. a
#             systemctl line, a docker/k8s command), and refuses with
#             guidance when unset. Supervisor knowledge lives in the
#             setting's VALUE, never in kernel code.
# --------------------------------------------------------------------------- #
POOL_MAX_SIZE_KEY = "pgdb_pool_max_size"
# What `arc deploy site` writes into the nginx site (declared, with descriptions, in arc.deploy_settings): who may
# read /metrics besides this machine; the per-address limit on /login (rate, burst, networks exempt); how long nginx
# waits for the app on an ordinary request (WebSockets keep their own, longer one) and on a streaming upload.
from .deploy_settings import (  # noqa: E402
    DEPLOY_METRICS_ALLOW_KEY,
    NGINX_LOGIN_ALLOW_KEY,
    NGINX_LOGIN_BURST_KEY,
    NGINX_LOGIN_RATE_KEY,
    NGINX_READ_TIMEOUT_KEY,
    NGINX_UPLOAD_TIMEOUT_KEY,
)
#: The contract with pgdb (the kernel doesn't import it to read these): the plan `arc deploy` stores,
#: the same plan `arc run` hands its children, and the variable naming each child's kind.
PGDB_PLAN_KEY = "pgdb_connection_plan"
PGDB_PLAN_ENV = "ARC_CONNECTION_PLAN"
PROCESS_ROLE_ENV = "ARC_PROCESS_ROLE"
# Owned by gateway (plugins/gateway), restated here by string same as the
# four keys above — `arc deploy site` needs to flip these once nginx is
# doing the TLS termination in front of it, but core CLI code doesn't
# import a plugin module just to reference its setting name.
GATEWAY_TRUSTED_PROXIES_KEY = "gateway_trusted_proxies"
GATEWAY_FORCE_HTTPS_KEY = "gateway_force_https"
GATEWAY_MAINTENANCE_MODE_KEY = "gateway_maintenance_mode"


def _resolve_worker_count(kernel: Any, key: str, *, ceiling: int = sizing.DEFAULT_CEILING) -> int:
    """Reads `key` from arc.settings. Unset -> sizing.calculate_worker_count(), which never
    picks more than `ceiling` (8) on its own: that is a limit on what ARC chooses FOR you from
    the machine's CPU and memory. A number the operator sets is honoured as given (at least 1),
    the same as `arc deploy` honours it - a 32-core server runs 32 web workers if asked. What
    keeps that from overrunning PostgreSQL is the connection budget (`arc run` splits the
    server's connection limit over the processes and refuses a count that cannot fit), not a
    clamp here. Checked at read time, not at `arc settings set` time: that command is fully
    generic with no per-key validation, and a hand-edited value must be caught too."""
    raw = kernel.settings.get(key)
    if raw is None or raw == "":  # not `not raw`: the key is an int now, and a 0 is a wrong value to report, not "unset"
        return sizing.calculate_worker_count(ceiling=ceiling)
    try:
        n = int(raw)
    except ValueError:
        err_console.print(
            f"'{key}' is set to {raw!r}, not a valid integer — using the auto-calculated default instead."
        )
        return sizing.calculate_worker_count(ceiling=ceiling)
    if n < 1:
        console.print(
            f"[yellow]'{key}' is set to {n}, but at least 1 worker is required — using 1.[/yellow]"
        )
        return 1
    return n


# --------------------------------------------------------------------------- #
# arc run — the single-command way to stand up an entire ARC instance: the
# Gateway (N Granian worker processes) and, if lineup is installed and
# enabled, N lineup worker processes plus exactly one lineup scheduler —
# all launched as children of this one command, all stopped together.
#
# A convenience ORCHESTRATOR over the existing single-purpose commands
# (`arc gateway serve`, `arc lineup worker`, `arc lineup scheduler`), not a
# reimplementation of any of them — each child is a real subprocess running
# that exact command, reusing its already-correct startup/shutdown/signal
# handling untouched. Those commands remain the right tool for a
# split-topology deployment (gateway and lineup workers on separate
# machines); `arc run` is for the common single-box case, and is what a
# single supervisor unit's ExecStart should point at there — one process
# to restart, one Restart=always to trust for the whole stack.
#
# Worker counts are NEVER a CLI flag here (docs/arc-kernel-event-process-
# notification-proposal.md's own posture: configuration that outlives one
# invocation belongs in a setting, not something re-typed every launch) —
# gateway_workers/lineup_workers live in arc.settings, auto-calculated from
# THIS machine's CPU/memory (arc.sizing) when unset, always clamped to 8
# regardless of what's configured. Change with `arc settings set
# gateway_workers <N>` and re-run; no code, no unit-file editing.
#
# A child that exits unexpectedly is restarted on its own (arc.supervision:
# 1s, 2s, 4s, 8s...), without touching the others — one background-job worker
# killed by the OOM killer must not take the website down. Only a child that
# crashes 5 times within 60s makes arc run stop everything and exit non-zero,
# so a systemd Restart=always above it still has the last word. `arc deploy dev`
# and `arc deploy prod` go further: one unit per process, so the supervisor is
# systemd itself and `arc run` is not in the picture at all.
# --------------------------------------------------------------------------- #
# Matches a child process's own console line for a completed request —
# arc.log's console format is "[HH:MM:SS] <logger>: <message>", and
# access_log_middleware's message (gateway/middleware.py) is now
# "METHOD path -> status (Nms)" — e.g. "[14:23:05] gateway.middleware: GET
# /health -> 200 (3ms)". Recolors just the status code by HTTP status
# class so a scrolling console makes 4xx/5xx visually jump out; anything
# that doesn't match (every other log line) is left alone, never recolored.
_REQUEST_LINE_RE = re.compile(
    r"^(?P<prefix>\[[\d:]+\] \S+: \S+ \S+ -> )(?P<status>\d{3})(?P<suffix> \(\d+ms\))$"
)


def _status_style(status: int) -> str:
    if status < 300:
        return "green"
    if status < 400:
        return "cyan"
    if status < 500:
        return "yellow"
    return "bold red"


# The relay writes ANSI directly instead of going through Rich. It used to call
# console.print() per line (regex + markup parse + emoji pass + render +
# flush), and ONE thread does that for every child's output: at ~4,000
# request lines per second it sat at 100% of a core, and a saturated reader
# lets the child's stdout pipe fill, which blocks the workers in write().
# Plain text also cannot be misread as Rich markup or an emoji shortcode
# ("...:100:..." was once rendered as 💯), so nothing needs escaping.
_ANSI_RESET = "\x1b[0m"
_ANSI_DIM = "\x1b[2m"
_ANSI_STATUS = {
    "green": "\x1b[32m",
    "cyan": "\x1b[36m",
    "yellow": "\x1b[33m",
    "bold red": "\x1b[1;31m",
}
# The control characters Rich strips from anything it prints (bell,
# backspace, vertical tab, form feed, carriage return) — a child line could
# otherwise move the cursor and overwrite the rest of the terminal.
_STRIP_CONTROL = str.maketrans("", "", "\x07\x08\x0b\x0c\r")


def _format_child_line(role: str, text: str, *, color: bool) -> str:
    """One relayed child line, ready to write (trailing newline included):
    a "[role]" prefix, and — with `color` — the prefix dimmed and, on a
    request line, the HTTP status recolored by class. Pure and cheap."""
    text = text.translate(_STRIP_CONTROL)
    if not color:
        return f"[{role}] {text}\n"
    match = _REQUEST_LINE_RE.match(text) if " -> " in text else None
    if match is not None:
        ansi = _ANSI_STATUS[_status_style(int(match.group("status")))]
        text = f"{match.group('prefix')}{ansi}{match.group('status')}{_ANSI_RESET}{match.group('suffix')}"
    return f"{_ANSI_DIM}[{role}]{_ANSI_RESET} {text}\n"


def _start_log_collector(kernel: Any) -> "Any | None":
    """Start the single writer of logs/*.jsonl (arc.log_collector) and point this
    process and everything `arc run` spawns at it. None when disabled
    (`log_collector` = false) or when it cannot start — every process then writes
    the files itself, as before."""
    from . import log as arc_log
    from .log_collector import LogCollector, default_socket_path

    cfg = arc_log.read_sink_settings(kernel.settings)
    if not cfg.collector:
        return None
    socket_path = default_socket_path(kernel.project_root)
    if arc_log._collector_reachable(str(socket_path)):
        # `arc logs serve` (the split deployment's own log service) is already running:
        # starting a second collector would delete its socket and strand its senders.
        os.environ[arc_log.COLLECTOR_ENV] = str(socket_path)
        arc_log.use_collector(socket_path)
        console.print("[dim]logs: using the log collector that is already running[/dim]")
        return None
    collector = LogCollector(
        kernel.project_root / "logs",
        socket_path,
        max_bytes=cfg.max_bytes,
        backup_count=cfg.backup_count,
        flush_seconds=cfg.flush_seconds,
    )
    try:
        collector.start()
    except OSError as exc:
        console.print(
            f"[yellow]log collector not started ({exc}); every process will write logs/ itself.[/yellow]"
        )
        return None
    os.environ[arc_log.COLLECTOR_ENV] = str(collector.socket_path)
    arc_log.use_collector(collector.socket_path)
    console.print(
        f"[dim]logs: one writer for logs/*.jsonl (flush {cfg.flush_seconds * 1000:.0f}ms)[/dim]"
    )
    return collector


def _stop_log_collector(collector: "Any | None") -> None:
    """Counterpart of _start_log_collector. Called only after every child has
    exited, so whatever they sent is already in the socket buffers and the
    collector's final drain writes it."""
    if collector is None:
        return
    from . import log as arc_log

    os.environ.pop(arc_log.COLLECTOR_ENV, None)
    arc_log.use_direct()  # flush this process's own queued records first
    collector.stop()


@logs_app.command(name="serve")
def logs_serve() -> None:
    """Run the log collector as a process of its own, in the foreground, until
    SIGTERM/SIGINT. This is what the split deployment's `<name>-logs` systemd
    service runs: the gateway, the lineup workers and the scheduler find it
    through ARC_LOG_SOCKET and keep logging to files of their own if it is down,
    so restarting it never takes anything else with it. (`arc run` starts one
    of its own; use this only when the processes are supervised separately.)"""
    from . import log as arc_log
    from .log_collector import LogCollector, default_socket_path

    root = find_project_root()
    cfg = arc_log.read_sink_settings(SettingsManager(root / ".arc"))
    socket_path = default_socket_path(root)
    if arc_log._collector_reachable(str(socket_path)):
        err_console.print(
            f"A log collector is already running at {socket_path} — not starting a second one."
        )
        raise typer.Exit(code=1)
    collector = LogCollector(
        root / "logs",
        socket_path,
        max_bytes=cfg.max_bytes,
        backup_count=cfg.backup_count,
        flush_seconds=cfg.flush_seconds,
    )
    # Before the socket exists, not after: once start() has it listening, senders may already be
    # writing to it, and a stop signal in the gap before the handlers are installed would kill
    # this process outright (exit -15) without the final drain of what they sent. A signal that
    # arrives during start() just makes the wait below return at once.
    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    try:
        collector.start()
    except OSError as exc:
        err_console.print(f"Could not start the log collector on {socket_path}: {exc}")
        raise typer.Exit(code=1)

    console.print(
        f"[dim]arc logs: writing {root / 'logs'} (flush {cfg.flush_seconds * 1000:.0f}ms), "
        f"socket {socket_path}[/dim]"
    )
    stop.wait()
    collector.stop()  # drains what the senders already put on the wire
    console.print("[dim]arc logs: stopped.[/dim]")


@app.command(name="run")
def run_(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8001, "-p", "--port"),
) -> None:
    """Spin up Gateway + (if installed/enabled) lineup worker(s) + lineup
    scheduler as one supervised unit. See this section's own module
    comment in cli.py for the full design."""
    root = find_project_root()
    # Prefer the executable next to THIS interpreter (the same venv's own
    # bin/) over a bare PATH lookup — matters under a minimal-PATH invoker
    # like systemd (arc deploy setup's own generated unit), which never
    # sources a shell profile or venv activation. sys.argv[0] is the last
    # resort, for an unusual invocation this doesn't cover.
    arc_bin = str(Path(sys.executable).parent / "arc")
    if not Path(arc_bin).is_file():
        arc_bin = shutil.which("arc") or sys.argv[0]
    if not arc_bin:
        err_console.print("Could not locate the `arc` executable.")
        raise typer.Exit(code=1)
    granian_bin = str(Path(sys.executable).parent / "granian")
    if not Path(granian_bin).is_file():
        granian_bin = shutil.which("granian")
    if not granian_bin:
        err_console.print(
            "`granian` was not found next to this Python interpreter or on PATH. It "
            "should already be a dependency of the gateway plugin — check "
            "`uv sync --all-packages` ran cleanly."
        )
        raise typer.Exit(code=1)

    import arc as _arc

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", _arc.ArcAdvisory)
        try:
            kernel = _arc.boot()
        except _arc.BootError as exc:
            err_console.print(str(exc))
            raise typer.Exit(code=1)

    # Only one `arc run` per project at a time — see events.py's own
    # comment on acquire_run_lock for why (this is the ORCHESTRATOR lock,
    # distinct from the per-process registry `arc ps`/`arc reload` use).
    # Fails fast, before anything is spawned, so a second accidental
    # invocation never gets far enough to fight the first one for a port.
    from . import events

    try:
        events.acquire_run_lock(kernel.project_root)
    except events.RunLockError as exc:
        err_console.print(f"[bold red]{exc}[/bold red]")
        raise typer.Exit(code=1)

    # gateway_workers / lineup_workers / lineup_queues / restart_command are declared, with their
    # descriptions, at boot (arc.deploy_settings): the admin Settings page lists them whoever reads them.

    gateway_workers = _resolve_worker_count(kernel, GATEWAY_WORKERS_KEY)
    console.print(
        f"[bold]gateway[/bold]: {gateway_workers} worker(s) → "
        f"[bold cyan]http://{host}:{port}[/bold cyan]"
    )

    has_lineup = kernel.has("lineup")
    lineup_workers = 0
    lineup_queues: str | None = None
    if has_lineup:
        lineup_workers = _resolve_worker_count(kernel, LINEUP_WORKERS_KEY)
        lineup_queues = kernel.settings.get(LINEUP_QUEUES_KEY)
        if lineup_queues:
            queues_label = f"queues: {lineup_queues}"
        else:
            # `arc.boot()` above already ran every plugin's register(), which
            # is the exact boot a worker with no --queues does for itself,
            # so this is the real list it will consume — not a guess. Shown
            # instead of a blanket warning because plugins that send work to
            # a queue only via ad hoc enqueue() calls (mail) now declare it
            # at registration (arc.relay.declare_queue); the old warning told
            # every fresh install to set lineup_queues by hand for a problem
            # it no longer had.
            discovered = ", ".join(kernel.get("lineup").queues()) or "none"
            queues_label = f"auto-discovered queues: {discovered}"
            console.print(
                "[dim]A queue used only through an ad hoc arc.relay.enqueue(fn, "
                'queue="...") call and never declared is not consumed — declare it '
                "with arc.relay.declare_queue(), or list every queue with "
                "`arc settings set lineup_queues a,b`.[/dim]"
            )
        console.print(f"[bold]lineup worker[/bold]: {lineup_workers} process(es) ({queues_label})")
        console.print(
            "[bold]lineup scheduler[/bold]: 1 (fixed — never scaled, would double-fire cron jobs)"
        )
    else:
        console.print("[dim]lineup not installed/enabled — skipping worker + scheduler.[/dim]")

    queue_args = ["--queues", lineup_queues] if lineup_queues else []

    threads: list[threading.Thread] = []
    stopping = threading.Event()
    exit_code = 0
    # Snapshot of what we spawned, written once children.pid values are
    # known and removed on the way out — `arc kill`'s fallback for reaching
    # these process GROUPS (see _spawn's start_new_session comment) even
    # when this orchestrator process itself is already gone (crashed past
    # its own finally, or was killed directly) and arc_run.lock's pid is
    # therefore dead too.
    children_path = kernel.project_root / ".arc" / "runtime" / "arc_run.children.json"
    collector = None

    # Everything past this point runs with the lock held — wrapped in one
    # try/finally so ANY exit path (a spawn failure, the normal stop-loop
    # below, an unhandled exception) still releases it. A leaked lock
    # would otherwise wrongly block every future `arc run` on this project
    # until someone noticed and deleted the file by hand.
    try:
        # Before anything is spawned: children read ARC_LOG_SOCKET at boot.
        collector = _start_log_collector(kernel)
        # Split PostgreSQL's connection limit over the processes THIS command starts and hand each
        # child its share through the environment (nothing is written down: this plan is only for this
        # run). Inside the try so that "it doesn't fit" still releases the run lock.
        run_plan = _compute_connection_plan(
            SettingsManager(kernel.project_root / ".arc"),
            sizing.process_counts(gateway_workers, lineup_workers, has_lineup),
        )
        relay_lock = threading.Lock()
        relay_color = bool(
            console.is_terminal and console.color_system is not None and not console.no_color
        )

        #: Set once the terminal is gone (its window was closed). Nothing is written to it from then on, but the
        #: children's output is still read: one whose pipe is full stops at its next line.
        no_terminal = threading.Event()

        def _say(message: str) -> None:
            if no_terminal.is_set():
                return
            try:
                console.print(message)
            except (OSError, ValueError, SystemExit):  # rich ends the program on a closed pipe: not before the children
                no_terminal.set()

        def _stream(role: str, proc: "subprocess.Popen[str]") -> None:
            assert proc.stdout is not None
            out = console.file
            for line in proc.stdout:
                if no_terminal.is_set():
                    continue
                rendered = _format_child_line(role, line.rstrip(), color=relay_color)
                try:
                    with relay_lock:  # one whole line at a time across the relay threads
                        out.write(rendered)
                        out.flush()
                except (OSError, ValueError):
                    no_terminal.set()

        start_times: dict[int, int | None] = {}  # of each child, by pid: how `arc kill` knows it again

        def _spawn(role: str, argv: list[str]) -> "subprocess.Popen[str]":
            proc = subprocess.Popen(
                argv,
                cwd=root,
                env=_child_environment(dict(os.environ), role, run_plan),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                bufsize=1,
                # Its own session (POSIX setsid), not arc run's process
                # group — two things this buys us. (1) A force-kill below
                # can target this child's WHOLE group (killpg) without also
                # hitting arc run itself, which matters because gateway
                # execvp's into Granian, and Granian spawns its own pool of
                # worker processes underneath THIS one pid — SIGKILL can't
                # be caught, so killing just this pid gives Granian zero
                # chance to pass anything to its own workers first, and
                # they're orphaned (reparented to init) still running.
                # (2) Ctrl-C's terminal-generated SIGINT no longer also
                # lands on every child directly (they're not in the
                # terminal's foreground group anymore) — _shutdown() below,
                # already the thing wired to SIGINT, becomes the ONE path
                # children ever get signaled through, not a race between
                # that and the terminal hitting them independently.
                start_new_session=True,
            )
            start_times[proc.pid] = events._pid_start_time(proc.pid)
            t = threading.Thread(target=_stream, args=(role, proc), daemon=True)
            t.start()
            threads.append(t)
            return proc

        def _kill_group(proc: "subprocess.Popen[str]") -> None:
            # See _spawn's start_new_session comment: proc.pid IS its process-group
            # id, so this also reaches what a dead child left behind — a gateway
            # master killed with SIGKILL leaves its Granian workers running, still
            # holding the listening port, and its replacement could never bind it.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass  # group already gone
            proc.wait()

        def _write_children() -> None:
            children_path.parent.mkdir(parents=True, exist_ok=True)
            children_path.write_text(
                json.dumps(
                    [{"pid": p.pid, "role": r, "start_time": start_times.get(p.pid)} for r, p in supervisor.processes()]
                )
            )

        def _on_event(kind: str, role: str, **info: Any) -> None:
            if kind == "restarting":
                _say(
                    f"[yellow]arc run: '{role}' exited unexpectedly (code {info['code']}) — "
                    f"restarting it in {info['delay']:.0f}s; everything else keeps running.[/yellow]"
                )
            elif kind == "restarted":
                _say(f"[dim]arc run: '{role}' restarted (pid {info['pid']}).[/dim]")
            elif kind == "gave_up":
                _say(
                    f"[bold red]arc run: '{role}' crashed {info['crashes']} times within "
                    f"{info['window']:.0f}s (last exit code {info['code']}) — giving up and "
                    f"stopping the rest.[/bold red]"
                )

        supervisor = Supervisor(
            spawn=_spawn, kill_group=_kill_group, on_event=_on_event, on_change=_write_children
        )

        supervisor.add(
            "gateway",
            [
                arc_bin,
                "gateway",
                "serve",
                "--host",
                host,
                "--port",
                str(port),
                "--workers",
                str(gateway_workers),
            ],
        )
        for i in range(lineup_workers):
            supervisor.add(f"lineup-worker-{i + 1}", [arc_bin, "lineup", "worker", *queue_args])
        if has_lineup:
            supervisor.add("lineup-scheduler", [arc_bin, "lineup", "scheduler", *queue_args])

        _write_children()

        def _shutdown(*_args: object) -> None:
            if stopping.is_set():
                return
            stopping.set()
            for _role, proc in supervisor.processes():
                if proc.poll() is None:
                    proc.terminate()
            _say("[dim]arc run: stopping...[/dim]")  # last: it may fail, and the children must stop all the same

        signal.signal(signal.SIGINT, _shutdown)
        signal.signal(signal.SIGTERM, _shutdown)
        # The terminal window was closed. The children are in sessions of their own, so nothing else tells them.
        # `nohup arc run` has the signal ignored already, and stays that way.
        if hasattr(signal, "SIGHUP") and signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:
            signal.signal(signal.SIGHUP, _shutdown)

        try:
            while not stopping.is_set():
                gave_up = supervisor.tick()
                if gave_up is not None:  # a child is crash-looping: restarting it forever hides the fault
                    exit_code = gave_up[1]
                    _shutdown()
                    break
                time.sleep(0.5)
        finally:
            told = time.monotonic()
            for role, proc in supervisor.processes():
                remaining = max(0.0, told + stop_seconds(role) - time.monotonic())
                try:
                    proc.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    _say(
                        f"[yellow]arc run: '{role}' didn't stop in time — killing.[/yellow]"
                    )
                    # killpg, not proc.kill() — see _spawn's start_new_session
                    # comment above. proc.pid IS its own session/group id
                    # (start_new_session=True), so this reaches any
                    # grandchildren (Granian's own worker pool) too, not
                    # just the one pid we happen to be tracking.
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass  # group already gone
                    proc.wait()
            for t in threads:
                t.join(timeout=2)
    finally:
        _stop_log_collector(collector)
        children_path.unlink(missing_ok=True)
        events.release_run_lock(kernel.project_root)

    raise typer.Exit(code=exit_code)


# --------------------------------------------------------------------------- #
# arc deploy setup — generates + installs the ONE systemd unit `arc run`
# needs (ExecStart=arc run --port N), and wires `restart_command` to match.
# See arc/deploy.py's own module docstring for the full design; the one
# thing worth restating here: SAFE BY DEFAULT. Without --enable, the unit
# is written and loaded but left stopped and NOT enabled — nothing starts
# on the next boot/login unless you explicitly ask for that. A dev box
# should never silently bring up gateway workers (and their DB/Redis
# connections) just because the machine restarted; --enable is the
# explicit opt-in for "yes, this is the always-on production posture."
# --------------------------------------------------------------------------- #
#: Settings an operator uses to size a `arc deploy` deployment. Anything set here wins over
#: the mode's defaults (sizing.plan_workers). `gateway_workers` is shared with `arc run`.
LINEUP_WORKERS_PER_QUEUE_KEY = "lineup_workers_per_queue"
LINEUP_QUEUE_WORKERS_PREFIX = "lineup_workers_"  # + the queue name, e.g. lineup_workers_mail


def _count_setting(mgr: SettingsManager, key: str) -> int | None:
    """A worker count the operator set on purpose; None when unset. A value that is not
    a whole number of at least 1 stops the command rather than silently deploying
    something nobody asked for."""
    raw = mgr.get(key)
    if raw in (None, ""):
        return None
    try:
        n = int(raw)
    except (TypeError, ValueError):
        n = 0
    if n < 1:
        err_console.print(f"'{key}' must be a whole number of at least 1, got {raw!r}.")
        raise typer.Exit(code=1)
    return n


def _discover_queues(mgr: SettingsManager) -> list[str]:
    """Every queue this project has work for: the `lineup_queues` setting when set, else
    what the plugins declare when they boot — the same list `arc run` prints. There is
    deliberately no silent fallback: a queue missing from the units is a queue nobody
    consumes, which is silent data loss."""
    configured = mgr.get(LINEUP_QUEUES_KEY)
    if configured:
        return list(dict.fromkeys(q.strip() for q in configured.split(",") if q.strip()))
    import arc as _arc

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", _arc.ArcAdvisory)
            kernel = _arc.boot()
        return list(kernel.get("lineup").queues())
    except Exception as exc:  # noqa: BLE001 - any boot failure means we cannot know the queues
        err_console.print(
            f"Could not work out which lineup queues exist ({exc}). Fix the error above, or name "
            f"them yourself: `arc settings set {LINEUP_QUEUES_KEY} default,mail` and run this again."
        )
        raise typer.Exit(code=1)


def _capability_enabled(root: Path, capability: str) -> bool:
    """Is a plugin providing `capability` installed and enabled in this project (plugins.lock)?"""
    plugins = _load_lock(root / ".arc" / "plugins.lock").get("plugins", {})
    return any(p.get("capability") == capability and p.get("enabled", True) for p in plugins.values())


#: Settings that name a folder the processes write to, which may be outside the project. They are the
#: filer plugin's, written here as literals (the kernel never imports a plugin; filer.providers does the same).
_STORAGE_FOLDER_KEYS = ("filer_local_root", "filer_spool_dir")


def _storage_write_paths(mgr: SettingsManager, root: Path) -> tuple[Path, ...]:
    """The storage folders the settings put outside `root`: a sandboxed process must be allowed to write them.
    A relative or empty value is under the project (or unset), so it needs nothing extra."""
    found: list[Path] = []
    for key in _STORAGE_FOLDER_KEYS:
        value = mgr.get(key)
        if not value:
            continue
        path = Path(str(value)).expanduser()
        if path.is_absolute() and path != root and root not in path.parents and path not in found:
            found.append(path)
    return tuple(found)


def _can_reload() -> bool:
    """`gateway serve --reload` needs watchfiles, which comes with the gateway plugin. An older gateway
    without it would exit at once on --reload, so the flag is left off and the reason said."""
    if importlib.util.find_spec("watchfiles") is not None:
        return True
    err_console.print("Auto-reload is off: `watchfiles` is not installed. Update the gateway plugin, then run this again.")
    return False


def _deployment_spec(
    root: Path, arc_bin: str, host: str, port: int, mode: str, *, sandbox: bool = True, reload: bool = False
) -> "deploy.SplitSpec":
    """What to run, from plugins.lock, the settings and (for prod) this machine's
    resources. `mode` is "dev" (2 web workers, 1 worker per queue) or "prod" (sized from the
    machine). `sandbox` is whether systemd confines each process (see deploy.SANDBOX_COMMON)."""
    from .log_collector import default_socket_path

    mgr = SettingsManager(root / ".arc")
    has_gateway, has_lineup = _capability_enabled(root, "gateway"), _capability_enabled(root, "lineup")
    queues = _discover_queues(mgr) if has_lineup else []
    if has_lineup and not queues:
        err_console.print("lineup is installed but no queues are registered — nothing for workers to do.")
        raise typer.Exit(code=1)
    overrides = {
        q: n for q in queues if (n := _count_setting(mgr, LINEUP_QUEUE_WORKERS_PREFIX + q)) is not None
    }
    plan = sizing.plan_workers(
        mode=mode,
        queues=queues,
        gateway=_count_setting(mgr, GATEWAY_WORKERS_KEY),
        per_queue=_count_setting(mgr, LINEUP_WORKERS_PER_QUEUE_KEY),
        queue_overrides=overrides,
    )
    return deploy.SplitSpec(
        project_root=root,
        arc_bin=arc_bin,
        host=host,
        port=port,
        log_socket=default_socket_path(root),
        gateway_workers=plan.gateway if has_gateway else None,
        queue_workers=plan.per_queue if has_lineup else {},
        scheduler=has_lineup,
        sandbox=sandbox,
        extra_write_paths=_storage_write_paths(mgr, root) if sandbox else (),
        reload=reload and mode == "dev" and _can_reload(),
    )


def _child_environment(
    environ: dict[str, str], supervisor_role: str, plan: "sizing.ConnectionPlan | None"
) -> dict[str, str]:
    """The environment `arc run` gives one child: which kind of process it is (so its database
    pool is its share of the connection plan, and the operator's per-role settings apply to it)
    and the plan itself, which only exists for as long as this run does."""
    env = dict(environ)
    kind = {"gateway": sizing.ROLE_GATEWAY, "lineup-scheduler": sizing.ROLE_LINEUP_SCHEDULER}.get(
        supervisor_role,
        sizing.ROLE_LINEUP_WORKER if supervisor_role.startswith("lineup-worker") else None,
    )
    if kind is not None:
        env[PROCESS_ROLE_ENV] = kind
    if plan is not None:
        env[PGDB_PLAN_ENV] = plan.to_json()
    return env


def _compute_connection_plan(
    mgr: SettingsManager, processes: dict[str, int]
) -> "sizing.ConnectionPlan | None":
    """Split PostgreSQL's connection limit over `processes`. Asks the server what it allows
    (max_connections minus its superuser reserve, the role's and the database's own limits) —
    never assumes 100, because the DBA may have changed it — keeps `pgdb_connection_reserve`
    free for migrations, `arc console`, backups and administrators, and honours the operator's
    own `pgdb_pool_max_size_<role>` choices as fixed. None when there is nothing to budget (no
    database plugin, no DSN, nobody uses the database) or the server can't be asked — that is
    reported, and never stops a deployment, because the pools then simply keep their default size.
    Raises typer.Exit when the processes cannot fit at all: starting them would only turn into
    refused connections and 500s under load."""
    if not any(processes.values()):
        return None
    try:
        from pgdb import budget
    except ImportError:
        return None
    dsn = mgr.get("pgdb_dsn", reveal=True)
    if not dsn:
        return None
    try:
        limits = asyncio.run(budget.fetch_limits_for_dsn(dsn))
    except Exception as exc:  # noqa: BLE001 - not being able to ask must not block a deployment
        console.print(
            f"[yellow]warning:[/yellow] could not read PostgreSQL's connection limits ({exc}) — "
            f"connection pools keep their default size and no budget was checked."
        )
        return None
    override = _count_setting(mgr, budget.BUDGET_KEY)
    usable = budget.usable_connections(limits, override)
    raw_reserve = mgr.get(budget.RESERVE_KEY)
    reserve = int(raw_reserve) if raw_reserve not in (None, "") else sizing.DEFAULT_CONNECTION_RESERVE
    fixed = {r: n for r in processes if (n := _count_setting(mgr, budget.role_pool_key(r))) is not None}
    everywhere = _count_setting(mgr, POOL_MAX_SIZE_KEY)
    try:
        plan = sizing.plan_connection_pools(
            usable=usable,
            reserve=reserve,
            processes=processes,
            desired={r: everywhere for r in processes} if everywhere else None,
            fixed=fixed,
        )
    except sizing.ConnectionBudgetError as exc:
        err_console.print(f"Connection budget: {exc}")
        raise typer.Exit(code=1)
    source = f"pgdb_connection_budget = {override}" if override else (
        f"max_connections {limits.max_connections} − {limits.reserved} reserved for superusers"
        if usable == limits.max_connections - limits.reserved
        else f"the role/database CONNECTION LIMIT ({usable})"
    )
    console.print(f"[bold]Database connections:[/bold] {usable} usable ({source}), {reserve} kept free")
    for role, count in processes.items():
        if count:
            console.print(f"  {role:<17} {count} × {plan.pools[role]:<2} = {count * plan.pools[role]}")
    console.print(f"  [bold]{plan.total} of {plan.budget}[/bold] available for the application")
    return plan


def _install_units(
    root: Path,
    arc_bin: str,
    host: str,
    port: int,
    name: str | None,
    *,
    scope: "deploy.Scope",
    mode: str,
    enable: bool,
    restart_command: str,
    sandbox: bool = True,
    reload: bool = False,
) -> str:
    """Shared by `arc deploy dev` and `arc deploy prod`: work out the processes, write one
    unit per process, point `restart_command` at the target. Returns the target name."""
    base = deploy.base_name(root, name=name)
    spec = _deployment_spec(root, arc_bin, host, port, mode, sandbox=sandbox, reload=reload)
    # Before a single unit is written: if the processes can't fit PostgreSQL's connection limit the
    # command stops here with nothing changed, instead of installing a deployment that fails under load.
    mgr = SettingsManager(root / ".arc")
    plan = _compute_connection_plan(
        mgr, sizing.process_counts(spec.gateway_workers, spec.queue_workers, spec.scheduler)
    )
    if plan is not None:
        mgr.set(PGDB_PLAN_KEY, plan.to_json(), updated_by=cli_actor())
    else:
        mgr.delete(PGDB_PLAN_KEY)  # a plan for some other topology must not outlive this one
    try:
        written = deploy.install_split(base=base, spec=spec, scope=scope, enable=enable)
    except deploy.DeployError as exc:
        err_console.print(str(exc))
        raise typer.Exit(code=1)

    where = f"system-wide, running as {scope.run_as[0]}" if scope.run_as else "per-user"
    console.print(f"[bold green]Wrote {len(written)} units for {base} ({where}):[/bold green]")
    if spec.gateway_workers is not None:
        console.print(f"  gateway        {spec.gateway_workers} web worker(s) on {spec.host}:{spec.port}")
    for queue, count in spec.queue_workers.items():
        console.print(f"  queue {queue:<9} {count} worker process(es)")
    if spec.scheduler:
        console.print("  scheduler      1 (always one: more would double-fire cron jobs)")
    if spec.sandbox:
        outside = "".join(f", {p}" for p in spec.extra_write_paths)
        console.print(
            f"[dim]Sandboxed: each process is read-only everywhere but the project folder{outside}, has its own "
            f"/tmp, cannot gain privileges and is limited to the system calls and network types a service uses. "
            f"If something legitimate is blocked, run this again with --no-sandbox.[/dim]"
        )
    elif scope.kind != "launchd":  # launchd has no sandbox to turn off; deploy_dev says so
        console.print("[yellow]Not sandboxed (--no-sandbox): the processes can use everything the user can.[/yellow]")
    console.print(
        f"[dim]{mode} sizing"
        + (" (2 web workers, 1 worker per queue)" if mode == "dev" else " (from this machine's CPU and memory)")
        + f". Change it with `arc settings set {GATEWAY_WORKERS_KEY} N`, "
        f"`{LINEUP_WORKERS_PER_QUEUE_KEY} N` or `{LINEUP_QUEUE_WORKERS_PREFIX}<queue> N`, then run "
        f"this command again — counts are read when it runs. Every process holds its own "
        f"database connection pool; running this command splits PostgreSQL's connection limit "
        f"between them (also after changing max_connections).[/dim]"
    )
    if scope.kind == "launchd":
        restart_note = (
            "Each process restarts on its own (launchd waits 3s between starts and never gives up, so a "
            "crash loop shows in `arc status` and `logs/launchd-*.log`). "
        )
    else:
        restart_note = (
            "Each process restarts on its own (3s) and stops trying after 5 starts in 120s, so a "
            "crash loop shows up as one failed unit instead of spinning. "
        )
    console.print(
        f"[dim]{restart_note}Adding a queue later means running this command again, or nothing will "
        f"consume it.[/dim]"
    )
    SettingsManager(root / ".arc").set(
        RESTART_COMMAND_KEY, restart_command, updated_by=cli_actor(), operator=True
    )
    console.print(f"[bold green]Set {RESTART_COMMAND_KEY} = {restart_command}[/bold green]")
    return f"{base}.target"


@deploy_app.command(name="dev")
def deploy_dev(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8001, "-p", "--port"),
    name: str = typer.Option(
        None, "--name", help="Unit name prefix (default: arc-<project-directory-name>)."
    ),
    enable: bool = typer.Option(
        False,
        "--enable/--no-enable",
        help="Also `systemctl --user enable` (starts on every future boot/login), "
        "`loginctl enable-linger` (keeps it running across logout too — no root needed "
        "for either), and (re)start it now. On macOS: load the LaunchAgents into launchd, "
        "which starts them now and at every login. Default OFF: the units are written but stay "
        "stopped and unmanaged — start them with `systemctl --user start <name>.target` "
        "(macOS: pass --enable).",
    ),
    sandbox: bool = typer.Option(
        True,
        "--sandbox/--no-sandbox",
        help="Confine each process with systemd (read-only file system except the project folder, own /tmp, "
        "no privilege gain, restricted system calls and sockets). Default ON; --no-sandbox is the way out if "
        "something legitimate is blocked.",
    ),
    reload: bool = typer.Option(
        True,
        "--reload/--no-reload",
        help="Restart the gateway whenever a .py file under arc/ or plugins/ changes. Default ON. "
        "Job workers and the scheduler are not reloaded: use `arc restart` for those.",
    ),
) -> None:
    """Install systemd --user units (macOS: launchd LaunchAgents), one per process (log writer,
    gateway, one worker per queue, scheduler), grouped under <name>.target (macOS: by name), and
    set `restart_command` so `arc restart` works. Sized small: 2 web workers, 1 worker per
    queue, 1 scheduler.
    No root needed, and none accepted. Safe to re-run: it refreshes the units every time, and without
    --enable never changes what is enabled or running. An older single `arc run` unit for
    this project is stopped and disabled when you pass --enable.

    This is the app process only — internal host:port, no public traffic.
    For that, use `arc deploy prod`."""
    _deploy_services(
        find_project_root(), host, port, name, mode="dev", enable=enable, sandbox=sandbox, reload=reload
    )


def _deploy_services(
    root: Path, host: str, port: int, name: str | None, *, mode: str, enable: bool, sandbox: bool, reload: bool = False
) -> None:
    """`arc deploy dev` and `arc deploy prod`: the user's own services, for this machine's service manager."""
    import getpass

    if os.geteuid() == 0:
        err_console.print(
            "Run this as the user who owns the project, without sudo: the services are that user's own, and "
            "nothing here needs root. (Only `sudo arc deploy site`, the public nginx part, does.)"
        )
        raise typer.Exit(code=1)
    scope = deploy.dev_scope()
    launchd = scope.kind == "launchd"
    if shutil.which(scope.ctl[0]) is None:
        err_console.print(f"`{scope.ctl[0]}` was not found on PATH — this machine has no service manager Arc can use.")
        raise typer.Exit(code=1)
    arc_bin = _find_arc_bin()
    if not arc_bin:
        err_console.print("Could not locate the `arc` executable.")
        raise typer.Exit(code=1)
    if enable and (old := deploy.system_services(root)):
        # Both would want the same port, and run every scheduled job twice.
        err_console.print(
            f"This project already runs as system services in {old[0].scope.unit_dir}, which belong to root. "
            f"Remove those first (the site is down until you run this command again):\n"
            f"  sudo {shlex.quote(arc_bin)} disable services",
            soft_wrap=True,
        )
        raise typer.Exit(code=1)
    base = deploy.base_name(root, name=name)
    if enable and not launchd:  # first: it also starts the user's service manager where there is no login session
        try:
            deploy.enable_linger(getpass.getuser())
        except deploy.DeployError as exc:
            console.print(
                f"[yellow]warning:[/yellow] {exc} The services stop when you log out and do not start at boot, "
                f"until an administrator runs this once: `sudo loginctl enable-linger {getpass.getuser()}`."
            )
        else:
            console.print("[dim]Lingering enabled: the services go on after logout and start at boot.[/dim]")

    target = _install_units(
        root,
        arc_bin,
        host,
        port,
        name,
        scope=scope,
        mode=mode,
        enable=enable,
        restart_command=deploy.restart_command(scope, base=base, arc_bin=arc_bin),
        sandbox=sandbox and not launchd,
        reload=reload,
    )
    if launchd:
        if sandbox:
            console.print("[dim]Not sandboxed: launchd has no equivalent of the systemd sandbox.[/dim]")
        if enable:
            console.print(
                f"[bold green]{base} is enabled and running[/bold green] — every process is a "
                f"LaunchAgent in {scope.unit_dir}: launchd restarts the one that dies and starts them all "
                f"again at every login. Status: `arc status`. Restart: `arc restart`."
            )
            console.print(
                "[dim]A LaunchAgent starts when you log in, not at power-on; turn on automatic login "
                "(System Settings > Users & Groups) if this Mac should come back by itself after a reboot.[/dim]"
            )
        else:
            console.print(
                f"[yellow]{base} is installed but NOT enabled[/yellow] (launchd will not load it "
                f"at login). Pass --enable to start it now and at every login."
            )
        return
    if not enable:
        console.print(
            f"[yellow]{target} is installed but NOT enabled.[/yellow] Start it with "
            f"`systemctl --user start {target}`, or pass --enable for the always-on posture. "
            f"Status of one process: `systemctl --user status {base}-gateway`."
        )
        return
    down = _not_running(root, base)
    if down:
        err_console.print(
            f"{len(down)} service(s) did not start: {', '.join(down)}. See why: "
            f"`journalctl --user -u {down[0]} -n 30`. If it says NAMESPACE or USER, this server does not allow the "
            f"sandbox to a normal user: run this again with --no-sandbox."
        )
        raise typer.Exit(code=1)
    console.print(
        f"[bold green]{target} is enabled and running[/bold green] — every process is "
        f"supervised on its own and starts again on boot. Restart: `arc restart`."
    )


def _not_running(root: Path, base: str, *, wait: float = 2.0) -> list[str]:
    """The services of `base` that are not up a moment after they were started. systemctl itself does not tell: it
    reports a group as started whatever becomes of its members."""
    from . import status

    time.sleep(wait)
    found = [d for d in deploy.read_deployments(root, [deploy.dev_scope()]) if d.base == base]
    names = [unit.name for d in found for unit in d.units]
    states = (status.read_unit_states(found[0].scope, names) or {}) if found else {}
    return sorted(name for name, state in states.items() if state.active_state != "active")


@deploy_app.command(name="restart")
def deploy_restart(
    name: str = typer.Option(
        None, "--name", help="Deployment name (default: arc-<project-directory-name>)."
    ),
) -> None:
    """Restart every process of this project's `arc deploy` deployment through its own manager
    (launchd on macOS, systemd on Linux). This is what `restart_command` runs on macOS, where
    launchd cannot restart a group of jobs in a single command."""
    root = find_project_root()
    base = deploy.base_name(root, name=name)
    found = [d for d in deploy.read_deployments(root) if d.base == base]
    if not found:
        err_console.print(
            f"No deployment named {base} for this project (run `arc deploy dev --enable` first)."
        )
        raise typer.Exit(code=1)
    try:
        restarted = deploy.restart_deployment(found[0])
    except deploy.DeployError as exc:
        err_console.print(str(exc))
        raise typer.Exit(code=1)
    console.print(f"[bold green]Restarted {len(restarted)} {'process' if len(restarted) == 1 else 'processes'} of {base}.[/bold green]")


@deploy_app.command(name="prod")
def deploy_prod(
    port: int = typer.Option(8001, "-p", "--port", help="The port on 127.0.0.1 the app listens on, behind nginx or a tunnel."),
    name: str = typer.Option(None, "--name", help="Service name prefix (default: arc-<project-directory-name>)."),
    sandbox: bool = typer.Option(
        True,
        "--sandbox/--no-sandbox",
        help="Linux: confine each process with systemd (read-only file system except the project folder, own /tmp, "
        "no privilege gain, restricted system calls and sockets). Default ON; --no-sandbox is the way out if "
        "something legitimate is blocked.",
    ),
) -> None:
    """Run the project always, as YOUR OWN services: no root, and none for `arc restart` or `arc status` either.
    One service per process (log writer, gateway, one or more workers per queue, scheduler), sized from THIS machine's
    CPU and memory, started now and at every boot (macOS: at every login).
    Safe to re-run, which is also how a changed worker count takes effect: `arc settings set gateway_workers N`,
    `lineup_workers_per_queue N`, `lineup_workers_<queue> N`.

    The app then answers on 127.0.0.1 only. To put it on the internet, an administrator runs `sudo arc deploy site`
    once (nginx and HTTPS), or you point a tunnel or load balancer at the port."""
    root = find_project_root()
    _deploy_services(root, "127.0.0.1", port, name, mode="prod", enable=True, sandbox=sandbox)
    if sys.platform != "darwin":
        console.print(
            f"[dim]To serve it to the internet with nginx, an administrator runs this once: `sudo {_find_arc_bin()} "
            f"deploy site --domain <name> --port {port}`.[/dim]"
        )


@deploy_app.command(name="site")
def deploy_site(
    domain: str = typer.Option(..., "--domain", help="Public domain this site will be served at."),
    ssl: bool = typer.Option(
        True,
        "--ssl/--no-ssl",
        help="Obtain a Let's Encrypt certificate via certbot and serve HTTPS (port 443 by "
        "default). --no-ssl serves plain HTTP (port 80 by default).",
    ),
    port: int = typer.Option(
        8001,
        "--port",
        help="The internal port the app listens on: the --port of `arc deploy prod`.",
    ),
    email: str = typer.Option(
        None,
        "--email",
        help="Contact email for Let's Encrypt renewal notices (--ssl only). Prompted if "
        "omitted; leave blank at the prompt to register without one.",
    ),
    name: str = typer.Option(
        None,
        "--name",
        help="nginx site name (default: arc-<project-directory-name>).",
    ),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Never prompt — fail instead wherever this would otherwise ask."
    ),
) -> None:
    """Put nginx (+ certbot for --ssl) in front of the app on the standard public port for the mode you chose.
    Needs root, because nginx and the public ports belong to the whole machine; it is the only part of a deployment
    that does. Run it once, and again after changing an `nginx_...` setting, `deploy_metrics_allow` or a route's
    size limit. The app itself is yours: `arc deploy prod`.
    Only ever touches THIS project's own nginx site file; every other site nginx is already serving is left alone."""
    root = find_project_root()
    if sys.platform == "darwin":
        err_console.print(
            "`arc deploy site` is Linux only: it uses apt, nginx and certbot. On a Mac, point a tunnel or your own "
            "web server at the port of `arc deploy prod`."
        )
        raise typer.Exit(code=1)
    try:
        deploy.require_root()
    except deploy.DeployError as exc:
        err_console.print(str(exc))
        raise typer.Exit(code=1)

    # Checked before anything is installed: a typo here must not leave a half-deployed site.
    try:
        site_settings = SettingsManager(root / ".arc")
        metrics_allow = deploy.parse_metrics_allow(site_settings.get(DEPLOY_METRICS_ALLOW_KEY))
        login_rate = deploy.parse_login_rate(site_settings.get(NGINX_LOGIN_RATE_KEY))
        login_burst = deploy.parse_login_burst(site_settings.get(NGINX_LOGIN_BURST_KEY))
        login_allow = deploy.parse_ip_list(NGINX_LOGIN_ALLOW_KEY, site_settings.get(NGINX_LOGIN_ALLOW_KEY))
        read_timeout = deploy.parse_read_timeout(site_settings.get(NGINX_READ_TIMEOUT_KEY))
        upload_timeout = deploy.parse_upload_timeout(site_settings.get(NGINX_UPLOAD_TIMEOUT_KEY))
    except deploy.DeployError as exc:
        err_console.print(str(exc))
        raise typer.Exit(code=1)

    arc_bin = _find_arc_bin()
    if not arc_bin:
        err_console.print("Could not locate the `arc` executable.")
        raise typer.Exit(code=1)

    # Body-size ceilings and WebSockets belong to individual routes, so nginx is told per route what
    # the gateway declares rather than one figure for the whole site. No silent fallback: with no
    # answer, an upload route would be refused at the shared ceiling, or a WebSocket not connect.
    routes = deploy.RoutePlan()
    if _capability_enabled(root, "gateway"):
        try:
            routes = deploy.read_gateway_routes(root, arc_bin)
        except deploy.DeployError as exc:
            err_console.print(f"Could not read the gateway's routes, which nginx needs: {exc}")
            raise typer.Exit(code=1)

    public_port = 443 if ssl else 80
    if deploy.port_blocked_by_other(public_port):
        console.print(
            f"[yellow]Port {public_port} is already in use by something other than nginx.[/yellow]"
        )
        if yes:
            err_console.print("Can't prompt for an alternate port with --yes — free that port, or re-run without --yes.")
            raise typer.Exit(code=1)
        if ssl:
            console.print(
                "[dim]Note: a non-443 HTTPS port means visitors must type it explicitly in the "
                "URL, and Let's Encrypt's standard validation still needs port 80 reachable "
                "regardless of which port you end up serving on.[/dim]"
            )
        while True:
            alt = typer.prompt("Which port instead?", type=int)
            if not deploy.port_blocked_by_other(alt):
                public_port = alt
                break
            console.print(f"[yellow]{alt} is also in use.[/yellow]")

    resolved = deploy.resolve_domain(domain)
    if resolved is None:
        console.print(f"[yellow]warning:[/yellow] '{domain}' doesn't resolve at all right now (no DNS A record found).")
        if not yes and not typer.confirm("Proceed anyway?", default=False):
            raise typer.Exit(code=1)
    else:
        my_ip = deploy.public_ip()
        if my_ip and resolved != my_ip:
            console.print(
                f"[yellow]warning:[/yellow] '{domain}' resolves to {resolved}, but this "
                f"server's public IP looks like {my_ip} — they don't match."
            )
            if ssl:
                console.print("[dim]certbot's validation will very likely fail until DNS points here.[/dim]")
            if not yes and not typer.confirm("Proceed anyway?", default=False):
                raise typer.Exit(code=1)

    site = deploy.site_name(root, name=name)
    collision = deploy.domain_already_configured_elsewhere(domain, own_site=site)
    if collision:
        console.print(
            f"[yellow]warning:[/yellow] '{domain}' also appears in '{collision}', a different "
            f"nginx site file — nginx will only ever use ONE of them for this domain."
        )
        if not yes and not typer.confirm("Proceed anyway?", default=False):
            raise typer.Exit(code=1)

    try:
        deploy.ensure_nginx_and_certbot_installed(need_certbot=ssl)
    except deploy.DeployError as exc:
        err_console.print(str(exc))
        raise typer.Exit(code=1)

    # certbot --nginx is what adds the 443 server block + redirect, on top
    # of a plain HTTP block it can find and edit — so this always installs
    # an HTTP(80) proxy block first, standard-port SSL or not. A non-443
    # SSL port is handled by certbot separately below, not through this
    # same nginx-plugin path (certbot's --nginx assumes 443).
    http_port = 80 if (not ssl or public_port == 443) else public_port
    conf = deploy.generate_nginx_conf(
        project_name=root.name,
        domain=domain,
        internal_port=port,
        public_port=http_port,
        metrics_allow=metrics_allow,
        site=site,
        login_rate=login_rate,
        login_burst=login_burst,
        login_allow=login_allow,
        routes=routes,
        read_timeout=read_timeout,
        upload_timeout=upload_timeout,
    )
    console.print(
        f"[dim]nginx limits: {routes.describe()}; ordinary requests time out after {read_timeout} s, "
        f"streamed uploads after {upload_timeout} s.[/dim]"
    )
    try:
        path = deploy.install_nginx_site(site=site, text=conf)
    except deploy.DeployError as exc:
        err_console.print(str(exc))
        raise typer.Exit(code=1)
    console.print(f"[bold green]Wrote {path}[/bold green] (proxying {domain} -> 127.0.0.1:{port})")

    if ssl:
        if email is None:
            email = typer.prompt("Email for Let's Encrypt renewal notices (blank to skip)", default="", show_default=False) or None
        try:
            deploy.run_certbot(domain=domain, email=email)
        except deploy.DeployError as exc:
            err_console.print(str(exc))
            raise typer.Exit(code=1)
        console.print(f"[bold green]certbot: HTTPS is live for {domain}.[/bold green]")
        if public_port != 443:
            console.print(
                f"[yellow]note:[/yellow] certbot always serves HTTPS on 443 — {public_port} "
                f"was only relevant for the plain-HTTP fallback above."
            )

    mgr = SettingsManager(root / ".arc")
    mgr.set(GATEWAY_TRUSTED_PROXIES_KEY, "127.0.0.1", updated_by=cli_actor())
    if ssl:
        mgr.set(GATEWAY_FORCE_HTTPS_KEY, "true", updated_by=cli_actor())
    console.print(
        f"[bold green]Set {GATEWAY_TRUSTED_PROXIES_KEY}=127.0.0.1[/bold green]"
        + (f" and {GATEWAY_FORCE_HTTPS_KEY}=true" if ssl else "")
        + " so gateway trusts nginx's forwarded headers."
    )

    console.print("Now restart the app as its own user, so that it uses these settings: `arc restart`.")


@disable_app.command(name="services")
def disable_services(
    name: str = typer.Option(None, "--name", help="Service name prefix, if you chose one when deploying."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask."),
) -> None:
    """Stop this project's services and remove them, so they no longer start by themselves. Your own need no root.
    System services, which an earlier `arc deploy prod` made, belong to root: for those, run it with sudo.
    Data, settings and the nginx site stay."""
    root = find_project_root()
    system = deploy.system_services(root)
    if os.geteuid() == 0:
        found = system
    else:
        found = deploy.read_deployments(root, [deploy.dev_scope()])
        if system:
            console.print(
                f"There are system services in {system[0].scope.unit_dir}, which only root can remove: "
                f"`sudo {_find_arc_bin()} disable services`.",
                soft_wrap=True,
            )
    found = [d for d in found if name is None or d.base == name]
    if not found:
        console.print("[dim]No services of this project to remove.[/dim]")
        return
    names = [unit.name for d in found for unit in d.units]
    console.print(f"In {found[0].scope.unit_dir}: {', '.join(names)}")
    if not yes and not typer.confirm("Stop and remove them? The app is down until you deploy it again", default=False):
        raise typer.Exit(code=1)
    try:
        for deployment in found:
            deploy.remove_services(deployment)
    except (deploy.DeployError, OSError) as exc:
        err_console.print(str(exc))
        raise typer.Exit(code=1)
    console.print(
        f"[bold green]Removed {len(names)} service(s).[/bold green] To run the project as your own services, "
        f"without sudo: `arc deploy prod`."
    )


@disable_app.command(name="prod", hidden=True)  # what it was called when `deploy prod` wrote the nginx site
@disable_app.command(name="site")
def disable_site(
    name: str = typer.Option(None, "--name", help="nginx site name, if you overrode it at `arc deploy site --name ...`."),
) -> None:
    """Removes this project's own nginx site config and reloads nginx —
    exactly like `arc deploy site` never ran, for this project's site
    only. Every other site nginx is serving is untouched. Needs root.
    The app itself (`arc deploy prod`) is left running
    on its own internal port — this only takes down the public nginx
    layer in front of it. Leaves any SSL certificate on disk (a future
    `arc deploy site --ssl` re-run reuses it rather than requesting a new
    one)."""
    root = find_project_root()
    try:
        deploy.require_root()
    except deploy.DeployError as exc:
        err_console.print(str(exc))
        raise typer.Exit(code=1)

    site = deploy.site_name(root, name=name)
    try:
        existed = deploy.disable_nginx_site(site=site)
    except deploy.DeployError as exc:
        err_console.print(str(exc))
        raise typer.Exit(code=1)

    if not existed:
        console.print(f"[dim]No nginx site named '{site}' was configured — nothing to remove.[/dim]")
        return

    mgr = SettingsManager(root / ".arc")
    mgr.set(GATEWAY_FORCE_HTTPS_KEY, "false", updated_by=cli_actor())
    console.print(
        f"[bold green]Removed nginx site '{site}'.[/bold green] Set {GATEWAY_FORCE_HTTPS_KEY}=false "
        f"— nginx isn't terminating TLS for this app anymore, so the app shouldn't assume HTTPS "
        f"either. The app itself is still running on its internal port; nothing public serves "
        f"it now. Restart the app (`arc restart`) for the settings change to take effect."
    )


@app.command(name="set-maintenance")
def set_maintenance(
    state: str = typer.Argument(..., help="on, off, true, or false."),
) -> None:
    """Toggle maintenance mode. While on, gateway returns a 503 for every
    request instead of routing normally — an HTML page to a browser, a
    plain JSON body to an API client — including WebSocket upgrade
    attempts and already-mounted SPA static assets.

    Gateway reads this setting fresh on every request rather than caching
    it at startup like most settings (see gateway/__init__.py's own
    `_dispatch`), so this takes effect immediately across every running
    worker process — no `arc restart` needed, and no window where some
    workers have flipped and others haven't."""
    root = find_project_root()
    val = state.strip().lower()
    if val not in ("on", "off", "true", "false"):
        err_console.print(f"expected one of: on, off, true, false — got {state!r}")
        raise typer.Exit(code=1)

    mgr = SettingsManager(root / ".arc")
    mgr.set(GATEWAY_MAINTENANCE_MODE_KEY, val, updated_by=cli_actor())

    is_on = val in ("on", "true")
    if is_on:
        console.print("[bold yellow]Maintenance mode is ON.[/bold yellow] Every request now gets a 503.")
    else:
        console.print("[bold green]Maintenance mode is OFF.[/bold green] Routing normally again.")


@app.command(name="ps")
def ps() -> None:
    """List registered long-running ARC processes (gateway workers, lineup
    worker/scheduler) — the ones `arc reload` would notify."""
    from . import events

    root = find_project_root()
    procs = events.list_processes(root)
    if not procs:
        console.print(
            "[dim]No registered ARC processes. Long-running processes register "
            "themselves at startup (gateway lifespan, lineup worker/scheduler) — "
            "processes started on older code register after their next restart.[/dim]"
        )
        return
    table = Table("PID", "Role", "Started")
    import datetime as _dt

    for p in sorted(procs, key=lambda x: x["pid"]):
        started = _dt.datetime.fromtimestamp(p.get("started_at", 0)).strftime("%Y-%m-%d %H:%M:%S")
        table.add_row(str(p["pid"]), p.get("role", "?"), started)
    console.print(table)


@app.command(name="reload")
def reload() -> None:
    """Tell every registered ARC process to reconcile its reloadable state
    NOW (SIGUSR1 -> system.reload). Data/schema/config only — code changes
    need `arc restart` (a real process restart) instead."""
    from . import events

    if events.BRIDGE_SIGNAL is None:
        err_console.print(
            "This platform has no SIGUSR1 — processes rely on the reload-stamp poll instead."
        )
        raise typer.Exit(code=1)

    root = find_project_root()
    procs = events.list_processes(root)
    if not procs:
        console.print(
            "[dim]No registered ARC processes to notify. (Bridge-running processes "
            "also self-reconcile within a few seconds via the reload-stamp poll — "
            "this command only makes that instant.)[/dim]"
        )
        return
    ok, failed = 0, 0
    for p in sorted(procs, key=lambda x: x["pid"]):
        try:
            os.kill(int(p["pid"]), events.BRIDGE_SIGNAL)
            console.print(f"  [green]signaled[/green] pid {p['pid']} ({p.get('role', '?')})")
            ok += 1
        except OSError as exc:
            console.print(f"  [red]failed[/red] pid {p['pid']} ({p.get('role', '?')}): {exc}")
            failed += 1
    console.print(
        f"[bold green]Reload pushed to {ok} process(es).[/bold green]"
        + (f" {failed} failed." if failed else "")
    )
    if failed:
        raise typer.Exit(code=1)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # alive, just not ours
        return True
    return True


@app.command(name="kill")
def kill(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
    force: bool = typer.Option(
        False, "--force", "-f", help="Send SIGKILL immediately instead of SIGTERM-then-escalate."
    ),
) -> None:
    """Manually stop every ARC process still running for this project — for
    when Ctrl-C on `arc run` didn't fully clean up (a request/WS connection
    still draining past the graceful window, or a `uv run arc run`
    wrapper whose own pid isn't `arc run`'s real pid and never forwarded
    the signal to it).

    Two sources, unioned:
      - .arc/runtime/arc_run.lock — the orchestrator's own pid, if alive.
        Killing it re-enters arc run's own (already-correct) shutdown path,
        which cascades to everything it's still tracking.
      - .arc/runtime/arc_run.children.json — a snapshot of what the LAST
        `arc run` spawned directly (gateway, each lineup worker, the
        scheduler), used as-is even if the orchestrator above is already
        gone. Each was started in its own session (see cli.py's `_spawn`),
        so its pid IS its process group's id — signaling the whole group,
        not just that one pid, is what actually reaches Granian's own pool
        of worker processes underneath the "gateway" entry.

    A pid alone does not say which program it is: once an ARC process has
    ended (a crash, a restart of the machine), the system may give its number
    to any other program. So each pid was written down with the moment its
    process started, and is signaled only while both still match: checked
    now, again after the question (which may wait for hours), and again
    before a SIGKILL. A pid with no such moment is named and left alone.
    Never a fuzzy `ps`/pattern match against process names, which risks
    hitting something unrelated that happens to match. Safe to run with
    nothing left to kill; it just reports that and exits."""
    from . import events

    root = find_project_root()

    targets: list[tuple[int, str]] = []
    started: dict[int, int] = {}  # pid -> when its process started
    unknown: dict[int, str] = {}

    def _add(pid: int, role: str, start_time: Any) -> None:
        if pid in started or not events._process_matches(pid, start_time):
            return
        if start_time is None:
            unknown[pid] = role
        else:
            unknown.pop(pid, None)  # another file knows more about it
            started[pid] = start_time
            targets.append((pid, role))

    lock_path = root / ".arc" / "runtime" / "arc_run.lock"
    if lock_path.is_file():
        try:
            info = json.loads(lock_path.read_text())
            _add(int(info["pid"]), "arc run (orchestrator)", info.get("start_time"))
        except (OSError, ValueError, KeyError, TypeError):
            pass

    children_path = root / ".arc" / "runtime" / "arc_run.children.json"
    if children_path.is_file():
        try:
            children = json.loads(children_path.read_text())
        except (OSError, json.JSONDecodeError):
            children = []
        for c in children:
            try:
                _add(int(c["pid"]), f"{c.get('role', '?')} (process group)", c.get("start_time"))
            except (ValueError, KeyError, TypeError):
                continue

    # Third source, and the only one an instance started before this
    # command existed still has: the same per-process registry `arc ps`
    # reads, one real entry per gateway/lineup worker (each registers its
    # OWN pid in its own lifespan startup — see gateway/__init__.py and
    # lineup/cli.py). Covers every individual worker even with no run.lock
    # or children.json at all; the one thing it can't reach on its own is
    # a still-alive Granian MASTER with all its registered workers already
    # gone (rare, and the master usually follows once every worker under it
    # has — nothing else here is watching for that specific case).
    for p in events.list_processes(root, prune=True):
        _add(int(p["pid"]), p.get("role", "?"), p.get("start_time"))

    for pid, role in unknown.items():
        console.print(
            f"[yellow]Left alone:[/yellow] pid {pid} ({role}) was written down without the moment it started, so it "
            f"may be another program by now. See what it is with `ps -p {pid}`, and stop it with `kill {pid}` if it is ARC."
        )
    if not targets:
        console.print("[dim]No ARC processes found for this project — nothing to kill.[/dim]")
        return

    table = Table("PID", "Target")
    for pid, role in sorted(targets):
        table.add_row(str(pid), role)
    console.print(table)

    verb = "SIGKILL" if force else "Stop"
    if not yes and not typer.confirm(f"{verb} {len(targets)} process(es)?", default=False):
        console.print("[dim]Aborted — nothing killed.[/dim]")
        return

    def _signal_one(pid: int, role: str, sig: int) -> bool:
        """Whether there may be something left to wait for."""
        # A "(process group)" target's pid IS its group id (start_new_session
        # in arc run's own _spawn) — killpg reaches any children it has of
        # its own (Granian's worker pool); the orchestrator itself is a
        # single process, plain kill() is correct and sufficient for it.
        if not events._process_matches(pid, started[pid]):
            console.print(f"  [dim]already gone[/dim] pid {pid} ({role})")
            return False
        try:
            if role.endswith("(process group)"):
                os.killpg(pid, sig)
            else:
                os.kill(pid, sig)
            console.print(f"  [green]signaled[/green] pid {pid} ({role})")
        except ProcessLookupError:
            console.print(f"  [dim]already gone[/dim] pid {pid} ({role})")
        except OSError as exc:
            console.print(f"  [red]failed[/red] pid {pid} ({role}): {exc}")
        return True

    if force:
        for pid, role in targets:
            _signal_one(pid, role, signal.SIGKILL)
    else:
        targets = [(pid, role) for pid, role in targets if _signal_one(pid, role, signal.SIGTERM)]
        longest = max((stop_seconds(role) for _pid, role in targets), default=0)
        console.print(f"[dim]Waiting up to {longest:.0f}s for a graceful stop...[/dim]")
        told = time.monotonic()
        remaining = [(pid, role) for pid, role in targets if _pid_alive(pid)]
        while remaining:
            for pid, role in [t for t in remaining if time.monotonic() >= told + stop_seconds(t[1])]:
                remaining.remove((pid, role))
                if events._process_matches(pid, started[pid]):
                    console.print(f"  [yellow]didn't stop in time — killing[/yellow] pid {pid} ({role})")
                    _signal_one(pid, role, signal.SIGKILL)
            time.sleep(0.5)
            remaining = [(pid, role) for pid, role in remaining if _pid_alive(pid)]

    events.list_processes(root, prune=True)  # self-heals now-stale registry entries
    if not unknown:  # else they are the only trace of what was left alone
        lock_path.unlink(missing_ok=True)
        children_path.unlink(missing_ok=True)
    console.print("[bold green]Done.[/bold green]")


#: A word made only of these characters is shell syntax (`&&`, `;`, `|`, `>`, `$(`...), not an argument.
_SHELL_ONLY_CHARS = frozenset("();<>|&`")


class RestartCommandError(ValueError):
    """The `restart_command` setting cannot be run as written."""


def _restart_argv(command: str) -> list[str]:
    """`command` as the argument list to execute directly - NOT through a shell.

    It used to be handed to `shell=True`, and `restart_command` is a plain setting that the admin
    console could write, so a web login became a command on the host. It is now split like a
    shell would split it (quotes honoured) and executed as a program with arguments: nothing is
    expanded, and `a && b`, pipes, redirects and `$(...)` have no meaning. They are refused with a
    pointer to the way to do it - a script - instead of being passed to the program as arguments
    and doing something surprising. The settings that deploy writes (`systemctl ... restart x`,
    `sudo systemctl restart x`) are already of this plain shape."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    try:
        argv = list(lexer)
    except ValueError as exc:  # an unbalanced quote
        raise RestartCommandError(f"it has an unbalanced quote ({exc})") from exc
    if not argv:
        raise RestartCommandError("it is empty")
    syntax = [word for word in argv if all(ch in _SHELL_ONLY_CHARS for ch in word)]
    if syntax:
        raise RestartCommandError(
            f"it uses shell syntax ({' '.join(syntax)}), and the command is run directly, not through a "
            f"shell. Put what you need in a script and make the setting its path, e.g. "
            f"`arc settings set {RESTART_COMMAND_KEY} /usr/local/bin/restart-arc.sh`"
        )
    return argv


def _load_lock(lock_path: Path):
    """registry.load_lock for a command: a plugins.lock that cannot be read is said in words, with the way to rebuild
    it, and the command stops with exit code 1, not a traceback."""
    try:
        return registry.load_lock(lock_path)
    except registry.RegistryError as exc:
        err_console.print(str(exc))
        raise typer.Exit(code=1)


def _run_restart_command(root: Path, *, required: bool = True) -> int:
    """Runs the `restart_command` setting - directly, not through a shell (see
    _restart_argv) - and returns its exit code. Never raises typer.Exit itself — both `arc restart` and `arc
    build`'s own auto-restart (§ build should keep the running instance in
    sync with what's on disk, not leave it silently stale) call through
    here and decide independently how to react to a non-zero result.

    When the setting isn't configured at all, `required` decides what that
    means. `arc restart` is an explicit request to restart something, so
    there it's an error (default, returns 1, with on-screen guidance).
    `arc build` restarts only as a courtesy to a RUNNING instance, and on a
    fresh dev machine there is no supervisor to restart — nothing is
    broken, so it passes required=False and gets a note and a 0 instead.
    That used to exit 1 and end every first-time `arc build` with "the
    restart failed", right after a build that had in fact succeeded.

    A restart command that IS configured and then fails is a real failure
    in both modes: required only softens the "never configured" case."""
    mgr = SettingsManager(root / ".arc")
    command = mgr.get(RESTART_COMMAND_KEY)
    if not command:
        if not required:
            console.print(
                f"[yellow]Not restarted:[/yellow] '{RESTART_COMMAND_KEY}' isn't set, so "
                "ARC doesn't know how to restart your processes — anything already "
                "running (`arc run`) is still on the old code until you restart it "
                "yourself. For a dev machine, `arc deploy dev` installs a user service "
                f"and sets '{RESTART_COMMAND_KEY}' for you."
            )
            return 0
        err_console.print(
            f"'{RESTART_COMMAND_KEY}' is not set — the kernel is deliberately supervisor-blind"
        )
        console.print(
            "Tell ARC how YOUR deployment restarts its processes, e.g.:\n"
            f'  arc settings set {RESTART_COMMAND_KEY} "systemctl --user restart '
            'arc-gateway.service arc-lineup-worker.service arc-lineup-scheduler.service"\n'
            "(or a docker/k8s/supervisord equivalent), then run `arc restart` again."
        )
        return 1
    try:
        argv = _restart_argv(command)
    except RestartCommandError as exc:
        err_console.print(f"'{RESTART_COMMAND_KEY}' cannot be run: {exc}.")
        return 1
    console.print(f"[dim]$ {command}[/dim]")
    try:
        result = subprocess.run(argv, cwd=root, env=deploy.manager_env())
    except FileNotFoundError:
        err_console.print(f"restart command not found: {argv[0]!r} is not on PATH.")
        return 127
    except PermissionError:
        err_console.print(f"restart command not allowed to run: {argv[0]!r} is not executable.")
        return 126
    if result.returncode != 0:
        err_console.print(f"restart command exited with code {result.returncode}.")
        return result.returncode
    console.print("[bold green]Restart command completed.[/bold green]")
    _regenerate_stubs_best_effort(root)
    return 0


@app.command(name="restart")
def restart() -> None:
    """Restart every ARC process via the deployment's own supervisor —
    runs the `restart_command` setting verbatim. Required after CODE
    changes (a running interpreter can't hot-load new Python); for
    data/schema changes, `arc reload` (or just waiting out the stamp poll)
    is enough and much cheaper."""
    root = find_project_root()
    code = _run_restart_command(root)
    if code != 0:
        raise typer.Exit(code=code)


# --------------------------------------------------------------------------- #
# arc perform / arc console — Frappe's `bench execute`/`bench console`
# equivalents. Both boot the real project (ArcAdvisory suppressed, same as
# every other CLI entrypoint) and open EVERY capability that exposes an
# open() method before doing anything else — unlike every other command in
# this file, which opens an explicit, known-ahead-of-time list (e.g.
# clear_cache's `open=("redix",)`), these two exist specifically to run
# ARBITRARY code, so there's no fixed list to hand-pick; "open everything,
# close it again in reverse on the way out" is the only correct default.
# --------------------------------------------------------------------------- #
async def _open_every_capability(kernel: Any) -> list[Any]:
    opened: list[Any] = []
    for cap in kernel.capabilities().values():
        open_fn = getattr(cap.instance, "open", None)
        if callable(open_fn):
            await open_fn()
            opened.append(cap.instance)
    return opened


async def _close_all(opened: list[Any]) -> None:
    for instance in reversed(opened):
        close_fn = getattr(instance, "close", None)
        if callable(close_fn):
            await close_fn()


def _parse_perform_json_args(args: str, kwargs: str) -> tuple[list, dict]:
    """--args/--kwargs, validated. Raises ValueError with a message already
    fit to print directly to the user — never a raw json.JSONDecodeError
    or a bare "expected list" with no context."""
    try:
        parsed_args = json.loads(args)
    except json.JSONDecodeError as exc:
        raise ValueError(f"--args is not valid JSON: {exc}") from exc
    if not isinstance(parsed_args, list):
        raise ValueError('--args must be a JSON array, e.g. \'[1, "x"]\'.')

    try:
        parsed_kwargs = json.loads(kwargs)
    except json.JSONDecodeError as exc:
        raise ValueError(f"--kwargs is not valid JSON: {exc}") from exc
    if not isinstance(parsed_kwargs, dict):
        raise ValueError('--kwargs must be a JSON object, e.g. \'{"x": 1}\'.')

    return parsed_args, parsed_kwargs


def _resolve_perform_target(target: str) -> tuple[str, str] | None:
    """`target` has two forms (see perform()'s own docstring): a bare
    "plugin.function_name" (a whitelisted function — no colon, returns
    None here) or "module.path:function_name" (any function at all,
    returns (module_path, attr_path) here). Raises ValueError if a colon
    is present but either side of it is empty."""
    if ":" not in target:
        return None
    module_path, _, attr_path = target.partition(":")
    if not module_path or not attr_path:
        raise ValueError(
            f"'{target}' must be 'module.path:function_name' — both sides "
            f"of ':' are required."
        )
    return module_path, attr_path


@app.command()
def perform(
    target: str = typer.Argument(
        ...,
        help="'plugin.function_name' (a whitelisted function or a scheduled job) or "
        "'module.path:function_name' (any function at all, imported directly).",
    ),
    args: str = typer.Option(
        "[]", "--args", help='JSON array of positional arguments, e.g. \'[1, "x"]\'.'
    ),
    kwargs: str = typer.Option(
        "{}",
        "--kwargs",
        help='JSON object of keyword arguments, e.g. \'{"employee_id": "E001"}\'.',
    ),
) -> None:
    """
    Call any function from the terminal — like Frappe's `bench execute`.

    TARGET has two forms:

      * "plugin.function_name" (no colon) — an existing
        @arc.relay.whitelist()-decorated function, invoked exactly the way
        arc.relay.call() would (kwargs only — pass them via --kwargs). Or a
        scheduled job, by the name the admin's Jobs page shows.

      * "module.path:function_name" (colon before the function name) — ANY
        function at all, whitelisted or not: a plain helper, a hook
        function, something that was never touched by @arc.relay.whitelist.
        Imported directly and called with --args/--kwargs.

    A coroutine function is awaited automatically either way. The return
    value is printed as JSON; anything that isn't JSON-serializable falls
    back to a plain repr.

        arc perform hrms.get_employee --kwargs '{"employee_id": "E001"}'
        arc perform hrms.nightly_headcount_report
        arc perform hrms._internal:recompute_leave_balance --args '["E001"]'
    """
    import arc

    try:
        parsed_args, parsed_kwargs = _parse_perform_json_args(args, kwargs)
        resolved_target = _resolve_perform_target(target)
    except ValueError as exc:
        err_console.print(str(exc))
        raise typer.Exit(code=1)

    if resolved_target is None and parsed_args:
        err_console.print(
            "a whitelisted function (no ':' in TARGET) only accepts keyword "
            "arguments — pass them via --kwargs, not --args."
        )
        raise typer.Exit(code=1)

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", arc.ArcAdvisory)
        try:
            kernel = arc.boot()
        except arc.BootError as exc:
            err_console.print(str(exc))
            raise typer.Exit(code=1)

    async def _resolve_and_call() -> Any:
        obj: Any = None
        lineup = kernel.get("lineup") if kernel.has("lineup") else None
        if resolved_target is not None:
            module_path, attr_path = resolved_target
            obj = importlib.import_module(module_path)
            for part in attr_path.split("."):
                obj = getattr(obj, part)
        elif lineup is not None and target not in {wf.name for wf in arc.relay.whitelisted()}:
            obj = lineup.registered(target)
        if obj is not None:
            # a job (@arc.relay.task) is wrapped for the queue, and only a worker can call the wrapper
            result = (lineup.original(obj) if lineup is not None else obj)(*parsed_args, **parsed_kwargs)
        else:
            result = arc.relay.call(target, **parsed_kwargs)
        if inspect.isawaitable(result):
            result = await result
        return result

    async def _run() -> Any:
        opened = await _open_every_capability(kernel)
        try:
            return await as_one_transaction(kernel, _resolve_and_call)
        finally:
            await _close_all(opened)

    try:
        result = asyncio.run(_run())
    except (typer.Exit, typer.Abort):
        raise  # the function's own exit code
    except arc.relay.RelayError as exc:
        err_console.print(f"{exc.code or 'error'}: {exc.message}")
        raise typer.Exit(code=1)
    except Exception as exc:
        err_console.print(f"{type(exc).__name__}: {exc}")
        raise typer.Exit(code=1)

    if result is None:
        console.print("[dim](no return value)[/dim]")
        return
    try:
        console.print_json(json.dumps(result, default=str))
    except TypeError:
        console.print(repr(result))


@app.command(name="console")
def console_cmd() -> None:
    """
    Interactive Python console with arc already booted — like Frappe's
    `bench console`. Every capability's open() is called before the prompt
    appears (and close() after you exit, even on an error), and `await`
    works directly at the prompt, no `asyncio.run(...)` wrapper needed —
    same mechanism as `python -m asyncio`, just with `arc` already
    imported, booted, and every capability already open.

        $ arc console
        >>> await arc.relay.list("employee", fields=["full_name"], limit=5)

    Ctrl-D (or `exit()`) to leave.
    """
    import arc

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", arc.ArcAdvisory)
        try:
            kernel = arc.boot()
        except arc.BootError as exc:
            err_console.print(str(exc))
            raise typer.Exit(code=1)

    try:
        import asyncio.__main__ as _asyncio_repl

        AsyncIOInteractiveConsole = _asyncio_repl.AsyncIOInteractiveConsole
    except (ImportError, AttributeError):
        err_console.print(
            "this Python build doesn't expose asyncio's interactive-console "
            "internals (asyncio.__main__.AsyncIOInteractiveConsole) — run "
            "`python -m asyncio` yourself instead, then `import arc; arc.boot()`."
        )
        raise typer.Exit(code=1)

    try:
        import readline  # noqa: F401 - imported only for its line-editing side effect
    except ImportError:
        pass

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    opened = loop.run_until_complete(_open_every_capability(kernel))

    cap_names = sorted(kernel.capabilities())
    banner = (
        f"arc console — {len(cap_names)} capabilit{'y' if len(cap_names) == 1 else 'ies'} "
        f"booted and open: {', '.join(cap_names) or 'none'}\n"
        f'Use "await" directly — e.g. `await arc.relay.list("employee", fields=["id"])`.\n'
        f"Ctrl-D to exit."
    )
    repl_locals = {"arc": arc, "asyncio": asyncio, "kernel": kernel, "__name__": "__console__"}
    py_console = AsyncIOInteractiveConsole(repl_locals, loop)

    # AsyncIOInteractiveConsole.runcode() (asyncio.__main__, reused as-is
    # above rather than reimplemented) reads/writes `repl_future` and
    # `repl_future_interrupted` as GLOBALS of the MODULE IT WAS DEFINED IN
    # (asyncio.__main__), not of this function — so this loop must read
    # them back off that same module, initialized here exactly like
    # asyncio.__main__'s own `if __name__ == "__main__":` block does when
    # run as `python -m asyncio`, or a Ctrl-C during a pending await could
    # never be recognized as "cancel the in-flight coroutine" below. Confirmed
    # directly against the installed Python's own asyncio/__main__.py: on
    # 3.12, runcode()'s own inner callback() schedules itself via a BARE
    # `loop.call_soon_threadsafe(...)` — not `self.loop` — so that same
    # module-level `loop` name must exist too, or every single line typed
    # at the prompt raises NameError before it ever runs.
    _asyncio_repl.loop = loop
    _asyncio_repl.repl_future = None
    _asyncio_repl.repl_future_interrupted = False

    class _REPLThread(threading.Thread):
        def run(self) -> None:
            try:
                py_console.interact(banner=banner, exitmsg="exiting arc console...")
            finally:
                warnings.filterwarnings(
                    "ignore",
                    message=r"^coroutine .* was never awaited$",
                    category=RuntimeWarning,
                )
                loop.call_soon_threadsafe(loop.stop)

    repl_thread = _REPLThread(daemon=True)
    repl_thread.start()

    while True:
        try:
            loop.run_forever()
        except KeyboardInterrupt:
            future = _asyncio_repl.repl_future
            if future is not None and not future.done():
                future.cancel()
                _asyncio_repl.repl_future_interrupted = True
            continue
        else:
            break

    loop.run_until_complete(_close_all(opened))
    loop.close()


# --------------------------------------------------------------------------- #
# arc settings get / set / delete
# --------------------------------------------------------------------------- #
@settings_app.command("get")
def settings_get(
    key: str,
    reveal: bool = typer.Option(
        False,
        "--reveal",
        help="Show the real value even if the key is a secret. Each reveal of a secret is recorded "
        "(who, which key, when) and read back with `arc settings access-log`.",
    ),
) -> None:
    """Get a setting's value. Secret values print as ******** unless --reveal is passed.

    This command is the only way to see a secret's value: the admin console neither lists nor reveals secrets.
    Revealing one writes a row to the access log first, and shows nothing if that row cannot be written."""
    root = find_project_root()
    mgr = SettingsManager(root / ".arc")
    try:
        value = mgr.get(key, reveal=reveal)
    except SettingsError as exc:
        err_console.print(str(exc))
        raise typer.Exit(code=1)

    if value is None:
        err_console.print(f"'{key}' is not set.")
        raise typer.Exit(code=1)
    if reveal and mgr.is_secret(key):
        # A person is about to be shown a secret. Recorded before it is printed, and a failure to record stops the
        # reveal rather than letting a secret out unlogged. (A masked read, and the system reading its own
        # secrets, record nothing.)
        try:
            mgr.record_secret_access(key, cli_actor())
        except (SettingsError, sqlite3.Error) as exc:
            err_console.print(f"Could not record the reveal of '{key}' in the access log, so it was not shown: {exc}")
            raise typer.Exit(code=1) from exc
    console.print(value)


def _settings_manager_that_knows_declared_keys(root: Path) -> tuple[SettingsManager, str | None]:
    """The project's settings manager after booting it, so it knows what every plugin declared (types, defaults,
    descriptions) - which `SettingsManager(...)` alone cannot, since declare() only runs inside each plugin's
    register(). A project that cannot boot yet (e.g. no DSN set) falls back to the plain manager, and the second
    value is why the boot failed (None when it booted): settings management has to work before the project is
    otherwise runnable, and the caller says what it could not check rather than hiding it - a bad *typed*
    setting value is exactly the kind of boot failure these commands exist to reveal (§1 P0)."""
    import arc as _arc

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", _arc.ArcAdvisory)
        try:
            return _arc.boot(project_root=root).settings, None
        except _arc.BootError as exc:
            return SettingsManager(root / ".arc"), str(exc)


@settings_app.command("list")
def settings_list(
    secrets: bool = typer.Option(
        False,
        "--secrets",
        help="List the secrets instead of the settings: ONLY secrets, with every value masked. Without this "
        "flag secrets are not listed at all. To see one value use `arc settings get <key> --reveal`.",
    ),
) -> None:
    """List the known settings: value, kind, type, default and description. Secrets are NOT listed, and
    --secrets lists only them (values and defaults masked as ********; reveal one with `arc settings get <key>
    --reveal`). Secrets are managed from the command line only; the admin console does not show them.

    When the project boots cleanly each entry carries the type/default/doc its plugin declared for it via
    arc.settings.declare(type=...) (§1 P0). declare(type=...) only runs inside each plugin's register(), so a
    project that can't boot yet (e.g. no DSN set) falls back to a boot-less listing with no type metadata rather
    than failing outright — settings management is meant to work before the project is otherwise runnable."""
    root = find_project_root()
    if root is None:
        err_console.print("Not inside an ARC project — no .arc/arc.toml found.")
        raise typer.Exit(code=1)

    mgr, boot_error = _settings_manager_that_knows_declared_keys(root)
    booted = boot_error is None

    wanted_kind = "secret" if secrets else "setting"
    noun = "secrets" if secrets else "settings"
    data = {key: info for key, info in mgr.list_all().items() if info["kind"] == wanted_kind}
    # read from the store and the process registry: needs no boot, and secrets are never labelled waiting here
    waiting = {} if secrets else SettingsManager(root / ".arc").waiting_for_restart(root)
    if not data:
        console.print(f"[dim]no {noun} declared or set yet.[/dim]")
    else:
        table = Table()
        for col in ("key", "value", "kind", "type", "default", "applies", "doc"):
            table.add_column(col)
        for key, info in sorted(data.items()):
            if secrets:
                # a secret's value never leaves the store here, and neither does a default (a placeholder
                # credential declared in code is as good as a value)
                value = REDACTED
                default = "-" if info["default"] is None else REDACTED
            else:
                value = info["value"] or "[dim](unset)[/dim]"
                default = "-" if info["default"] is None else str(info["default"])
            applies = info.get("applies") or "-"
            if key in waiting:
                applies = f"[yellow]{applies}: waiting[/yellow]"
            table.add_row(key, value, info["kind"], info["type"] or "-", default, applies, info["doc"] or "")
        console.print(table)
    shown_waiting = [key for key in waiting if key in data]
    if shown_waiting:
        console.print(
            f"\n[yellow]Saved, not in use until a restart (`arc restart`):[/yellow] {', '.join(shown_waiting)} "
            f"— see `arc settings pending`."
        )
    if not booted:
        err_console.print(f"\nboot failed: {boot_error}")
        console.print(
            "[yellow]note:[/yellow] the listing above has no type/default/doc "
            "metadata (that only exists once every plugin's register() has "
            "run) — fix the error above, or run `arc doctor` for more detail."
        )


#: The types `arc settings set --type` offers: the ones a key added by hand can have (store.STORED_TYPES).
SettingType = enum.Enum("SettingType", {name: name for name in store.STORED_TYPES}, type=str)


@settings_app.command("set")
def settings_set(
    key: str,
    value: str,
    secret: bool = typer.Option(
        False, "--secret", help="Store this value encrypted and mark the key as secret."
    ),
    value_type: Annotated[
        SettingType | None,
        typer.Option(
            "--type",
            help="The type of a NEW key: only values of that type are accepted, now and later. Fixed once the key exists.",
        ),
    ] = None,
    description: str = typer.Option(
        None,
        "--description",
        help="What a NEW key is for, in plain words (shown on the admin Settings page, where it can be edited).",
    ),
) -> None:
    """Set a setting. Both plain and --secret values live in .arc/arc.store.db —
    --secret ones encrypted, keyed by .arc/arc.mkey.

    --type and --description are what a key is created with, so they are
    accepted only for a key that does not exist yet. To change an existing
    key's description use the admin Settings page; its type cannot change."""
    root = find_project_root()
    type_name = value_type.value if value_type is not None else None
    creating = type_name is not None or description is not None
    # The plain manager reads the store only. That is enough to refuse a value of the wrong type (boot copies each
    # declared type into the store) and to say when a change is used. It cannot run a key's own format check (a list
    # of networks, a JSON object): that is code a plugin registers when it boots. So the project is booted for a key
    # that has one, for a key being created (the plain manager cannot tell a declared key nobody has set from a new
    # one), and for a key it has never seen (it may be declared, or new). Not for the rest.
    mgr = SettingsManager(root / ".arc")
    boot_error = None
    if creating or mgr.has_stored_check(key) or not mgr.knows(key):
        mgr, boot_error = _settings_manager_that_knows_declared_keys(root)
    if boot_error is not None and creating:
        err_console.print(
            f"[yellow]note:[/yellow] the project did not boot, so '{key}' could not be checked against what plugins "
            f"declare for it (its type, its format) ({boot_error})"
        )
    # A new key is created with its type, which is fixed from then on. Only when the project booted: one that cannot
    # boot yet (no database address, which is the first thing set) cannot say whether the key is declared.
    if boot_error is None and type_name is None and not mgr.knows(key):
        err_console.print(
            f"'{key}' is a new setting: say what kind of value it holds with --type (str, int, float or bool). "
            f"Its type is fixed once it exists and every later value is checked against it."
        )
        raise typer.Exit(code=1)
    try:
        mgr.set(
            key,
            value,
            secret=secret,
            updated_by=cli_actor(),
            type=type_name,
            description=description,
            operator=True,  # this command is run by whoever has the server
        )
    except SettingsError as exc:
        err_console.print(str(exc))
        raise typer.Exit(code=1)

    shown = REDACTED if secret else value
    saved = [part for part, given in (("secret", secret), (type_name, type_name), ("with a description", description)) if given]
    console.print(f"[green]Set {key} = {shown}[/green]" + (f" ({', '.join(saved)})" if saved else ""))
    _say_when_used(mgr, root, key)


def _process_counts(processes: list[dict]) -> str:
    """'2 gateway, 3 lineup' for a list of registry entries."""
    counts: dict[str, int] = {}
    for p in processes:
        role = str(p.get("role") or "process")
        counts[role] = counts.get(role, 0) + 1
    return ", ".join(f"{n} {role}" for role, n in sorted(counts.items()))


def _say_when_used(mgr: SettingsManager, root: Path, key: str) -> None:
    """After `arc settings set/delete`: when the change is used, by the key's label (arc.settings APPLIES), which
    the last boot copied into the store, so this needs no boot. Nothing for a key no plugin declares."""
    applies = mgr.applies(key)
    if applies == "restart":
        waiting = mgr.waiting_for_restart(root).get(key, [])
        if waiting:
            n = len(waiting)
            who = f"{n} running process{'' if n == 1 else 'es'} ({_process_counts(waiting)})"
            console.print(
                f"Applies after a restart (`arc restart`): until then {who} "
                f"{'keeps the value it' if n == 1 else 'keep the value they'} started with."
            )
        else:
            console.print("Applies after a restart (`arc restart`): ARC reads it once, when it starts.")
    elif applies == "deploy":
        console.print("Used at the next `arc deploy` (or when `arc run` starts again): nothing running reads it.")
    elif applies == "live":
        console.print("[dim]In use within a second in every running ARC process.[/dim]")


@settings_app.command("delete")
def settings_delete(key: str) -> None:
    """Delete a setting, whether plain or secret."""
    root = find_project_root()
    mgr = SettingsManager(root / ".arc")
    existed = mgr.delete(key, operator=True)
    if existed:
        console.print(f"[green]Deleted '{key}'.[/green]")
        _say_when_used(mgr, root, key)
    else:
        err_console.print(f"'{key}' was not set.")
        raise typer.Exit(code=1)


@settings_app.command("pending")
def settings_pending() -> None:
    """The settings saved since a running ARC process started that apply only after a restart, and which processes
    still use the value they started with. Empty when every running process uses what is saved. `arc restart`
    puts them in use."""
    root = find_project_root()
    if root is None:
        err_console.print("Not inside an ARC project — no .arc/arc.toml found.")
        raise typer.Exit(code=1)
    mgr = SettingsManager(root / ".arc")
    waiting = mgr.waiting_for_restart(root)
    if not waiting:
        console.print("[green]Nothing waiting: every running ARC process uses the saved settings.[/green]")
        return
    table = Table()
    for col in ("key", "still using the value they started with"):
        table.add_column(col)
    for key, processes in waiting.items():
        table.add_row(key, ", ".join(f"{p['role']} {p['pid']}" for p in processes))
    console.print(table)
    console.print("Run `arc restart` to put them in use.")


@settings_app.command("access-log")
def settings_access_log(
    key: str = typer.Option(None, "--key", help="Only show reveals of this one secret."),
    limit: int = typer.Option(100, "--limit", help="Max rows to show, most recent first."),
) -> None:
    """Who revealed which secret and when — one row per `--reveal`/reveal=True
    read only. A masked read is never logged (arc/arc/store.py)."""
    root = find_project_root()
    mgr = SettingsManager(root / ".arc")
    rows = mgr.access_log(key=key, limit=limit)
    if not rows:
        console.print("[dim]No secret reveals logged yet.[/dim]")
        return
    for row in rows:
        console.print(f"{row['accessed_at']}  {row['key']}  by {row['accessed_by'] or 'unknown'}")


# --------------------------------------------------------------------------- #
# arc plugin enable / disable / list
# --------------------------------------------------------------------------- #
def _plugins_not_in_lock(lock_doc, names: list[str]) -> list[str]:
    known = lock_doc.get("plugins", {})
    return [name for name in names if name not in known]


def _refuse_unknown_plugins(lock_doc, names: list[str]) -> None:
    """Exit 1 naming every plugin that is not in plugins.lock. Checked before anything is changed, so a typo in
    the third name does not leave the first two switched."""
    unknown = _plugins_not_in_lock(lock_doc, names)
    if not unknown:
        return
    known = list(lock_doc.get("plugins", {}).keys())
    shown = ", ".join(f"'{name}'" for name in unknown)
    err_console.print(
        f"{'Plugin' if len(unknown) == 1 else 'Plugins'} {shown} "
        f"{'is' if len(unknown) == 1 else 'are'} not in plugins.lock. "
        f"Run `arc build` first. Known plugins: {known or 'none'}. Nothing was changed."
    )
    raise typer.Exit(code=1)


@plugin_app.command("enable")
def plugin_enable(
    names: list[str] = typer.Argument(
        ..., metavar="PLUGIN", help="One or more plugin names, e.g. `arc plugin enable hrms finance`."
    ),
) -> None:
    """Enable one or more plugins. arc.boot() will call each one's register() and attach its namespace.

    Every name is checked first: if any is not in plugins.lock nothing is changed. A plugin that was disabled with
    --wipe has no tables any more; run `arc pgdb plan` and `arc pgdb migrate` to create them again."""
    names = list(dict.fromkeys(names))
    root = find_project_root()
    lock_path = root / ".arc" / "plugins.lock"
    lock_doc = _load_lock(lock_path)
    _refuse_unknown_plugins(lock_doc, names)

    already = [name for name in names if lock_doc["plugins"][name].get("enabled", True)]
    for name in names:
        registry.set_enabled(lock_doc, name, True)
    registry.save_lock(lock_path, lock_doc)
    for name in names:
        if name in already:
            console.print(f"[dim]Plugin '{name}' was already enabled.[/dim]")
        else:
            console.print(f"[green]Enabled plugin '{name}'.[/green]")
    _regenerate_stubs_best_effort(root)


@plugin_app.command("disable")
def plugin_disable(
    names: list[str] = typer.Argument(
        ..., metavar="PLUGIN", help="One or more plugin names, e.g. `arc plugin disable hrms finance`."
    ),
    wipe: bool = typer.Option(
        False,
        "--wipe",
        help="Also DROP every table each of these plugins owns from the database. Irreversible.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="With --wipe: proceed even if another plugin has patched fields onto, or a live "
        "REFERENCE into, one of these tables (destroys that too — see the command's own help).",
    ),
    yes: bool = typer.Option(
        False, "--yes", help="Skip the drop confirmation prompt (--wipe only)."
    ),
) -> None:
    """Disable one or more plugins. Each is fully unregistered — arc.boot() skips it entirely,
    and its capability namespace (arc.<name>) will not exist at runtime.

    --wipe additionally DROPs every table EACH named plugin owns — a real DROP
    TABLE, not the recoverable soft-delete `arc pgdb clear` uses (a
    dropped table has no _trash entry, only a dropped ROW does). The plugins
    are wiped together: one list of every table that will go, one
    confirmation, and tables that reference each other across the named
    plugins are dropped in the right order. A plugin that is already
    disabled cannot be wiped (its tables are no longer known to ARC): enable
    it first. Two real risks, handled two different ways: if a plugin
    that is NOT being disabled has PATCHED extra fields onto one of these
    tables, that's checked directly (Postgres has no concept of "which
    plugin owns this column") and refused unless --force. If another
    plugin's table has a live REFERENCE pointing at one of these, Postgres's
    own FK constraint refuses the plain DROP TABLE on its own — --force
    retries with CASCADE in that case. Either way, --force means real,
    additional data loss beyond these plugins' own tables — read the
    preview before confirming. Nothing is disabled unless the wipe finished."""
    names = list(dict.fromkeys(names))
    root = find_project_root()
    lock_path = root / ".arc" / "plugins.lock"
    lock_doc = _load_lock(lock_path)
    _refuse_unknown_plugins(lock_doc, names)

    if wipe:
        disabled = [name for name in names if not lock_doc["plugins"][name].get("enabled", True)]
        if disabled:
            shown = ", ".join(f"'{name}'" for name in disabled)
            err_console.print(
                f"Cannot --wipe {shown}: already disabled, so ARC no longer knows which tables "
                f"{'it owns' if len(disabled) == 1 else 'they own'}. Run `arc plugin enable "
                f"{' '.join(disabled)}` first, then disable with --wipe. Nothing was changed."
            )
            raise typer.Exit(code=1)

        import arc

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", arc.ArcAdvisory)
            try:
                arc.boot()
            except arc.BootError as exc:
                err_console.print(str(exc))
                raise typer.Exit(code=1)

        async def _run() -> bool:
            await arc.pgdb.open()
            try:
                plan = await arc.pgdb.wipe_plugins_tables(names, force=force, dry_run=True)
                all_tables = plan["tables"] + plan["audit_tables"]
                shown = ", ".join(f"'{name}'" for name in names)
                if not all_tables:
                    console.print(f"[dim]{shown} own no tables — nothing to wipe.[/dim]")
                    return True
                owner_of = {schema.table: schema.plugin for schema in arc.pgdb.schemas()}
                console.print(
                    f"[bold red]About to PERMANENTLY DROP {len(all_tables)} table(s) "
                    f"of {shown}:[/bold red]"
                )
                for table in all_tables:
                    owner = owner_of.get(table) or table.removeprefix("_audit_")
                    console.print(
                        f"  {table} ({plan['row_counts'].get(table, 0)} row(s)) — {owner}"
                    )
                console.print(
                    "[bold red]These tables are dropped for good: nothing is copied to _trash, "
                    "so the data CANNOT be recovered afterwards.[/bold red] Take a backup first "
                    "(`arc backup`) if you may need any of it."
                )
                if not yes and not typer.confirm(
                    "This cannot be undone. Have you taken a backup, and do you want to proceed?",
                    default=False,
                ):
                    console.print("[dim]Aborted — nothing dropped, no plugin disabled.[/dim]")
                    return False
                await arc.pgdb.wipe_plugins_tables(names, force=force, dry_run=False)
                console.print(f"[green]Dropped {len(all_tables)} table(s).[/green]")
                return True
            finally:
                await arc.pgdb.close()

        try:
            proceed = asyncio.run(_run())
        except Exception as exc:
            err_console.print(str(exc))
            raise typer.Exit(code=1)
        if not proceed:
            raise typer.Exit(code=1)

    already = [name for name in names if not lock_doc["plugins"][name].get("enabled", True)]
    for name in names:
        registry.set_enabled(lock_doc, name, False)
    registry.save_lock(lock_path, lock_doc)
    for name in names:
        if name in already:
            console.print(f"[dim]Plugin '{name}' was already disabled.[/dim]")
        else:
            console.print(
                f"[yellow]Disabled plugin '{name}'. It will not be loaded by arc.boot().[/yellow]"
            )
    _regenerate_stubs_best_effort(root)


@plugin_app.command("list")
def plugin_list() -> None:
    """Show every plugin known to plugins.lock and its enabled/disabled state."""
    root = find_project_root()
    lock_path = root / ".arc" / "plugins.lock"
    lock_doc = _load_lock(lock_path)
    entries = registry.list_plugins(lock_doc)

    if not entries:
        console.print("[dim]No plugins in plugins.lock yet. Run `arc build` first.[/dim]")
        return

    table = Table()
    table.add_column("Name")
    table.add_column("Version")
    table.add_column("Capability")
    table.add_column("Enabled")
    table.add_column("Requires")
    for name, entry in entries:
        enabled = entry.get("enabled", True)
        table.add_row(
            name,
            str(entry.get("version", "")),
            str(entry.get("capability", "")),
            "[green]yes[/green]" if enabled else "[red]no[/red]",
            ", ".join(entry.get("requires", [])) or "-",
        )
    console.print(table)


if __name__ == "__main__":
    app()
