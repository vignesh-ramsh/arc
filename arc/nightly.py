"""
arc.nightly
-----------------
The backup every night, started by the system's cron.

    arc backup schedule [--at 00:01] [--keep 14] [--no-test-restore] | --off
        Writes (or removes) this project's one line in the crontab of whoever runs it. `arc init` does the same.

    arc backup nightly [--keep 14] [--no-test-restore]
        What that line runs: a full backup into backups/nightly/, proof that it can be restored, and only then the
        old ones are deleted.

The proof: key.enc is opened with the passphrase, as on a new machine; every archive is read to its end; and the
database is restored into a trial database, whose row counts must be those of the moment of the backup. Where the
server lets nobody create a database the last step is left out, and the log says so.

cron cannot type a passphrase, so it is kept in .arc/backup.passphrase (0600). It is made once and never replaced:
every backup needs the one it was made with. cron does not make up for a time the machine was off; `arc doctor` says
when the newest backup is too old.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import typer
from rich.markup import escape

from . import backup, errors, permissions
from . import log as arc_log
from .backupcmd import DSN_KEY, _fail, _pgdump, _project, backup_app, console, make_backup, prune
from .settings import SettingsManager

DEFAULT_AT = "00:01"
DEFAULT_KEEP = 14
FOLDER = Path("backups") / "nightly"
PASSPHRASE = Path(".arc") / "backup.passphrase"
MARKER = "# arc-backup: "
#: `arc doctor` speaks up when the newest backup is older than this: a night was missed.
OLD_AFTER_HOURS = 48

logger = logging.getLogger("arc.backup")


class CronError(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# the crontab: one marked line per project, and nothing else is ever changed
# --------------------------------------------------------------------------- #
def _crontab(*args: str, text: str | None = None) -> subprocess.CompletedProcess:
    tool = shutil.which("crontab")
    if tool is None:
        raise CronError("this machine has no cron (the `crontab` command was not found)")
    try:
        # a time limit: macOS may ask the person at the screen whether the terminal may change the crontab
        return subprocess.run([tool, *args], input=text, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired as exc:
        hint = "; if macOS asks whether this program may change it, answer that first" if sys.platform == "darwin" else ""
        raise CronError(f"the `crontab` command did not finish{hint}") from exc


def _read() -> list[str]:
    done = _crontab("-l")
    if done.returncode == 0:
        return done.stdout.splitlines()
    if "no crontab" in done.stderr.lower():
        return []
    # Anything else must stop here: writing now would replace lines that could not be read.
    raise CronError(f"cannot read the crontab: {done.stderr.strip() or f'exit code {done.returncode}'}")


def _write(lines: list[str]) -> None:
    done = _crontab("-", text="".join(line + "\n" for line in lines))
    if done.returncode != 0:
        raise CronError(f"cannot write the crontab: {done.stderr.strip() or f'exit code {done.returncode}'}")


def _escaped(text: str) -> str:
    return text.replace("%", r"\%")  # a bare % is a line break to cron


def _marker(root: Path) -> str:
    return MARKER + _escaped(str(root))


def cron_line(root: Path, *, at: str = DEFAULT_AT, keep: int = DEFAULT_KEEP, test_restore: bool = True) -> str:
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", at)
    if not match:
        raise CronError(f"{at!r} is not a time of day; write it like 00:01 or 23:30")
    if "\n" in str(root):
        raise CronError("cron cannot work with a line break in the project's path")
    options = f"--keep {keep}" + ("" if test_restore else " --no-test-restore")
    command = f"cd {shlex.quote(str(root))} && {shlex.quote(str(root / '.venv/bin/arc'))} backup nightly {options} >> logs/backup.log 2>&1"
    return f"{int(match[2])} {int(match[1])} * * * {_escaped(command)} {_marker(root)}"


def scheduled(root: Path) -> str | None:
    """This project's line in the crontab, if it has one."""
    return next((line for line in _read() if line.endswith(_marker(root)) and not line.lstrip().startswith("#")), None)


def set_schedule(root: Path, line: str | None) -> None:
    lines = _read()
    others = [other for other in lines if not other.endswith(_marker(root))]
    wanted = others + ([line] if line else [])
    if line:  # the shell cron starts would make it readable by everyone, and fail without the folder
        permissions.create_private_dir(root / "logs", permissions.SHARED_DIR_MODE)
        os.close(os.open(root / "logs" / "backup.log", os.O_WRONLY | os.O_CREAT, permissions.SHARED_FILE_MODE))
    if wanted != lines:
        _write(wanted)


