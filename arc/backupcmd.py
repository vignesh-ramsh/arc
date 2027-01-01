"""
arc.backupcmd
-----------------
`arc backup` and `arc restore` - the command line over arc.backup (read that module's docstring for what a
backup holds and how it is protected).

    arc backup [--db] [--files] [--settings] [--logs] [--out DIR] [--no-encrypt] [--keep N]
        -> backups/<timestamp>/{db,files,settings,logs}-<timestamp>.tar.zst.enc, key.enc, manifest.json
    arc backup nightly | schedule
        -> the same every night, from cron: see arc.nightly

    arc restore [DB_FILE] [--files FILE] [--settings FILE] [--logs FILE] [--secrets] [--exclude KEY] [--force] ...
        DB_FILE alone restores the database into the one this project is configured for (pgdb_dsn).
        --files / --settings / --logs add (or, with no DB_FILE, are) the other parts. Secrets are never restored
        unless --secrets says so.

The master key decides how a restore goes, in this order:
  1. The key this project already has is tried first (each archive records a fingerprint of its key, so this
     costs nothing). If it is the backup's key too, there are no prompts and nothing is re-encrypted.
  2. Otherwise the backup's master key is asked for (hidden prompt, or --key-file with the key or the backup's
     key.enc). A wrong key is refused with nothing changed.
  3. When a DATABASE is restored with the backup's key, the project adopts that key: the database's own
     encrypted values only open with it. Every secret already stored here is re-encrypted under it (the same
     routine as `arc master-key rotate`), and the key this project had is handed back at the end, once.
     A settings-only or files-only restore never changes this project's key: the key is used to open the
     backup, and any secrets restored from it are re-encrypted under the key this project keeps.
"""

from __future__ import annotations

import getpass
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import tomlkit
import typer
from rich.console import Console
from rich.markup import escape

from . import backup, registry, store
from .masterkeycmd import (
    announce_old_key,
    finish_interrupted_rotation,
    interactive,
    old_key_problem,
    perform_rotation,
)
from .runtime import find_project_root
from .secrets import SecretsError, fernet_for_key, parse_master_key, read_master_key
from .settings import SettingsError, SettingsManager

console = Console()
err_console = Console(stderr=True, style="bold red")

PASSPHRASE_ENV = "ARC_BACKUP_PASSPHRASE"
FILER_ROOT_KEY = "filer_local_root"
FILER_STORAGE_KEY = "filer_default_storage"
DSN_KEY = "pgdb_dsn"
MAX_KEY_ATTEMPTS = 3


def _fail(message: str) -> typer.Exit:
    err_console.print(escape(message))
    return typer.Exit(code=1)


def _passphrase(file: Path | None, *, confirm: bool = False, prompt: str = "Passphrase for key.enc") -> str:
    """From --passphrase-file, else $ARC_BACKUP_PASSPHRASE, else asked for (hidden)."""
    if file is not None:
        try:
            return file.read_text().rstrip("\r\n")
        except OSError as exc:
            raise _fail(f"cannot read the passphrase file: {exc}") from exc
    if os.environ.get(PASSPHRASE_ENV):
        return os.environ[PASSPHRASE_ENV]
    first = getpass.getpass(f"{prompt}: ")
    if confirm and getpass.getpass("Repeat it: ") != first:
        raise _fail("the two passphrases differ")
    return first


def _project() -> tuple[Path, SettingsManager]:
    root = find_project_root()
    if root is None:
        raise _fail("Not an ARC project (no .arc/arc.toml found here or in any parent).")
    return root, SettingsManager(root / ".arc")


def _pgdump() -> Any | None:
    try:
        from pgdb import dump
    except ImportError:
        return None
    return dump


def _project_name(root: Path) -> str:
    try:
        return str(tomlkit.parse((root / ".arc" / "arc.toml").read_text())["project"]["name"])
    except Exception:  # noqa: BLE001 - a name is for the filename only
        return root.name


def _plugin_versions(root: Path) -> dict[str, str]:
    try:
        doc = registry.load_lock(root / ".arc" / "plugins.lock")
        return {str(name): str(entry.get("version", "")) for name, entry in doc.get("plugins", {}).items()}
    except Exception:  # noqa: BLE001 - informational only
        return {}


