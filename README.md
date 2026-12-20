# http-cache

An HTTP cache that follows the rules the headers actually set: `ETag`,
`Cache-Control`, `Vary`, conditional revalidation, corrected age, and
invalidation on writes.

## Problem

Most hand-rolled HTTP caching is a dictionary with a TTL. That gets the easy
case right and every interesting one wrong:

- It ignores `Vary`, so a gzip response gets served to a client that cannot
  decompress it.
- It ignores `Age`, so a response that already spent five minutes in a CDN is
  treated as new.
- It treats "no `Cache-Control`" as "do not cache" or "cache forever", when the
  specification permits a bounded heuristic.
- It never revalidates, so a stale entry is either served wrongly or refetched
  in full when a 304 would have cost nothing.
- It keeps serving the old body after a `POST` to the same URL.
- It stores `Cache-Control: private` responses in a cache shared between users.

This implements the decisions properly, with no dependencies, and no HTTP
client of its own — you bring the transport.

## What it handles

| Concern | Behaviour |
| ------- | --------- |
| `Cache-Control` | `max-age`, `s-maxage`, `no-cache`, `no-store`, `must-revalidate`, `private`, `public`, `immutable`, `max-stale`, `min-fresh`, `stale-while-revalidate` |
| `ETag` | Strong and weak tags, strong and weak matching, `*` |
| `Last-Modified` | `If-Modified-Since` fallback, heuristic freshness |
| `Expires` | Relative to `Date`, overridden by `Cache-Control` |
| `Age` | Corrected age, including time in flight |
| `Vary` | Per-variant storage; `Vary: *` is never stored |
| Writes | `POST`/`PUT`/`PATCH`/`DELETE` invalidate every variant of the URL |
| Eviction | LRU by entry count and by total bytes |

## Install

```bash
pip install -e ".[dev]"
```

Requires Python 3.10+. No runtime dependencies.

## Usage

The cache decides; you perform the request.

```python
from http_cache import Decision, HTTPCache, Request, Response

cache = HTTPCache(max_entries=5000, ignore_params=frozenset({"utm_source"}))

def fetch(url, headers=None):
    request = Request(method="GET", url=url, headers=headers or {})
    decision, stored = cache.lookup(request)

    if decision is Decision.FRESH:
        return stored.body                      # no network at all

    if decision is Decision.REVALIDATE:
        raw = transport.get(url, headers={**request.headers,
                                          **stored.conditional_headers()})
        if raw.status == 304:
            cache.record_validation(request, raw.headers)
            return stored.body                  # body never crossed the wire
        fresh = Response(raw.status, raw.headers, raw.body)
        cache.record_refresh(request, fresh)
        return fresh.body

    raw = transport.get(url, headers=request.headers)
    fresh = Response(raw.status, raw.headers, raw.body)
    cache.store(request, fresh)                 # refused if not storable
    return fresh.body
```

Walking one entry through its life — stored with `max-age=60`, `ETag: "v1"`,
`Vary: Accept-Encoding`:

```
URL normalised: https://api.example.test/v1/items?a=1&b=2

  same URL, different spelling    fresh
  no Accept-Encoding              miss
  after max-age                   revalidate   -> {'If-None-Match': '"v1"'}
  client sent no-cache            revalidate   -> {'If-None-Match': '"v1"'}
  client accepts max-stale=60     fresh

after 304: body preserved, 200 age=0s lifetime=600s fresh

5 lookups: 2 hit, 1 validated, 1 miss, 0 bypass (40% hit, 60% effective)
```

## Decisions worth knowing

**Age is corrected, not assumed.** The age of a stored response is the larger
of the server's own `Age` header and the gap since its `Date`, plus the time
the request spent in flight, plus the time it has sat in the cache. Using only
`Age` under-reports; using only `Date` ignores an upstream cache. A response
that took ten seconds to arrive is already ten seconds old.

