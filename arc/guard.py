"""
arc.guard
---------
The connection guard: a check on every network connection this process opens, whatever package opens it.

A server can reach what outsiders cannot: other programs on the same machine, the private network, a cloud provider's
internal address. Code that opens an address somebody else chose can be used to reach those (SSRF). `arc.http` is the
way to open such an address; the guard is the net below it, for code that uses httpx, requests or anything else.

How it works: Python tells the "audit hooks" (sys.addaudithook) before a socket connects, with the address it is about
to connect to, and does not connect if a hook raises. By then a name has become an IP address, so a name that points
inside, a DNS answer that changes and a redirect are all seen as what they are.

What it lets through:

  * every public address;
  * the internal addresses ARC was told about: a plugin names those that come from its settings with
    `arc.guard.allow("pgdb", [dsn])`, and an operator any other in `config/services.toml`.

Any other internal address is reported (`connection_guard` = `log`) or refused (`block`); `off` does nothing.

What it cannot see: a separate program (curl, pg_dump), and a package that opens connections without Python's socket
module (uvloop). It knows where a connection goes, not who chose the address: a plugin that gives httpx an address typed
by a user can still reach an allowed one. And it is no jail: a plugin is code in the same process and can get around it.

The hook can't be removed again (Python has no way to), so it is added once per process and does nothing while no kernel
is booted. It may run in any thread, where the settings must not be read: it uses copies, refreshed when a setting changes.
"""

from __future__ import annotations

import errno
import ipaddress
import logging
import os
import socket
import sys
import threading
import time
from collections.abc import Iterable, Iterator
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import _services_file, _state

MODE_KEY = "connection_guard"
MODES = ("off", "log", "block")
DEFAULT_MODE = "log"

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
Address = tuple[str, int]  # host as written (a name or an IP address), port

_logger = logging.getLogger("arc.guard")

_DEFAULT_PORTS = {"http": 80, "https": 443, "postgresql": 5432, "postgres": 5432, "redis": 6379, "rediss": 6379}
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_REPORT_AGAIN_SECONDS = 600.0
_MAX_REPORTED = 1000
_LOOKUP_AGAIN_SECONDS = 5.0
_LOOKUP_TIMEOUT_SECONDS = 2.0

#: What a web client is told when only an administrator can allow the address.
BLOCKED_MESSAGE = "This URL is blocked. Contact your administrator."

_mode = "off"
_allowed: dict[str, frozenset[Address]] = {}  # who told us -> the addresses
_lookups: dict[str, tuple[float, frozenset[IPAddress]]] = {}  # name -> (when, what it resolved to)
_reported: dict[tuple, float] = {}
_services: dict[str, str] | None = None  # the last ones read from the file
_counts = {"refused_total": 0, "would_refuse_total": 0}
_lock = threading.Lock()
_inside = threading.local()  # set while the guard itself opens a socket
_installed = False


class ConnectionRefused(PermissionError):
    """The guard did not let a connection be opened. An OSError, so every package reports it as a failed connection.
    Uncaught in an API call, the client gets `public_message` (see `refusal_in`)."""

    http_status = 500
    http_code = "address_blocked"
    http_log_level = logging.ERROR
    public_message = BLOCKED_MESSAGE


def refusal_in(error: BaseException | None) -> ConnectionRefused | None:
    """The guard's refusal behind `error`: packages wrap it in an error of their own (httpx.ConnectError, URLError)."""
    waiting, seen = [error], set()
    while waiting:
        one = waiting.pop()
        if one is None or id(one) in seen:
            continue
        seen.add(id(one))
        if isinstance(one, ConnectionRefused):
            return one
        waiting += [one.__context__, one.__cause__, *(one.exceptions if isinstance(one, BaseExceptionGroup) else ())]
    return None


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #
def check_mode(value: str | None) -> str:
    mode = str(value or DEFAULT_MODE).strip().lower()
    if mode not in MODES:
        raise ValueError(f"{MODE_KEY} must be one of {', '.join(MODES)}, not {value!r}.")
    return mode


