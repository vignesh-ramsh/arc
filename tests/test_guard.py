"""arc.guard: which connections are let through, whatever package opens them, and what is said about the others."""

import asyncio
import logging
import socket
import threading
import urllib.request

import httpx
import pytest

import arc
from arc import _services_file, guard
from arc.settings import SettingsError


@pytest.fixture
def server():
    """Something that listens on this machine and is in none of the settings: (port, how many connected)."""
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(0.05)
    seen, stop = [], threading.Event()

    def serve():
        while not stop.is_set():
            try:
                client, _ = listener.accept()
            except TimeoutError:
                continue
            seen.append(1)
            with client:
                client.settimeout(1)
                client.recv(65536)
                client.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")

    thread = threading.Thread(target=serve)
    thread.start()
    yield listener.getsockname()[1], seen
    stop.set()
    thread.join()
    listener.close()


@pytest.fixture
def booted(project):
    def start(mode="block", services=None):
        arc.settings.SettingsManager(project / ".arc").set("connection_guard", mode, operator=True)
        if services is not None:
            (project / "config").mkdir(exist_ok=True)
            (project / _services_file.FILE).write_text(services)
        return arc.boot(project, force=True, entry_points=[])

    return start


@pytest.fixture
def warned():
    """What the guard wrote to the log. (Not caplog: booting sets up the log handlers anew.)"""
    messages = []

    class Keep(logging.Handler):
        def emit(self, record):
            messages.append(record.getMessage())

    handler = Keep()
    logging.getLogger("arc.guard").addHandler(handler)
    yield messages
    logging.getLogger("arc.guard").removeHandler(handler)


async def with_httpx(port):
    async with httpx.AsyncClient(trust_env=False) as client:
        return (await client.get(f"http://127.0.0.1:{port}/")).text


async def with_httpx_sync(port):
    return await asyncio.to_thread(lambda: httpx.get(f"http://127.0.0.1:{port}/", trust_env=False).text)


async def with_urllib(port):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return await asyncio.to_thread(lambda: opener.open(f"http://127.0.0.1:{port}/").read().decode())


async def with_streams(port):
    reader, writer = await asyncio.open_connection("localhost", port, family=socket.AF_INET)
    writer.write(b"GET / HTTP/1.0\r\n\r\n")
    answer = await reader.read()
    writer.close()
    return answer.decode()[-2:]


async def with_a_name(port):
    """A package that leaves the look-up to the socket."""

    def call():
        with socket.socket() as sock:
            sock.connect(("localhost", port))
            sock.sendall(b"GET / HTTP/1.0\r\n\r\n")
            return sock.recv(1000).decode()[-2:]

    return await asyncio.to_thread(call)


EVERY_WAY = [with_httpx, with_httpx_sync, with_urllib, with_streams, with_a_name]


@pytest.mark.parametrize("call", EVERY_WAY)
async def test_block_refuses_an_unknown_internal_address_whatever_opens_it(booted, server, call):
    port, seen = server
    booted("block")
    with pytest.raises(Exception) as caught:
        await call(port)
    assert isinstance(caught.value, (OSError, httpx.ConnectError))
    assert not seen, "it was connected all the same"


@pytest.mark.parametrize("call", EVERY_WAY)
@pytest.mark.parametrize("mode", ["log", "off"])
async def test_log_and_off_let_it_through(booted, server, call, mode, warned):
    port, _ = server
    booted(mode)
    assert await call(port) == "ok"
    assert len(warned) == (1 if mode == "log" else 0)
    if warned:
        assert f"would refuse 127.0.0.1:{port} (this machine" in warned[0]
        assert "test_guard.py" in warned[0] and "config/services.toml" in warned[0]


async def test_the_log_names_the_code_even_when_httpx_connects_in_a_task_of_its_own(booted, server, warned):
    booted("log")
    await with_httpx(server[0])
    assert "in with_httpx." in warned[0]


@pytest.mark.parametrize("call", EVERY_WAY)
async def test_what_a_plugin_named_is_allowed(booted, server, call):
    port, _ = server
    booted("block")
    guard.allow("crate", [f"http://localhost:{port}/files"])
    assert await call(port) == "ok"
    guard.allow("crate", [])
    with pytest.raises((OSError, httpx.ConnectError)):
        await call(port)


async def test_a_named_service_is_allowed_only_at_its_own_port(booted, server):
    port, _ = server
    booted("block", services=f'[services]\nreports = "http://127.0.0.1:{port}"')
    assert await with_httpx(port) == "ok"
    with pytest.raises(httpx.ConnectError):
        await with_httpx(port + 1 if port < 65535 else port - 1)


async def test_a_changed_setting_is_used_without_a_restart(booted, server):
    port, _ = server
    kernel = booted("block")
    kernel.settings.set("connection_guard", "off", operator=True)
    await arc.events.emit(arc.events.SETTINGS_CHANGED_EVENT, keys=["connection_guard"])
    assert guard.mode() == "off" and await with_httpx(port) == "ok"


async def test_nothing_is_checked_without_a_kernel(booted, server):
    booted("block")
    arc.shutdown()
    assert await with_httpx(server[0]) == "ok"


async def test_local_socket_files_are_not_the_guards_business(booted):
    booted("block")
    import tempfile

    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        with socket.socket(socket.AF_UNIX) as listener, socket.socket(socket.AF_UNIX) as client:
            listener.bind(f"{folder}/s")
            listener.listen()
            client.connect(f"{folder}/s")


