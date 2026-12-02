"""Outbound connection policy for tenant-supplied URLs (MCP servers): the SSRF guard.

One module, used by the API (registration and connection test) and the worker (tool calls):

- `OutboundPolicy.check(url)` at registration/update: https only (http only for hosts listed in
  EAP_MCP_DEV_ALLOW_HOSTS), no credentials in the URL, at most MAX_URL_LENGTH characters, a host is
  required, and every address the host resolves to must be public. Refused: private (RFC 1918, ULA),
  loopback, link-local (including cloud metadata 169.254.169.254), multicast, CGNAT (100.64.0.0/10),
  unspecified, reserved and any other non-global range, for IPv4 and IPv6, including IPv4 wrapped in
  IPv6 (IPv4-mapped ::ffff:a.b.c.d, 6to4 2002::/16, NAT64 64:ff9b::/96).
- `OutboundPolicy(only_hosts=...)` narrows a policy to those hosts: nothing else is reachable.
- `OutboundPolicy.http_client()` for the connection itself: an `httpx2.AsyncClient` whose transport
  re-checks the URL on every request and whose network backend resolves the host again at connect
  time, refuses blocked addresses and connects to the checked address itself (TLS still verifies the
  hostname). A name that resolved to a public address at registration and to 127.0.0.1 later (DNS
  rebinding) is refused before any connection is made. The client ignores proxy environment
  variables (a proxy would make the address check meaningless) and does not follow redirects.

Hosts in EAP_MCP_DEV_ALLOW_HOSTS (comma-separated, exact host names or IP literals, for local
development and tests only) may use http and may resolve to any address. The API and the worker call
`log_dev_allow_hosts_warning` at start: a non-empty list is one WARNING, never a refusal.

`OutboundPolicy.for_listed_hosts(entries)` is the reach of the tool `http.request_unsafe`: only the
hosts an operator listed in EAP_HTTP_UNSAFE_ALLOW_HOSTS (`host` or `host:port`, an IPv6 literal with a
port in brackets), over http or https, whatever address they resolve to. It never consults
EAP_MCP_DEV_ALLOW_HOSTS. `log_unsafe_hosts_warning` is the start-up warning for a non-empty list.

`OutboundPolicy.for_managed_runtime(runtime_id, endpoint)` is the policy of a platform-managed MCP
pod: it allows exactly that endpoint's scheme, host and port (the in-cluster service name resolves to
a private address, which is allowed for that one host by identity) and nothing else. It never
consults EAP_MCP_DEV_ALLOW_HOSTS. The grant is logged.

Errors are `OutboundBlocked` with a stable `code` (and `address_class` for blocked addresses); the
message never contains the URL, so it is safe to log and to return.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import socket
import typing
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

import anyio
import httpcore2
import httpx2

log = logging.getLogger("eap_secrets.outbound")

DEV_ALLOW_HOSTS_ENV = "EAP_MCP_DEV_ALLOW_HOSTS"
UNSAFE_HOSTS_ENV = "EAP_HTTP_UNSAFE_ALLOW_HOSTS"
MAX_URL_LENGTH = 2048

Resolver = Callable[[str, int], Awaitable[list[str]]]
IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_ALLOWED_SCHEMES = {"https"}
_DEFAULT_PORTS = {"https": 443, "http": 80}


class OutboundBlocked(Exception):
    """A URL or address the outbound policy refuses. `code` is a stable, loggable identifier."""

    def __init__(self, code: str, address_class: str | None = None) -> None:
        self.code = code
        self.address_class = address_class
        # args are the constructor arguments, so the error survives pickling (DBOS step errors).
        super().__init__(code, address_class)

    def __str__(self) -> str:
        suffix = f" ({self.address_class})" if self.address_class else ""
        return f"outbound connection refused: {self.code}{suffix}"


@dataclass(frozen=True)
class Target:
    scheme: str
    host: str
    port: int


def _ipv4_inside(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip.sixtofour is not None:
        return ip.sixtofour
    if ip in _NAT64:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def blocked_address_class(ip: IPAddress) -> str | None:
    """Why `ip` may not be connected to (a class name), or None when it is a public address."""
    if isinstance(ip, ipaddress.IPv6Address):
        inner = _ipv4_inside(ip)
        if inner is not None:
            return blocked_address_class(inner)
    if ip.is_unspecified:
        return "unspecified"
    if ip.is_loopback:
        return "loopback"
    if ip.is_link_local:
        return "link_local"
    if ip.is_multicast:
        return "multicast"
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT:
        return "cgnat"
    if ip.is_reserved:
        return "reserved"
    if ip.is_private:
        return "private"
    if not ip.is_global:
        return "non_global"
    return None


async def system_resolver(host: str, port: int) -> list[str]:
    """Every address the system resolver returns for `host` (A and AAAA)."""
    infos = await anyio.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def _listed_entry(entry: str) -> tuple[str, int | None]:
    """The host and the port (None: any) of one `host`, `host:port`, `[v6]:port` or bare IPv6 entry. ValueError
    for anything else; it never repeats the entry (it could be a pasted URL with a credential)."""
    bad = ValueError(f"{UNSAFE_HOSTS_ENV} entries must be a host name or IP address, optionally with :port")
    text = entry.strip()
    if not text or any(c in "/@?#%" or c.isspace() for c in text):
        raise bad
    port_text: str | None = None
    if text.startswith("["):
        host, closed, rest = text[1:].partition("]")
        if not closed or (rest and not rest.startswith(":")):
            raise bad
        port_text = rest[1:] if rest else None
    elif text.count(":") == 1:
        host, _, port_text = text.partition(":")
    else:
        host = text
    if ":" in host:
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise bad from None
    if port_text is not None and not (port_text.isascii() and port_text.isdigit() and 0 < int(port_text) < 65536):
        raise bad
    try:
        host = _normalise_host(host)
    except OutboundBlocked:
        raise bad from None
    if not host:
        raise bad
    return host, None if port_text is None else int(port_text)


def _normalise_host(host: str) -> str:
    host = host.strip().lower().rstrip(".")
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        raise OutboundBlocked("url_invalid") from None


class OutboundPolicy:
    def __init__(
        self,
        *,
        dev_allow_hosts: Iterable[str] = (),
        resolver: Resolver | None = None,
        max_url_length: int = MAX_URL_LENGTH,
        only_hosts: Iterable[str] | None = None,
    ) -> None:
        # When set, no other host is reachable (a provider definition's own hosts); every other rule still holds.
        self.only_hosts = None if only_hosts is None else frozenset(_normalise_host(h) for h in only_hosts)
        self.dev_allow_hosts = frozenset(h.strip().lower().rstrip(".") for h in dev_allow_hosts if h.strip())
        self._resolver = resolver or system_resolver
        self.max_url_length = max_url_length
        self._managed: tuple[str, Target] | None = None  # (runtime id, the one allowed endpoint)
        # `for_listed_hosts`: the ports each listed host may be reached on (None: any)
        self._listed_ports: dict[str, frozenset[int] | None] | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, **kwargs: typing.Any) -> OutboundPolicy:
        env = os.environ if env is None else env
        return cls(dev_allow_hosts=env.get(DEV_ALLOW_HOSTS_ENV, "").split(","), **kwargs)

    @classmethod
    def for_listed_hosts(cls, entries: Iterable[str], **kwargs: typing.Any) -> OutboundPolicy:
        """The policy that reaches exactly the listed hosts (see the module docstring); an empty list reaches
        nothing. ValueError for a malformed entry."""
        ports: dict[str, set[int] | None] = {}
        for entry in entries:
            host, port = _listed_entry(entry)
            if port is None:
                ports[host] = None
            elif (known := ports.setdefault(host, set())) is not None:
                known.add(port)
        policy = cls(dev_allow_hosts=ports, only_hosts=ports, **kwargs)
        policy._listed_ports = {h: None if p is None else frozenset(p) for h, p in ports.items()}
        return policy

    def _check_listed(self, host: str, port: int) -> None:
        if self._listed_ports is None:
            return
        ports = self._listed_ports.get(host, frozenset())
        if ports is not None and port not in ports:
            raise OutboundBlocked("url_host_not_allowed")

    def for_managed_runtime(self, runtime_id: str, endpoint: str) -> OutboundPolicy:
        """The policy for one managed runtime: exactly `endpoint`'s scheme, host and port, by identity.

        No dev allowlist (EAP_MCP_DEV_ALLOW_HOSTS is for hand-entered servers only), no other host,
        no other port. The endpoint comes from the platform's runtime adapter, never from a tenant."""
        try:
            parts = urlsplit(endpoint)
            port = parts.port
        except ValueError:
            raise OutboundBlocked("managed_endpoint_invalid") from None
        scheme = parts.scheme.lower()
        if scheme not in _DEFAULT_PORTS or not parts.hostname or parts.username is not None or parts.password is not None:
            raise OutboundBlocked("managed_endpoint_invalid")
        target = Target(scheme=scheme, host=_normalise_host(parts.hostname), port=port or _DEFAULT_PORTS[scheme])
        policy = OutboundPolicy(resolver=self._resolver, max_url_length=self.max_url_length)
        policy._managed = (runtime_id, target)
        log.info("outbound policy: managed runtime %s may reach %s:%d", runtime_id, target.host, target.port)
        return policy

    def _dev_allowed(self, host: str) -> bool:
        return host in self.dev_allow_hosts

    def check_url(self, url: str) -> Target:
        """The URL-shape rules (no DNS): scheme, credentials, length, host, port."""
        if len(url) > self.max_url_length:
            raise OutboundBlocked("url_too_long")
        if any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in url):
            raise OutboundBlocked("url_invalid")
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            raise OutboundBlocked("url_invalid") from None
        scheme = parts.scheme.lower()
        if scheme not in _DEFAULT_PORTS:
            raise OutboundBlocked("url_scheme_not_allowed")
        if "@" in parts.netloc or parts.username is not None or parts.password is not None:
            raise OutboundBlocked("url_credentials")
        if not parts.hostname:
            raise OutboundBlocked("url_host_missing")
        host = _normalise_host(parts.hostname)
        if not host:
            raise OutboundBlocked("url_host_missing")
        if self.only_hosts is not None and host not in self.only_hosts:
            raise OutboundBlocked("url_host_not_allowed")
        self._check_listed(host, port if port is not None else _DEFAULT_PORTS[scheme])
        if self._managed is not None:
            allowed = self._managed[1]
            target = Target(scheme=scheme, host=host, port=port or _DEFAULT_PORTS[scheme])
            if target != allowed:
                raise OutboundBlocked("managed_endpoint_mismatch")
            return target
        if scheme not in _ALLOWED_SCHEMES and not self._dev_allowed(host):
            raise OutboundBlocked("url_scheme_not_allowed")
        return Target(scheme=scheme, host=host, port=port or _DEFAULT_PORTS[scheme])

    async def resolve_checked(self, host: str, port: int) -> list[str]:
        """The addresses to connect to for host:port, after refusing any blocked one.

        Every resolved address must be allowed (not just the first), so a name with one public and
        one private record is refused."""
        host = _normalise_host(host.strip("[]"))
        self._check_listed(host, port)
        try:
            literal: IPAddress | None = ipaddress.ip_address(host)
        except ValueError:
            literal = None
        if literal is not None:
            addresses = [str(literal)]
        else:
            try:
                addresses = await self._resolver(host, port)
            except (OSError, UnicodeError):
                raise OutboundBlocked("host_unresolvable") from None
            if not addresses:
                raise OutboundBlocked("host_unresolvable")
        if self._dev_allowed(host) or (
            self._managed is not None and (host, port) == (self._managed[1].host, self._managed[1].port)
        ):
            return addresses
        if self._managed is not None:
            raise OutboundBlocked("managed_endpoint_mismatch")
        for address in addresses:
            try:
                ip = ipaddress.ip_address(address.split("%", 1)[0])
            except ValueError:
                raise OutboundBlocked("host_unresolvable") from None
            blocked = blocked_address_class(ip)
            if blocked is not None:
                raise OutboundBlocked("address_blocked", blocked)
        return addresses

    async def check(self, url: str) -> Target:
        """Registration-time check: URL shape plus DNS resolution to public addresses only."""
        target = self.check_url(url)
        await self.resolve_checked(target.host, target.port)
        return target

    def http_client(self, **kwargs: typing.Any) -> httpx2.AsyncClient:
        """An AsyncClient that enforces this policy on every request and every new connection.

        Takes AsyncClient keyword arguments (headers, timeout, auth, ...); `transport`, `proxy`,
        `trust_env`, `mounts` and `follow_redirects` are fixed by the policy."""
        for fixed in ("transport", "mounts", "proxy"):
            if kwargs.pop(fixed, None) is not None:
                raise ValueError(f"{fixed} is set by the outbound policy")
        kwargs.pop("follow_redirects", None)
        kwargs.pop("trust_env", None)
        return httpx2.AsyncClient(
            transport=GuardedTransport(self), trust_env=False, follow_redirects=False, **kwargs
        )

    def httpx_client_factory(self, **kwargs: typing.Any) -> httpx2.AsyncClient:
        """The `httpx_client_factory` shape FastMCP/MCP transports accept."""
        kwargs.setdefault("timeout", httpx2.Timeout(30.0, read=300.0))
        return self.http_client(**kwargs)


