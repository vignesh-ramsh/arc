"""
arc.backup
-----------------
Backups of an ARC project: four separate, compressed, encrypted archives in one timestamped folder.

    backups/20261202T091500Z/
        db-20261202T091500Z.tar.zst.enc         the database (pg_dump custom format)
        files-20261202T091500Z.tar.zst.enc      the filer's local files
        settings-20261202T091500Z.tar.zst.enc   the settings store (secrets stay encrypted inside it),
                                                config/*.toml, arc.toml and plugins.lock
        logs-20261202T091500Z.tar.zst.enc       everything in logs/
        key.enc                                 the master key, wrapped with a passphrase (scrypt + AES-256-GCM)
        manifest.json                           what is in the folder, with a SHA-256 for every archive

With `--no-encrypt` the archives are plain `.tar.zst`. `key.enc` is written either way: the database and the
settings still hold values only the master key can read.

How an archive is made: tar -> zstd -> (AES-256-GCM, in 1 MiB frames). The first tar member is `meta.json`
(which kind of archive this is, project, arc version, and the master key's fingerprint). The AES key is derived
(HKDF-SHA256) from the master key and a random per-file salt, so no two archives share a key. Every frame
carries a flag saying whether it is the last one and is authenticated together with the file header: a
truncated file, a missing or reordered frame, trailing bytes or a flipped bit all fail to decrypt. That is also
the whole authenticity story: a file that decrypts was written by someone holding the master key. A plain
archive carries none of that - only the checksums in manifest.json, which catch corruption but not tampering -
so restoring one warns first.

The master key's fingerprint (`key_check`) is an HMAC of a fixed text under the key: it lets a restore tell
"this backup belongs to the key this site already has" from "it needs the old site's key" without trying to
decrypt, and without revealing anything about the key.

What is deliberately NOT in a backup: the code (arc/ and plugins/ are in your git repositories), runtime
state, `.venv`, and files kept in S3 or Crate (back those up on their own side).

Restore reads each archive twice: once to authenticate and check every name and size (nothing is written
anywhere but a temp file), then again to extract. Nothing is trusted before the first pass ends clean.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import struct
import tarfile
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

import zstandard
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from . import permissions, store
from .secrets import SecretsError, fernet_for_key, parse_master_key

FORMAT_VERSION = 3
MANIFEST = "manifest.json"
KEY = "key.enc"
META = "meta.json"
DATABASE = "database.dump"
STORE = "state/arc.store.db"
TOML = "state/arc.toml"
LOCK = "state/plugins.lock"
CONFIG = "config/"
FILES = "files/"
LOGS = "logs/"
SCOPES = ("db", "files", "settings", "logs")
SUFFIX = ".tar.zst"
ENCRYPTED_SUFFIX = ".enc"
STAMP_FORMAT = "%Y%m%dT%H%M%SZ"
STAMP_PATTERN = re.compile(r"\d{8}T\d{6}Z")
MIN_PASSPHRASE_LENGTH = 12

#: Settings that decide what the operator's own commands run or where files live. A settings restore treats them
#: like secrets - skipped unless `--secrets` is given - because writing them is the same as running code.
#: (A booted kernel knows more of them; these are the ones declared by arc itself and the filer.)
OPERATOR_ONLY_KEYS = frozenset(
    {"restart_command", "lineup_queues", "gateway_workers", "lineup_workers", "filer_spool_dir", "filer_local_root"}
)

_MAGIC = b"ARCBAK3\n"
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_HEADER_LENGTH = len(_MAGIC) + 16 + 16  # magic, file salt, key check
_FRAME = struct.Struct(">BI")  # last-frame flag, ciphertext length
_PLAINTEXT_FRAME = 1024 * 1024
_MAX_FRAME = _PLAINTEXT_FRAME + 16
_MAX_META = 1024 * 1024
_CHUNK = 1024 * 1024
_DATA_INFO = b"arc-backup-data-v3"
_CHECK_INFO = b"arc-backup-key-check-v3"

_SCRYPT = {"n": 2**15, "r": 8, "p": 1}  # ~32 MiB and ~0.1 s: costly to guess, instant to use
_SCRYPT_LIMITS = {"n": (2**14, 2**20), "r": (1, 16), "p": (1, 4)}  # what a restore will accept from a file
_KEY_AAD = b"arc-backup-key-v1"


class BackupError(RuntimeError):
    """The backup or restore cannot proceed, with a message saying why."""


class WrongKeyError(BackupError):
    """The master key given is not the one this backup was made with."""


class NeedsKeyError(BackupError):
    """The archive is encrypted and no master key was given."""


# --------------------------------------------------------------------------- #
# keys
# --------------------------------------------------------------------------- #
def key_check(master_key: str) -> str:
    """A fingerprint of the master key (32 hex characters): equal for the same key, useless for finding it."""
    raw = bytes.fromhex(parse_master_key(master_key))
    return hmac.new(raw, _CHECK_INFO, hashlib.sha256).hexdigest()[:32]


def _data_key(master_key: str, salt: bytes) -> bytes:
    raw = bytes.fromhex(parse_master_key(master_key))
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=_DATA_INFO).derive(raw)


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def seal_key(master_key: str, passphrase: str) -> bytes:
    """`master_key` (the text of .arc/arc.mkey) encrypted so only `passphrase` opens it."""
    salt, nonce = os.urandom(16), os.urandom(12)
    derived = Scrypt(salt=salt, length=32, **_SCRYPT).derive(passphrase.encode("utf-8"))
    sealed = AESGCM(derived).encrypt(nonce, master_key.encode("utf-8"), _KEY_AAD)
    return json.dumps(
        {"v": 1, "kdf": "scrypt", **_SCRYPT, "salt": _b64(salt), "nonce": _b64(nonce), "ct": _b64(sealed)}
    ).encode("ascii")


def open_key(blob: bytes, passphrase: str) -> str:
    """The master key text, or BackupError for a wrong passphrase / a damaged or hostile blob."""
    try:
        doc = json.loads(blob)
        params = {k: int(doc[k]) for k in _SCRYPT}
        salt, nonce, sealed = (base64.b64decode(doc[k]) for k in ("salt", "nonce", "ct"))
        if doc["v"] != 1 or doc["kdf"] != "scrypt":
            raise ValueError("unknown key format")
    except (ValueError, KeyError, TypeError) as exc:
        raise BackupError(f"the master key file is unreadable ({exc})") from exc
    for name, (low, high) in _SCRYPT_LIMITS.items():
        if not low <= params[name] <= high:  # a hostile file must not be able to make us allocate gigabytes
            raise BackupError(f"the master key file asks for scrypt {name}={params[name]}, outside {low}..{high}")
    derived = Scrypt(salt=salt, length=32, **params).derive(passphrase.encode("utf-8"))
    try:
        text = AESGCM(derived).decrypt(nonce, sealed, _KEY_AAD).decode("utf-8")
    except InvalidTag:
        raise BackupError("wrong passphrase, or the master key file was altered") from None
    try:
        return parse_master_key(text)
    except SecretsError as exc:
        raise BackupError("the master key file opens, but what is inside is not a master key") from exc


def check_passphrase(passphrase: str) -> None:
    if len(passphrase) < MIN_PASSPHRASE_LENGTH:
        raise BackupError(
            f"the passphrase must be at least {MIN_PASSPHRASE_LENGTH} characters: it is the only thing "
            f"protecting the master key in a file that will sit on other machines"
        )


# --------------------------------------------------------------------------- #
# the encrypted stream: AES-256-GCM in frames
# --------------------------------------------------------------------------- #
class _EncryptWriter:
    """A write-only file that encrypts what it is given. `finish()` writes the last frame; without it the file
    is rejected on restore as truncated."""

    def __init__(self, raw: BinaryIO, master_key: str) -> None:
        salt = os.urandom(16)
        self._header = _MAGIC + salt + bytes.fromhex(key_check(master_key))
        raw.write(self._header)
        self._raw, self._aead = raw, AESGCM(_data_key(master_key, salt))
        self._buffer, self._counter, self._finished = bytearray(), 0, False

    def write(self, data: bytes) -> int:
        self._buffer.extend(data)
        while len(self._buffer) > _PLAINTEXT_FRAME:  # always keeps something back for the final frame
            self._emit(bytes(self._buffer[:_PLAINTEXT_FRAME]), final=False)
            del self._buffer[:_PLAINTEXT_FRAME]
        return len(data)

    def flush(self) -> None:  # the compressor flushes its sink; frames go out when they fill
        pass

    def finish(self) -> None:
        if not self._finished:
            self._emit(bytes(self._buffer), final=True)
            self._buffer.clear()
            self._finished = True

    def _emit(self, plaintext: bytes, *, final: bool) -> None:
        if self._counter >= 2**32:
            raise BackupError("the archive is too large to encrypt in one file")
        nonce = self._counter.to_bytes(12, "big")
        self._counter += 1
        sealed = self._aead.encrypt(nonce, plaintext, self._header + (b"\x01" if final else b"\x00"))
        self._raw.write(_FRAME.pack(1 if final else 0, len(sealed)))
        self._raw.write(sealed)


class _DecryptReader:
    """A read-only file over an encrypted archive. Raises WrongKeyError for another master key, and BackupError
    for anything that is not exactly what a writer produced: a damaged frame, a truncated file, bytes after the
    last frame."""

    def __init__(self, raw: BinaryIO, master_key: str) -> None:
        header = raw.read(_HEADER_LENGTH)
        if len(header) != _HEADER_LENGTH or not header.startswith(_MAGIC):
            raise BackupError("this is not an arc backup file")
        salt, stored_check = header[len(_MAGIC) : len(_MAGIC) + 16], header[len(_MAGIC) + 16 :]
        if stored_check.hex() != key_check(master_key):
            raise WrongKeyError("this backup was made with a different master key")
        self._header, self._raw = header, raw
        self._aead = AESGCM(_data_key(master_key, salt))
        self._pending, self._counter, self._done = b"", 0, False

    def read(self, size: int = -1) -> bytes:
        while (size < 0 or len(self._pending) < size) and not self._done:
            self._next_frame()
        if size < 0:
            data, self._pending = self._pending, b""
        else:
            data, self._pending = self._pending[:size], self._pending[size:]
        return data

    def readable(self) -> bool:
        return True

    def _next_frame(self) -> None:
        head = self._raw.read(_FRAME.size)
        if len(head) != _FRAME.size:
            raise BackupError("this backup file is truncated")
        flag, length = _FRAME.unpack(head)
        if flag not in (0, 1) or length < 16 or length > _MAX_FRAME:
            raise BackupError("this backup file is damaged (bad frame)")
        sealed = self._raw.read(length)
        if len(sealed) != length:
            raise BackupError("this backup file is truncated")
        nonce = self._counter.to_bytes(12, "big")
        self._counter += 1
        try:
            plaintext = self._aead.decrypt(nonce, sealed, self._header + bytes([flag]))
        except InvalidTag:
            raise BackupError("this backup file is damaged or was altered (a frame failed authentication)") from None
        self._pending += plaintext
        if flag == 1:
            if self._raw.read(1):
                raise BackupError("this backup file has data after its last frame")
            self._done = True


# --------------------------------------------------------------------------- #
# writing
# --------------------------------------------------------------------------- #
class _Reader:
    """Reads exactly `size` bytes of a file (padding with zeros / cutting off if it changed while
    being backed up, so the tar stays well-formed)."""

    def __init__(self, handle: BinaryIO, size: int) -> None:
        self._handle, self._left, self.short = handle, size, False

    def read(self, n: int = -1) -> bytes:
        n = self._left if n is None or n < 0 else min(n, self._left)
        data = self._handle.read(n)
        if len(data) < n:  # the file shrank under us
            self.short = True
            data += b"\0" * (n - len(data))
        self._left -= len(data)
        return data

    def grew(self) -> bool:
        return bool(self._handle.read(1))


@dataclass
class FileRoot:
    """A directory of files to include. `relative` is its path inside the project, or None when it lives
    elsewhere. Informational: a restore puts the files where THIS site keeps them."""

    label: str
    path: Path
    relative: str | None = None


@dataclass
class _Writer:
    tar: tarfile.TarFile
    members: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def add_bytes(self, name: str, data: bytes) -> None:
        info = tarfile.TarInfo(name)
        info.size, info.mode, info.mtime = len(data), 0o600, int(datetime.now(UTC).timestamp())
        self.tar.addfile(info, _BytesSource(data))
        self.members[name] = len(data)

    def add_file(self, name: str, path: Path, *, growing: bool = False) -> int:
        """`growing`: a log. That lines are added while it is read is no reason for a warning."""
        with open(path, "rb") as handle:
            stat_result = os.fstat(handle.fileno())  # of the file that was opened, whatever its name is by now
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = stat_result.st_size, stat_result.st_mode & 0o777, int(stat_result.st_mtime)
            reader = _Reader(handle, stat_result.st_size)
            self.tar.addfile(info, reader)
            changed = reader.short or reader.grew()
        if changed and not growing:
            self.warnings.append(f"{path} changed while it was being backed up; the copy may be incomplete")
        self.members[name] = stat_result.st_size
        return stat_result.st_size


class _BytesSource:
    def __init__(self, data: bytes) -> None:
        self._data, self._at = data, 0

    def read(self, n: int = -1) -> bytes:
        n = len(self._data) - self._at if n is None or n < 0 else n
        chunk = self._data[self._at : self._at + n]
        self._at += len(chunk)
        return chunk


@contextmanager
def _create_archive(path: Path, master_key: str, *, encrypt: bool) -> Iterator[_Writer]:
    """One archive file, written 0600, never over an existing file: tar -> zstd -> (encryption)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as raw:
        sink: Any = _EncryptWriter(raw, master_key) if encrypt else raw
        # write_checksum: zstd then detects accidental corruption by itself, which is all a plain archive has
        with zstandard.ZstdCompressor(level=3, write_checksum=True).stream_writer(sink, closefd=False) as compressed:
            with tarfile.open(fileobj=compressed, mode="w|", format=tarfile.PAX_FORMAT) as tar:
                yield _Writer(tar)
        if encrypt:
            sink.finish()
        raw.flush()
        os.fsync(raw.fileno())


