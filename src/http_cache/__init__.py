"""http-cache: an HTTP cache that follows the rules the headers actually set."""

from .freshness import (
    CACHEABLE_METHODS,
    CACHEABLE_STATUSES,
    HEURISTIC_CAP,
    HEURISTIC_FRACTION,
    UNSAFE_METHODS,
    Decision,
    Request,
    Response,
    evaluate,
)
from .headers import (
    UNLIMITED_STALE,
    CacheControl,
    ETag,
    format_http_date,
    parse_age,
    parse_cache_control,
    parse_etag_list,
    parse_http_date,
    parse_vary,
)
from .store import (
    CacheKey,
    HTTPCache,
    Statistics,
    normalize_url,
    variant_key,
)

__version__ = "0.1.0"

__all__ = [
    "CACHEABLE_METHODS",
    "CACHEABLE_STATUSES",
    "HEURISTIC_CAP",
    "HEURISTIC_FRACTION",
    "UNLIMITED_STALE",
    "UNSAFE_METHODS",
    "CacheControl",
    "CacheKey",
    "Decision",
    "ETag",
    "HTTPCache",
    "Request",
    "Response",
    "Statistics",
    "evaluate",
    "format_http_date",
    "normalize_url",
    "parse_age",
    "parse_cache_control",
    "parse_etag_list",
    "parse_http_date",
    "parse_vary",
    "variant_key",
]