async def test_the_same_connection_is_reported_once_and_counted_every_time(booted, server, warned):
    booted("log")
    before = guard.metrics()["would_refuse_total"]
    for _ in range(3):
        await with_urllib(server[0])
    assert len(warned) == 1
    assert guard.metrics()["would_refuse_total"] == before + 3
    assert arc.metrics.collect(arc.boot())["guard"]["would_refuse_total"] == before + 3


async def test_a_fault_in_the_guard_lets_through_in_log_and_refuses_in_block(booted, server, monkeypatch):
    def broken(_address):
        raise RuntimeError("bug")

    monkeypatch.setattr(guard, "_look", broken)
    booted("log")
    assert await with_urllib(server[0]) == "ok"
    booted("block")
    with pytest.raises(OSError, match="could not be checked"):
        await with_urllib(server[0])


INTERNAL = [
    "127.0.0.1", "127.8.8.8", "0.0.0.0", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1", "224.0.0.1",
    "255.255.255.255", "::1", "::", "fe80::1%en0", "fc00::1", "ff02::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::127.0.0.1",
    "64:ff9b::7f00:1", "64:ff9b::a9fe:a9fe", "2002:7f00:1::1", "2001:0:7f00:1::",
]  # fmt: skip


@pytest.mark.parametrize("text", INTERNAL)
def test_internal(text):
    assert guard.why_internal(guard.parse_ip(text))


@pytest.mark.parametrize("text", ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111", "::ffff:8.8.8.8", "64:ff9b::808:808"])
def test_public(text):
    assert guard.why_internal(guard.parse_ip(text)) is None


def test_this_machines_own_public_address_counts_as_internal(monkeypatch):
    class Probe:
        """The system answers that it would connect to 8.8.8.8 from 8.8.8.8."""

        def __init__(self, *_): ...
        def __enter__(self): return self
        def __exit__(self, *_): ...
        def connect(self, address): self.address = address
        def getsockname(self): return ("8.8.8.8", 5000)

    monkeypatch.setattr(guard.socket, "socket", Probe)
    assert guard.why_internal(guard.parse_ip("8.8.8.8")) == "this machine's own address"
    assert guard.why_internal(guard.parse_ip("1.1.1.1")) is None


@pytest.mark.parametrize(
    ("address", "found"),
    [
        ("postgresql://u:p%40ss@db.internal/app", ["db.internal:5432"]),
        ("postgresql://u:p@a:5433,b:5434/app", ["a:5433", "b:5434"]),
        ("postgresql:///app?host=10.0.0.4&port=5440", ["10.0.0.4:5440"]),
        ("postgresql:///app?host=/tmp", []),
        ("redis://:secret@[::1]:6380/0", ["::1:6380"]),
        ("redis://cache", ["cache:6379"]),
        ("https://Files.Example.com./x", ["files.example.com:443"]),
        (("mail", "587"), ["mail:587"]),
        ("http://127.0.0.1:notaport", []),
        ((None, 25), []),
    ],
)
def test_what_is_read_from_an_address(address, found):
    guard.allow("t", [address])
    assert guard.allowed()["t"] == found
    guard.allow("t", [])


def test_a_name_that_moved_is_looked_up_again(monkeypatch):
    answers = {"db": "10.0.0.1"}
    monkeypatch.setattr(guard.socket, "getaddrinfo", lambda name, *a, **k: [(0, 0, 0, "", (answers[name], 0))])
    monkeypatch.setattr(guard, "_lookups", {})
    guard.allow("t", [("db", 5432)])
    ip = guard.parse_ip
    assert guard._is_allowed(ip("10.0.0.1"), 5432) and not guard._is_allowed(ip("10.0.0.1"), 5433)
    answers["db"] = "10.0.0.2"
    assert not guard._is_allowed(ip("10.0.0.2"), 5432)  # asked a moment ago
    monkeypatch.setattr(guard, "_LOOKUP_AGAIN_SECONDS", 0)
    assert guard._is_allowed(ip("10.0.0.2"), 5432) and not guard._is_allowed(ip("10.0.0.9"), 5432)
    guard.allow("t", [])


def test_the_guard_can_only_be_changed_on_the_server(booted):
    kernel = booted()
    assert kernel.settings.is_operator_only("connection_guard")
    assert guard.DEFAULT_MODE == "log"
    with pytest.raises(SettingsError):
        kernel.settings.set("connection_guard", "sometimes", operator=True)


@pytest.mark.parametrize("call", EVERY_WAY)
async def test_the_refusal_is_found_in_whatever_error_a_package_makes_of_it(booted, server, call):
    booted("block")
    with pytest.raises(Exception) as caught:
        await call(server[0])
    refusal = guard.refusal_in(caught.value)
    assert refusal.http_status == 500 and refusal.public_message == "This URL is blocked. Contact your administrator."


def test_other_errors_are_not_the_guards():
    try:
        try:
            raise ValueError("a")
        except ValueError as exc:
            raise ConnectionError("b") from exc
    except ConnectionError as exc:
        assert guard.refusal_in(exc) is None
    looped = ValueError("c")
    looped.__cause__ = KeyError("d")
    looped.__cause__.__cause__ = looped
    assert guard.refusal_in(looped) is None and guard.refusal_in(None) is None
    assert guard.refusal_in(ExceptionGroup("e", [ValueError("f"), guard.ConnectionRefused(13, "g")])) is not None