def _human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


# --------------------------------------------------------------------------- #
# arc backup
# --------------------------------------------------------------------------- #
backup_app = typer.Typer(invoke_without_command=True)


@backup_app.callback()
def backup_command(
    ctx: typer.Context,
    db: bool = typer.Option(False, "--db", help="Back up the database."),
    files: bool = typer.Option(False, "--files", help="Back up the filer's local files."),
    settings: bool = typer.Option(False, "--settings", help="Back up the settings store, config/ and arc.toml."),
    logs: bool = typer.Option(False, "--logs", help="Back up everything in logs/."),
    out: Path = typer.Option(None, "--out", help="The folder to create the timestamped backup folder in. Default: backups/"),
    no_encrypt: bool = typer.Option(False, "--no-encrypt", help="Write plain .tar.zst files. They are readable by anyone who gets them."),
    passphrase_file: Path = typer.Option(
        None, "--passphrase-file", help=f"The passphrase that protects key.enc: read from this file (else ${PASSPHRASE_ENV}, else asked)."
    ),
    keep: int = typer.Option(None, "--keep", min=1, help="Afterwards delete all but the newest N backup folders in that directory."),
) -> None:
    """Write a timestamped backup folder: the database, the files, the settings and the logs as separate encrypted,
    compressed archives, plus key.enc (the master key, wrapped with a passphrase). With none of --db, --files,
    --settings and --logs, all four are backed up. Never overwrites a backup."""
    if ctx.invoked_subcommand is not None:
        return
    root, mgr = _project()
    explicit = [name for name, chosen in (("db", db), ("files", files), ("settings", settings), ("logs", logs)) if chosen]
    passphrase = _passphrase(passphrase_file, confirm=True)  # backup.create() refuses a short one, before dumping anything
    base = out if out is not None else root / "backups"
    folder, _ = make_backup(root, mgr, base, passphrase=passphrase, explicit=explicit, encrypt=not no_encrypt)
    if keep is not None:
        prune(base, keep, written=folder)


