"""
arc.store
------------------
SQLite-backed settings + secrets store for one ARC project — replaces the
old two-file split (`.arc/arc.toml`'s `[settings]`/`[secrets].declared` +
`.arc/arc.secrets`, one Fernet-encrypted JSON blob for every secret) with
one `.arc/arc.store.db` holding three tables:

  * `setting`            one row per key, plain or secret. A secret row's
                          `value` column is always NULL — the real value
                          lives in `secret` below; this table only ever
                          carries the bookkeeping (`is_secret`) needed to
                          know how to read a key at all.
  * `secret`              ciphertext for secret keys only, one row per key
                          (Fernet-encrypted independently — writing one
                          secret never re-encrypts another's ciphertext,
                          unlike the old whole-store-blob format).
  * `secret_access_log`   an explicit audit trail, written ONLY by
                          `record_access()` — i.e. by a caller that is
                          showing a secret to a person (`arc settings get
                          --reveal` records who and when; the Admin UI
                          neither lists nor reveals secrets). Reading a
                          secret never writes here: `get(key, reveal=True)`
                          is also how the system itself reads its own
                          secrets on every request (e.g. authn's CSRF
                          key), and a synchronous INSERT+COMMIT on a
                          SQLite file shared by every worker process, per
                          request, serialised them all behind SQLite's
                          single writer lock.
  * `broadcast`           one counter per event name sent with
                          arc.events.broadcast() ("this changed, read it
                          again", from any process on this server). No
                          setting or secret is in it. See ring().

`.arc/arc.mkey` stays a plain file outside this database on purpose — it's
the key that unlocks the `secret` table, so it cannot live inside the
store it unlocks.

No hand-rolled cache/invalidation layer here (unlike the old file-based
store's (mtime_ns, size) stat trick) — WAL mode gives every connection,
including another process's, a correct, current view of the last
committed write for free.
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from . import permissions
from .secrets import SecretsError, _fernet_from_mkey, reading_fernet

_SCHEMA = """
CREATE TABLE IF NOT EXISTS setting (
    key         TEXT PRIMARY KEY,
    value       TEXT,
    is_secret   INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL,
    updated_by  TEXT,
    description         TEXT,
    description_edited  INTEGER NOT NULL DEFAULT 0,
    description_by      TEXT,
    description_at      TEXT,
    type                TEXT
);
CREATE TABLE IF NOT EXISTS secret (
    key         TEXT PRIMARY KEY REFERENCES setting(key),
    ciphertext  BLOB NOT NULL,
    updated_at  TEXT NOT NULL,
    updated_by  TEXT
);
CREATE TABLE IF NOT EXISTS secret_access_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    key         TEXT NOT NULL,
    accessed_at TEXT NOT NULL,
    accessed_by TEXT
);
CREATE TABLE IF NOT EXISTS broadcast (
    name        TEXT PRIMARY KEY,
    counter     INTEGER NOT NULL,
    sent_at     TEXT NOT NULL
);
"""

#: The columns added to `setting` after the first release, and the SQL that adds each to a store made before it.
#: `description` is the text shown on the admin Settings page: the code's text copied in at boot, or what an
#: administrator wrote (`description_edited` = 1, by `description_by` at `description_at`). Kept next to the
#: value it describes, but independent of it: a value change never touches them, and clearing a value keeps them.
#: `type` is the type (`str`, `int`, `float`, `bool`) of the key's value: the one the code declares (copied in at
#: boot, see sync_types, so a process that has not booted the plugins can still check a value), or the one a key
#: added by hand was given, which nothing declares. A type the code declares always wins over a stored one. A key
#: added by hand keeps the type it was created with.
#: `checked` is 1 for a key whose code declares a format check on its value (a list of networks, a JSON object):
#: only a booted process can run it, so `arc settings set` boots the project for such a key and for no other.
_ADDED_COLUMNS = (
    ("description", "TEXT"),
    ("description_edited", "INTEGER NOT NULL DEFAULT 0"),
    ("description_by", "TEXT"),
    ("description_at", "TEXT"),
    ("type", "TEXT"),
    ("applies", "TEXT"),  # when a change is used: live / restart / deploy, as declared (sync_applies)
    ("checked", "INTEGER NOT NULL DEFAULT 0"),  # 1: the code declares a format check for this key (sync_checked)
)

#: The types a key added by hand may be given: the same closed set `declare(type=...)` accepts.
STORED_TYPES = ("str", "int", "float", "bool")

#: The longest description an administrator may save, in characters.
MAX_DESCRIPTION_CHARS = 2000


def _ensure_added_columns(conn: sqlite3.Connection) -> None:
    """Add whichever of the later-added columns the `setting` table lacks. Safe to run any number of times and from
    several processes at once: a column another process added a moment ago is not an error."""
    have = {row[1] for row in conn.execute("PRAGMA table_info(setting)")}
    for name, ddl in _ADDED_COLUMNS:
        if name in have:
            continue
        try:
            conn.execute(f"ALTER TABLE setting ADD COLUMN {name} {ddl}")
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise
    conn.commit()


# One cached connection per store path per process — mirrors how the old
# file-based stores were reopened per call, just with a real handle instead
# of stat()ing a path each time. Never closed explicitly: it lives for the
# process's lifetime, same as any other kernel-level resource.
_connections: dict[Path, sqlite3.Connection] = {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def open_db(db_path: Path) -> sqlite3.Connection:
    conn = _connections.get(db_path)
    if conn is not None:
        return conn
    # A new store is private to its owner from the start: created 0600 BEFORE SQLite opens it, so
    # that its -wal and -shm files (which take the mode of the main file) are too. A store that
    # already exists is never touched here - `arc doctor --fix` repairs an old one explicitly.
    permissions.create_private_dir(db_path.parent)
    permissions.create_private_file(db_path)
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(_SCHEMA)
    conn.commit()
    _ensure_added_columns(conn)
    _connections[db_path] = conn
    return conn


# Every thread of a process shares the one connection, and with it the transaction: without this, the rollback of one
# thread's failed write could take another's along.
_write_lock = threading.RLock()


@contextlib.contextmanager
def _writing(conn: sqlite3.Connection) -> Iterator[None]:
    """One write: saved whole, or undone whole when anything fails.

    The undoing matters most for "database is locked" (another process is writing for longer than the 5 s busy
    timeout). sqlite3 has opened a transaction by then, and leaves it open. This connection would go on reading the
    store as it was at that moment, and never notice again what other processes save."""
    with _write_lock, conn:  # `with conn` commits, or rolls back
        yield


def get_setting_typed(conn: sqlite3.Connection, key: str) -> tuple[str | None, bool, str | None]:
    """(value, is_secret, type) in ONE query, which is what get() needs on every read. value is always None for
    a secret row — the real value only ever comes back through reveal_secret(). type is the one a key added by
    hand was given, or None."""
    row = conn.execute("SELECT value, is_secret, type FROM setting WHERE key = ?", (key,)).fetchone()
    if row is None:
        return None, False, None
    value, is_secret, type_ = row
    return (None if is_secret else value), bool(is_secret), type_


def get_setting(conn: sqlite3.Connection, key: str) -> tuple[str | None, bool]:
    """(value, is_secret). value is always None for a secret row — the real
    value only ever comes back through reveal_secret()."""
    value, is_secret, _ = get_setting_typed(conn, key)
    return value, is_secret


def key_exists(conn: sqlite3.Connection, key: str) -> bool:
    """Whether the store has a row for `key`, even one with no value (a key whose description was copied in)."""
    return conn.execute("SELECT 1 FROM setting WHERE key = ?", (key,)).fetchone() is not None


def is_secret(conn: sqlite3.Connection, key: str) -> bool:
    row = conn.execute("SELECT is_secret FROM setting WHERE key = ?", (key,)).fetchone()
    return bool(row and row[0])


def secret_has_value(conn: sqlite3.Connection, key: str) -> bool:
    """Cheap existence check for a masked (reveal=False) read — whether a
    secret has a real value at all, without decrypting it. Decrypting is
    reveal_secret()'s job below."""
    row = conn.execute("SELECT 1 FROM secret WHERE key = ?", (key,)).fetchone()
    return row is not None