def _snapshot_store(source: Path, destination: Path) -> None:
    """A consistent copy of the SQLite settings store: the backup API reads a snapshot even while
    another process writes, where copying the file could miss what is still in the -wal file."""
    src = sqlite3.connect(source)  # read-write on purpose: a WAL-mode database needs its -shm file even to be read
    try:
        dst = sqlite3.connect(destination)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def _newest_first(logs: Path) -> list[Path]:
    """The log files, newest first. A rotation renames x to x.1 and x.1 to x.2: read in this order, a file renamed
    meanwhile may be in the backup twice, but never missing."""
    found = []
    for path in logs.rglob("*"):
        try:
            if path.is_file() and not path.is_symlink() and path.name != ".gitkeep":
                found.append((path.stat().st_mtime, path))
        except FileNotFoundError:
            continue
    return [path for _, path in sorted(found, reverse=True)]


def archive_name(kind: str, stamp: str, *, encrypted: bool) -> str:
    return f"{kind}-{stamp}{SUFFIX}{ENCRYPTED_SUFFIX if encrypted else ''}"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _meta(kind: str, *, check: str, project_name: str, arc_version: str, created_at: str, **extra: Any) -> bytes:
    return json.dumps(
        {
            "format": FORMAT_VERSION,
            "kind": kind,
            "key_check": check,
            "project": project_name,
            "arc_version": arc_version,
            "created_at": created_at,
            **extra,
        },
        indent=2,
    ).encode("utf-8")


