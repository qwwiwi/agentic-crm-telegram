"""In-memory sliding-window rate limiter and the client-address helper.

- Every key is pruned against its own window.
- The number of keys is capped. When the table is full of live keys, a new key counts
  as limited (fail closed) instead of being tracked or let through. In the public demo
  a new key is then let through uncounted: there is nothing to guess, a flood of addresses
  must not shut other visitors out, and the limit of the whole demo (``app.public_gate``)
  still holds. Nobody's counter is ever dropped to make room.
- ``PUBLIC_RL_ENABLED=false`` is the emergency switch that turns the limits off, except
  buckets opened with ``mandatory=True``: authentication stays limited.

Client address: the connection's, unless ``TRUSTED_PROXY_IPS`` names the reverse proxies
in front of the API; only then is ``X-Forwarded-For`` read.
"""

from __future__ import annotations

import ipaddress
import os
import threading
import time
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field

from fastapi import Request

# Hard ceiling on tracked keys. Past this, new keys are refused (reported as
# limited) rather than admitted — see FAIL-CLOSED OVERFLOW above.
_MAX_KEYS = 5000

# Full sweeps are O(N); never run one more often than this.
_SWEEP_INTERVAL_SECONDS = 5.0

@dataclass
class _Bucket:
    """Hit timestamps for one key, plus the window they must be judged against."""

    window: float
    hits: deque[float] = field(default_factory=deque)


def enabled() -> bool:
    """False when the emergency switch is set."""
    return os.getenv("PUBLIC_RL_ENABLED", "true").strip().lower() not in ("false", "0", "no")


def _prune_locked(bucket: _Bucket, now: float) -> None:
    """Drop this bucket's own expired hits. Caller MUST hold the lock."""
    cutoff = now - bucket.window
    while bucket.hits and bucket.hits[0] <= cutoff:
        bucket.hits.popleft()


class Limiter:
    """One key table with its own lock, key cap and sweep clock.

    The module functions below use the shared default instance. A surface that can be
    flooded from many addresses may get an instance of its own, so its keys never fill
    the shared table and make the other checks fail closed.

    ``max_keys=None`` reads the module's ``_MAX_KEYS`` on every call (tests
    patch it for the default instance).
    """

    def __init__(self, max_keys: int | None = None) -> None:
        self.hits: dict[str, _Bucket] = {}
        self.lock = threading.Lock()
        self.last_sweep = 0.0
        self._max_keys = max_keys
        self.admit_untracked = False

    def _cap(self) -> int:
        return _MAX_KEYS if self._max_keys is None else self._max_keys

    def _sweep_locked(self, now: float, keep: frozenset[str] = frozenset()) -> None:
        """Drop expired hits and empty buckets, never a bucket in ``keep`` (the
        keys of the hit being checked: it records into them right after).
        Caller MUST hold the lock."""
        self.last_sweep = now
        for key in list(self.hits.keys()):
            bucket = self.hits[key]
            _prune_locked(bucket, now)  # each bucket judged by its OWN window
            if not bucket.hits and key not in keep:
                del self.hits[key]

    def _room_locked(self, now: float, new: int, keep: frozenset[str] = frozenset()) -> bool:
        """True when ``new`` more keys fit. Sweeps only when full, at most once
        per interval, so a flood cannot turn every request into an O(N) pass;
        the sweep keeps the buckets in ``keep``. Caller MUST hold the lock."""
        if len(self.hits) + new <= self._cap():
            return True
        if (now - self.last_sweep) >= _SWEEP_INTERVAL_SECONDS:
            self._sweep_locked(now, keep)
        return len(self.hits) + new <= self._cap()

    def rate_limited(self, key: str, limit: int, window: float = 60.0, *,
                     mandatory: bool = False) -> bool:
        """See the module function ``rate_limited``."""
        return self.hit_all(((key, limit),), window, mandatory=mandatory)

    def hit_all(self, checks: Sequence[tuple[str, int]], window: float = 60.0, *,
                mandatory: bool = False) -> bool:
        """All-or-nothing sliding window over several keys: True (limited) if ANY
        ``(key, limit)`` is over, checked in the given order; then nothing is
        recorded and no key is admitted. Otherwise one hit is recorded in every
        key. Put the global key first: a hit it refuses never creates the
        per-IP entry, and a hit refused per IP never takes a global slot."""
        if not mandatory and not enabled():
            return False
        now = time.monotonic()
        with self.lock:
            missing: list[str] = []
            for key, limit in checks:
                bucket = self.hits.get(key)
                if bucket is None:
                    if limit <= 0:
                        return True
                    missing.append(key)
                    continue
                # A key may be reused with a different window; the latest one wins.
                bucket.window = window
                _prune_locked(bucket, now)
                if len(bucket.hits) >= limit:
                    return True
            # Admission control BEFORE insert (no defaultdict); at capacity means
            # «under flood»: fail closed. The sweep it may run keeps this hit's
            # checked buckets (an all-expired one is empty, yet recorded below).
            if missing and not self._room_locked(
                    now, len(missing), frozenset(key for key, _ in checks)):
                if not self.admit_untracked:
                    return True
                missing = []
            for key in missing:
                self.hits[key] = _Bucket(window=window)
            for key, _ in checks:
                if key in self.hits:
                    self.hits[key].hits.append(now)
            return False

    def over_limit(self, key: str, limit: int, window: float = 60.0, *,
                   mandatory: bool = False) -> bool:
        """See the module function ``over_limit``."""
        if not mandatory and not enabled():
            return False
        now = time.monotonic()
        with self.lock:
            bucket = self.hits.get(key)
            if bucket is None:
                return False
            _prune_locked(bucket, now)
            return len(bucket.hits) >= limit

    def key_count(self) -> int:
        """Number of live buckets – memory-growth assertions in tests."""
        with self.lock:
            return len(self.hits)

    def reset(self) -> None:
        """Clear every bucket – test isolation only."""
        with self.lock:
            self.hits.clear()
            self.last_sweep = 0.0


