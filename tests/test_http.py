"""arc.http: never an internal address, whatever is typed, whatever its name says and wherever it redirects.

The servers run on this machine. `outside` says which (address, port) stands for a public one, and `names` is the DNS."""

import asyncio
import datetime as dt
import gzip
import ssl

import pytest

import arc
from arc import _services_file, guard, http


class Server:
    def __init__(self):
        self.requests, self.answers, self.connections = [], {}, 0

    async def start(self, **options):
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0, **options)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def _serve(self, reader, writer):
        self.connections += 1
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            first, *lines = head.strip().split("\r\n")
            headers = {k.lower(): v for k, v in (line.split(": ", 1) for line in lines)}
            body = await reader.readexactly(int(headers.get("content-length", 0)))
            path = first.split(" ")[1]
            self.requests.append((path, headers, body))
            status, extra, content = self.answers.get(path, (200, {}, b"hello"))
            if status == "slow":
                await asyncio.sleep(30)
            lines = [f"HTTP/1.1 {status} X", *(f"{k}: {v}" for k, v in extra.items()), f"content-length: {len(content)}"]
            writer.write("\r\n".join([*lines, "", ""]).encode() + content)
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    def stop(self):
        self._server.close()


@pytest.fixture
async def world(project, monkeypatch):
    class World:
        names, outside, looked_up, servers = {}, set(), [], []

        async def server(self, *, public=False, **options):
            server = await Server().start(**options)
            self.servers.append(server)
            if public:
                self.outside.add(server.port)
            return server

    world = World()
    world.names, world.outside, world.looked_up, world.servers = {}, set(), [], []
    real = http._look_up

    async def look_up(host, port):
        world.looked_up.append((host, port))
        world.port = port
        if host in world.names:
            answer = world.names[host]
            return answer.pop(0) if isinstance(answer[0], list) else answer
        return await real(host, port)

    why = guard.why_internal
    monkeypatch.setattr(http, "_look_up", look_up)
    monkeypatch.setattr(
        guard, "why_internal", lambda ip: None if str(ip) == "127.0.0.1" and world.port in world.outside else why(ip)
    )
    world.port = None

    def listed(text):
        """Written by the operator while the server runs."""
        (project / "config").mkdir(exist_ok=True)
        (project / _services_file.FILE).write_text(text)

    world.listed = listed
    monkeypatch.setattr(_services_file, "_LOOK_AGAIN_SECONDS", 0)
    monkeypatch.setattr(_services_file, "_SETTLED_SECONDS", 0)
    world.kernel = arc.boot(project, force=True, entry_points=[])
    yield world
    for server in world.servers:
        server.stop()


async def test_a_public_address_is_called(world):
    site = await world.server(public=True)
    world.names["site.test"] = ["127.0.0.1"]
    response = await arc.http.post(f"http://site.test:{site.port}/a?b=1", json={"x": 1}, headers={"X-Key": "k"})
    assert (response.status_code, response.text, str(response.url)) == (200, "hello", f"http://site.test:{site.port}/a?b=1")
    path, headers, body = site.requests[0]
    assert (path, body, headers["host"], headers["x-key"]) == ("/a?b=1", b'{"x":1}', f"site.test:{site.port}", "k")


async def test_an_error_status_is_an_answer(world):
    site = await world.server(public=True)
    site.answers["/"] = (404, {}, b"no")
    assert (await arc.http.get(f"http://127.0.0.1:{site.port}/")).status_code == 404


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1", "localhost", "127.1", "2130706433", "0x7f000001", "0177.0.0.1", "0", "[::1]", "[::ffff:127.0.0.1]", "[::ffff:7f00:1]",
     "LOCALHOST.", "127.0.0.1.", "user:pass@127.0.0.1", "good.example@127.0.0.1", "①②⑦.0.0.1"],
)  # fmt: skip
async def test_every_way_to_write_this_machine_is_refused(world, host):
    inside = await world.server()
    with pytest.raises((http.Refused, http.Unreachable)) as caught:
        await arc.http.get(f"http://{host}:{inside.port}/")
    assert not inside.connections
    if host in ("127.0.0.1", "localhost", "127.1", "2130706433", "0x7f000001", "[::1]", "[::ffff:127.0.0.1]"):
        assert caught.type is http.Refused


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://example.com/", "gopher://127.0.0.1/", "//example.com", "/x", "", "http://", "http:///x", None])
async def test_what_is_no_web_address_is_refused(world, url):
    with pytest.raises(http.Refused):
        await arc.http.check(url)
    if url is not None:
        with pytest.raises(http.Refused):
            await arc.http.get(url)