# --------------------------------------------------------------------------- #
# the passphrase
# --------------------------------------------------------------------------- #
def ensure_passphrase(root: Path) -> str | None:
    """Make the passphrase if there is none, and return a new one (None: it was there already)."""
    gitignore, entry = root / ".gitignore", PASSPHRASE.as_posix()
    if gitignore.exists() and entry not in gitignore.read_text().splitlines():
        backup.add_lines(gitignore, [entry])
    if (root / PASSPHRASE).exists():
        return None
    passphrase = "-".join(secrets.token_hex(3) for _ in range(6))
    permissions.write_private_file(root / PASSPHRASE, passphrase)
    return passphrase


def _announce(root: Path, passphrase: str | None) -> None:
    path = root / PASSPHRASE
    if passphrase is None:
        console.print(f"[dim]The passphrase of the backups is in {escape(str(path))}.[/dim]")
        return
    shown = f": [bold]{passphrase}[/bold]" if sys.stdout.isatty() else ""  # not into the log of a script
    console.print(
        f"[yellow]Save the backup passphrase in your password manager now{shown}\n"
        f"It is kept only in {escape(str(path))}. If this machine is lost, the backups cannot be opened without it.[/yellow]"
    )


def set_up(root: Path) -> None:
    """For `arc init`: turn the nightly backup on, without a question. A project that has it keeps its time. A machine
    without cron is no reason for the installation to fail."""
    passphrase = ensure_passphrase(root)
    try:
        if scheduled(root) is None:
            set_schedule(root, cron_line(root))
            console.print(
                f"[green]Backup every night at {DEFAULT_AT} into {FOLDER}, the newest {DEFAULT_KEEP} are kept.[/green] "
                "[dim]Change it with `arc backup schedule`.[/dim]"
            )
    except CronError as exc:
        console.print(
            f"[yellow]No nightly backup was set up: {escape(str(exc))}. Let this machine's own timer run "
            f"`arc backup nightly` in {escape(str(root))}.[/yellow]"
        )
    _announce(root, passphrase)


@backup_app.command("schedule")
def schedule_command(
    at: str = typer.Option(DEFAULT_AT, "--at", help="The time of day, HH:MM, on this machine's clock."),
    keep: int = typer.Option(DEFAULT_KEEP, "--keep", min=1, help="How many nightly backups to keep."),
    test_restore: bool = typer.Option(
        True, "--test-restore/--no-test-restore", help="Restore each backup into a trial database. Needs room for a second copy of the database for a moment."
    ),
    off: bool = typer.Option(False, "--off", help="Stop it. The backups and the passphrase stay."),
) -> None:
    """Back up this project every night, with the system's cron. Run it again to change the time or the number kept."""
    root, _ = _project()
    try:
        if off:
            set_schedule(root, None)
            console.print("The nightly backup is off. The backups already made stay.")
            return
        line = cron_line(root, at=at, keep=keep, test_restore=test_restore)
        passphrase = ensure_passphrase(root)
        set_schedule(root, line)
    except CronError as exc:
        raise _fail(str(exc)) from exc
    console.print(f"[green]Backup every night at {at} into {FOLDER}, the newest {keep} are kept.[/green]")
    _announce(root, passphrase)