#: Bumped by every function here that changes a setting's VALUE. Read by
#: SettingsManager to invalidate its own read cache.
#:
#: Needed alongside `PRAGMA data_version` rather than instead of it,
#: because the two catch different writers and neither catches both.
#: data_version only moves for a write committed by a DIFFERENT
#: connection — but open_db() hands every SettingsManager in a process
#: the SAME cached connection, so one manager's write is invisible to
#: another manager's data_version check even though they're separate
#: objects with separate caches. (Exactly the shape
#: test_gateway_error_pages.py exercises: a second SettingsManager
#: standing in for an `arc set-maintenance` CLI process, toggling the
#: setting out from under a running gateway.) This counter covers every
#: in-process writer; data_version covers genuinely other processes.
_write_epoch = 0


def write_epoch() -> int:
    """Current value of the process-wide settings-write counter — see
    _write_epoch's own comment for what it's for and why data_version
    alone isn't enough."""
    return _write_epoch


def _bump_write_epoch() -> None:
    global _write_epoch
    _write_epoch += 1


# ---------------------------------------------------------------------- #
# Broadcasts (arc.events.broadcast): one row per event name, whose counter
# goes up each time it is sent. Every process on this server already
# watches this file for a change every half second (arc.events'
# _settings_loop, for the settings), so a counter going up reaches them
# all with no signal and no database. Not a queue: two sends between two
# looks are one delivery, which is all a "this changed, read it again"
# event needs. Its own epoch, not _write_epoch, so a broadcast sent in
# this process does not make its SettingsManager reload the settings. One
# from another process moves data_version, so the others read the settings
# once and find nothing changed: a millisecond, on a rare admin write.
# ring() runs on the caller's thread and waits at most the connection's
# 5 s busy timeout for another process's write (milliseconds in practice).
# ---------------------------------------------------------------------- #
_broadcast_epoch = 0