def create(
    project_root: Path,
    out_base: Path,
    *,
    scopes: Sequence[str],
    passphrase: str,
    encrypt: bool = True,
    project_name: str,
    arc_version: str,
    plugins: dict[str, str] | None = None,
    dump_database: Callable[[Path], None] | None = None,
    database_name: str | None = None,
    file_roots: Sequence[FileRoot] = (),
    when: datetime | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Write the backup into a new timestamped folder under `out_base` and return (that folder, its manifest).
    The folder appears all at once (it is built under a hidden name and renamed), so a failure leaves no
    half-written backup; an existing folder is never touched."""
    check_passphrase(passphrase)
    unknown = [scope for scope in scopes if scope not in SCOPES]
    if unknown or not scopes:
        raise BackupError(f"choose what to back up from {', '.join(SCOPES)}")
    if "db" in scopes and dump_database is None:
        raise BackupError("there is no database to back up (pgdb_dsn is not set)")
    arc_dir = project_root / ".arc"
    mkey_path, store_path = arc_dir / "arc.mkey", arc_dir / "arc.store.db"
    if not mkey_path.exists() or not store_path.exists():
        raise BackupError(f"{arc_dir} has no arc.mkey / arc.store.db - is this an ARC project?")
    master_key = parse_master_key(mkey_path.read_text())
    check = key_check(master_key)

    moment = when or datetime.now(UTC)
    stamp = moment.strftime(STAMP_FORMAT)
    created_at = moment.isoformat(timespec="seconds")
    final = out_base / stamp
    if final.exists():
        raise BackupError(f"{final} already exists; backups are never overwritten")
    permissions.create_private_dir(out_base)
    work = out_base / f".{stamp}.partial"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(mode=permissions.PRIVATE_DIR_MODE)
    common = {"check": check, "project_name": project_name, "arc_version": arc_version, "created_at": created_at}
    archives: dict[str, dict[str, Any]] = {}
    summaries: list[dict[str, Any]] = []
    warnings: list[str] = []
    try:
        if "db" in scopes:  # first: see the module docstring on ordering
            assert dump_database is not None
            path = work / archive_name("db", stamp, encrypted=encrypt)
            with _create_archive(path, master_key, encrypt=encrypt) as writer:
                writer.add_bytes(META, _meta("db", database_name=database_name, **common))
                with tempfile.TemporaryDirectory(dir=work, prefix=".dump-") as dump_dir:
                    dump_path = Path(dump_dir) / DATABASE
                    dump_database(dump_path)
                    writer.add_file(DATABASE, dump_path)
                    dump_path.unlink()  # a large dump need not sit in two places at once
            archives[path.name] = {"kind": "db"}
        if "files" in scopes:  # after the dump, so every row in it has its file
            path = work / archive_name("files", stamp, encrypted=encrypt)
            with _create_archive(path, master_key, encrypt=encrypt) as writer:
                writer.add_bytes(
                    META,
                    _meta("files", roots=[{"label": r.label, "relative": r.relative} for r in file_roots], **common),
                )
                for root in file_roots:
                    count = total = 0
                    if root.path.is_dir():
                        for item in sorted(p for p in root.path.rglob("*") if p.is_file() and not p.is_symlink()):
                            writer.add_file(f"{FILES}{root.label}/{item.relative_to(root.path).as_posix()}", item)
                            count, total = count + 1, total + item.stat().st_size
                    summaries.append({"label": root.label, "relative": root.relative, "files": count, "bytes": total})
            warnings += writer.warnings
            archives[path.name] = {"kind": "files"}
        if "settings" in scopes:
            path = work / archive_name("settings", stamp, encrypted=encrypt)
            with _create_archive(path, master_key, encrypt=encrypt) as writer:
                writer.add_bytes(META, _meta("settings", **common))
                with tempfile.TemporaryDirectory(dir=work, prefix=".store-") as store_dir:
                    snapshot = Path(store_dir) / "arc.store.db"
                    _snapshot_store(store_path, snapshot)
                    writer.add_file(STORE, snapshot)
                for name, source in ((TOML, arc_dir / "arc.toml"), (LOCK, arc_dir / "plugins.lock")):
                    if source.exists():
                        writer.add_file(name, source)
                config_dir = project_root / "config"
                if config_dir.is_dir():
                    for item in sorted(p for p in config_dir.rglob("*") if p.is_file() and not p.is_symlink()):
                        writer.add_file(CONFIG + item.relative_to(config_dir).as_posix(), item)
            warnings += writer.warnings
            archives[path.name] = {"kind": "settings"}
        log_summary = {"files": 0, "bytes": 0}
        if "logs" in scopes:
            path = work / archive_name("logs", stamp, encrypted=encrypt)
            with _create_archive(path, master_key, encrypt=encrypt) as writer:
                writer.add_bytes(META, _meta("logs", **common))
                for item in _newest_first(project_root / "logs"):
                    try:
                        size = writer.add_file(LOGS + item.relative_to(project_root / "logs").as_posix(), item, growing=True)
                    except FileNotFoundError:
                        continue  # the oldest one, dropped by a rotation meanwhile
                    log_summary = {"files": log_summary["files"] + 1, "bytes": log_summary["bytes"] + size}
            archives[path.name] = {"kind": "logs"}
        for name, record in archives.items():
            record["size"] = (work / name).stat().st_size
            record["sha256"] = _sha256(work / name)
        permissions.write_private_file(work / KEY, seal_key(master_key, passphrase).decode("ascii"))
        manifest = {
            "format": FORMAT_VERSION,
            "created_at": created_at,
            "project": project_name,
            "arc_version": arc_version,
            "plugins": plugins or {},
            "encrypted": encrypt,
            "key_check": check,
            "key_file": KEY,
            "archives": archives,
            "database": {"included": "db" in scopes, "name": database_name},
            "files": summaries,
            "logs": log_summary,
            "warnings": warnings,
        }
        permissions.write_private_file(work / MANIFEST, json.dumps(manifest, indent=2))
        os.replace(work, final)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    return final, manifest


def prune(directory: Path, keep: int, *, written: Path) -> tuple[list[Path], list[Path]]:
    """Delete all but the newest `keep` backups of one project in `directory` (by name: the timestamp sorts).
    `written`, the backup just made, says which project: several may share the folder, and only backups whose manifest
    has the same project name AND the same master key are counted or touched; `written` itself never is. Returns what
    was deleted, and this project's backups made with another master key: those are left for a person to delete, since
    a restore from them needs a key that this project no longer has."""
    own = read_manifest(written) or {}
    found, other_key = [], []
    for path in sorted(p for p in directory.iterdir() if p.is_dir() and STAMP_PATTERN.fullmatch(p.name)):
        manifest = read_manifest(path)
        if manifest is None or not own or manifest.get("project") != own.get("project"):
            continue
        (found if manifest.get("key_check") == own.get("key_check") else other_key).append(path)
    doomed = [p for p in found[: max(0, len(found) - keep)] if p.name != written.name]
    for path in doomed:
        shutil.rmtree(path)
    return doomed, other_key


def add_lines(path: Path, lines: list[str]) -> None:
    """Add `lines` to the end of a text file (created if there is none), each on a line of its own even when the last
    line there has no line break yet."""
    text = path.read_text() if path.exists() else ""
    with path.open("a") as handle:
        handle.write(("\n" if lines and text and not text.endswith("\n") else "") + "".join(line + "\n" for line in lines))


def ensure_gitignored(project_root: Path, directory: Path) -> bool:
    """A backup holds business data: make sure git cannot pick it up by accident. If the project has
    a .gitignore that does not already cover `directory`, append it. True if it did."""
    gitignore = project_root / ".gitignore"
    if not gitignore.exists():
        return False
    try:
        relative = directory.resolve().relative_to(project_root.resolve()).as_posix()
    except ValueError:
        return False  # outside the project: git cannot see it
    lines = {line.strip() for line in gitignore.read_text().splitlines()}
    if {relative, relative + "/", relative + "/*", "/" + relative, "/" + relative + "/"} & lines:
        return False
    add_lines(gitignore, [f"{relative}/*"])
    return True


# --------------------------------------------------------------------------- #
# reading
# --------------------------------------------------------------------------- #
def _check_name(name: str) -> None:
    parts = name.split("/")
    if name.startswith("/") or ".." in parts or "" in parts or "\\" in name or "\0" in name:
        raise BackupError(f"the backup contains an unsafe path {name!r}; refusing to read it")


@contextmanager
def _reading(path: Path, master_key: str | None) -> Iterator[tarfile.TarFile]:
    """The tar inside `path`, read as a stream, with encryption and compression undone. On a normal exit
    everything after the last member is read too, which is what checks an encrypted file's last frame."""
    try:
        raw = open(path, "rb")  # noqa: SIM115 - closed in the finally below
    except OSError as exc:
        raise BackupError(f"cannot read {path}: {exc}") from exc
    try:
        head = raw.read(len(_MAGIC))
        raw.seek(0)
        source: Any
        if head == _MAGIC:
            if master_key is None:
                raise NeedsKeyError(f"{path.name} is encrypted: the master key is needed to read it")
            source = _DecryptReader(raw, master_key)
        elif head[:4] == _ZSTD_MAGIC:
            source = raw
        else:
            raise BackupError(f"{path.name} is not an arc backup file (backups made by older versions are not supported)")
        try:
            with zstandard.ZstdDecompressor().stream_reader(source, read_across_frames=True) as stream:
                with tarfile.open(fileobj=stream, mode="r|") as tar:
                    yield tar
                while stream.read(_CHUNK):
                    pass
        except (tarfile.TarError, zstandard.ZstdError, EOFError) as exc:
            raise BackupError(f"{path.name} is damaged ({exc})") from exc
    finally:
        raw.close()


@dataclass
class ArchiveInfo:
    path: Path
    encrypted: bool
    key_check: str


def _load_meta(tar: tarfile.TarFile, member: tarfile.TarInfo, path: Path) -> dict[str, Any]:
    if member.name != META or member.size > _MAX_META:
        raise BackupError(f"{path.name} does not start with {META}: it is not an arc backup")
    handle = tar.extractfile(member)
    try:
        meta = json.loads(handle.read() if handle else b"")
    except ValueError as exc:
        raise BackupError(f"{path.name} has an unreadable {META}") from exc
    if not isinstance(meta, dict) or meta.get("format") != FORMAT_VERSION:
        raise BackupError(f"{path.name} is format {meta.get('format') if isinstance(meta, dict) else '?'}; this arc reads format {FORMAT_VERSION}")
    if not isinstance(meta.get("key_check"), str) or not re.fullmatch(r"[0-9a-f]{32}", meta["key_check"]):
        raise BackupError(f"{path.name} has no usable key fingerprint")
    return meta


def inspect(path: Path) -> ArchiveInfo:
    """Whether the archive is encrypted and which master key made it - without any key. For a plain archive
    this reads its first member; for an encrypted one, its header."""
    try:
        with open(path, "rb") as raw:
            head = raw.read(_HEADER_LENGTH)
    except OSError as exc:
        raise BackupError(f"cannot read {path}: {exc}") from exc
    if head.startswith(_MAGIC):
        if len(head) != _HEADER_LENGTH:
            raise BackupError(f"{path.name} is truncated")
        return ArchiveInfo(path, True, head[len(_MAGIC) + 16 :].hex())
    if head[:4] != _ZSTD_MAGIC:
        raise BackupError(f"{path.name} is not an arc backup file (backups made by older versions are not supported)")
    try:
        with _reading(path, None) as tar:
            member = tar.next()
            if member is None:
                raise BackupError(f"{path.name} is empty")
            meta = _load_meta(tar, member, path)
            return ArchiveInfo(path, False, meta["key_check"])
    except (tarfile.TarError, zstandard.ZstdError) as exc:
        raise BackupError(f"{path.name} is damaged ({exc})") from exc


_ALLOWED = {
    "db": lambda name: name == DATABASE,
    "files": lambda name: name.startswith(FILES) and name.count("/") >= 2,
    "settings": lambda name: name in (STORE, TOML, LOCK) or name.startswith(CONFIG),
    "logs": lambda name: name.startswith(LOGS) and name != LOGS,
}


@dataclass
class Scan:
    meta: dict[str, Any]
    members: dict[str, int]


def scan(path: Path, master_key: str | None, *, kind: str) -> Scan:
    """The authentication pass: read the whole archive, change nothing. Raises if it is not a `kind` archive, is
    damaged, truncated or altered (encrypted ones), has an unsafe or unexpected member, or needs a key it was
    not given. Returns what is inside."""
    members: dict[str, int] = {}
    meta: dict[str, Any] | None = None
    with _reading(path, master_key) as tar:
        for member in tar:
            if meta is None:
                meta = _load_meta(tar, member, path)
                if meta.get("kind") != kind:
                    raise BackupError(f"{path.name} is a {meta.get('kind')!r} backup, not a {kind!r} one")
                continue
            _check_name(member.name)
            if not member.isreg():
                raise BackupError(f"{member.name} in {path.name} is not a regular file")
            if member.name in members or not _ALLOWED[kind](member.name):
                raise BackupError(f"{path.name} holds an unexpected member {member.name!r}")
            members[member.name] = member.size
    if meta is None:
        raise BackupError(f"{path.name} is empty")
    if kind == "db" and DATABASE not in members:
        raise BackupError(f"{path.name} holds no database dump")
    if kind == "settings" and STORE not in members:
        raise BackupError(f"{path.name} holds no settings store")
    return Scan(meta, members)


def manifest_problem(path: Path) -> str | None:
    """If a manifest.json sits beside `path` and lists it, whether its recorded size and SHA-256 still match.
    None when they do, or when there is nothing to compare."""
    try:
        record = json.loads((path.parent / MANIFEST).read_text())["archives"][path.name]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if path.stat().st_size != record.get("size") or _sha256(path) != record.get("sha256"):
        return f"{path.name} does not match {MANIFEST}: it was changed or damaged after it was written"
    return None


def read_manifest(folder: Path) -> dict[str, Any] | None:
    try:
        manifest = json.loads((folder / MANIFEST).read_text())
    except (OSError, ValueError):
        return None
    return manifest if isinstance(manifest, dict) else None


def _make_dirs(path: Path, file_mode: int) -> None:
    """Create `path` and its missing parents with the permissions module's modes (0700 for a private
    file, 0750 for a group-readable one), not whatever the umask leaves."""
    dir_mode = permissions.PRIVATE_DIR_MODE if file_mode == permissions.PRIVATE_FILE_MODE else permissions.SHARED_DIR_MODE
    missing = []
    while not path.exists():
        missing.append(path)
        path = path.parent
    for directory in reversed(missing):
        permissions.create_private_dir(directory, dir_mode)


def _write_member(tar: tarfile.TarFile, member: tarfile.TarInfo, dest: Path, mode: int) -> None:
    source = tar.extractfile(member)
    _make_dirs(dest.parent, mode)
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "wb") as out:
        if source is not None:
            shutil.copyfileobj(source, out, _CHUNK)
    os.chmod(dest, mode)