def declare(kernel: Any) -> None:
    # Operator only: a web login, even a Superuser's, must not be able to switch off what protects the server.
    kernel.settings.declare(
        MODE_KEY,
        type=str,
        default=DEFAULT_MODE,
        check=check_mode,
        operator_only=True,
        doc="What ARC does when code opens a connection to an internal address (this machine, the private network) that "
        "is in none of its settings. `log` (the default) allows it and writes a warning to `logs/system.jsonl`; `block` "
        "refuses it; `off` does not look. The database, Redis, file storages, mail servers and the tracing and error "
        "trackers set up in ARC are always allowed; add any other to `config/services.toml`.",
    )


def validate(kernel: Any) -> None:
    """At the end of boot: a stored value that can't be used stops the start, like any other."""
    from .settings import SettingsError

    try:
        check_mode(kernel.settings.get(MODE_KEY))
    except ValueError as exc:
        raise SettingsError(str(exc)) from exc


def start(kernel: Any) -> None:
    """Called by arc.boot() once the kernel is active, before the plugins register."""
    global _installed, _services
    from . import events

    _services = None
    _allowed.clear()
    _lookups.clear()
    _reported.clear()
    _services_file.start(kernel.project_root)
    _read_the_services()
    _refresh(kernel)

    async def read_the_settings_again(**_payload: Any) -> None:
        _refresh(kernel)

    events.on(events.SETTINGS_CHANGED_EVENT, read_the_settings_again)
    if not _installed:
        sys.addaudithook(_hook)
        _installed = True


def _refresh(kernel: Any) -> None:
    global _mode
    from . import errors, tracing

    get = kernel.settings.get
    try:
        _mode = check_mode(get(MODE_KEY))
    except ValueError as exc:  # only possible for a value written around `arc settings set`
        _logger.error("%s", exc)
    proxies = [v for k, v in os.environ.items() if k.lower() in ("http_proxy", "https_proxy", "all_proxy") and v]
    own = [get(tracing.OTLP_ENDPOINT_KEY), get(errors.DSN_KEY, reveal=True), *proxies]
    allow("arc", [address for address in own if address])


def _read_the_services() -> None:
    """The file may have changed since: asked for whenever an internal address is about to be judged."""
    global _services
    try:
        services = _services_file.current().services
    except _services_file.ServicesFileError:
        services = {}
    if services is not _services:
        _services = services
        allow(_services_file.FILE, services.values())


def mode() -> str:
    return _mode


# --------------------------------------------------------------------------- #
# What is allowed
# --------------------------------------------------------------------------- #
def allow(source: str, addresses: Iterable[str | Address]) -> None:
    """The internal addresses `source` (a plugin's name, as a rule) connects to because its SETTINGS say so: an address
    such as `postgresql://user:password@db:5432/app` or a (host, port) pair. Replaces what `source` said before, so call
    it again when they change. Never pass an address that came from a request. One that can't be read is left out."""
    found: set[Address] = set()
    for address in addresses:
        try:
            pairs = [address] if isinstance(address, tuple) else _in_url(str(address))
            found |= {(str(host).strip("[]").rstrip(".").lower(), int(port)) for host, port in pairs if host}
        except (ValueError, TypeError):
            _logger.warning("connection guard: an address given by %s can't be read, so it is not allowed", source)
    _allowed[source] = frozenset(found)


def _in_url(url: str) -> Iterator[Address]:
    """Every (host, port) in an address; a PostgreSQL one may name several hosts, also as `?host=...&port=...`."""
    parts = urlsplit(url if "://" in url else f"//{url}")
    default = _DEFAULT_PORTS.get(parts.scheme, 0)
    for item in parts.netloc.rpartition("@")[2].split(","):
        one = urlsplit(f"//{item}")
        if one.hostname:
            yield one.hostname, one.port or default
    if parts.scheme in ("postgresql", "postgres"):
        query = parse_qs(parts.query)
        hosts = ",".join(query.get("host", [])).split(",")
        ports = ",".join(query.get("port", [])).split(",")
        for n, host in enumerate(hosts):
            if host and not host.startswith("/"):  # a folder: a local socket, not the network
                yield host, int((ports[n] if n < len(ports) else ports[0]) or default)