def broadcast_epoch() -> int:
    """Bumped by every ring() in this process (data_version does not move for this connection's own writes)."""
    return _broadcast_epoch


def ring(conn: sqlite3.Connection, name: str) -> None:
    """Send the broadcast `name`: its counter goes up by one."""
    global _broadcast_epoch
    with _writing(conn):
        conn.execute(
            "INSERT INTO broadcast (name, counter, sent_at) VALUES (?, 1, ?) "
            "ON CONFLICT(name) DO UPDATE SET counter = counter + 1, sent_at = excluded.sent_at",
            (name, _now()),
        )
    _broadcast_epoch += 1


def broadcast_counters(conn: sqlite3.Connection) -> dict[str, int]:
    return {name: counter for name, counter in conn.execute("SELECT name, counter FROM broadcast")}


def _first_write(type_: str | None, description: str | None, by: str | None, now: str) -> tuple:
    """The `type` and description columns for a row being created. They are applied only when the key is new:
    a key that already has a row keeps its type and its description, whatever a later write says."""
    return (type_, description, 1 if description else 0, by if description else None, now if description else None)


def set_plain(
    conn: sqlite3.Connection,
    key: str,
    value: str,
    updated_by: str | None,
    type_: str | None = None,
    description: str | None = None,
) -> None:
    """Store a plain value. `type_` and `description` are the new key's own, written once, with the row; an
    existing key keeps what it has (see _first_write)."""
    _bump_write_epoch()
    now = _now()
    with _writing(conn):
        conn.execute(
            "INSERT INTO setting(key, value, is_secret, updated_at, updated_by, "
            "type, description, description_edited, description_by, description_at) "
            "VALUES (?, ?, 0, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, is_secret=0, "
            "updated_at=excluded.updated_at, updated_by=excluded.updated_by",
            (key, value, now, updated_by, *_first_write(type_, description, updated_by, now)),
        )