def log_dev_allow_hosts_warning(*, production: bool, env: Mapping[str, str] | None = None) -> None:
    """One WARNING naming the hosts of a non-empty EAP_MCP_DEV_ALLOW_HOSTS and what the list gives up; nothing
    for an empty one. `production`: EAP_AUTH_MODE=production, where the list is not meant to be set."""
    hosts = sorted(OutboundPolicy.from_env(env).dev_allow_hosts)
    if not hosts:
        return
    lead = (
        f"EAP_AUTH_MODE=production with {DEV_ALLOW_HOSTS_ENV} set, which is meant for development and test "
        "deployments only. " if production else ""
    )
    log.warning(
        "%s%s allows these hosts to use http and private addresses (for tool calls and MCP servers): %s. "
        "Credentials sent to them over http are not encrypted, and the private-address guard does not apply to them.",
        lead, DEV_ALLOW_HOSTS_ENV, ", ".join(hosts),
    )


def log_unsafe_hosts_warning(entries: Iterable[str], *, production: bool) -> None:
    """One WARNING naming the entries of a non-empty EAP_HTTP_UNSAFE_ALLOW_HOSTS; nothing for an empty one.
    ValueError for a malformed entry, so a typo fails the start rather than the first call."""
    listed = sorted(e.strip().lower() for e in entries if e.strip())
    if not listed:
        return
    OutboundPolicy.for_listed_hosts(listed)
    lead = (
        f"EAP_AUTH_MODE=production with {UNSAFE_HOSTS_ENV} set, which is meant for development and test "
        "deployments only. " if production else ""
    )
    log.warning(
        "%s%s makes the tool http.request_unsafe available for these hosts, over http or https, private addresses "
        "included: %s. What is sent over http, credentials included, travels in plaintext.",
        lead, UNSAFE_HOSTS_ENV, ", ".join(listed),
    )


