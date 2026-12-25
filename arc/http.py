"""
arc.http
--------
Calling another server: the one checked way out of ARC.

    response = await arc.http.get(url)                             # any public address, also one a user typed
    response = await arc.http.service("reports").get("/monthly")   # one named in config/services.toml

The first kind never reaches an internal address (this machine, the private network, a cloud provider's internal
address), whatever is typed, whatever its name resolves to and wherever it redirects:

  1. only http and https;
  2. the name is looked up, and refused if ANY of its addresses is internal;
  3. the connection goes to the very address that was checked, so a second DNS answer can't change it. The certificate
     is still checked against the name;
  4. all of it again for every redirect. The caller's own headers (an API key) are not sent on to another server;
  5. the whole call has a time limit, and the answer a size limit;
  6. if `config/services.toml` lists outside sites, only those.

There is no option to skip this. A service inside is an operator's decision, so it is named in that file, on the
server, and code asks for it by that name; it is only ever reached at its own address, and a redirect elsewhere is refused.

The answer is an `httpx.Response`, read completely. An error status is an answer, not an error (`raise_for_status()`).
What goes wrong is an `HttpError`: `Refused`, `Blocked`, `Unreachable`, `TimedOut` or `TooLarge`; over HTTP the gateway answers with
its short sentence, and the details go to the log. HTTP_PROXY is not used: a proxy would look the name up itself.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import socket
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from . import _services_file, guard

if TYPE_CHECKING:
    import httpx

DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_BYTES = 25 * 1024 * 1024
_CONNECT_TIMEOUT_SECONDS = 10.0
_MAX_REDIRECTS = 5
# Sent on when a redirect leads to another server; anything else the caller set may be meant for the first one only.
_SENT_ON = frozenset(
    {"accept", "accept-encoding", "accept-language", "connection", "content-length", "content-type", "host",
     "transfer-encoding", "user-agent"}
)  # fmt: skip


class HttpError(Exception):
    """A call that got no answer. `public_message` is what a web client may be told."""

    http_status = 502
    http_code = "upstream_failed"
    public_message = "The other server could not be reached."


class Refused(HttpError):
    """The address may not be called."""

    http_status = 400
    http_code = "address_refused"
    public_message = "This address can't be used."


class Blocked(HttpError):
    """Only an administrator can put this right, in `config/services.toml`."""

    http_status = 500
    http_code = "address_blocked"
    http_log_level = logging.ERROR
    public_message = guard.BLOCKED_MESSAGE


class NoSuchService(Blocked, LookupError):
    """`config/services.toml` has no service of this name."""


class Unreachable(HttpError):
    """No such name, no connection, or a connection that broke."""


class TimedOut(HttpError):
    http_status = 504
    http_code = "upstream_timeout"
    public_message = "The other server did not answer in time."


class TooLarge(HttpError):
    http_code = "upstream_too_large"
    public_message = "The other server's answer is too large."


# --------------------------------------------------------------------------- #
# The check
# --------------------------------------------------------------------------- #
async def check(url: str) -> None:
    """Raise `Refused` if `url` may not be called, `Unreachable` if its name has no address. Calls nothing. For telling a
    person at once; a later call checks again, as the answer may have changed."""
    import httpx

    try:
        parsed = httpx.URL(url)
    except (httpx.InvalidURL, TypeError, ValueError) as exc:
        raise Refused(f"not an address: {url!r:.200}") from exc
    await _addresses(parsed)


async def _addresses(url: httpx.URL) -> list[str]:
    """The checked addresses of `url`'s host, in the order the system prefers them."""
    host = url.raw_host.decode("ascii").lower().rstrip(".")
    if url.scheme not in ("http", "https") or not host:
        raise Refused(f"only http:// and https:// addresses can be called, not {str(url)!r:.200}")
    try:
        only = _services_file.current().outside
    except _services_file.ServicesFileError as exc:
        raise Blocked(str(exc)) from exc
    if only and host not in only and not any(host.endswith(item[1:]) for item in only if item.startswith("*.")):
        raise Refused(f"{host} is not one of the outside sites in {_services_file.FILE}")
    found = await _look_up(host, url.port or (443 if url.scheme == "https" else 80))
    for address in found:
        ip = guard.parse_ip(address)
        why = guard.why_internal(ip) if ip is not None else "not an IP address"
        if why is not None:
            raise Refused(
                f"{host} is {address}, {why}. A service of your own goes into {_services_file.FILE} and is "
                f"called with arc.http.service(name)"
            )
    return found