def declare_secret_key(conn: sqlite3.Connection, key: str) -> None:
    """Marks `key` as secret with no value yet — the persistence half of
    declare(secret=True) before any set() has happened, so a get() in the
    meantime already knows to redact rather than treating it as a plain
    unset key. A no-op if the key is already a secret (declare() is idempotent).

    A key that already has a row with no value (its description was copied in while an earlier release declared
    it plain) is turned into a secret: leaving it plain would stop it being redacted. A row that holds a plain
    VALUE is left alone; declare() refuses that case before it gets here."""
    _bump_write_epoch()
    with _writing(conn):
        conn.execute(
            "INSERT INTO setting(key, value, is_secret, updated_at, updated_by) "
            "VALUES (?, NULL, 1, ?, 'declare') "
            "ON CONFLICT(key) DO UPDATE SET is_secret=1 WHERE is_secret=0 AND value IS NULL",
            (key, _now()),
        )


def set_secret(
    conn: sqlite3.Connection,
    mkey_path: Path,
    key: str,
    value: str,
    updated_by: str | None,
    type_: str | None = None,
    description: str | None = None,
) -> None:
    """Store a secret. `type_` and `description` are the new key's own, as in set_plain."""
    _bump_write_epoch()
    now = _now()
    with _writing(conn):
        # The write lock first, then the key: a key read before could be the old one by the time it is this write's
        # turn, when a change of the master key was what it waited for (see masterkeycmd.perform_rotation).
        conn.execute("BEGIN IMMEDIATE")
        ciphertext = _fernet_from_mkey(mkey_path).encrypt(value.encode("utf-8"))
        conn.execute(
            "INSERT INTO setting(key, value, is_secret, updated_at, updated_by, "
            "type, description, description_edited, description_by, description_at) "
            "VALUES (?, NULL, 1, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=NULL, is_secret=1, "
            "updated_at=excluded.updated_at, updated_by=excluded.updated_by",
            (key, now, updated_by, *_first_write(type_, description, updated_by, now)),
        )
        conn.execute(
            "INSERT INTO secret(key, ciphertext, updated_at, updated_by) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET ciphertext=excluded.ciphertext, "
            "updated_at=excluded.updated_at, updated_by=excluded.updated_by",
            (key, ciphertext, now, updated_by),
        )


def all_secret_values(conn: sqlite3.Connection, mkey_path: Path) -> list[str]:
    """Every stored secret's decrypted value, in ONE query.

    Exists for exactly one job: scrubbing real secret values out of text
    that is about to be shown to someone (gateway's own traceback
    redaction). That is the opposite of a reveal — nobody sees these
    values, they are being blacklisted so they CAN'T be seen.

    NEVER use this to DISPLAY a secret to a caller: a caller that shows a
    secret to a person must record that with record_access(). A corrupt/undecryptable row is skipped rather than
    raising: redaction is best-effort by nature, and one bad row must not
    turn an ordinary 500 into a second, different failure."""
    values: list[str] = []
    rows = conn.execute("SELECT ciphertext FROM secret").fetchall()
    fernet = reading_fernet(mkey_path)
    for (ciphertext,) in rows:
        try:
            values.append(fernet.decrypt(ciphertext).decode("utf-8"))
        except (InvalidToken, UnicodeDecodeError):
            continue
    return values


def all_values(conn: sqlite3.Connection) -> dict[str, tuple[str | None, bool, str | None]]:
    """Every key's (value, is_secret, type), in ONE query: what SettingsManager keeps in memory in a long-running
    process (SettingsManager.serve_from_memory). value is always None for a secret row, as in get_setting_typed()."""
    return {
        key: (None if is_secret else value, bool(is_secret), type_)
        for key, value, is_secret, type_ in conn.execute("SELECT key, value, is_secret, type FROM setting")
    }


def all_stamps(conn: sqlite3.Connection) -> dict[str, str]:
    """Every key's `updated_at`: when its value was last written or cleared. What a process records, for the
    settings it holds from when it started, so another can tell which of them changed since
    (SettingsManager.waiting_for_restart). A description or label never moves it."""
    return dict(conn.execute("SELECT key, updated_at FROM setting"))