def allowed() -> dict[str, list[str]]:
    """What may be reached inside, by who said so. For people: no passwords, they are never kept."""
    _read_the_services()
    return {source: sorted(f"{host}:{port}" for host, port in found) for source, found in sorted(_allowed.items())}


def _is_allowed(ip: IPAddress, port: int) -> bool:
    _read_the_services()
    for found in list(_allowed.values()):
        for host, its_port in found:
            if its_port != port:
                continue
            literal = parse_ip(host)
            if literal is not None:
                if literal == ip:
                    return True
            elif host == "localhost":
                if ip.is_loopback:
                    return True
            elif ip in _resolve(host, ip):
                return True
    return False


def _resolve(name: str, wanted: IPAddress | None = None) -> frozenset[IPAddress]:
    """The addresses of `name`. Asked again (at most every few seconds) when `wanted` is not among those known: a
    container that was started again has a new one. In a thread, so that a DNS server that does not answer costs a
    connection to an unknown internal address two seconds, not more."""
    known = _lookups.get(name)
    if known is not None and (wanted in known[1] or time.monotonic() - known[0] < _LOOKUP_AGAIN_SECONDS):
        return known[1]
    answer: list[IPAddress] = []

    def look() -> None:
        try:
            for *_rest, address in socket.getaddrinfo(name, None, type=socket.SOCK_STREAM):
                if (ip := parse_ip(address[0])) is not None:
                    answer.append(ip)
        except (OSError, UnicodeError):
            pass

    thread = threading.Thread(target=look, name="arc-guard-lookup", daemon=True)
    thread.start()
    thread.join(_LOOKUP_TIMEOUT_SECONDS)
    found = frozenset(answer) or (known[1] if known is not None else frozenset())
    _lookups[name] = (time.monotonic(), found)
    return found


# --------------------------------------------------------------------------- #
# Internal or public
# --------------------------------------------------------------------------- #
def parse_ip(text: str) -> IPAddress | None:
    """`text` as an address, or None. An IPv4 address inside an IPv6 one (::ffff:127.0.0.1) is the IPv4 address."""
    try:
        ip = ipaddress.ip_address(text.partition("%")[0])
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        if ip in _NAT64:
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


def why_internal(ip: IPAddress) -> str | None:
    """Why `ip` is not a public address of another machine, or None when it is one."""
    if ip.is_loopback or ip.is_unspecified:
        return "this machine"
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        return "an internal address"
    if _is_this_machine(ip):
        return "this machine's own address"
    return None


def _is_this_machine(ip: IPAddress) -> bool:
    """A public address may be this machine's own, and reach what its firewall keeps from everyone else. Asks the
    system which address it would connect from, which is `ip` itself only for its own; a UDP socket sends nothing."""
    before = getattr(_inside, "on", False)
    _inside.on = True
    try:
        family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
        with socket.socket(family, socket.SOCK_DGRAM) as probe:
            probe.connect((str(ip), 9))
            return parse_ip(probe.getsockname()[0]) == ip
    except OSError:
        return False
    finally:
        _inside.on = before


# --------------------------------------------------------------------------- #
# The hook
# --------------------------------------------------------------------------- #
def _hook(event: str, args: tuple) -> None:
    if event != "socket.connect":  # called for every audited action (open, import...): out at once
        return
    if _mode == "off" or getattr(_inside, "on", False) or _state.get_kernel() is None:
        return
    address = args[1]
    if not isinstance(address, tuple) or len(address) < 2:
        return  # a local socket file
    blocking = _mode == "block"
    _inside.on = True
    try:
        refusal = _look(address)
        if refusal is not None:
            _report(refusal, blocking)
    except Exception:  # noqa: BLE001 - a fault of the guard's own: while it only reports it must not break anything
        _logger.exception("connection guard: could not check a connection")
        refusal = (str(address[0]), address[1], "it could not be checked")
    finally:
        _inside.on = False
    if blocking and refusal is not None:
        raise ConnectionRefused(errno.EACCES, _sentence(refusal, True))