# --------------------------------------------------------------------------- #
# the run
# --------------------------------------------------------------------------- #
def _prove(folder: Path, passphrase: str, dsn: str | None, rows: dict[str, int] | None, *, test_restore: bool) -> str:
    """Raises unless the backup in `folder` can be restored. Returns what was found."""
    key = backup.open_key((folder / backup.KEY).read_bytes(), passphrase)
    manifest = backup.read_manifest(folder) or {}
    found = []
    for name, record in manifest["archives"].items():
        problem = backup.manifest_problem(folder / name)
        if problem:
            raise backup.BackupError(problem)
        held = len(backup.scan(folder / name, key, kind=record["kind"]).members)
        said = {"files": sum(entry["files"] for entry in manifest["files"]), "logs": manifest["logs"]["files"]}.get(record["kind"], held)
        if held != said:
            raise backup.BackupError(f"{name} holds {held} files, not {said}")
        if record["kind"] in ("files", "logs"):
            found.append(f"{held} {'uploaded files' if record['kind'] == 'files' else 'logs'}")
    if rows is None or dsn is None:
        return f"{' and '.join(found)} are readable; there is no database yet"
    if not test_restore:
        return f"{' and '.join(found)} are readable, and so is the database"

    pgdump = _pgdump()
    assert pgdump is not None
    database = next(name for name, record in manifest["archives"].items() if record["kind"] == "db")
    with tempfile.TemporaryDirectory(dir=folder.parent, prefix=".restore-check-") as work:
        try:
            restored = pgdump.restore_trial(dsn, backup.extract_database(folder / database, key, Path(work)))
        except pgdump.NoTrial as exc:
            return f"{' and '.join(found)} are readable, and so is the database. No trial restore: {exc}"
    if restored != rows:
        tables = [t for t in sorted(rows.keys() | restored.keys()) if rows.get(t) != restored.get(t)]
        shown = ", ".join(f"{t}: {rows.get(t, 'no table')} -> {restored.get(t, 'no table')}" for t in tables[:10])
        raise backup.BackupError(f"the restored database differs in {len(tables)} table(s) (rows saved -> restored): {shown}")
    return f"restored on trial: {len(restored)} tables with {sum(restored.values())} rows; {' and '.join(found)} are readable"


@backup_app.command("nightly")
def nightly_command(
    keep: int = typer.Option(DEFAULT_KEEP, "--keep", min=1, help="Afterwards delete all but the newest N nightly backups."),
    test_restore: bool = typer.Option(True, "--test-restore/--no-test-restore", help="Restore the backup into a trial database."),
) -> None:
    """Make a full backup in backups/nightly/, prove that it can be restored, then delete the old ones. This is what
    cron runs (`arc backup schedule`). It asks nothing; a failure is logged as an error and leaves the old backups."""
    root, mgr = _project()
    socket = root / ".arc" / "runtime" / "log.sock"
    if socket.exists():  # the running system's one writer of logs/*.jsonl
        os.environ.setdefault(arc_log.COLLECTOR_ENV, str(socket))
    arc_log.configure(SimpleNamespace(settings=mgr, project_root=root))
    try:
        folder, result = _run(root, mgr, keep=keep, test_restore=test_restore)
    except Exception as exc:
        cause = (exc.__cause__ or RuntimeError("see logs/backup.log")) if isinstance(exc, typer.Exit) else exc
        logger.error("the nightly backup failed: %s", cause)
        errors.capture(cause, source="backup")
        raise typer.Exit(code=1) from exc
    logger.info("nightly backup %s: %s", folder.name, result)


def _run(root: Path, mgr: SettingsManager, *, keep: int, test_restore: bool) -> tuple[Path, str]:
    try:
        passphrase = (root / PASSPHRASE).read_text().strip()
    except FileNotFoundError as exc:
        raise backup.BackupError(f"{PASSPHRASE} is missing: `arc backup schedule` makes a new one") from exc
    base = root / FOLDER
    folder, rows = make_backup(root, mgr, base, passphrase=passphrase, count_rows=test_restore)
    dsn = mgr.get(DSN_KEY, reveal=True) if _pgdump() is not None else None
    result = _prove(folder, passphrase, dsn, rows, test_restore=test_restore)
    prune(base, keep, written=folder)  # only now: a bad backup must not push out a good one
    return folder, result


# --------------------------------------------------------------------------- #
# arc doctor
# --------------------------------------------------------------------------- #
def problem(root: Path) -> str | None:
    """What is wrong with this project's nightly backups, or None."""
    base, passphrase = root / FOLDER, root / PASSPHRASE
    made = sorted(p.name for p in base.iterdir() if backup.STAMP_PATTERN.fullmatch(p.name)) if base.is_dir() else []
    if made:
        newest = datetime.strptime(made[-1], backup.STAMP_FORMAT).replace(tzinfo=UTC).timestamp()
        since = f"the newest nightly backup is from {datetime.fromtimestamp(newest):%Y-%m-%d %H:%M}"
    elif passphrase.exists():
        newest, since = passphrase.stat().st_mtime, "no nightly backup was ever made"
    else:
        return "this project is not backed up every night: run `arc backup schedule`"
    if time.time() - newest < OLD_AFTER_HOURS * 3600:
        return None
    try:
        reason = "see logs/backup.log" if scheduled(root) else "it is not in the crontab: run `arc backup schedule`"
    except CronError as exc:
        reason = str(exc)
    return f"{since}; {reason}"