_default = Limiter()
# The default table and its lock under their historical names (tests read them).
_rl_hits = _default.hits
_rl_lock = _default.lock


def rate_limited(key: str, limit: int, window: float = 60.0, *, mandatory: bool = False) -> bool:
    """Sliding-window limiter. Returns True if this hit is OVER the limit.

    Records the hit only when it is allowed, so a caller that is already over
    does not push its own window forward and lock itself out indefinitely.

    ``mandatory=True`` makes this bucket IGNORE the ``PUBLIC_RL_ENABLED`` switch.
    The switch is for unblocking honest users behind one shared address; it must never
    strip brute-force protection from authentication, where the limiter is a security
    control rather than an abuse damper.
    """
    return _default.rate_limited(key, limit, window, mandatory=mandatory)


def hit_all(checks: Sequence[tuple[str, int]], window: float = 60.0, *,
            mandatory: bool = False) -> bool:
    """``Limiter.hit_all`` on the shared table."""
    return _default.hit_all(checks, window, mandatory=mandatory)


def over_limit(key: str, limit: int, window: float = 60.0, *, mandatory: bool = False) -> bool:
    """Check a bucket WITHOUT recording a hit and WITHOUT admitting a new key.

    For gates that must run BEFORE the work they protect (e.g. refusing a blocked
    IP before it can test a guess). Such a gate runs on every request, so it must
    not consume limiter capacity or count legitimate traffic — hence check-only.
    An unknown key is by definition not over its limit.
    """
    return _default.over_limit(key, limit, window, mandatory=mandatory)


# ── Trusted reverse proxies ───────────────────────────────────────────────────
#
# ``TRUSTED_PROXY_IPS`` (comma-separated IPs / CIDRs) names the proxies in front of the
# API. Empty (default): ``X-Forwarded-For`` is not read. Read from the environment at
# import; ``app.config`` re-applies its own value (which also sees ``.env``), and a bad
# value fails either path at startup.

_Net = ipaddress.IPv4Network | ipaddress.IPv6Network
_Addr = ipaddress.IPv4Address | ipaddress.IPv6Address

# A proxy on this host connects from loopback. Trusted once the setting is on; only a
# process on this host can connect from it.
_LOOPBACK: tuple[_Net, ...] = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
)


