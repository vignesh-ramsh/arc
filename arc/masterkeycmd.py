"""
arc.masterkeycmd
-----------------
The project's master key, `.arc/arc.mkey`: how a person supplies one, and `arc master-key rotate`.

The master key is 32 random bytes written as 64 hex characters. It encrypts every secret in the settings
store, and it is the root of the key `arc.encrypt()` / `arc.decrypt()` use when no `key=` is given. A person
may choose it when the project is created (`arc init`) or replace it later (`arc master-key rotate`); both
take it the same way, and never as a command-line argument, which shell history and `ps` would keep:

  1. --key-file PATH       the key as a file's text; `-` reads standard input
  2. a hidden prompt       only when a person is at the terminal; pressing Enter generates a key
  3. generated             no terminal and no file: 32 random bytes, as `arc init` always did

What rotation changes, and what it cannot:

  * every secret in the store is decrypted with the old key and encrypted with the new one, in ONE
    transaction (store.rekey_secrets): either all of them move or none does;
  * then `.arc/arc.mkey` is replaced. The new key is written next to it first (`arc.mkey.new`, mode 0600)
    and renamed over it afterwards, so a crash between the two steps leaves a file that the next
    `arc master-key rotate` recognises and finishes (or removes), instead of a store nobody can open;
  * whoever reads a secret in the moment between the two steps finds the new key in `arc.mkey.new`
    (secrets.reading_fernet), so nothing fails. Whoever SAVES one in that moment encrypts it with the old key;
    after the rename a second look re-encrypts what was saved meanwhile;
  * values your OWN code encrypted with `arc.encrypt()` (in your own tables) are out of reach: arc cannot know
    where they are. They stay encrypted with the old key, which is why the old key is handed to the person at
    the end - to decrypt them with `arc.decrypt(token, key=bytes.fromhex(old_key))` and encrypt them again.
"""

from __future__ import annotations

import getpass
import os
import secrets as stdlib_secrets
import sqlite3
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape

from . import permissions, store
from .runtime import find_project_root
from .secrets import PENDING_NAME, SecretsError, fernet_for_key, parse_master_key, read_master_key

console = Console()
err_console = Console(stderr=True, style="bold red")

app = typer.Typer(help="The master key that encrypts this project's secrets.", no_args_is_help=True)

MAX_PROMPT_ATTEMPTS = 3


def _fail(message: str) -> typer.Exit:
    err_console.print(escape(message))
    return typer.Exit(code=1)