async def _look_up(host: str, port: int) -> list[str]:
    try:
        answers = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise Unreachable(f"no address found for {host}: {exc}") from exc
    return list(dict.fromkeys(answer[4][0] for answer in answers))


# --------------------------------------------------------------------------- #
# The call
# --------------------------------------------------------------------------- #
@functools.cache
def _parts() -> tuple[Any, Any, Any]:
    """httpx is only imported by a process that calls something. (httpx, transport to anywhere, transport to a service)"""
    import httpx

    certificates = httpx.create_ssl_context(trust_env=False)

    def plain() -> httpx.AsyncHTTPTransport:
        # no kept connections: they are pooled by IP address, and two names may share one
        limits = httpx.Limits(max_keepalive_connections=0)
        return httpx.AsyncHTTPTransport(verify=certificates, trust_env=False, limits=limits)

    class Checked(httpx.AsyncBaseTransport):
        """Sends each request (the first, and one per redirect) to an address that was checked just before."""

        def __init__(self) -> None:
            self._plain = plain()
            self._first: tuple | None = None

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            url = request.url
            addresses = await _addresses(url)
            origin = (url.scheme, url.raw_host, url.port)
            self._first = self._first or origin
            headers = request.headers
            if origin != self._first:
                headers = [(name, value) for name, value in headers.multi_items() if name.lower() in _SENT_ON]
            extensions = {**request.extensions, "sni_hostname": url.raw_host.decode("ascii")}
            for n, address in enumerate(addresses, 1):
                pinned = httpx.Request(
                    request.method, url.copy_with(host=address), headers=headers, stream=request.stream, extensions=extensions
                )
                try:
                    return await self._plain.handle_async_request(pinned)
                except (httpx.ConnectError, httpx.ConnectTimeout):  # nothing was sent yet: try the next one
                    if n == len(addresses):
                        raise
            raise Unreachable(f"no address found for {url.host}")

        async def aclose(self) -> None:
            await self._plain.aclose()

    class OneServer(httpx.AsyncBaseTransport):
        """Sends requests to one server, and refuses every other."""

        def __init__(self, base: httpx.URL) -> None:
            self._plain = plain()
            self._base = base

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            url, base = request.url, self._base
            if (url.scheme, url.raw_host, url.port) != (base.scheme, base.raw_host, base.port):
                raise Refused(f"the service at {base} redirected to {url.scheme}://{url.host}, which is not followed")
            return await self._plain.handle_async_request(request)

        async def aclose(self) -> None:
            await self._plain.aclose()

    return httpx, Checked, OneServer