def make_backup(
    root: Path,
    mgr: SettingsManager,
    base: Path,
    *,
    passphrase: str,
    explicit: Sequence[str] = (),
    encrypt: bool = True,
    count_rows: bool = False,
) -> tuple[Path, dict[str, int] | None]:
    """Make a backup in `base` and say so. Returns its folder and, with `count_rows`, how many rows each table had at
    the moment the database was read (None without a database)."""
    scopes = list(explicit or backup.SCOPES)
    rows: dict[str, int] | None = None
    dump_database = database_name = None
    if "db" in scopes:
        pgdump = _pgdump()
        dsn = mgr.get(DSN_KEY, reveal=True) if pgdump is not None else None
        if not dsn:
            if "db" in explicit:
                raise _fail("--db needs a database: pgdb_dsn is not set (or the pgdb plugin is not installed)")
            scopes.remove("db")
            console.print("[yellow]no database configured (pgdb_dsn is not set): the backup has no database archive[/yellow]")
        else:
            try:
                pgdump.require_tools("pg_dump")
            except pgdump.DumpError as exc:
                raise _fail(str(exc)) from exc
            database_name = pgdump.connection_args(dsn)[1]

            def dump_database(path: Path) -> None:
                nonlocal rows
                if count_rows:
                    rows = pgdump.dump_and_count(dsn, path)
                else:
                    pgdump.dump(dsn, path)

    file_roots: list[backup.FileRoot] = []
    if "files" in scopes:
        override = mgr.get(FILER_ROOT_KEY)
        files_dir = Path(override) if override else root / "files"
        if files_dir.is_dir():
            try:
                relative = files_dir.resolve().relative_to(root.resolve()).as_posix()
            except ValueError:
                relative = None
            file_roots.append(backup.FileRoot("filer", files_dir, relative))
        if mgr.get(FILER_STORAGE_KEY) not in (None, "", "local"):
            console.print(
                "[yellow]new files go to a remote storage (filer_default_storage): files kept in S3 or Crate are not "
                "in this backup - back those up on their own side (the bucket's versioning / replication, Crate's volume)[/yellow]"
            )
    if not scopes:
        raise _fail("nothing to back up")

    try:
        import arc as arc_pkg

        folder, manifest = backup.create(
            root,
            base,
            scopes=scopes,
            passphrase=passphrase,
            encrypt=encrypt,
            project_name=_project_name(root),
            arc_version=getattr(arc_pkg, "__version__", "?"),
            plugins=_plugin_versions(root),
            dump_database=dump_database,
            database_name=database_name,
            file_roots=file_roots,
        )
    except (backup.BackupError, SettingsError) as exc:
        raise _fail(str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - pg_dump failures etc.: report, do not traceback
        pgdump = _pgdump()
        if pgdump is not None and isinstance(exc, pgdump.DumpError):
            raise _fail(str(exc)) from exc
        raise

    console.print(f"[bold green]Backup written:[/bold green] {escape(str(folder))}")
    for name, record in manifest["archives"].items():
        console.print(f"  {escape(name)}  ({record['kind']}, {_human(record['size'])})")
    for entry in manifest["files"]:
        console.print(f"  files {escape('[' + entry['label'] + ']')}: {entry['files']} ({_human(entry['bytes'])})")
    if manifest["logs"]["files"]:
        console.print(f"  logs: {manifest['logs']['files']} ({_human(manifest['logs']['bytes'])})")
    for warning in manifest["warnings"]:
        console.print(f"[yellow]warning:[/yellow] {escape(warning)}")
    if not encrypt:
        console.print(
            "[yellow]--no-encrypt: these archives are NOT encrypted, and a restore cannot tell if they were "
            "tampered with. They hold every row of the database, password hashes included: keep them private.[/yellow]"
        )
    if backup.ensure_gitignored(root, base):
        console.print(f"[dim]added {base.relative_to(root).as_posix()}/* to .gitignore: a backup holds business data[/dim]")
    console.print(
        "[dim]Keep key.enc and its passphrase somewhere other than the archives: with both, anyone can read "
        "everything; without the passphrase (or the master key itself) the backup cannot be opened. "
        "There is no way to recover a forgotten passphrase.[/dim]"
    )
    return folder, rows


def prune(base: Path, keep: int, *, written: Path) -> None:
    removed, other_key = backup.prune(base, keep, written=written)
    for gone in removed:
        console.print(f"[dim]removed old backup {gone.name}[/dim]")
    if other_key:
        console.print(
            f"[yellow]--keep left {len(other_key)} older backup(s) made with another master key: "
            f"{', '.join(path.name for path in other_key)}. Delete them yourself once you no longer need them.[/yellow]"
        )


# --------------------------------------------------------------------------- #
# arc restore
# --------------------------------------------------------------------------- #
def _read_key_source(key_file: Path, passphrase_file: Path | None) -> str:
    """The master key from --key-file: 64 hex characters, or a key.enc (then its passphrase is asked for)."""
    try:
        text = sys.stdin.read() if str(key_file) == "-" else key_file.read_text()
    except OSError as exc:
        raise _fail(f"cannot read {key_file}: {exc}") from exc
    try:
        return parse_master_key(text)
    except SecretsError:
        pass
    try:
        return backup.open_key(text.encode("utf-8"), _passphrase(passphrase_file, prompt="Passphrase for that key file"))
    except backup.BackupError as exc:
        raise _fail(f"{key_file} is neither a master key nor a readable key.enc: {exc}") from exc


def _obtain_key(
    key_file: Path | None, passphrase_file: Path | None, wanted_checks: dict[str, str]
) -> str:
    """The backup's master key, from --key-file or the hidden prompt, checked against the fingerprint of every
    archive that needs it. `wanted_checks` maps archive name -> fingerprint."""

    def acceptable(candidate: str) -> str | None:
        wrong = [name for name, check in wanted_checks.items() if backup.key_check(candidate) != check]
        return None if not wrong else f"that is not the master key {', '.join(wrong)} was made with"

    if key_file is not None:
        candidate = _read_key_source(key_file, passphrase_file)
        problem = acceptable(candidate)
        if problem:
            raise _fail(problem)
        return candidate
    if not interactive():
        raise _fail(
            "these backups were made with a different master key than this project has. Pass --key-file PATH "
            "(the master key as 64 hex characters, or the backup's key.enc)."
        )
    console.print("These backups were made with a different master key than this project has.")
    for _ in range(MAX_KEY_ATTEMPTS):
        typed = getpass.getpass("Master key of the backup (64 hex characters): ")
        try:
            candidate = parse_master_key(typed)
        except SecretsError as exc:
            err_console.print(escape(str(exc)))
            continue
        problem = acceptable(candidate)
        if problem is None:
            return candidate
        err_console.print(escape(problem))
    raise _fail("no matching master key was entered; nothing was changed")


def restore_command(
    database_file: Path = typer.Argument(None, help="The db-*.tar.zst[.enc] file: restore the database from it."),
    files: Path = typer.Option(None, "--files", help="Also (or only) restore the files from this files-*.tar.zst[.enc]."),
    settings: Path = typer.Option(None, "--settings", help="Also (or only) restore the settings from this settings-*.tar.zst[.enc]."),
    logs: Path = typer.Option(
        None, "--logs", help="Also (or only) unpack the logs from this logs-*.tar.zst[.enc] into restored-logs/, beside the live ones."
    ),
    secrets: bool = typer.Option(
        False,
        "--secrets",
        help="Also restore secrets and operator-only settings (restart_command, ...). Without it they are skipped.",
    ),
    exclude: list[str] = typer.Option(
        [], "--exclude", help="A setting NOT to restore even with --secrets, e.g. --exclude pgdb_dsn --exclude redix_url. Repeatable."
    ),
    key_file: Path = typer.Option(
        None, "--key-file", help="The backup's master key (64 hex characters) or its key.enc; '-' reads standard input. Needed only if this project's own key does not open the backup."
    ),
    passphrase_file: Path = typer.Option(None, "--passphrase-file", help=f"The passphrase of a key.enc given to --key-file (else ${PASSPHRASE_ENV}, else asked)."),
    old_key_file: Path = typer.Option(
        None, "--old-key-file", help="If this project's key is replaced, write the old key to this new file instead of printing it. Required when output is not a terminal."
    ),
    force: bool = typer.Option(False, "--force", help="Restore into a database that already has tables (replacing them), and over files that already exist."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask for confirmation."),
    check: bool = typer.Option(False, "--check", help="Authenticate and check everything, say what would be restored, and change nothing."),
) -> None:
    """Restore a backup into THIS project (run `arc init` first on a new machine, optionally with the same master key).

    `arc restore DB` restores the database only, into the one pgdb_dsn names. Add `--files FILE`, `--settings FILE`
    and/or `--logs FILE` for those parts; with no DB file, they are restored alone. Secrets are skipped unless
    --secrets. The code (arc/, plugins/) is not in a backup: reinstall it from your repositories first.
    """
    root, mgr = _project()
    work = Path(tempfile.mkdtemp(dir=root / ".arc", prefix="restore-"))  # private (0700); removed whatever happens
    try:
        _restore(
            root, mgr, work, database_file=database_file, files=files, settings=settings, logs=logs, secrets=secrets,
            exclude=exclude, key_file=key_file, passphrase_file=passphrase_file, old_key_file=old_key_file,
            force=force, yes=yes, check=check,
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _restore(
    root: Path,
    mgr: SettingsManager,
    work: Path,
    *,
    database_file: Path | None,
    files: Path | None,
    settings: Path | None,
    logs: Path | None,
    secrets: bool,
    exclude: list[str],
    key_file: Path | None,
    passphrase_file: Path | None,
    old_key_file: Path | None,
    force: bool,
    yes: bool,
    check: bool,
) -> None:
    arc_dir = root / ".arc"
    archives: dict[str, Path] = {
        kind: path for kind, path in (("db", database_file), ("files", files), ("settings", settings), ("logs", logs)) if path is not None
    }
    if not archives:
        raise _fail("say what to restore: a database file, --files FILE, --settings FILE, or --logs FILE")
    for path in archives.values():
        if not path.is_file():
            raise _fail(f"{path} does not exist")
    excluded = [part for item in exclude for part in item.split(",") if part.strip()]

    # --- this project: the key it has, and (for a database) where the data would go -------------------------
    try:
        note = finish_interrupted_rotation(arc_dir)
        if note:
            console.print(f"[yellow]{escape(note)}[/yellow]")
        site_key = read_master_key(arc_dir / "arc.mkey").hex()
        conn = store.open_db(arc_dir / "arc.store.db")
        if not store.secrets_open_with(conn, fernet_for_key(site_key)):
            raise SecretsError("this project's stored secrets do not open with its own master key; fix that first")
    except (SecretsError, OSError, sqlite3.Error) as exc:
        raise _fail(str(exc)) from exc
    site_check = backup.key_check(site_key)

    dsn = pgdump = None
    if "db" in archives:
        pgdump = _pgdump()
        dsn = mgr.get(DSN_KEY, reveal=True) if pgdump is not None else None
        if pgdump is None:
            raise _fail("restoring the database needs the pgdb plugin (pg_restore) on this machine")
        if not dsn:
            raise _fail("pgdb_dsn is not set: this project has no database to restore into. Set it with `arc settings set pgdb_dsn <url> --secret`")
        try:
            pgdump.require_tools("pg_restore")
            if not force and not check and not pgdump.is_empty(dsn):
                raise _fail("the database already has tables. Restore into an empty database, or pass --force to replace what is there.")
        except pgdump.DumpError as exc:
            raise _fail(str(exc)) from exc
        except OSError as exc:
            raise _fail(f"cannot reach the database: {exc}") from exc

    # --- which key opens the backups -------------------------------------------------------------------------
    try:
        infos = {kind: backup.inspect(path) for kind, path in archives.items()}
    except backup.BackupError as exc:
        raise _fail(str(exc)) from exc
    needing_key = {
        kind: info for kind, info in infos.items() if info.encrypted or kind == "db" or (kind == "settings" and secrets)
    }
    mismatched = {kind: info for kind, info in needing_key.items() if info.key_check != site_check}
    key: str | None
    if not needing_key:
        key = None
    elif not mismatched:
        key = site_key
    else:
        key = _obtain_key(key_file, passphrase_file, {archives[kind].name: info.key_check for kind, info in needing_key.items()})
    adopts_key = "db" in archives and key is not None and key != site_key

    # --- warnings, one confirmation --------------------------------------------------------------------------
    warnings: list[str] = []
    plain = [archives[kind].name for kind, info in infos.items() if not info.encrypted]
    if plain:
        warnings.append(
            f"{', '.join(plain)} is not encrypted: nothing proves it is the backup that was made, and it will be "
            "restored as it is."
        )
    if secrets:
        warnings.append(
            "--secrets restores the backup's secrets and operator-only settings, including connection strings such "
            "as pgdb_dsn (the database) and redix_url (Redis) that point at the BACKUP's servers. Remap them for "
            "this project afterwards - or skip them now with --exclude pgdb_dsn --exclude redix_url."
        )
    if adopts_key:
        problem = old_key_problem(old_key_file)
        if problem:
            raise _fail(problem)
        warnings.append(
            "the backup's master key will REPLACE this project's: every secret stored here is re-encrypted with it, "
            "while the system may be running. A request that reads a secret during the switch can FAIL, and values "
            "your own code encrypted with arc.encrypt() stay readable only with the old key (shown at the end)."
        )
    if "db" in archives and force:
        warnings.append("--force: the database's existing tables are replaced.")

    # --- the authentication pass: nothing is written anywhere until every archive is read clean --------------
    scans: dict[str, backup.Scan] = {}
    try:
        for kind, path in archives.items():
            problem = backup.manifest_problem(path)
            if problem:
                raise _fail(problem)
            scans[kind] = backup.scan(path, key, kind=kind)
    except backup.BackupError as exc:
        raise _fail(f"{exc}; nothing was restored") from exc
    dump_path: Path | None = None
    if "db" in archives:  # the cheapest proof that pg_restore can read it, before anything is changed
        try:
            dump_path = backup.extract_database(archives["db"], key, work)
            pgdump.describe(dump_path)
        except pgdump.DumpError as exc:
            raise _fail(f"the database dump in {archives['db'].name} is not readable: {exc}; nothing was restored") from exc
        except backup.BackupError as exc:
            raise _fail(f"{exc}; nothing was restored") from exc
    console.print(
        "Checked "
        + ", ".join(f"{escape(archives[kind].name)} ({scan.meta.get('project')!r}, made {scan.meta.get('created_at')})" for kind, scan in scans.items())
    )

    if check:
        for warning in warnings:
            console.print(f"[yellow]note:[/yellow] {escape(warning)}")
        console.print("[bold green]OK[/bold green] --check: everything is readable; nothing was changed.")
        return
    if warnings:
        for warning in warnings:
            console.print(f"[bold yellow]{escape(warning)}[/bold yellow]")
        if not yes:
            if not interactive():
                raise _fail("Not at a terminal to confirm: pass --yes to restore without asking.")
            if not typer.confirm("Restore now?", default=False):
                raise _fail("Cancelled; nothing was changed.")

    # --- do it: database, then the key, then files and settings ----------------------------------------------
    if "db" in archives:
        try:
            pgdump.restore(dsn, dump_path, replace=force, portable=True)
        except pgdump.DumpError as exc:
            raise _fail(f"{exc}\nNothing was restored.") from exc
        console.print(f"[green]Database restored[/green] into {escape(pgdump.connection_args(dsn)[1])}.")

    old_hex = None
    if adopts_key and key is not None:
        try:
            perform_rotation(conn, arc_dir, site_key, key, old_key_file)
        except SecretsError as exc:
            raise _fail(
                f"The database was restored but the master key could not be switched: {exc}\n"
                f"Finish it with `arc master-key rotate --key-file <the backup's key>`."
            ) from exc
        old_hex = site_key
        console.print("[green]This project now uses the backup's master key; its stored secrets were re-encrypted.[/green]")

    if "files" in archives:
        def destination(label: str) -> Path:
            if label == "filer":
                override = mgr.get(FILER_ROOT_KEY)
                return Path(override) if override else root / "files"
            return root / "restored-files" / label

        try:
            result = backup.extract_files(archives["files"], key, destination, overwrite=force)
        except backup.BackupError as exc:
            raise _fail(f"files: {exc}") from exc
        console.print(
            f"[green]Files restored:[/green] {result.written} written"
            + (f", {result.skipped} already there and left alone (--force overwrites)" if result.skipped else "")
            + "".join(f" | {escape(label)} -> {escape(str(path))}" for label, path in result.roots.items())
        )

    if "logs" in archives:
        folder = root / "restored-logs" / re.sub(r"[^0-9TZ-]", "-", str(scans["logs"].meta.get("created_at")))
        try:
            count = backup.extract_logs(archives["logs"], key, folder)
        except backup.BackupError as exc:
            raise _fail(f"logs: {exc}") from exc
        backup.ensure_gitignored(root, root / "restored-logs")
        console.print(f"[green]Logs unpacked:[/green] {count} files into {escape(str(folder))}. The live logs were not touched.")

    if "settings" in archives:
        try:
            snapshot = backup.extract_settings(archives["settings"], key, work / "settings")
            report = backup.apply_settings(
                snapshot,
                arc_dir=arc_dir,
                project_root=root,
                source_key=key if secrets else None,
                include_secrets=secrets,
                exclude=excluded,
            )
        except backup.BackupError as exc:
            raise _fail(f"settings: {exc}") from exc
        console.print(
            f"[green]Settings restored:[/green] {len(report.applied)} settings"
            + (f", {len(report.secrets_applied)} secrets" if report.secrets_applied else "")
            + (f", {len(report.config_written)} config files" if report.config_written else "")
        )
        if report.skipped_excluded:
            console.print(f"  left alone (--exclude): {escape(', '.join(report.skipped_excluded))}")
        if report.skipped_protected:
            console.print(
                f"  [yellow]not restored (secrets / operator-only):[/yellow] {escape(', '.join(report.skipped_protected))} "
                "- add --secrets to restore them"
            )
        console.print("[dim]arc.toml and plugins.lock are not restored: they say which project this is and which plugins its code has.[/dim]")

    if "db" in archives and not secrets:
        console.print(
            "[dim]Secrets were not restored. Anything in the database that points at one (a mail account's or a "
            "storage's secret_ref) needs that secret set again here, or restore the settings with --secrets.[/dim]"
        )
    if old_hex is not None:
        announce_old_key(old_hex, old_key_file)
    console.print(
        "[dim]Next: `arc doctor`, `arc pgdb status` and `arc status`, and restart the system so every process reads the restored state.[/dim]"
    )