**Absent is not zero.** `freshness_lifetime()` returns `None` when the server
said nothing, which permits heuristic freshness from `Last-Modified` — capped
at a day, so a document last touched a decade ago is not cached for a year.
`max-age=0` is different: explicitly already stale.

**A client's `no-cache` revalidates rather than bypassing.** The stored
validators are still useful and may save the whole body transfer.

**A client's `max-age` can shorten the lifetime but never extend it.** The
server's instruction is the ceiling.

**`must-revalidate` beats `max-stale`.** When the server forbids serving
stale, the client's tolerance does not override it.

**A 304 restarts the clock and keeps the body**, and does not overwrite the
stored entity's content headers — a 304 carries no body, so its
`Content-Length` describes nothing.

**`If-None-Match` is preferred over `If-Modified-Since`**, because
second-granularity timestamps cannot distinguish two edits in the same second.

**A weak ETag never matches strongly, even against itself.** That is what weak
means; range requests need the strong form.

**URLs are canonicalised.** Scheme and host are lowercased, a default port and
the fragment are dropped, and the query is sorted — `?b=2&a=1` and `?a=1&b=2`
are the same resource, and caching them separately halves the hit rate for
nothing. Paths keep their case, because paths are case-sensitive.

**Varying headers are part of the key**, not checked afterwards, so a variant
can never be served to a client that did not ask for it. When a resource
changes *what* it varies on, the old variants are discarded: they were keyed
on headers that no longer select them.

**A shared cache refuses `private` responses.** Construct with
`shared=False` for a per-user cache.

**Writes invalidate.** A `POST` to a URL drops every stored variant of it,
otherwise the cache keeps serving the state from before the write:

```python
cache.invalidate(Request(method="POST", url="https://api.example.test/v1/items"))
# 3  — one per stored variant
```

## Measuring it

```python
print(cache.statistics.format())
# 5 lookups: 2 hit, 1 validated, 1 miss, 0 bypass (40% hit, 60% effective)
```

`effective_hit_ratio` counts successful revalidations alongside full hits,
because a 304 still saves the body transfer. Reporting only full hits
understates what the cache is doing.

## Architecture

| Module         | Responsibility                                                 |
| -------------- | -------------------------------------------------------------- |
| `headers.py`   | `Cache-Control`, `ETag`, `Vary`, `Age` and HTTP date parsing.      |
| `freshness.py` | `Request`, `Response`, age, lifetime, storability, `evaluate`.     |
| `store.py`     | URL normalisation, variant keys, LRU eviction, statistics.          |

```
src/http_cache/
    __init__.py   headers.py   freshness.py   store.py
tests/
    test_headers.py   test_freshness.py   test_store.py
```

## Tests

```bash
pytest
```

142 tests, all with an injected clock so nothing waits. They pin the
behaviour that is easy to get wrong: corrected age including time in flight,
heuristic freshness capped at a day, `None` lifetime being distinct from zero,
a 304 not overwriting content headers, a weak ETag failing a strong match, a
client's `max-age` only ever shortening, `must-revalidate` overriding
`max-stale`, a changed `Vary` discarding the old variants, and a `POST`
removing every variant at once.

## Known limitations

- **In-memory only.** No disk or Redis backend; entries vanish with the
  process. The store is behind a small interface, so another backend is a
  contained change.
- **No transport.** This decides what to do; performing requests and handling
  304s is the caller's loop, as in the example above.
- **`stale-while-revalidate` is parsed, not acted on.** Serving stale while
  refreshing in the background needs a scheduler this does not have.
- **Range requests are not supported.** A 206 can be stored but partial
  content is not assembled or served from fragments.
- **`no-cache` with field names is parsed but not enforced** — the named
  headers are recorded, not stripped.
- **Invalidation is per-URL.** `Location` and `Content-Location` on a response
  do not invalidate the URLs they name.
- **Bounded by entries and bytes, not by cost.** There is no notion of which
  entries are expensive to refetch.

## License

MIT — see [LICENSE](LICENSE).