async def _call(
    transport: Any,
    method: str,
    url: Any,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    follow_redirects: bool = True,
    headers: Any = None,
    params: Any = None,
    json: Any = None,
    data: Any = None,
    content: Any = None,
    files: Any = None,
    auth: Any = None,
) -> httpx.Response:
    httpx, _, _ = _parts()
    limits = httpx.Timeout(timeout, connect=min(timeout, _CONNECT_TIMEOUT_SECONDS))
    shown = f"{method} {str(url).partition('?')[0]:.200}"  # a query may hold a key: not for the log
    try:
        async with (
            asyncio.timeout(timeout),
            httpx.AsyncClient(
                transport=transport, timeout=limits, trust_env=False, follow_redirects=follow_redirects,
                max_redirects=_MAX_REDIRECTS, headers={"User-Agent": "arc"},
            ) as client,
            client.stream(
                method, url, headers=headers, params=params, json=json, data=data, content=content, files=files,
                **({"auth": auth} if auth is not None else {}),
            ) as response,
        ):  # fmt: skip
            body = bytearray()
            async for piece in response.aiter_bytes():  # unpacked: a small answer can hold a huge one
                body += piece
                if len(body) > max_bytes:
                    raise TooLarge(f"{shown}: the answer is larger than {max_bytes} bytes")
            gone = ("content-encoding", "content-length", "transfer-encoding")  # of the packed answer
            kept = [(name, value) for name, value in response.headers.multi_items() if name.lower() not in gone]
            return httpx.Response(
                response.status_code, headers=kept, content=bytes(body), request=response.request, history=response.history
            )
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise TimedOut(f"{shown}: no complete answer within {timeout:g} seconds") from exc
    except httpx.InvalidURL as exc:
        raise Refused(f"not an address: {str(url)!r:.200}") from exc
    except httpx.UnsupportedProtocol as exc:
        raise Refused(f"only http:// and https:// addresses can be called, not {str(url)!r:.200}") from exc
    except (httpx.TransportError, httpx.TooManyRedirects, httpx.DecodingError) as exc:
        raise Unreachable(f"{shown}: {type(exc).__name__}: {exc}") from exc


class _Verbs:
    async def request(self, method: str, url: str, **options: Any) -> httpx.Response:
        raise NotImplementedError

    async def get(self, url: str, **options: Any) -> httpx.Response:
        return await self.request("GET", url, **options)

    async def head(self, url: str, **options: Any) -> httpx.Response:
        return await self.request("HEAD", url, **options)

    async def post(self, url: str, **options: Any) -> httpx.Response:
        return await self.request("POST", url, **options)

    async def put(self, url: str, **options: Any) -> httpx.Response:
        return await self.request("PUT", url, **options)

    async def patch(self, url: str, **options: Any) -> httpx.Response:
        return await self.request("PATCH", url, **options)

    async def delete(self, url: str, **options: Any) -> httpx.Response:
        return await self.request("DELETE", url, **options)


class _Anywhere(_Verbs):
    async def request(self, method: str, url: str, **options: Any) -> httpx.Response:
        """Call `url`. Options: `headers`, `params`, `json`, `data`, `content`, `files`, `auth`, `follow_redirects` (yes),
        `timeout` (seconds for the whole call, 30) and `max_bytes` (of the answer, 25 MB)."""
        return await _call(_parts()[1](), method, url, **options)


class Service(_Verbs):
    """One entry of `config/services.toml`. Calls take a path, not an address."""

    def __init__(self, name: str, base: str) -> None:
        self.name = name
        self.base = base

    async def request(self, method: str, path: str, **options: Any) -> httpx.Response:
        """Call `path` (starting with /) of this service. The options are those of `arc.http.request`."""
        httpx, _, one_server = _parts()
        if not isinstance(path, str) or not path.startswith("/"):
            raise Refused(f"service {self.name!r}: a path starts with /, got {path!r:.200}")
        base = httpx.URL(self.base)
        url = httpx.URL(self.base + path)
        if not (url.path + "/").startswith(base.path.rstrip("/") + "/"):
            raise Refused(f"service {self.name!r}: {path!r:.200} leaves {self.base}")
        return await _call(one_server(base), method, url, **options)


def service(name: str) -> Service:
    """The service called `name` in `config/services.toml`. Never pass a name that came from a request."""
    try:
        services = _services_file.current().services
    except _services_file.ServicesFileError as exc:
        raise Blocked(str(exc)) from exc
    base = services.get(name)
    if base is None:
        raise NoSuchService(
            f"there is no service {name!r} in {_services_file.FILE} (it has: {', '.join(sorted(services)) or 'none'}). Add it "
            f'there, below [services]: {name} = "http://127.0.0.1:<port>"'
        )
    if urlsplit(base).scheme == "tcp":
        raise NoSuchService(f"service {name!r} is a tcp:// one: connect to it with its own package, not arc.http")
    return Service(name, base)


_anywhere = _Anywhere()
request = _anywhere.request
get = _anywhere.get
head = _anywhere.head
post = _anywhere.post
put = _anywhere.put
patch = _anywhere.patch
delete = _anywhere.delete