class _GuardedBackend(httpcore2.AsyncNetworkBackend):
    """Resolves and checks at connect time, then connects to the checked address (no second lookup)."""

    def __init__(self, policy: OutboundPolicy) -> None:
        self._policy = policy
        self._inner = httpcore2.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Iterable[typing.Any] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        addresses = await self._policy.resolve_checked(host, port)
        last: Exception | None = None
        for address in addresses:
            try:
                return await self._inner.connect_tcp(
                    address, port, timeout=timeout, local_address=local_address, socket_options=socket_options
                )
            except httpcore2.ConnectError as exc:  # try the next checked address
                last = exc
        assert last is not None
        raise last

    async def connect_unix_socket(self, *args: typing.Any, **kwargs: typing.Any) -> httpcore2.AsyncNetworkStream:
        raise OutboundBlocked("url_scheme_not_allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class GuardedTransport(httpx2.AsyncHTTPTransport):
    """httpx2's default transport with the policy's URL check per request and a guarded backend."""

    def __init__(self, policy: OutboundPolicy) -> None:
        super().__init__(trust_env=False)
        self._policy = policy
        # Same pool httpx2 builds, with our network backend: every new TCP connection goes through
        # _GuardedBackend. (Covered by the DNS-rebinding test, which fails if this stops applying.)
        self._pool = httpcore2.AsyncConnectionPool(
            ssl_context=httpx2.create_ssl_context(trust_env=False),
            max_connections=100,
            max_keepalive_connections=20,
            keepalive_expiry=5.0,
            network_backend=_GuardedBackend(policy),
        )

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self._policy.check_url(str(request.url))
        return await super().handle_async_request(request)


__all__ = [
    "DEV_ALLOW_HOSTS_ENV",
    "MAX_URL_LENGTH",
    "GuardedTransport",
    "OutboundBlocked",
    "OutboundPolicy",
    "Resolver",
    "Target",
    "blocked_address_class",
    "log_dev_allow_hosts_warning",
    "log_unsafe_hosts_warning",
    "UNSAFE_HOSTS_ENV",
    "system_resolver",
]