def extract_database(path: Path, master_key: str | None, dest_dir: Path) -> Path:
    """Write the dump to `dest_dir/database.dump` (0600) and return that path."""
    dest = dest_dir / DATABASE
    with _reading(path, master_key) as tar:
        for member in tar:
            if member.name == DATABASE:
                _write_member(tar, member, dest, permissions.PRIVATE_FILE_MODE)
    return dest


@dataclass
class FilesResult:
    written: int = 0
    skipped: int = 0
    roots: dict[str, Path] = field(default_factory=dict)


def extract_files(
    path: Path, master_key: str | None, destination: Callable[[str], Path], *, overwrite: bool
) -> FilesResult:
    """Put each file set back under `destination(label)`. A file that already exists is left alone unless
    `overwrite`. Names were checked by scan(); the destination is also re-checked so nothing lands outside it."""
    result = FilesResult()
    with _reading(path, master_key) as tar:
        for member in tar:
            if not member.name.startswith(FILES):
                continue
            label, _, relative = member.name[len(FILES) :].partition("/")
            if not re.fullmatch(r"[A-Za-z0-9._-]+", label):
                raise BackupError(f"the backup has a file set with an unusable name {label!r}")
            base = destination(label)
            target = (base / relative).resolve()
            if base.resolve() not in target.parents:
                raise BackupError(f"{member.name} would be restored outside {base}; refusing")
            result.roots[label] = base
            if target.exists() and not overwrite:
                result.skipped += 1
                continue
            _write_member(tar, member, target, permissions.SHARED_FILE_MODE)
            result.written += 1
    return result