def _look(address: tuple) -> tuple[str, int, str] | None:
    """(address, port, why) of a connection that is not allowed; None when it is."""
    host, port = address[0], address[1]
    host = host.decode("ascii", "replace") if isinstance(host, (bytes, bytearray)) else str(host)
    ip = parse_ip(host)
    # Most packages look a name up first and connect to the address. One that connects to a name leaves that to Python.
    ips = [ip] if ip is not None else sorted(_resolve(host.lower()), key=str) if host else [ipaddress.IPv4Address(0)]
    for ip in ips:
        why = why_internal(ip)
        if why is not None and not _is_allowed(ip, port):
            return str(ip), port, why
    return None


def _sentence(refusal: tuple[str, int, str], blocking: bool) -> str:
    ip, port, why = refusal
    shown = f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"
    return (
        f"connection guard: {'refused' if blocking else 'would refuse'} {shown} ({why}, in none of ARC's settings). "
        f'If it is needed, add it to {_services_file.FILE} on the server: <name> = "http://{shown}"'
    )


def _report(refusal: tuple[str, int, str], blocking: bool) -> None:
    where = _opened_by(refusal[1])
    now = time.monotonic()
    key = (*refusal[:2], where)
    with _lock:
        _counts["refused_total" if blocking else "would_refuse_total"] += 1
        last = _reported.get(key)
        if last is not None and now - last < _REPORT_AGAIN_SECONDS:
            return
        if len(_reported) >= _MAX_REPORTED:
            _reported.clear()
        _reported[key] = now
    _logger.warning("%s. Opened by %s.", _sentence(refusal, blocking), where)


def _opened_by(port: int) -> str:
    """The innermost line of our own code (the project, its plugins) that led to this connection."""
    from .errors import _is_project_code, _relative

    def ours(code: Any) -> bool:
        return code.co_filename != __file__ and not code.co_filename.startswith("<") and _is_project_code(code.co_filename)

    frame = sys._getframe(1)
    # Up to the event loop: what is above it only says who started the loop.
    while frame is not None and frame.f_code.co_name != "_run_once":
        if ours(frame.f_code):
            return f"{_relative(frame.f_code.co_filename)}:{frame.f_lineno} in {frame.f_code.co_name}"
        frame = frame.f_back
    # anyio (httpx) connects in a task of its own: find the task that waits for it
    for frames in _waiting_tasks():
        if any(f.f_code.co_name == "connect_tcp" and f.f_locals.get("remote_port") == port for f in frames):
            for frame in reversed(frames):
                if ours(frame.f_code):
                    return f"{_relative(frame.f_code.co_filename)}:{frame.f_lineno} in {frame.f_code.co_name}"
    return "code that could not be told"


def _waiting_tasks() -> Iterator[list[Any]]:
    """For every other task of this loop: the frames from its start to what it is waiting in."""
    import asyncio

    try:
        current, tasks = asyncio.current_task(), asyncio.all_tasks()
    except RuntimeError:  # no loop in this thread
        return
    for task in tasks:
        if task is current:
            continue
        frames, step = [], task.get_coro()
        while step is not None and len(frames) < 200:
            frame = getattr(step, "cr_frame", None) or getattr(step, "gi_frame", None) or getattr(step, "ag_frame", None)
            if frame is not None:
                frames.append(frame)
            step = getattr(step, "cr_await", None) or getattr(step, "gi_yieldfrom", None) or getattr(step, "ag_await", None)
        yield frames


def metrics() -> dict[str, Any]:
    """This process's counters, for arc.metrics."""
    with _lock:
        return dict(_counts)
