"""Age, freshness and what a cache is allowed to do with a stored response."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum

from .headers import (
    CacheControl,
    ETag,
    parse_age,
    parse_cache_control,
    parse_etag_list,
    parse_http_date,
    parse_vary,
)

#: Status codes a cache may store without being told to.
CACHEABLE_STATUSES = frozenset({200, 203, 204, 206, 300, 301, 308, 404, 405, 410, 414, 501})

#: Methods whose responses may be cached.
CACHEABLE_METHODS = frozenset({"GET", "HEAD"})

#: Methods that invalidate stored entries for the same URL.
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

#: Share of the time since Last-Modified used as heuristic freshness when the
#: server gave no explicit lifetime.
HEURISTIC_FRACTION = 0.1
HEURISTIC_CAP = 86400.0


class Decision(str, Enum):
    """What the cache should do with a request."""

    FRESH = "fresh"                  # serve from cache, no network
    REVALIDATE = "revalidate"        # conditional request
    MISS = "miss"                    # nothing stored
    BYPASS = "bypass"                # caching not permitted for this request


@dataclass
class Response:
    """A stored HTTP response.

    ``requested_at`` and ``received_at`` bracket the request, which is what
    makes corrected age possible: a response that spent ten seconds in flight
    is already ten seconds old on arrival.
    """

    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    requested_at: datetime | None = None
    received_at: datetime | None = None

    def __post_init__(self) -> None:
        # Header names are case-insensitive; storing them folded makes every
        # lookup below correct without repeating the normalisation.
        self.headers = {k.lower(): v for k, v in self.headers.items()}
        now = datetime.now(timezone.utc)
        if self.received_at is None:
            self.received_at = now
        if self.requested_at is None:
            self.requested_at = self.received_at

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())

    @property
    def cache_control(self) -> CacheControl:
        return parse_cache_control(self.header("cache-control"))

    @property
    def etag(self) -> ETag | None:
        raw = self.header("etag")
        return ETag.parse(raw) if raw else None

    @property
    def last_modified(self) -> datetime | None:
        return parse_http_date(self.header("last-modified"))

    @property
    def date(self) -> datetime | None:
        return parse_http_date(self.header("date"))

    @property
    def expires(self) -> datetime | None:
        return parse_http_date(self.header("expires"))

    @property
    def vary(self) -> tuple[bool, frozenset[str]]:
        return parse_vary(self.header("vary"))

    def age(self, now: datetime | None = None) -> float:
        """Corrected age in seconds, per the HTTP specification.

        Takes the larger of the server's own ``Age`` and the gap since its
        ``Date``, then adds the time the response spent in flight and the time
        it has sat in the cache. Using only ``Age`` under-reports; using only
        ``Date`` ignores an upstream cache.
        """
        now = now or datetime.now(timezone.utc)
        assert self.received_at is not None and self.requested_at is not None

        apparent = 0.0
        if self.date is not None:
            apparent = max(0.0, (self.received_at - self.date).total_seconds())

        from_header = float(parse_age(self.header("age")))
        response_delay = (self.received_at - self.requested_at).total_seconds()

        initial = max(apparent, from_header + response_delay)
        resident = max(0.0, (now - self.received_at).total_seconds())
        return initial + resident

    def freshness_lifetime(self) -> float | None:
        """How long the response may be served without revalidation.

        ``None`` means the server gave no explicit lifetime, which leaves the
        cache free to guess heuristically.
        """
        control = self.cache_control
        explicit = control.effective_max_age
        if explicit is not None:
            return float(explicit)

        expires, date = self.expires, self.date
        if expires is not None:
            reference = date or self.received_at
            assert reference is not None
            return max(0.0, (expires - reference).total_seconds())

        return None

    def heuristic_lifetime(self) -> float:
        """A guess from ``Last-Modified``, capped at a day.

        Permitted only when the server gave no lifetime of its own, and never
        a substitute for one: the cap is there so a document last touched a
        decade ago is not cached for a year.
        """
        modified, date = self.last_modified, self.date or self.received_at
        if modified is None or date is None:
            return 0.0
        elapsed = (date - modified).total_seconds()
        if elapsed <= 0:
            return 0.0
        return min(elapsed * HEURISTIC_FRACTION, HEURISTIC_CAP)

    def is_fresh(self, now: datetime | None = None, *, heuristic: bool = True) -> bool:
        lifetime = self.freshness_lifetime()
        if lifetime is None:
            lifetime = self.heuristic_lifetime() if heuristic else 0.0
        return self.age(now) < lifetime

    def stale_seconds(self, now: datetime | None = None, *, heuristic: bool = True) -> float:
        lifetime = self.freshness_lifetime()
        if lifetime is None:
            lifetime = self.heuristic_lifetime() if heuristic else 0.0
        return max(0.0, self.age(now) - lifetime)

    def is_storable(self, *, method: str = "GET") -> bool:
        """Whether a cache may store this response at all."""
        if method.upper() not in CACHEABLE_METHODS:
            return False
        control = self.cache_control
        if control.no_store:
            return False
        varies_on_everything, _ = self.vary
        if varies_on_everything:
            return False
        if self.status not in CACHEABLE_STATUSES:
            return False
        # Without an explicit lifetime or a validator there is nothing to base
        # reuse on, and nothing to revalidate with.
        if (
            self.freshness_lifetime() is None
            and self.etag is None
            and self.last_modified is None
        ):
            return False
        return True

    @property
    def can_revalidate(self) -> bool:
        return self.etag is not None or self.last_modified is not None

    def conditional_headers(self) -> dict[str, str]:
        """Headers for a revalidation request.

        ``If-None-Match`` is preferred and ``If-Modified-Since`` is the
        fallback, because second-granularity timestamps cannot distinguish two
        edits in the same second.
        """
        headers: dict[str, str] = {}
        tag = self.etag
        if tag is not None:
            headers["If-None-Match"] = tag.serialize()
        modified = self.header("last-modified")
        if modified and tag is None:
            headers["If-Modified-Since"] = modified
        return headers

    def with_updated_headers(self, fresh: dict[str, str]) -> "Response":
        """Apply a 304's headers to the stored response and restart its clock.

        A 304 updates metadata without resending the body; failing to refresh
        ``received_at`` would leave the entry immediately stale again.
        """
        merged = dict(self.headers)
        # A 304 must not overwrite the stored entity's own content headers.
        protected = {"content-length", "content-encoding", "content-type", "content-range"}
        for name, value in fresh.items():
            folded = name.lower()
            if folded not in protected:
                merged[folded] = value

        now = datetime.now(timezone.utc)
        return Response(
            status=self.status,
            headers=merged,
            body=self.body,
            requested_at=now,
            received_at=now,
        )

    def describe(self, now: datetime | None = None) -> str:
        lifetime = self.freshness_lifetime()
        shown = f"{lifetime:.0f}s" if lifetime is not None else f"~{self.heuristic_lifetime():.0f}s"
        return (
            f"{self.status} age={self.age(now):.0f}s lifetime={shown} "
            f"{'fresh' if self.is_fresh(now) else 'stale'}"
        )


@dataclass
class Request:
    """An outgoing request and the cache directives it carries."""

    method: str = "GET"
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.method = self.method.upper()
        self.headers = {k.lower(): v for k, v in self.headers.items()}

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())

    @property
    def cache_control(self) -> CacheControl:
        return parse_cache_control(self.header("cache-control"))

    @property
    def if_none_match(self) -> list[ETag]:
        return parse_etag_list(self.header("if-none-match"))

    @property
    def is_safe(self) -> bool:
        return self.method in CACHEABLE_METHODS

    @property
    def is_unsafe(self) -> bool:
        return self.method in UNSAFE_METHODS


def evaluate(
    request: Request,
    stored: Response | None,
    *,
    now: datetime | None = None,
    heuristic: bool = True,
) -> Decision:
    """Decide what to do with ``request`` given ``stored``.

    >>> evaluate(Request(url="/x"), None) is Decision.MISS
    True
    """
    if not request.is_safe:
        return Decision.BYPASS

    directives = request.cache_control
    if directives.no_store:
        return Decision.BYPASS
    if stored is None:
        return Decision.MISS

    # A client asking for no-cache wants revalidation, not a bypass: the
    # stored validators are still useful and may save the body transfer.
    if directives.no_cache:
        return Decision.REVALIDATE if stored.can_revalidate else Decision.MISS

    response_directives = stored.cache_control
    if response_directives.no_cache:
        return Decision.REVALIDATE if stored.can_revalidate else Decision.MISS

    age = stored.age(now)
    lifetime = stored.freshness_lifetime()
    if lifetime is None:
        lifetime = stored.heuristic_lifetime() if heuristic else 0.0

    # A client's max-age shortens the lifetime but can never extend it.
    if directives.max_age is not None:
        lifetime = min(lifetime, float(directives.max_age))

    # min-fresh demands that the response stay fresh for a while longer.
    if directives.min_fresh is not None:
        lifetime -= float(directives.min_fresh)

    if age < lifetime:
        return Decision.FRESH

    # Stale. A client may accept staleness, unless the server forbade it.
    allowance = directives.max_stale
    if (
        allowance is not None
        and allowance > 0
        and not response_directives.must_revalidate
        and age - lifetime <= float(allowance)
    ):
        return Decision.FRESH

    return Decision.REVALIDATE if stored.can_revalidate else Decision.MISS