def sync_applies(conn: sqlite3.Connection, labels: dict[str, str]) -> int:
    """Copy each declared key's label (when a change to it is used) into its row, so a process that has not booted
    the plugins (`arc settings set` from a shell) can say when a change will be used. Only rows that already exist
    (every documented key has one, see sync_descriptions) and whose label differs; changes no value and no
    `updated_at`. Returns how many rows it wrote; with nothing to change it executes no write at all."""
    if not labels:
        return 0
    have = dict(conn.execute("SELECT key, applies FROM setting"))
    changed = [(label, key) for key, label in labels.items() if key in have and have[key] != label]
    if not changed:
        return 0
    with _writing(conn):
        conn.executemany("UPDATE setting SET applies = ? WHERE key = ?", changed)
    return len(changed)


def sync_types(conn: sqlite3.Connection, types: dict[str, str]) -> int:
    """Copy each declared key's type name into its row, so a process that has not booted the plugins can refuse a
    value of the wrong type. Like sync_applies: only rows that exist and whose type differs, no value and no
    `updated_at` touched, and no write at all when nothing differs. Returns how many rows it wrote."""
    if not types:
        return 0
    have = dict(conn.execute("SELECT key, type FROM setting"))
    changed = [(name, key) for key, name in types.items() if key in have and have[key] != name]
    if not changed:
        return 0
    with _writing(conn):
        conn.executemany("UPDATE setting SET type = ? WHERE key = ?", changed)
    return len(changed)


def sync_checked(conn: sqlite3.Connection, checked: dict[str, bool]) -> int:
    """Copy whether each declared key has a format check into its row (the `checked` column), the way sync_types
    copies the type. Returns how many rows it wrote; with nothing to change it executes no write at all."""
    if not checked:
        return 0
    have = dict(conn.execute("SELECT key, checked FROM setting"))
    changed = [(1 if flag else 0, key) for key, flag in checked.items() if key in have and bool(have[key]) != flag]
    if not changed:
        return 0
    with _writing(conn):
        conn.executemany("UPDATE setting SET checked = ? WHERE key = ?", changed)
    return len(changed)


def stored_checked(conn: sqlite3.Connection, key: str) -> bool:
    """Whether a booted process recorded a format check for `key` (False for a key it never saw)."""
    row = conn.execute("SELECT checked FROM setting WHERE key = ?", (key,)).fetchone()
    return bool(row and row[0])


