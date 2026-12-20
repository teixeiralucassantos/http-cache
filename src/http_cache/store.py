"""The cache store: keys, variants, eviction and statistics."""

from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from .freshness import Decision, Request, Response, evaluate


def normalize_url(url: str, *, ignore_params: frozenset[str] = frozenset()) -> str:
    """Canonicalise a URL so equivalent spellings share a cache entry.

    Lowercases the scheme and host, drops a default port and the fragment, and
    sorts the query — ``?b=2&a=1`` and ``?a=1&b=2`` are the same resource, and
    caching them separately halves the hit rate for no reason.
    """
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = parts.hostname or ""
    host = host.lower()

    port = parts.port
    default_port = {"http": 80, "https": 443}.get(scheme)
    netloc = host if port in (None, default_port) else f"{host}:{port}"
    if parts.username:
        credentials = parts.username + (f":{parts.password}" if parts.password else "")
        netloc = f"{credentials}@{netloc}"

    query = parse_qsl(parts.query, keep_blank_values=True)
    if ignore_params:
        query = [(k, v) for k, v in query if k.lower() not in ignore_params]
    sorted_query = "&".join(f"{k}={v}" for k, v in sorted(query))

    path = parts.path or "/"
    return urlunsplit((scheme, netloc, path, sorted_query, ""))


def variant_key(request: Request, vary_headers: frozenset[str]) -> tuple[tuple[str, str], ...]:
    """The request-header values a stored variant was selected on.

    A response that varies on ``Accept-Encoding`` must not be served to a
    client that did not ask for the same encoding, so the varying headers are
    part of the key rather than checked afterwards.
    """
    return tuple(
        sorted((name, request.header(name) or "") for name in vary_headers)
    )


@dataclass(frozen=True)
class CacheKey:
    """What identifies a stored entry."""

    method: str
    url: str
    variant: tuple[tuple[str, str], ...] = ()

    def __str__(self) -> str:
        suffix = "".join(f" {name}={value!r}" for name, value in self.variant)
        return f"{self.method} {self.url}{suffix}"


@dataclass
class Statistics:
    """Counters for judging whether the cache is earning its keep."""

    hits: int = 0
    misses: int = 0
    revalidations: int = 0
    validated: int = 0       # revalidation returned 304
    refreshed: int = 0       # revalidation returned a new body
    bypasses: int = 0
    stores: int = 0
    evictions: int = 0
    invalidations: int = 0

    @property
    def lookups(self) -> int:
        return self.hits + self.misses + self.revalidations + self.bypasses

    @property
    def hit_ratio(self) -> float:
        return self.hits / self.lookups if self.lookups else 0.0

    @property
    def effective_hit_ratio(self) -> float:
        """Hits plus successful revalidations.

        A 304 still saves the body transfer, so counting only full hits
        understates what the cache is doing.
        """
        if not self.lookups:
            return 0.0
        return (self.hits + self.validated) / self.lookups

    def as_dict(self) -> dict:
        return {
            "lookups": self.lookups,
            "hits": self.hits,
            "misses": self.misses,
            "revalidations": self.revalidations,
            "validated_304": self.validated,
            "refreshed": self.refreshed,
            "bypasses": self.bypasses,
            "stores": self.stores,
            "evictions": self.evictions,
            "invalidations": self.invalidations,
            "hit_ratio": round(self.hit_ratio, 4),
            "effective_hit_ratio": round(self.effective_hit_ratio, 4),
        }

    def format(self) -> str:
        return (
            f"{self.lookups} lookups: {self.hits} hit, {self.validated} validated, "
            f"{self.misses} miss, {self.bypasses} bypass "
            f"({self.hit_ratio:.0%} hit, {self.effective_hit_ratio:.0%} effective)"
        )


