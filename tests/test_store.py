from datetime import datetime, timedelta, timezone

import pytest

from http_cache import CacheKey, Decision, HTTPCache, Request, Response, normalize_url

NOW = datetime(2024, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def response(body=b"x", **headers):
    return Response(
        status=200,
        headers={k.replace("_", "-"): v for k, v in headers.items()},
        body=body,
        requested_at=NOW,
        received_at=NOW,
    )


def get(url="https://Example.test/a", **headers):
    # Underscores in kwargs stand for the hyphens in real header names.
    return Request(
        method="GET",
        url=url,
        headers={k.replace("_", "-"): v for k, v in headers.items()},
    )


class TestNormalizeUrl:
    def test_lowercases_scheme_and_host(self):
        assert normalize_url("HTTPS://Example.COM/Path") == "https://example.com/Path"

    def test_preserves_path_case(self):
        """Paths are case-sensitive; hosts are not."""
        assert normalize_url("https://x.test/CaseSensitive").endswith("/CaseSensitive")

    def test_drops_a_default_port(self):
        assert normalize_url("https://x.test:443/a") == "https://x.test/a"
        assert normalize_url("http://x.test:80/a") == "http://x.test/a"

    def test_keeps_a_non_default_port(self):
        assert normalize_url("https://x.test:8443/a") == "https://x.test:8443/a"

    def test_drops_the_fragment(self):
        assert normalize_url("https://x.test/a#section") == "https://x.test/a"

    def test_sorts_the_query(self):
        """?b=2&a=1 is the same resource as ?a=1&b=2."""
        assert normalize_url("https://x.test/a?b=2&a=1") == normalize_url(
            "https://x.test/a?a=1&b=2"
        )

    def test_empty_path_becomes_root(self):
        assert normalize_url("https://x.test") == "https://x.test/"

    def test_ignored_params_are_stripped(self):
        cleaned = normalize_url(
            "https://x.test/a?id=1&utm_source=mail", ignore_params=frozenset({"utm_source"})
        )
        assert cleaned == "https://x.test/a?id=1"

    def test_blank_values_are_kept(self):
        assert "flag=" in normalize_url("https://x.test/a?flag=")


class TestStoreAndLookup:
    def test_a_miss_on_an_empty_cache(self):
        cache = HTTPCache()
        decision, stored = cache.lookup(get())
        assert decision is Decision.MISS and stored is None

    def test_a_stored_fresh_entry_hits(self):
        cache = HTTPCache()
        cache.store(get(), response(cache_control="max-age=600"))
        decision, stored = cache.lookup(get(), now=NOW)
        assert decision is Decision.FRESH and stored is not None

    def test_equivalent_urls_share_an_entry(self):
        cache = HTTPCache()
        cache.store(get("https://x.test/a?b=2&a=1"), response(cache_control="max-age=600"))
        decision, _ = cache.lookup(get("https://X.TEST/a?a=1&b=2"), now=NOW)
        assert decision is Decision.FRESH

    def test_an_unstorable_response_is_refused(self):
        cache = HTTPCache()
        assert not cache.store(get(), response(cache_control="no-store"))
        assert len(cache) == 0

    def test_a_private_response_is_refused_by_a_shared_cache(self):
        cache = HTTPCache(shared=True)
        assert not cache.store(get(), response(cache_control="private, max-age=600"))

    def test_a_private_response_is_kept_by_a_private_cache(self):
        cache = HTTPCache(shared=False)
        assert cache.store(get(), response(cache_control="private, max-age=600"))

    def test_contains(self):
        cache = HTTPCache()
        cache.store(get(), response(cache_control="max-age=600"))
        assert get() in cache

    def test_get_returns_a_stale_entry_without_counting(self):
        cache = HTTPCache()
        cache.store(get(), response(cache_control="max-age=1", etag='"a"'))
        before = cache.statistics.lookups
        assert cache.get(get()) is not None
        assert cache.statistics.lookups == before


class TestVariants:
    def test_different_variants_are_stored_separately(self):
        cache = HTTPCache()
        gzip = get(Accept_Encoding="gzip")
        plain = get(Accept_Encoding="identity")
        cache.store(gzip, response(b"zipped", cache_control="max-age=600",
                                   vary="Accept-Encoding"))
        assert cache.lookup(plain, now=NOW)[0] is Decision.MISS
        assert cache.lookup(gzip, now=NOW)[0] is Decision.FRESH

    def test_a_matching_variant_is_served(self):
        cache = HTTPCache()
        request = get(Accept_Language="pt-BR")
        cache.store(request, response(cache_control="max-age=600", vary="Accept-Language"))
        assert cache.lookup(get(Accept_Language="pt-BR"), now=NOW)[0] is Decision.FRESH

    def test_a_missing_varying_header_is_its_own_variant(self):
        cache = HTTPCache()
        cache.store(get(), response(cache_control="max-age=600", vary="Accept-Encoding"))
        assert cache.lookup(get(), now=NOW)[0] is Decision.FRESH
        assert cache.lookup(get(Accept_Encoding="gzip"), now=NOW)[0] is Decision.MISS

    def test_vary_star_is_never_stored(self):
        cache = HTTPCache()
        assert not cache.store(get(), response(cache_control="max-age=600", vary="*"))

    def test_changing_vary_discards_the_old_variants(self):
        """Old variants were keyed on headers that no longer select them."""
        cache = HTTPCache()
        cache.store(get(Accept_Encoding="gzip"),
                    response(cache_control="max-age=600", vary="Accept-Encoding"))
        assert len(cache) == 1
        cache.store(get(Accept_Language="pt"),
                    response(cache_control="max-age=600", vary="Accept-Language"))
        assert len(cache) == 1

    def test_unrelated_headers_do_not_split_the_cache(self):
        cache = HTTPCache()
        cache.store(get(User_Agent="a"), response(cache_control="max-age=600"))
        assert cache.lookup(get(User_Agent="b"), now=NOW)[0] is Decision.FRESH


class TestRevalidation:
    def test_a_stale_entry_asks_for_revalidation(self):
        cache = HTTPCache()
        cache.store(get(), response(cache_control="max-age=60", etag='"a"'))
        decision, stored = cache.lookup(get(), now=NOW + timedelta(seconds=90))
        assert decision is Decision.REVALIDATE
        assert stored.conditional_headers() == {"If-None-Match": '"a"'}

    def test_a_304_refreshes_the_entry(self):
        cache = HTTPCache()
        cache.store(get(), response(b"body", cache_control="max-age=60", etag='"a"'))
        cache.lookup(get(), now=NOW + timedelta(seconds=90))

        refreshed = cache.record_validation(get(), {"Cache-Control": "max-age=600"})
        assert refreshed.body == b"body"
        assert cache.lookup(get())[0] is Decision.FRESH

    def test_validating_a_missing_entry_returns_none(self):
        assert HTTPCache().record_validation(get(), {}) is None

    def test_a_refresh_replaces_the_entry(self):
        cache = HTTPCache()
        cache.store(get(), response(b"old", cache_control="max-age=60", etag='"a"'))
        cache.record_refresh(get(), response(b"new", cache_control="max-age=600", etag='"b"'))
        assert cache.get(get()).body == b"new"


class TestInvalidation:
    def test_an_unsafe_method_invalidates_the_url(self):
        """Otherwise the cache keeps serving the state from before the write."""
        cache = HTTPCache()
        cache.store(get(), response(cache_control="max-age=600"))
        removed = cache.invalidate(Request(method="POST", url="https://Example.test/a"))
        assert removed == 1 and len(cache) == 0

    def test_invalidation_removes_every_variant(self):
        cache = HTTPCache()
        for encoding in ("gzip", "br", "identity"):
            cache.store(
                get(Accept_Encoding=encoding),
                response(cache_control="max-age=600", vary="Accept-Encoding"),
            )
        assert cache.invalidate(Request(method="PUT", url="https://Example.test/a")) == 3

    def test_invalidating_an_absent_url_removes_nothing(self):
        assert HTTPCache().invalidate(Request(method="DELETE", url="https://x.test/a")) == 0

    def test_other_urls_are_untouched(self):
        cache = HTTPCache()
        cache.store(get("https://x.test/a"), response(cache_control="max-age=600"))
        cache.store(get("https://x.test/b"), response(cache_control="max-age=600"))
        cache.invalidate(Request(method="POST", url="https://x.test/a"))
        assert len(cache) == 1


class TestEviction:
    def test_lru_eviction_by_count(self):
        cache = HTTPCache(max_entries=2)
        for index in range(3):
            cache.store(get(f"https://x.test/{index}"), response(cache_control="max-age=600"))
        assert len(cache) == 2
        assert cache.statistics.evictions == 1

    def test_a_lookup_counts_as_use(self):
        cache = HTTPCache(max_entries=2)
        cache.store(get("https://x.test/0"), response(cache_control="max-age=600"))
        cache.store(get("https://x.test/1"), response(cache_control="max-age=600"))
        cache.lookup(get("https://x.test/0"), now=NOW)          # 0 is now newest
        cache.store(get("https://x.test/2"), response(cache_control="max-age=600"))
        assert get("https://x.test/0") in cache
        assert get("https://x.test/1") not in cache

    def test_byte_limit_evicts(self):
        cache = HTTPCache(max_bytes=100)
        for index in range(5):
            cache.store(
                get(f"https://x.test/{index}"),
                response(b"y" * 50, cache_control="max-age=600"),
            )
        assert cache.total_bytes <= 100

    def test_one_oversized_entry_is_kept(self):
        """Evicting to zero would leave the cache unable to hold anything."""
        cache = HTTPCache(max_bytes=10)
        cache.store(get(), response(b"y" * 1000, cache_control="max-age=600"))
        assert len(cache) == 1

    def test_purge_removes_unrevalidatable_stale_entries(self):
        cache = HTTPCache()
        cache.store(get("https://x.test/a"), response(cache_control="max-age=1"))
        cache.store(get("https://x.test/b"), response(cache_control="max-age=1", etag='"b"'))
        assert cache.purge_stale(now=NOW + timedelta(hours=1)) == 1
        assert len(cache) == 1

    def test_clear(self):
        cache = HTTPCache()
        cache.store(get(), response(cache_control="max-age=600"))
        cache.clear()
        assert len(cache) == 0

    @pytest.mark.parametrize(
        "kwargs,message", [({"max_entries": 0}, "max_entries"), ({"max_bytes": 0}, "max_bytes")]
    )
    def test_invalid_limits_rejected(self, kwargs, message):
        with pytest.raises(ValueError, match=message):
            HTTPCache(**kwargs)


class TestStatistics:
    def test_counts_every_outcome(self):
        cache = HTTPCache()
        cache.lookup(get())                                        # miss
        cache.store(get(), response(cache_control="max-age=60", etag='"a"'))
        cache.lookup(get(), now=NOW)                               # hit
        cache.lookup(get(), now=NOW + timedelta(seconds=90))       # revalidate
        cache.lookup(Request(method="POST", url="https://x.test/a"))  # bypass

        stats = cache.statistics
        assert (stats.misses, stats.hits, stats.revalidations, stats.bypasses) == (1, 1, 1, 1)

    def test_hit_ratio(self):
        cache = HTTPCache()
        cache.store(get(), response(cache_control="max-age=600"))
        for _ in range(3):
            cache.lookup(get(), now=NOW)
        cache.lookup(get("https://x.test/other"))
        assert cache.statistics.hit_ratio == pytest.approx(0.75)

    def test_effective_hit_ratio_counts_validations(self):
        """A 304 still saves the body transfer."""
        cache = HTTPCache()
        cache.store(get(), response(cache_control="max-age=60", etag='"a"'))
        cache.lookup(get(), now=NOW + timedelta(seconds=90))
        cache.record_validation(get(), {"Cache-Control": "max-age=600"})
        stats = cache.statistics
        assert stats.hit_ratio == 0.0
        assert stats.effective_hit_ratio == pytest.approx(1.0)

    def test_empty_cache_ratios_are_zero(self):
        assert HTTPCache().statistics.hit_ratio == 0.0

    def test_report_formats(self):
        cache = HTTPCache()
        cache.lookup(get())
        assert "lookups" in cache.statistics.format()

    def test_dict_export(self):
        assert "hit_ratio" in HTTPCache().statistics.as_dict()


class TestKeys:
    def test_key_renders_readably(self):
        key = CacheKey("GET", "https://x.test/a", (("accept-encoding", "gzip"),))
        assert "gzip" in str(key)

    def test_keys_are_listed(self):
        cache = HTTPCache()
        cache.store(get(), response(cache_control="max-age=600"))
        assert len(cache.keys()) == 1
