from datetime import datetime, timezone

import pytest

from http_cache import (
    UNLIMITED_STALE,
    ETag,
    format_http_date,
    parse_age,
    parse_cache_control,
    parse_etag_list,
    parse_http_date,
    parse_vary,
)


class TestCacheControl:
    def test_parses_max_age(self):
        assert parse_cache_control("max-age=60").max_age == 60

    def test_parses_flags(self):
        control = parse_cache_control("no-store, must-revalidate, public")
        assert control.no_store and control.must_revalidate and control.public

    def test_absent_header_is_falsy_and_empty(self):
        """Absent is not zero: it permits heuristic freshness."""
        control = parse_cache_control(None)
        assert not control and control.max_age is None

    def test_max_age_zero_is_not_absent(self):
        assert parse_cache_control("max-age=0").max_age == 0

    def test_case_insensitive(self):
        assert parse_cache_control("MAX-AGE=30, No-Store").max_age == 30

    def test_s_maxage_wins_for_a_shared_cache(self):
        control = parse_cache_control("max-age=60, s-maxage=120")
        assert control.effective_max_age == 120

    def test_max_age_is_used_without_s_maxage(self):
        assert parse_cache_control("max-age=60").effective_max_age == 60

    def test_malformed_age_reads_as_already_stale(self):
        assert parse_cache_control("max-age=abc").max_age == 0

    def test_negative_age_reads_as_already_stale(self):
        assert parse_cache_control("max-age=-5").max_age == 0

    def test_no_cache_with_field_names(self):
        control = parse_cache_control('no-cache="set-cookie, authorization"')
        assert control.no_cache
        assert "set-cookie" in control.no_cache_fields

    def test_unknown_directives_are_ignored(self):
        assert parse_cache_control("max-age=10, surrogate-nonsense=7").max_age == 10

    def test_bare_max_stale_means_unlimited(self):
        """Bare max-stale is the opposite of max-stale=0."""
        assert parse_cache_control("max-stale").max_stale == UNLIMITED_STALE
        assert parse_cache_control("max-stale=0").max_stale == 0

    def test_min_fresh(self):
        assert parse_cache_control("min-fresh=30").min_fresh == 30

    def test_stale_while_revalidate(self):
        assert parse_cache_control("max-age=5, stale-while-revalidate=60").stale_while_revalidate == 60


class TestETag:
    def test_parses_a_strong_tag(self):
        tag = ETag.parse('"abc123"')
        assert tag.value == "abc123" and not tag.weak

    def test_parses_a_weak_tag(self):
        tag = ETag.parse('W/"abc123"')
        assert tag.value == "abc123" and tag.weak

    def test_weak_prefix_is_case_insensitive(self):
        assert ETag.parse('w/"x"').weak

    def test_unquoted_tag_is_tolerated(self):
        assert ETag.parse("abc").value == "abc"

    def test_empty_is_none(self):
        assert ETag.parse("   ") is None

    def test_round_trips(self):
        assert ETag.parse('W/"x"').serialize() == 'W/"x"'
        assert ETag.parse('"x"').serialize() == '"x"'

    def test_strong_match_requires_both_strong(self):
        """A weak tag never matches strongly, even against itself."""
        strong, weak = ETag("x"), ETag("x", weak=True)
        assert strong.strong_match(ETag("x"))
        assert not weak.strong_match(weak)
        assert not strong.strong_match(weak)

    def test_weak_match_ignores_weakness(self):
        assert ETag("x", weak=True).weak_match(ETag("x"))

    def test_different_values_never_match(self):
        assert not ETag("x").weak_match(ETag("y"))

    def test_star_matches_anything(self):
        assert ETag("*").weak_match(ETag("anything"))


class TestETagList:
    def test_parses_several(self):
        tags = parse_etag_list('"a", W/"b", "c"')
        assert [t.value for t in tags] == ["a", "b", "c"]

    def test_star(self):
        assert parse_etag_list("*")[0].value == "*"

    def test_empty(self):
        assert parse_etag_list(None) == []

    def test_a_comma_inside_a_tag_does_not_split_it(self):
        assert [t.value for t in parse_etag_list('"a,b", "c"')] == ["a,b", "c"]


class TestVary:
    def test_parses_header_names(self):
        varies_on_everything, names = parse_vary("Accept-Encoding, Accept-Language")
        assert not varies_on_everything
        assert names == frozenset({"accept-encoding", "accept-language"})

    def test_star_means_never_reusable(self):
        """Vary: * is different from an empty Vary."""
        varies_on_everything, names = parse_vary("*")
        assert varies_on_everything and names == frozenset()

    def test_absent(self):
        assert parse_vary(None) == (False, frozenset())


class TestDates:
    def test_parses_rfc_1123(self):
        parsed = parse_http_date("Sun, 06 Nov 1994 08:49:37 GMT")
        assert parsed == datetime(1994, 11, 6, 8, 49, 37, tzinfo=timezone.utc)

    def test_parses_asctime(self):
        assert parse_http_date("Sun Nov  6 08:49:37 1994") is not None

    def test_result_is_timezone_aware(self):
        assert parse_http_date("Sun, 06 Nov 1994 08:49:37 GMT").tzinfo is timezone.utc

    def test_rejects_rubbish(self):
        assert parse_http_date("yesterday") is None

    def test_rejects_empty(self):
        assert parse_http_date(None) is None

    def test_round_trips(self):
        original = "Sun, 06 Nov 1994 08:49:37 GMT"
        assert format_http_date(parse_http_date(original)) == original

    def test_formats_a_naive_datetime_as_utc(self):
        assert format_http_date(datetime(2024, 1, 1)).endswith("GMT")


class TestAge:
    def test_parses_seconds(self):
        assert parse_age("120") == 120

    def test_malformed_reads_as_zero(self):
        assert parse_age("soon") == 0

    def test_negative_reads_as_zero(self):
        assert parse_age("-5") == 0

    def test_absent(self):
        assert parse_age(None) == 0
