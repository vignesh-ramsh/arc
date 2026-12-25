"""
arc._services_file
------------------
`config/services.toml`: which servers plugins may call. Read by arc.http and the connection guard.

    [services]                                # on this machine or the private network; a plugin calls one by its name
    reports = "http://127.0.0.1:4200"
    legacy  = "tcp://10.0.0.5:3306"

    [outside]                                 # empty or left out: every public site
    allowed = ["api.stripe.com", "*.example.com"]

A saved change is used within about a second, in every running process, without a restart: whoever asks (`current()`) has
the file's date looked at first, at most once a second. A file with a mistake in it changes nothing in a running process,
which goes on with the last one that was right; a process that starts with one allows nothing the file could name. Either
way the mistake is in `logs/system.jsonl` and in `arc doctor`.

It is a file on the server, not a setting: a web login, even a Superuser's, must not be able to open the private network.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import tomllib
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit

FILE = "config/services.toml"

TEMPLATE = """\
# Which other servers plugins may call. A saved change is used within a second or two, no restart needed.
# `arc doctor` says whether this file is right. More: arc-kernel.MD, 4.8.

# Your own services, on this machine or the private network. A plugin calls one by its name:
#     await arc.http.service("reports").get("/monthly")
# tcp:// is for anything that is not a web server: the plugin connects with its own package.
[services]
# reports = "http://127.0.0.1:4200"
# legacy = "tcp://10.0.0.5:3306"

# The only outside sites plugins may call, such as ["api.stripe.com", "*.example.com"]. Empty: every public site.
[outside]
allowed = []
"""

_logger = logging.getLogger("arc.guard")

_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
_HOST = re.compile(r"(\*\.)?[a-z0-9_]([a-z0-9_.-]*[a-z0-9_])?|[0-9a-f:]+")
_LOOK_AGAIN_SECONDS = 1.0
_SETTLED_SECONDS = 0.2  # a file changed less than this ago may still be being written


class ServicesFileError(ValueError):
    """The file can't be used. The message says why, for whoever edits it."""


class Listed(NamedTuple):
    services: dict[str, str]  # name -> address
    outside: frozenset[str]  # empty: every public site


NOTHING = Listed({}, frozenset())

_path: Path | None = None
_listed: Listed | None = NOTHING  # None: there is a file and it was never right
_problem: str | None = None
_seen: tuple | None = None  # what the file looked like when it was read; None: no file
_missing = 0
_looked = 0.0
_lock = threading.Lock()


def parse(text: str) -> Listed:
    """The content of the file. Raises ServicesFileError."""
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise _wrong(str(exc)) from exc
    _only(document, "", ("services", "outside"))
    services = _table(document, "services")
    outside = _table(document, "outside")
    _only(outside, "[outside] ", ("allowed",))
    for name, address in services.items():
        if problem := _service_problem(name, address):
            raise _wrong(f"[services] {name}: {problem}")
    allowed = outside.get("allowed", [])
    if not isinstance(allowed, list) or not all(isinstance(host, str) for host in allowed):
        raise _wrong('[outside] allowed must be a list, such as ["api.example.com"]')
    hosts = frozenset(host.strip().lower().rstrip(".") for host in allowed)
    for host in hosts:
        if not _HOST.fullmatch(host):
            raise _wrong(
                f"[outside] allowed: {host!r} is not a site name such as api.example.com or *.example.com (no http://, "
                f"port or path)"
            )
    return Listed({name: address.strip().rstrip("/") for name, address in services.items()}, hosts)


def _wrong(problem: str) -> ServicesFileError:
    return ServicesFileError(f"{FILE}: {problem}")


def _only(table: dict[str, Any], where: str, known: tuple[str, ...]) -> None:
    for name in table:
        if name not in known:
            raise _wrong(f"{where}{name!r} is not known here, only {' and '.join(known)}")


def _table(document: dict[str, Any], name: str) -> dict[str, Any]:
    table = document.get(name, {})
    if not isinstance(table, dict):
        raise _wrong(f"{name} must be a table: a line [{name}] with its entries below")
    return table


def _service_problem(name: str, address: Any) -> str | None:
    if not _NAME.fullmatch(name):
        return "the name may hold lowercase letters, digits, - and _"
    if not isinstance(address, str):
        return 'the address must be text, such as "http://127.0.0.1:4200"'
    try:
        parts = urlsplit(address.strip())
        port = parts.port
    except ValueError:
        return "this is not an address"
    if parts.scheme not in ("http", "https", "tcp") or not parts.hostname:
        return "the address must start with http://, https:// or tcp://"
    if parts.scheme == "tcp" and port is None:
        return "a tcp:// address needs a port"
    if parts.username or parts.password or parts.query or parts.fragment:
        return "the address must be scheme://host:port and, for http, a path; no password or query"
    return None


def check(root: Path) -> str | None:
    """What is wrong with the file of this project, or None. For `arc doctor`."""
    try:
        parse((root / FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ServicesFileError as exc:
        return str(exc)
    except (OSError, UnicodeDecodeError) as exc:
        return f"{FILE} can't be read: {exc}"
    return None


def start(root: Path) -> None:
    """Called at boot."""
    global _path, _listed, _problem, _seen, _missing, _looked
    with _lock:
        _path, _listed, _problem, _seen, _missing = Path(root) / FILE, NOTHING, None, None, 0
        _read_if_changed(first=True)
        _looked = time.monotonic()


def current() -> Listed:
    """What the file says now. Raises ServicesFileError if it was wrong ever since this process started."""
    global _looked
    if _path is not None and time.monotonic() - _looked >= _LOOK_AGAIN_SECONDS and _lock.acquire(blocking=False):
        try:
            _looked = time.monotonic()
            _read_if_changed()
        finally:
            _lock.release()
    if _listed is None:
        raise ServicesFileError(_problem)
    return _listed


def _read_if_changed(first: bool = False) -> None:
    global _listed, _problem, _seen, _missing
    try:
        stat = _path.stat()
        seen = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
        if seen == _seen:
            _missing = 0
            return
        if not first and abs(time.time() - stat.st_mtime) < _SETTLED_SECONDS:
            return
        text = _path.read_text(encoding="utf-8")
    except FileNotFoundError:
        # Some editors take the old file away before they put the new one there: gone means gone twice in a row.
        _missing += 1
        if _seen is not None and _missing > 1:
            _listed, _problem, _seen = NOTHING, None, None
            _logger.info("%s is gone: no service has a name, and every public site may be called", FILE)
        return
    except (OSError, UnicodeDecodeError) as exc:
        _failed(f"{FILE} can't be read: {exc}", first)
        return
    _missing, _seen = 0, seen
    try:
        _listed = parse(text)
    except ServicesFileError as exc:
        _failed(str(exc), first)
        return
    _problem = None
    if not first:
        _logger.info("%s was read again: %d services, %s", FILE, len(_listed.services),
                     f"{len(_listed.outside)} outside sites" if _listed.outside else "every public site")  # fmt: skip


def _failed(problem: str, first: bool) -> None:
    global _listed, _problem
    if first:
        _listed = None
    if problem != _problem:
        _problem = problem
        now = "nothing is allowed until it is right" if _listed is None else "the last one that was right stays in use"
        _logger.error("%s; %s", problem, now)
