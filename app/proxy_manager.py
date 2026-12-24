"""Proxy parsing and sticky leasing.

One task keeps one proxy for its whole life: queue position and login
session are tied to the IP, so rotating mid-task breaks the task.
Rotation happens between tasks, never inside one.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass
class Proxy:
    host: str
    port: int
    username: str | None = None
    password: str | None = None
    scheme: str = "http"

    @property
    def key(self) -> str:
        return f"{self.host}:{self.port}:{self.username or ''}"

    def playwright_dict(self) -> dict:
        data = {"server": f"{self.scheme}://{self.host}:{self.port}"}
        if self.username:
            data["username"] = self.username
        if self.password:
            data["password"] = self.password
        return data

    def masked(self) -> str:
        return f"{self.scheme}://{self.host}:{self.port}" + (
            f" (user {self.username})" if self.username else ""
        )


def parse_proxy_line(line: str) -> Proxy:
    """Accept: host:port | host:port:user:pass | user:pass@host:port |
    scheme://user:pass@host:port"""
    text = line.strip()
    if not text:
        raise ValueError("empty proxy line")
    scheme = "http"
    if "://" in text:
        scheme, text = text.split("://", 1)
    username = password = None
    if "@" in text:
        creds, text = text.rsplit("@", 1)
        if ":" in creds:
            username, password = creds.split(":", 1)
        else:
            username = creds
        host, _, port = text.rpartition(":")
    else:
        parts = text.split(":")
        if len(parts) == 2:
            host, port = parts
        elif len(parts) == 4:
            host, port, username, password = parts
        else:
            raise ValueError(f"unrecognised proxy format: {line!r}")
    if scheme not in ("http", "https", "socks5"):
        raise ValueError(f"unsupported proxy scheme: {scheme!r}")
    if not host or not port.isdigit() or not 1 <= int(port) <= 65535:
        raise ValueError(f"unrecognised proxy format: {line!r}")
    return Proxy(host=host, port=int(port), username=username,
                 password=password, scheme=scheme)


def parse_proxy_list(text: str) -> tuple[list[Proxy], list[str]]:
    proxies, errors, seen = [], [], set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            proxy = parse_proxy_line(line)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        if proxy.key in seen:  # 5,000-account lists often repeat lines
            continue
        seen.add(proxy.key)
        proxies.append(proxy)
    return proxies, errors


@dataclass
class _Lease:
    proxy: Proxy
    task_id: int
    leased_at: float = field(default_factory=time.time)


class ProxyManager:
    """In-memory sticky leases + cooldown for failing proxies.

    Rotation is least-recently-used between tasks (never inside one):
    first-fit would hammer the first proxy in the list for every
    sequential task. Leases expire so a crashed worker cannot pin a
    proxy forever.
    """

    def __init__(self, proxies: list[Proxy] | None = None,
                 lease_ttl_seconds: int = 3600):
        self._proxies: dict[str, Proxy] = {p.key: p for p in (proxies or [])}
        self._leases: dict[str, _Lease] = {}
        self._cooldown_until: dict[str, float] = {}
        self._last_used: dict[str, float] = {}
        self._failures: dict[str, int] = {}
        self.lease_ttl_seconds = lease_ttl_seconds

    def add(self, proxy: Proxy) -> None:
        self._proxies[proxy.key] = proxy

    def _reap_expired(self, now: float) -> None:
        stale = [k for k, lease in self._leases.items()
                 if now - lease.leased_at > self.lease_ttl_seconds]
        for key in stale:
            del self._leases[key]

    def acquire(self, task_id: int) -> Proxy | None:
        now = time.time()
        self._reap_expired(now)
        candidates = [
            p for p in self._proxies.values()
            if p.key not in self._leases
            and self._cooldown_until.get(p.key, 0) <= now
        ]
        if not candidates:
            return None
        proxy = min(candidates,
                    key=lambda p: self._last_used.get(p.key, 0.0))
        self._leases[proxy.key] = _Lease(proxy=proxy, task_id=task_id)
        self._last_used[proxy.key] = now
        return proxy

    def release(self, proxy: Proxy, failed: bool = False,
                cooldown_seconds: int = 300) -> None:
        self._leases.pop(proxy.key, None)
        if failed:
            self._failures[proxy.key] = self._failures.get(proxy.key, 0) + 1
            # Repeat failures cool down longer (5m, 10m, 20m, cap 1h).
            backoff = min(cooldown_seconds * 2 ** (self._failures[proxy.key] - 1),
                          3600)
            self._cooldown_until[proxy.key] = time.time() + backoff
        else:
            self._failures.pop(proxy.key, None)

    def available_count(self) -> int:
        now = time.time()
        self._reap_expired(now)
        return sum(
            1 for p in self._proxies.values()
            if p.key not in self._leases
            and self._cooldown_until.get(p.key, 0) <= now
        )

    def stats(self) -> dict:
        now = time.time()
        self._reap_expired(now)
        return {
            "total": len(self._proxies),
            "leased": len(self._leases),
            "cooling_down": sum(
                1 for until in self._cooldown_until.values() if until > now),
            "available": self.available_count(),
        }