def extract_logs(path: Path, master_key: str | None, dest_dir: Path) -> int:
    """Write the log files under `dest_dir` and return how many. Names were checked by scan()."""
    written = 0
    with _reading(path, master_key) as tar:
        for member in tar:
            if member.name.startswith(LOGS):
                _write_member(tar, member, dest_dir / member.name[len(LOGS) :], permissions.SHARED_FILE_MODE)
                written += 1
    return written


@dataclass
class SettingsSnapshot:
    work: Path
    store: Path
    config: dict[str, Path] = field(default_factory=dict)


def extract_settings(path: Path, master_key: str | None, work: Path) -> SettingsSnapshot:
    """Unpack the settings archive into `work` (a private temp folder) for apply_settings to read."""
    snapshot = SettingsSnapshot(work=work, store=work / "arc.store.db")
    with _reading(path, master_key) as tar:
        for member in tar:
            if member.name == STORE:
                _write_member(tar, member, snapshot.store, permissions.PRIVATE_FILE_MODE)
            elif member.name.startswith(CONFIG):
                dest = work / "config" / member.name[len(CONFIG) :]
                _write_member(tar, member, dest, permissions.SHARED_FILE_MODE)
                snapshot.config[member.name[len(CONFIG) :]] = dest
    return snapshot