def interactive() -> bool:
    """A person is at this terminal: input comes from it and output goes to it."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def read_key_file(path: Path) -> str:
    """The master key held by `path` (`-` is standard input), validated."""
    try:
        text = sys.stdin.read() if str(path) == "-" else path.read_text()
    except OSError as exc:
        raise SecretsError(f"Cannot read the key file: {exc}") from exc
    return parse_master_key(text)


def _key_from_prompt(label: str) -> str | None:
    """Ask for a key with the typing hidden. None means 'generate one' (the person pressed Enter)."""
    for _ in range(MAX_PROMPT_ATTEMPTS):
        typed = getpass.getpass(f"{label} (64 hex characters, or press Enter to generate one): ")
        if not typed.strip():
            return None
        try:
            key = parse_master_key(typed)
        except SecretsError as exc:
            err_console.print(escape(str(exc)))
            continue
        if getpass.getpass("Repeat it: ").strip().lower() != key:
            err_console.print("The two keys differ.")
            continue
        return key
    raise SecretsError("No valid master key was entered.")


def choose_master_key(key_file: Path | None, *, label: str = "Master key") -> tuple[str, bool]:
    """(key as 64 hex characters, whether it was generated here): from `key_file`, else the hidden prompt when
    a person is at the terminal, else freshly generated."""
    if key_file is not None:
        return read_key_file(key_file), False
    if interactive():
        typed = _key_from_prompt(label)
        if typed is not None:
            return typed, False
    return stdlib_secrets.token_hex(32), True


def finish_interrupted_rotation(arc_dir: Path) -> str | None:
    """A previous rotation that stopped between committing the store and renaming the key leaves
    `arc.mkey.new` behind. If the store needs that key, put it in place (a secret saved since then has the
    current key, and is re-encrypted first); if the current key still opens everything, the rotation never
    reached the store and the leftover is removed. Returns a line to tell the person, or None when there was
    nothing left over."""
    pending = arc_dir / PENDING_NAME
    if not pending.exists():
        return None
    mkey_path = arc_dir / "arc.mkey"
    conn = store.open_db(arc_dir / "arc.store.db")
    current = fernet_for_key(read_master_key(mkey_path).hex())
    if store.secrets_open_with(conn, current):
        pending.unlink()
        return f"Removed {pending}, left by a rotation that never reached the store."
    try:
        new = fernet_for_key(parse_master_key(pending.read_text()))
        store.rekey_secrets(conn, current, new)
    except (OSError, SecretsError):
        pass
    else:
        os.replace(pending, mkey_path)
        return f"A rotation that had been interrupted was finished: {mkey_path} now holds the new key."
    raise SecretsError(
        f"{pending} exists but it and {mkey_path} together do not open the stored secrets. Nothing was changed; "
        "restore the key you used last from your own copy."
    )


def old_key_problem(old_key_file: Path | None) -> str | None:
    """Why the old key could not be handed over safely, or None if it can: it is shown only on a terminal, or
    written to a NEW file. Checked before anything changes, so a key is never lost."""
    if old_key_file is not None and old_key_file.exists():
        return f"{old_key_file} already exists; refusing to overwrite it."
    if old_key_file is None and not interactive():
        return "Output is not a terminal, so the old key cannot be shown safely: pass --old-key-file PATH."
    return None


def perform_rotation(
    conn: sqlite3.Connection, arc_dir: Path, old_hex: str, new_hex: str, old_key_file: Path | None = None
) -> int:
    """Re-encrypt every stored secret from `old_hex` to `new_hex` and put `new_hex` in `.arc/arc.mkey`;
    returns how many secrets moved. The steps and their crash safety are in the module docstring. The old key
    is first written to `old_key_file` when one is given (so it exists before anything changes). Raises
    SecretsError with a message fit to show, leaving the old key and the store as they were - except when only
    the final rename failed, which the next `arc master-key rotate` finishes."""
    mkey_path = arc_dir / "arc.mkey"
    pending = arc_dir / PENDING_NAME
    wrote_old_key_file = False
    try:
        if old_key_file is not None:
            permissions.write_private_file(old_key_file, old_hex)
            wrote_old_key_file = True
        permissions.write_private_file(pending, new_hex)
        count = store.rekey_secrets(conn, fernet_for_key(old_hex), fernet_for_key(new_hex))
    except (SecretsError, OSError, sqlite3.Error) as exc:
        pending.unlink(missing_ok=True)
        if wrote_old_key_file and old_key_file is not None:
            old_key_file.unlink(missing_ok=True)
        raise SecretsError(f"The master key was NOT rotated: {exc}") from exc
    try:
        os.replace(pending, mkey_path)
    except OSError as exc:
        raise SecretsError(
            f"The secrets were re-encrypted but {mkey_path} could not be replaced ({exc}). Run "
            "`arc master-key rotate` again to finish: it will put the new key in place."
        ) from exc
    try:
        count += store.rekey_secrets(conn, fernet_for_key(old_hex), fernet_for_key(new_hex))
    except (SecretsError, sqlite3.Error) as exc:
        err_console.print(
            escape(f"The master key was rotated, but a secret saved in the same moment may not open any more ({exc}). ")
            + "Save that one again."
        )
    return count


def announce_old_key(old_hex: str, old_key_file: Path | None) -> None:
    """Hand the old key to the person: written to `old_key_file`, or printed once to the terminal."""
    if old_key_file is not None:
        console.print(f"The old master key was written to {escape(str(old_key_file))} (mode 0600).")
    else:
        console.print("Old master key - copy it now; it is not stored anywhere any more:")
        typer.echo(old_hex)
    console.print(
        "[dim]To read a value your own code encrypted with the old key: "
        "arc.decrypt(token, key=bytes.fromhex(old_key)). Take a fresh backup now.[/dim]"
    )


@app.command("rotate")
def rotate(
    key_file: Path = typer.Option(
        None, "--key-file", help="The NEW master key, as 64 hex characters in this file ('-' for standard input)."
    ),
    old_key_file: Path = typer.Option(
        None,
        "--old-key-file",
        help="Write the OLD key to this new file (mode 0600) instead of printing it. Required when output is not a terminal.",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask for confirmation."),
) -> None:
    """
    Replace the master key and re-encrypt every secret with the new one.

    The old key is shown once at the end - keep it if values your own code encrypted with arc.encrypt() must
    stay readable. Without --key-file you are asked for the new key (Enter generates one).
    """
    root = find_project_root()
    if root is None:
        raise _fail("Not an ARC project (no .arc/arc.toml found here or in any parent).")
    arc_dir = root / ".arc"
    mkey_path = arc_dir / "arc.mkey"
    problem = old_key_problem(old_key_file)
    if problem:
        raise _fail(problem)
    if not interactive() and not yes:
        raise _fail("Not at a terminal to confirm: pass --yes to rotate without asking.")

    try:
        note = finish_interrupted_rotation(arc_dir)
        if note:
            console.print(f"[yellow]{escape(note)}[/yellow]")
        old_hex = read_master_key(mkey_path).hex()
        old = fernet_for_key(old_hex)
        conn = store.open_db(arc_dir / "arc.store.db")
        if not store.secrets_open_with(conn, old):
            raise SecretsError("The stored secrets do not open with the current master key; nothing was changed.")
    except (SecretsError, OSError, sqlite3.Error) as exc:
        raise _fail(str(exc)) from exc

    if not yes:
        console.print(
            "[bold yellow]Rotating the master key re-encrypts every stored secret while the system may be "
            "running.\nValues your own code "
            "encrypted with arc.encrypt() are not re-encrypted: they stay readable only with the old key.[/bold yellow]"
        )
        if not typer.confirm("Rotate the master key now?", default=False):
            raise _fail("Cancelled; nothing was changed.")

    try:
        new_hex, generated = choose_master_key(key_file, label="New master key")
    except SecretsError as exc:
        raise _fail(str(exc)) from exc
    if new_hex == old_hex:
        raise _fail("The new master key is the same as the current one; nothing was changed.")

    try:
        count = perform_rotation(conn, arc_dir, old_hex, new_hex, old_key_file)
    except SecretsError as exc:
        raise _fail(str(exc)) from exc

    console.print(
        f"[green]Master key rotated: {count} secret(s) re-encrypted"
        f"{' with a generated key' if generated else ''}.[/green]"
    )
    announce_old_key(old_hex, old_key_file)