async def test_a_name_that_points_inside_is_refused(world):
    inside = await world.server()
    for addresses in (["127.0.0.1"], ["169.254.169.254"], ["8.8.8.8", "10.0.0.1"], ["::ffff:192.168.0.1"]):
        world.names["evil.test"] = addresses
        with pytest.raises(http.Refused):
            await arc.http.get(f"http://evil.test:{inside.port}/")
        with pytest.raises(http.Refused):
            await arc.http.check(f"http://evil.test:{inside.port}/")
    assert not inside.connections


async def test_it_connects_to_the_address_it_checked(world):
    """The name answers with a public address once and with an internal one from then on."""
    site = await world.server(public=True)
    world.names["rebind.test"] = [["127.0.0.1"], ["10.0.0.1"], ["10.0.0.1"]]
    assert (await arc.http.get(f"http://rebind.test:{site.port}/")).text == "hello"
    assert world.looked_up == [("rebind.test", site.port)], "looked up again after the check"


async def test_a_redirect_inside_is_refused(world):
    site, inside = await world.server(public=True), await world.server()
    for n, where in enumerate((f"http://127.0.0.1:{inside.port}/", f"http://localhost:{inside.port}/", "http://169.254.169.254/latest/")):
        site.answers[f"/{n}"] = (302, {"location": where}, b"")
        with pytest.raises(http.Refused):
            await arc.http.get(f"http://127.0.0.1:{site.port}/{n}")
    site.answers["/file"] = (302, {"location": "file:///etc/passwd"}, b"")
    with pytest.raises(http.HttpError):
        await arc.http.get(f"http://127.0.0.1:{site.port}/file")
    assert not inside.connections


async def test_a_redirect_is_followed_without_the_callers_own_headers(world):
    one, two = await world.server(public=True), await world.server(public=True)
    one.answers["/here"] = (302, {"location": "/there"}, b"")
    one.answers["/there"] = (307, {"location": f"http://127.0.0.1:{two.port}/end"}, b"")
    secret = {"Authorization": "Bearer s", "X-Api-Key": "s", "Cookie": "s=1", "Accept": "text/plain"}
    response = await arc.http.get(f"http://127.0.0.1:{one.port}/here", headers=secret)
    assert response.text == "hello" and len(response.history) == 2
    assert one.requests[1][1]["x-api-key"] == "s"
    sent = two.requests[0][1]
    assert sent["accept"] == "text/plain" and sent["host"] == f"127.0.0.1:{two.port}"
    assert not {"authorization", "x-api-key", "cookie"} & sent.keys()
    assert (await arc.http.get(f"http://127.0.0.1:{one.port}/here", follow_redirects=False)).status_code == 302
    one.answers["/loop"] = (302, {"location": "/loop"}, b"")
    with pytest.raises(http.Unreachable, match="TooManyRedirects"):
        await arc.http.get(f"http://127.0.0.1:{one.port}/loop")


async def test_the_next_address_is_tried_when_one_does_not_answer(world):
    site = await world.server(public=True)
    world.names["two.test"] = ["::1", "127.0.0.1"]
    guard_says = guard.why_internal
    guard.why_internal = lambda ip: None if str(ip) == "::1" else guard_says(ip)
    try:
        assert (await arc.http.post(f"http://two.test:{site.port}/", content=b"once")).text == "hello"
    finally:
        guard.why_internal = guard_says
    assert [body for _, _, body in site.requests] == [b"once"]


async def test_limits_of_time_and_size(world):
    site = await world.server(public=True)
    base = f"http://127.0.0.1:{site.port}"
    site.answers["/slow"] = ("slow", {}, b"")
    with pytest.raises(http.TimedOut):
        await arc.http.get(f"{base}/slow", timeout=0.3)
    site.answers["/big"] = (200, {}, b"x" * 5000)
    with pytest.raises(http.TooLarge):
        await arc.http.get(f"{base}/big", max_bytes=4999)
    assert len((await arc.http.get(f"{base}/big", max_bytes=5000)).content) == 5000
    site.answers["/packed"] = (200, {"content-encoding": "gzip"}, gzip.compress(b"x" * 1_000_000))
    with pytest.raises(http.TooLarge):
        await arc.http.get(f"{base}/packed", max_bytes=100_000)
    assert (await arc.http.get(f"{base}/packed")).content == b"x" * 1_000_000