def parse_trusted_proxies(raw: str) -> tuple[_Net, ...]:
    """Parse `TRUSTED_PROXY_IPS`. Raises ValueError on anything doubtful.

    Blank value -> empty tuple. Every comma-separated item must be an IP or a
    CIDR without host bits; empty items, ports and /0 are refused so a typo can
    never silently widen trust.
    """
    if not raw.strip():
        return ()
    nets: list[_Net] = []
    for item in raw.split(","):
        item = item.strip()
        try:
            net = ipaddress.ip_network(item, strict=True)
        except ValueError as exc:
            raise ValueError(f"TRUSTED_PROXY_IPS: invalid entry {item!r}: {exc}") from exc
        if (isinstance(net, ipaddress.IPv6Network) and net.prefixlen >= 96
                and net.network_address.ipv4_mapped):
            # Peers and hops are unmapped before matching, so match as IPv4.
            net = ipaddress.ip_network(f"{net.network_address.ipv4_mapped}/{net.prefixlen - 96}")
        if net.prefixlen == 0:
            raise ValueError(f"TRUSTED_PROXY_IPS: {item!r} would trust every address")
        nets.append(net)
    return tuple(nets)


_trusted_proxies: tuple[_Net, ...] = parse_trusted_proxies(os.getenv("TRUSTED_PROXY_IPS", ""))
_group_ipv6 = False


def configure_public_demo(on: bool) -> None:
    """The limits of the public demo: one IPv6 /56 is one client (a subscriber may hold
    all of it), an IPv4 address written as IPv6 is that IPv4 client, and a full table lets a new key through uncounted instead of refusing it."""
    global _group_ipv6
    _group_ipv6 = on
    _default.admit_untracked = on


def _client_of(address: str) -> str:
    parsed = _parse_addr(address) if _group_ipv6 else None
    if isinstance(parsed, ipaddress.IPv6Address):
        return str(ipaddress.ip_network((parsed, 56), strict=False))
    return str(parsed or address)


def configure_trusted_proxies(raw: str) -> None:
    """Replace the trusted set. Invalid value raises and keeps the old set."""
    global _trusted_proxies
    _trusted_proxies = parse_trusted_proxies(raw)


def _parse_addr(value: str) -> _Addr | None:
    """One address from an XFF entry or socket peer; None when malformed.

    Accepts `ip`, `ip:port`, `[v6]`, `[v6]:port`; IPv4-mapped IPv6 is unmapped.
    """
    value = value.strip()
    if value.startswith("["):
        end = value.find("]")
        if end < 0:
            return None
        rest = value[end + 1:]
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return None
        value = value[1:end]
    elif value.count(":") == 1:
        value, port = value.split(":")
        if not port.isdigit():
            return None
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        return addr.ipv4_mapped
    return addr


def _is_trusted(addr: _Addr, trusted: tuple[_Net, ...]) -> bool:
    return any(addr.version == n.version and addr in n for n in trusted)


def resolve_client_ip(peer: str | None, xff: str | None, trusted: tuple[_Net, ...],
                      *, missing: str) -> str:
    """The client behind trusted proxies.

    The header is read only when the socket peer is itself trusted (loopback or a listed
    proxy). Then walk ``X-Forwarded-For`` from the right, skip trusted hops, return the
    first untrusted one. A malformed hop stops the walk at the last trusted address,
    never past it. All hops trusted: the leftmost one. ``missing`` is returned when there
    is no socket peer at all.
    """
    if peer is None:
        return missing
    current = _parse_addr(peer)
    if current is None or not (_is_trusted(current, trusted) or _is_trusted(current, _LOOPBACK)):
        return peer
    trusted_all = trusted + _LOOPBACK
    for raw in reversed((xff or "").split(",")):
        if not raw.strip():
            continue
        hop = _parse_addr(raw)
        if hop is None:
            break
        current = hop
        if not _is_trusted(hop, trusted_all):
            break
    return str(current)


def client_ip(request: Request) -> str:
    """The address a per-IP limit counts.

    Without ``TRUSTED_PROXY_IPS`` it is the address of the connection: ``X-Forwarded-For``
    is written by the client and is not read here. (uvicorn itself applies the header to a
    connection from 127.0.0.1, its ``--forwarded-allow-ips`` default: a proxy on this host.)
    With the setting, ``resolve_client_ip`` walks the header through the trusted proxies.
    """
    peer = request.client.host if request.client else None
    if _trusted_proxies:
        return _client_of(resolve_client_ip(peer, request.headers.get("x-forwarded-for"),
                                            _trusted_proxies, missing="?"))
    return _client_of(peer or "?")


def key_count() -> int:
    """Number of live buckets of the shared limiter — memory-growth assertions in tests."""
    return _default.key_count()


def reset_for_tests() -> None:
    """Clear every bucket of the shared limiter — test isolation only."""
    _default.reset()