def _normalise(key: str) -> str:
    return key.strip().lower().replace("-", "_")


@dataclass
class SettingsReport:
    applied: list[str] = field(default_factory=list)
    secrets_applied: list[str] = field(default_factory=list)
    skipped_protected: list[str] = field(default_factory=list)  #: secrets / operator-only left as they are
    skipped_excluded: list[str] = field(default_factory=list)
    config_written: list[str] = field(default_factory=list)


def apply_settings(
    snapshot: SettingsSnapshot,
    *,
    arc_dir: Path,
    project_root: Path,
    source_key: str | None,
    include_secrets: bool,
    exclude: Sequence[str] = (),
    write: bool = True,
) -> SettingsReport:
    """Merge a backup's settings into this project: a key in the backup overwrites the same key here, a key only
    here is left alone. Secrets and operator-only settings are skipped unless `include_secrets`; `exclude` skips
    any named key even then. A restored secret is decrypted with the backup's key (`source_key`) and stored
    under THIS project's key, so it works whichever key the project ends up with. config/*.toml overlays are
    written over this project's. arc.toml and plugins.lock are not touched: they say which project this is and
    which plugins its code has. `write=False` only reports what would change."""
    skip = {_normalise(key) for key in exclude}
    report = SettingsReport()
    source = sqlite3.connect(f"file:{snapshot.store}?mode=ro", uri=True)
    try:
        rows = source.execute(
            "SELECT s.key, s.value, s.is_secret, s.type, s.description, c.ciphertext "
            "FROM setting s LEFT JOIN secret c ON c.key = s.key ORDER BY s.key"
        ).fetchall()
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"the settings store in the backup is unreadable ({exc})") from exc
    finally:
        source.close()
    conn = store.open_db(arc_dir / "arc.store.db") if write else None
    mkey_path = arc_dir / "arc.mkey"
    source_fernet = fernet_for_key(source_key) if source_key else None
    for key, value, is_secret, type_, description, ciphertext in rows:
        protected = bool(is_secret) or key in OPERATOR_ONLY_KEYS
        if _normalise(key) in skip:
            report.skipped_excluded.append(key)
            continue
        if protected and not include_secrets:
            report.skipped_protected.append(key)
            continue
        if is_secret:
            if ciphertext is None:  # declared, never given a value
                continue
            if source_fernet is None:
                raise NeedsKeyError("the backup's master key is needed to restore its secrets")
            try:
                plaintext = source_fernet.decrypt(ciphertext).decode("utf-8")
            except Exception as exc:  # noqa: BLE001 - InvalidToken or a bad row: the key is not this backup's
                raise WrongKeyError(f"secret {key!r} in the backup does not open with the master key given") from exc
            if conn is not None:
                store.set_secret(conn, mkey_path, key, plaintext, "restore", type_=type_, description=description)
            report.secrets_applied.append(key)
            continue
        if value is None:
            continue
        if conn is not None:
            store.set_plain(conn, key, value, "restore", type_=type_, description=description)
        report.applied.append(key)
    for name, source_path in sorted(snapshot.config.items()):
        if write:
            dest = project_root / "config" / name
            _make_dirs(dest.parent, permissions.SHARED_FILE_MODE)
            shutil.copyfile(source_path, dest)
            os.chmod(dest, permissions.SHARED_FILE_MODE)
        report.config_written.append(name)
    return report