async def test_what_can_not_be_reached(world):
    world.outside.add(1)
    with pytest.raises(http.Unreachable):
        await arc.http.get("http://127.0.0.1:1/?key=secret")
    with pytest.raises(http.Unreachable):
        await arc.http.get("http://no-such-name.invalid/")
    with pytest.raises(http.Unreachable):
        await arc.http.get("http://a b/")


async def test_only_the_listed_sites(world):
    site = await world.server(public=True)
    for name in ("api.one.test", "a.two.test", "two.test", "eviltwo.test", "other.test"):
        world.names[name] = ["127.0.0.1"]
    world.listed('[outside]\nallowed = ["api.one.test", "*.two.test"]')
    for name in ("api.one.test", "API.one.test.", "a.two.test"):
        world.names.setdefault(name.lower().rstrip("."), ["127.0.0.1"])
        assert (await arc.http.get(f"http://{name}:{site.port}/")).text == "hello"
    for name in ("two.test", "eviltwo.test", "other.test", "127.0.0.1"):
        with pytest.raises(http.Refused, match="config/services.toml"):
            await arc.http.get(f"http://{name}:{site.port}/")
    site.answers["/away"] = (302, {"location": f"http://other.test:{site.port}/"}, b"")
    with pytest.raises(http.Refused):
        await arc.http.get(f"http://api.one.test:{site.port}/away")


async def test_a_service_is_reached_by_name_and_only_by_name(world):
    inside, other = await world.server(), await world.server()
    base = f"http://127.0.0.1:{inside.port}/api"
    world.listed(f'[services]\nreports = "{base}"\ndb = "tcp://127.0.0.1:{other.port}"')
    reports = arc.http.service("reports")
    assert (await reports.get("/monthly", params={"y": 1})).text == "hello"
    assert inside.requests[0][0] == "/api/monthly?y=1"
    with pytest.raises(http.Refused):
        await arc.http.get(f"{base}/monthly")  # the same address, typed
    before = inside.connections
    for path in ("monthly", "@evil.test/", ".evil.test/", "/../admin", "/x/../../admin", "", None):
        with pytest.raises(http.Refused):
            await reports.get(path)
    assert inside.connections == before
    inside.answers["/api/inner"] = (302, {"location": "/api/monthly"}, b"")
    assert (await reports.get("/inner")).text == "hello"
    inside.answers["/api/away"] = (302, {"location": f"http://127.0.0.1:{other.port}/"}, b"")
    with pytest.raises(http.Refused):
        await reports.get("/away")
    assert not other.connections
    for name in ("db", "nobody"):
        with pytest.raises(LookupError) as caught:
            arc.http.service(name)
        assert caught.value.public_message == "This URL is blocked. Contact your administrator."


async def test_both_work_with_the_guard_on_block(world):
    inside = await world.server()
    world.kernel.settings.set("connection_guard", "block", operator=True)
    await arc.events.emit(arc.events.SETTINGS_CHANGED_EVENT, keys=["connection_guard"])
    world.listed(f'[services]\nreports = "http://localhost:{inside.port}"')
    assert guard.mode() == "block"
    assert (await arc.http.service("reports").get("/")).text == "hello"


async def test_the_certificate_is_checked_against_the_name(world, tmp_path, monkeypatch):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key, now = ec.generate_private_key(ec.SECP256R1()), dt.datetime.now(dt.UTC)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "site.test")])
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(1)
        .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("site.test")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )  # fmt: skip
    pem = tmp_path / "server.pem"
    pem.write_bytes(
        certificate.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    own = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    own.load_cert_chain(pem)
    site = await world.server(public=True, ssl=own)
    world.names |= {"site.test": ["127.0.0.1"], "other.test": ["127.0.0.1"]}
    with pytest.raises(http.Unreachable, match="CERTIFICATE_VERIFY_FAILED"):
        await arc.http.get(f"https://site.test:{site.port}/")  # signed by nobody we trust

    trusting = ssl.create_default_context(cafile=str(pem))
    monkeypatch.setattr("httpx.create_ssl_context", lambda **_: trusting)
    http._parts.cache_clear()
    try:
        assert (await arc.http.get(f"https://site.test:{site.port}/")).text == "hello"
        with pytest.raises(http.Unreachable, match="CERTIFICATE_VERIFY_FAILED"):
            await arc.http.get(f"https://other.test:{site.port}/")
    finally:
        http._parts.cache_clear()


def test_what_a_web_client_is_told():
    for error in (http.Refused, http.Unreachable, http.TimedOut, http.TooLarge):
        assert error("10.0.0.1 secret").public_message and "10.0" not in error("10.0.0.1").public_message
    assert http.Refused.http_status == 400