def stored_applies(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT applies FROM setting WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def all_secrets(conn: sqlite3.Connection, mkey_path: Path) -> dict[str, str | SecretsError]:
    """Every stored secret, decrypted, by key: the other half of what a long-running process keeps in memory. A
    secret that cannot be decrypted maps to the SecretsError reveal_secret() would raise for it, so one bad row
    does not stop the others loading and still fails the read of that key, as it always did. Nothing is
    written, and no audit row: see reveal_secret()."""
    rows = conn.execute("SELECT key, ciphertext FROM secret").fetchall()
    if not rows:
        return {}  # no master key needed for a store with no secrets, as before
    try:
        fernet = reading_fernet(mkey_path)
    except SecretsError as exc:
        return {key: exc for key, _ in rows}
    out: dict[str, str | SecretsError] = {}
    for key, ciphertext in rows:
        try:
            out[key] = fernet.decrypt(ciphertext).decode("utf-8")
        except (InvalidToken, UnicodeDecodeError):
            out[key] = SecretsError(f"Could not decrypt secret '{key}' — wrong master key, or the store is corrupt.")
    return out


def secrets_open_with(conn: sqlite3.Connection, fernet: Fernet | MultiFernet) -> bool:
    """True if EVERY stored secret decrypts with `fernet` (vacuously true for a store with none). Key
    rotation asks this before it changes anything, and again to tell a rotation that was interrupted."""
    for (ciphertext,) in conn.execute("SELECT ciphertext FROM secret"):
        try:
            fernet.decrypt(ciphertext)
        except InvalidToken:
            return False
    return True


def rekey_secrets(conn: sqlite3.Connection, old: Fernet, new: Fernet) -> int:
    """Re-encrypt every stored secret from `old` to `new` in ONE transaction and return how many there were. One that
    `new` opens already is left as it is, so this can also finish what an earlier run began.

    All or nothing: the write lock is taken first (so no other process can change a secret between reading it
    and writing it back), every row is decrypted before the first one is rewritten, and a row neither key
    can open aborts the whole thing with nothing changed. The audit columns (`updated_at`, `updated_by`) are left
    alone: the value did not change, only how it is stored."""
    reencrypted = []
    with _writing(conn):
        conn.execute("BEGIN IMMEDIATE")
        for key, ciphertext in conn.execute("SELECT key, ciphertext FROM secret").fetchall():
            try:
                new.decrypt(ciphertext)
                continue
            except InvalidToken:
                pass
            try:
                plaintext = old.decrypt(ciphertext)
            except InvalidToken as exc:
                raise SecretsError(
                    f"Could not decrypt secret '{key}' with the current master key - nothing was changed."
                ) from exc
            reencrypted.append((new.encrypt(plaintext), key))
        conn.executemany("UPDATE secret SET ciphertext = ? WHERE key = ?", reencrypted)
    _bump_write_epoch()
    return len(reencrypted)


def reveal_secret(conn: sqlite3.Connection, mkey_path: Path, key: str) -> str | None:
    """The real value, decrypted. A pure read: it writes nothing, so it is
    safe on a hot path (the system reads its own secrets with it on every
    request). Returns None for a declared-but-never-set secret (no row in
    `secret` yet).

    It does NOT write an audit row. A caller that shows the value to a
    person records that explicitly with record_access()."""
    for last in (False, True):
        row = conn.execute("SELECT ciphertext FROM secret WHERE key = ?", (key,)).fetchone()
        if row is None:
            return None
        try:
            return reading_fernet(mkey_path).decrypt(row[0]).decode("utf-8")
        except InvalidToken as exc:
            if last:  # the first time, the master key may have been changed between the two reads
                raise SecretsError(
                    f"Could not decrypt secret '{key}' — wrong master key, or the store is corrupt."
                ) from exc


def record_access(conn: sqlite3.Connection, key: str, accessed_by: str | None) -> None:
    """Append one audit row: `accessed_by` was shown the value of secret
    `key`, now. The only writer of secret_access_log. Call it from the one
    place that surfaces a secret to a person (`arc settings get --reveal`)
    — never from code that merely uses a secret."""
    with _writing(conn):
        conn.execute(
            "INSERT INTO secret_access_log(key, accessed_at, accessed_by) VALUES (?, ?, ?)",
            (key, _now(), accessed_by),
        )


def delete_key(conn: sqlite3.Connection, key: str) -> bool:
    """Clear a key's value, the way back to its default (`arc settings delete`).

    A key whose row carries a description keeps the row (and so the description and, for a secret, the fact that
    it is one): only the value and any ciphertext go, and the answer is whether there was a value to clear. A key
    without a description disappears entirely, as it always did, and the answer is whether it existed."""
    row = conn.execute("SELECT value, description FROM setting WHERE key = ?", (key,)).fetchone()
    if row is None:
        return False
    value, description = row
    if description is None:
        _bump_write_epoch()
        with _writing(conn):
            conn.execute("DELETE FROM secret WHERE key = ?", (key,))
            conn.execute("DELETE FROM setting WHERE key = ?", (key,))
        return True
    had_value = value is not None or secret_has_value(conn, key)
    if not had_value:
        return False
    _bump_write_epoch()
    with _writing(conn):
        conn.execute("DELETE FROM secret WHERE key = ?", (key,))
        conn.execute("UPDATE setting SET value = NULL, updated_at = ?, updated_by = 'delete' WHERE key = ?", (_now(), key))
    return True


def list_all(conn: sqlite3.Connection) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for key, value, is_secret_flag, description, edited, by, at, type_, applies in conn.execute(
        "SELECT key, value, is_secret, description, description_edited, description_by, description_at, type, "
        "applies FROM setting"
    ):
        out[key] = {
            "value": value,
            "is_secret": bool(is_secret_flag),
            "type": type_,
            "applies": applies,
            "description": description,
            "description_edited": bool(edited),
            "description_by": by,
            "description_at": at,
        }
    return out


def _ensure_row(conn: sqlite3.Connection, key: str) -> None:
    """A row for a key that is known (declared) but has never been set: no value, not secret. A key that already
    has a row is left alone, whatever it holds."""
    conn.execute(
        "INSERT OR IGNORE INTO setting(key, value, is_secret, updated_at, updated_by) VALUES (?, NULL, 0, ?, 'declare')",
        (key, _now()),
    )


def sync_descriptions(conn: sqlite3.Connection, docs: dict[str, str]) -> int:
    """Copy the descriptions the code declares into the store: a row for a key that has none yet, and a changed
    text for a key nobody has edited. An administrator's edit is never overwritten. Returns how many rows it wrote;
    when nothing differs it executes no statement at all, because every ARC process runs this when it starts and
    they start together. It changes no value, so it does not touch the write counter that the read caches watch."""
    if not docs:
        return 0
    have = {k: (d, bool(e)) for k, d, e in conn.execute("SELECT key, description, description_edited FROM setting")}
    now = _now()
    new = [(key, now, doc) for key, doc in docs.items() if key not in have]
    changed = [(doc, key) for key, doc in docs.items() if key in have and not have[key][1] and have[key][0] != doc]
    if not new and not changed:
        return 0
    with _writing(conn):
        conn.executemany(
            "INSERT OR IGNORE INTO setting(key, value, is_secret, updated_at, updated_by, description) "
            "VALUES (?, NULL, 0, ?, 'declare', ?)",
            new,
        )
        conn.executemany("UPDATE setting SET description = ? WHERE key = ? AND description_edited = 0", changed)
    return len(new) + len(changed)


def set_description(conn: sqlite3.Connection, key: str, text: str, by: str | None, *, create: bool = False) -> bool:
    """An administrator's description for `key`, kept with who and when. `create` adds the row first for a key that
    is declared but has never been copied in. False when there is no such key. Changes no value."""
    with _writing(conn):
        if create:
            _ensure_row(conn, key)
        cursor = conn.execute(
            "UPDATE setting SET description = ?, description_edited = 1, description_by = ?, description_at = ? "
            "WHERE key = ?",
            (text, by, _now(), key),
        )
    return cursor.rowcount == 1


def reset_description(conn: sqlite3.Connection, key: str, original: str | None, *, create: bool = False) -> bool:
    """Back to the code's text (`original`, or none when the code declares none). A plain key that then has neither
    a value nor a description has no reason to keep its row, and loses it; a secret keeps its row so that it stays
    a secret. False when there is no such key."""
    with _writing(conn):
        if create and original:
            _ensure_row(conn, key)
        cursor = conn.execute(
            "UPDATE setting SET description = ?, description_edited = 0, description_by = NULL, description_at = NULL "
            "WHERE key = ?",
            (original or None, key),
        )
        if cursor.rowcount == 1 and not original:
            conn.execute("DELETE FROM setting WHERE key = ? AND value IS NULL AND is_secret = 0 AND description IS NULL", (key,))
    return cursor.rowcount == 1


def access_log(conn: sqlite3.Connection, key: str | None = None, limit: int = 100) -> list[dict]:
    if key is not None:
        rows = conn.execute(
            "SELECT key, accessed_at, accessed_by FROM secret_access_log "
            "WHERE key = ? ORDER BY id DESC LIMIT ?",
            (key, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT key, accessed_at, accessed_by FROM secret_access_log ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [{"key": k, "accessed_at": at, "accessed_by": by} for k, at, by in rows]