class HTTPCache:
    """An in-memory HTTP cache with LRU eviction and variant support.

    >>> cache = HTTPCache()
    >>> cache.lookup(Request(url="https://x.test/a"))[0] is Decision.MISS
    True
    """

    def __init__(
        self,
        *,
        max_entries: int = 1000,
        max_bytes: int | None = None,
        ignore_params: frozenset[str] = frozenset(),
        heuristic: bool = True,
        shared: bool = True,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        if max_bytes is not None and max_bytes < 1:
            raise ValueError("max_bytes must be positive")

        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.ignore_params = ignore_params
        self.heuristic = heuristic
        self.shared = shared

        self._entries: OrderedDict[CacheKey, Response] = OrderedDict()
        #: Which Vary headers each URL's variants were selected on.
        self._vary: dict[tuple[str, str], frozenset[str]] = {}
        self._lock = threading.RLock()
        self.statistics = Statistics()

    # -- keys -------------------------------------------------------------
    def _url_key(self, request: Request) -> tuple[str, str]:
        return request.method, normalize_url(request.url, ignore_params=self.ignore_params)

    def key_for(self, request: Request) -> CacheKey:
        method, url = self._url_key(request)
        vary = self._vary.get((method, url), frozenset())
        return CacheKey(method=method, url=url, variant=variant_key(request, vary))

    # -- size -------------------------------------------------------------
    @property
    def total_bytes(self) -> int:
        return sum(len(r.body) for r in self._entries.values())

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, request: Request) -> bool:
        return self.key_for(request) in self._entries

    # -- reads --------------------------------------------------------------
    def lookup(
        self, request: Request, *, now: datetime | None = None
    ) -> tuple[Decision, Response | None]:
        """Decide what to do, and return the stored response if any."""
        with self._lock:
            key = self.key_for(request)
            stored = self._entries.get(key)
            decision = evaluate(request, stored, now=now, heuristic=self.heuristic)

            if stored is not None and decision is not Decision.BYPASS:
                self._entries.move_to_end(key)

            if decision is Decision.FRESH:
                self.statistics.hits += 1
            elif decision is Decision.REVALIDATE:
                self.statistics.revalidations += 1
            elif decision is Decision.BYPASS:
                self.statistics.bypasses += 1
            else:
                self.statistics.misses += 1

            return decision, stored if decision in (Decision.FRESH, Decision.REVALIDATE) else None

    def get(self, request: Request) -> Response | None:
        """The stored response regardless of freshness, without counting."""
        with self._lock:
            return self._entries.get(self.key_for(request))

    # -- writes -------------------------------------------------------------
    def store(self, request: Request, response: Response) -> bool:
        """Store ``response`` if permitted; return whether it was stored."""
        if not response.is_storable(method=request.method):
            return False
        if self.shared and response.cache_control.private:
            # A private response belongs to one user; a shared cache must not
            # hold it where another request could be served from it.
            return False

        with self._lock:
            method, url = self._url_key(request)
            varies_on_everything, vary = response.vary
            if varies_on_everything:
                return False

            previous = self._vary.get((method, url))
            if previous is not None and previous != vary:
                # The resource changed what it varies on; old variants were
                # selected on the wrong headers and cannot be matched again.
                self._drop_url(method, url)
            self._vary[(method, url)] = vary

            key = CacheKey(method=method, url=url, variant=variant_key(request, vary))
            self._entries[key] = response
            self._entries.move_to_end(key)
            self.statistics.stores += 1
            self._evict()
            return True

    def record_validation(self, request: Request, fresh_headers: dict[str, str]) -> Response | None:
        """Apply a 304 to the stored entry and return the refreshed response."""
        with self._lock:
            key = self.key_for(request)
            stored = self._entries.get(key)
            if stored is None:
                return None
            updated = stored.with_updated_headers(fresh_headers)
            self._entries[key] = updated
            self._entries.move_to_end(key)
            self.statistics.validated += 1
            return updated

    def record_refresh(self, request: Request, response: Response) -> bool:
        """Replace the stored entry after a revalidation returned a body."""
        self.statistics.refreshed += 1
        return self.store(request, response)

    def invalidate(self, request: Request) -> int:
        """Drop every variant for this URL; returns how many went.

        An unsafe method invalidates the resource it acted on, otherwise a
        cache keeps serving the state from before the write.
        """
        with self._lock:
            method, url = self._url_key(request)
            removed = self._drop_url("GET", url) + self._drop_url("HEAD", url)
            if method not in ("GET", "HEAD"):
                removed += self._drop_url(method, url)
            self.statistics.invalidations += removed
            return removed

    def _drop_url(self, method: str, url: str) -> int:
        keys = [k for k in self._entries if k.method == method and k.url == url]
        for key in keys:
            del self._entries[key]
        self._vary.pop((method, url), None)
        return len(keys)

    def _evict(self) -> None:
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)
            self.statistics.evictions += 1
        if self.max_bytes is not None:
            while len(self._entries) > 1 and self.total_bytes > self.max_bytes:
                self._entries.popitem(last=False)
                self.statistics.evictions += 1

    def purge_stale(self, *, now: datetime | None = None) -> int:
        """Remove entries that are stale and cannot be revalidated."""
        now = now or datetime.now(timezone.utc)
        with self._lock:
            doomed = [
                key
                for key, response in self._entries.items()
                if not response.is_fresh(now, heuristic=self.heuristic)
                and not response.can_revalidate
            ]
            for key in doomed:
                del self._entries[key]
            return len(doomed)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._vary.clear()

    def keys(self) -> list[CacheKey]:
        return list(self._entries)
