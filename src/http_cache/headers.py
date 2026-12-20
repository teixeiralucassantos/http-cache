"""Parsing the HTTP headers that govern caching."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

#: Directives that carry a numeric argument, in seconds.
_NUMERIC_DIRECTIVES = frozenset(
    {"max-age", "s-maxage", "max-stale", "min-fresh", "stale-while-revalidate",
     "stale-if-error"}
)

_TOKEN = re.compile(r'([\w-]+)(?:\s*=\s*(?:"([^"]*)"|([^,\s]*)))?')
_WEAK = re.compile(r"^\s*W/", re.IGNORECASE)

#: Stands in for a bare max-stale, meaning any staleness is acceptable.
_UNLIMITED = 2**31 - 1
UNLIMITED_STALE = _UNLIMITED

_HTTP_DATE_FORMATS = (
    "%a, %d %b %Y %H:%M:%S GMT",      # RFC 1123, the only one still required
    "%A, %d-%b-%y %H:%M:%S GMT",      # RFC 850, obsolete but still seen
    "%a %b %d %H:%M:%S %Y",           # asctime
)


def parse_http_date(value: str | None) -> datetime | None:
    """Parse an HTTP date into an aware UTC datetime, or ``None``."""
    if not value:
        return None
    text = value.strip()
    for pattern in _HTTP_DATE_FORMATS:
        try:
            return datetime.strptime(text, pattern).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def format_http_date(moment: datetime) -> str:
    """Render a datetime in the one format a server must understand."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")


@dataclass(frozen=True)
class CacheControl:
    """A parsed ``Cache-Control`` header.

    Absent is not the same as zero: ``max_age is None`` means the header said
    nothing, which allows heuristic freshness, while ``max_age == 0`` means the
    server explicitly said the response is already stale.
    """

    no_store: bool = False
    no_cache: bool = False
    must_revalidate: bool = False
    proxy_revalidate: bool = False
    public: bool = False
    private: bool = False
    immutable: bool = False
    max_age: int | None = None
    s_maxage: int | None = None
    stale_while_revalidate: int | None = None
    stale_if_error: int | None = None
    #: Request-side directives: how much staleness the client accepts, and
    #: how much remaining freshness it demands.
    max_stale: int | None = None
    min_fresh: int | None = None
    no_cache_fields: frozenset[str] = field(default_factory=frozenset)
    raw: str = ""

    @property
    def prevents_storage(self) -> bool:
        return self.no_store

    @property
    def effective_max_age(self) -> int | None:
        """``s-maxage`` wins for a shared cache, which this is."""
        return self.s_maxage if self.s_maxage is not None else self.max_age

    def __bool__(self) -> bool:
        return bool(self.raw)


def parse_cache_control(value: str | None) -> CacheControl:
    """Parse ``Cache-Control``, ignoring directives we do not implement.

    >>> parse_cache_control("max-age=60, must-revalidate").max_age
    60
    """
    if not value:
        return CacheControl()

    flags: dict[str, object] = {}
    no_cache_fields: set[str] = set()

    for match in _TOKEN.finditer(value):
        name = match.group(1).lower()
        argument = match.group(2) if match.group(2) is not None else match.group(3)

        if name in _NUMERIC_DIRECTIVES:
            if name == "max-stale" and not argument:
                # Bare "max-stale" means any staleness is acceptable, which is
                # the opposite of max-stale=0.
                flags["max_stale"] = _UNLIMITED
                continue
            try:
                # A negative or malformed age is treated as "already stale"
                # rather than discarded, which is the safe reading.
                flags[name.replace("-", "_")] = max(0, int(argument or 0))
            except (TypeError, ValueError):
                flags[name.replace("-", "_")] = 0
        elif name == "no-cache":
            flags["no_cache"] = True
            if argument:
                no_cache_fields.update(f.strip().lower() for f in argument.split(",") if f.strip())
        elif name in ("no-store", "must-revalidate", "proxy-revalidate", "public",
                      "private", "immutable"):
            flags[name.replace("-", "_")] = True

    return CacheControl(
        no_store=bool(flags.get("no_store")),
        no_cache=bool(flags.get("no_cache")),
        must_revalidate=bool(flags.get("must_revalidate")),
        proxy_revalidate=bool(flags.get("proxy_revalidate")),
        public=bool(flags.get("public")),
        private=bool(flags.get("private")),
        immutable=bool(flags.get("immutable")),
        max_age=flags.get("max_age"),           # type: ignore[arg-type]
        s_maxage=flags.get("s_maxage"),         # type: ignore[arg-type]
        stale_while_revalidate=flags.get("stale_while_revalidate"),  # type: ignore[arg-type]
        stale_if_error=flags.get("stale_if_error"),                  # type: ignore[arg-type]
        max_stale=flags.get("max_stale"),       # type: ignore[arg-type]
        min_fresh=flags.get("min_fresh"),       # type: ignore[arg-type]
        no_cache_fields=frozenset(no_cache_fields),
        raw=value,
    )


@dataclass(frozen=True)
class ETag:
    """An entity tag, strong or weak."""

    value: str
    weak: bool = False

    @classmethod
    def parse(cls, raw: str) -> "ETag | None":
        text = raw.strip()
        if not text:
            return None
        weak = bool(_WEAK.match(text))
        if weak:
            text = _WEAK.sub("", text, count=1).strip()
        if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
            text = text[1:-1]
        elif text == "*":
            return cls(value="*", weak=False)
        return cls(value=text, weak=weak)

    def serialize(self) -> str:
        quoted = '"' + self.value + '"' if self.value != "*" else "*"
        return ("W/" + quoted) if self.weak else quoted

    def strong_match(self, other: "ETag") -> bool:
        """Byte-for-byte equality, required for range requests.

        A weak tag never matches strongly, even against itself: that is what
        "weak" means.
        """
        return (
            not self.weak and not other.weak and self.value == other.value
        )

    def weak_match(self, other: "ETag") -> bool:
        """Semantic equality, which is what revalidation needs."""
        return self.value == other.value or "*" in (self.value, other.value)


def parse_etag_list(value: str | None) -> list[ETag]:
    """Parse an ``If-None-Match``-style list of entity tags."""
    if not value:
        return []
    if value.strip() == "*":
        return [ETag(value="*")]

    tags: list[ETag] = []
    # Split on commas that are not inside quotes.
    for piece in re.split(r',(?=(?:[^"]*"[^"]*")*[^"]*$)', value):
        tag = ETag.parse(piece)
        if tag is not None:
            tags.append(tag)
    return tags


def parse_vary(value: str | None) -> tuple[bool, frozenset[str]]:
    """Return ``(varies_on_everything, header_names)``.

    ``Vary: *`` means no stored response can ever be reused, which is
    different from an empty list.
    """
    if not value:
        return False, frozenset()
    names = {n.strip().lower() for n in value.split(",") if n.strip()}
    if "*" in names:
        return True, frozenset()
    return False, frozenset(names)


def parse_age(value: str | None) -> int:
    """``Age`` in seconds; a malformed value is treated as zero."""
    if not value:
        return 0
    try:
        return max(0, int(value.strip()))
    except ValueError:
        return 0


def seconds(delta: timedelta | float | int) -> float:
    return delta.total_seconds() if isinstance(delta, timedelta) else float(delta)
