from datetime import datetime, timedelta, timezone

import pytest

from http_cache import Decision, Request, Response, evaluate, format_http_date

NOW = datetime(2024, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def response(status=200, body=b"x", requested=None, received=None, **headers):
    return Response(
        status=status,
        headers={k.replace("_", "-"): v for k, v in headers.items()},
        body=body,
        requested_at=requested or NOW,
        received_at=received or NOW,
    )


class TestAge:
    def test_a_just_received_response_is_new(self):
        assert response().age(NOW) == pytest.approx(0.0)

    def test_age_grows_with_time(self):
        assert response().age(NOW + timedelta(seconds=30)) == pytest.approx(30.0)

    def test_an_upstream_age_header_counts(self):
        assert response(age="100").age(NOW) == pytest.approx(100.0)

    def test_a_stale_date_header_counts(self):
        """A Date well in the past means the response was already old."""
        old = format_http_date(NOW - timedelta(seconds=50))
        assert response(date=old).age(NOW) == pytest.approx(50.0)

    def test_the_larger_of_date_and_age_is_used(self):
        old = format_http_date(NOW - timedelta(seconds=50))
        assert response(date=old, age="100").age(NOW) == pytest.approx(100.0)

    def test_time_in_flight_is_added(self):
        """A response that took ten seconds to arrive is ten seconds old."""
        sent = NOW - timedelta(seconds=10)
        assert response(age="5", requested=sent, received=NOW).age(NOW) == pytest.approx(15.0)

    def test_a_future_date_does_not_make_the_age_negative(self):
        future = format_http_date(NOW + timedelta(hours=1))
        assert response(date=future).age(NOW) >= 0.0


class TestFreshnessLifetime:
    def test_max_age(self):
        assert response(cache_control="max-age=60").freshness_lifetime() == 60.0

    def test_s_maxage_wins(self):
        control = "max-age=60, s-maxage=600"
        assert response(cache_control=control).freshness_lifetime() == 600.0

    def test_expires_relative_to_date(self):
        headers = {
            "date": format_http_date(NOW),
            "expires": format_http_date(NOW + timedelta(seconds=300)),
        }
        assert Response(200, headers, b"", NOW, NOW).freshness_lifetime() == pytest.approx(300.0)

    def test_cache_control_beats_expires(self):
        headers = {
            "cache-control": "max-age=60",
            "expires": format_http_date(NOW + timedelta(days=1)),
            "date": format_http_date(NOW),
        }
        assert Response(200, headers, b"", NOW, NOW).freshness_lifetime() == 60.0

    def test_a_past_expires_is_zero_not_negative(self):
        headers = {
            "date": format_http_date(NOW),
            "expires": format_http_date(NOW - timedelta(days=1)),
        }
        assert Response(200, headers, b"", NOW, NOW).freshness_lifetime() == 0.0

    def test_no_directives_leaves_it_unspecified(self):
        """None means "guess"; zero would mean "already stale"."""
        assert response().freshness_lifetime() is None


class TestHeuristicLifetime:
    def test_derived_from_last_modified(self):
        headers = {
            "date": format_http_date(NOW),
            "last-modified": format_http_date(NOW - timedelta(seconds=1000)),
        }
        assert Response(200, headers, b"", NOW, NOW).heuristic_lifetime() == pytest.approx(100.0)

    def test_capped_at_a_day(self):
        """A document last touched a decade ago is not fresh for a year."""
        headers = {
            "date": format_http_date(NOW),
            "last-modified": format_http_date(NOW - timedelta(days=3650)),
        }
        assert Response(200, headers, b"", NOW, NOW).heuristic_lifetime() == 86400.0

    def test_zero_without_last_modified(self):
        assert response().heuristic_lifetime() == 0.0

    def test_a_future_last_modified_gives_zero(self):
        headers = {
            "date": format_http_date(NOW),
            "last-modified": format_http_date(NOW + timedelta(days=1)),
        }
        assert Response(200, headers, b"", NOW, NOW).heuristic_lifetime() == 0.0


class TestIsFresh:
    def test_fresh_inside_max_age(self):
        assert response(cache_control="max-age=60").is_fresh(NOW + timedelta(seconds=30))

    def test_stale_past_max_age(self):
        assert not response(cache_control="max-age=60").is_fresh(NOW + timedelta(seconds=90))

    def test_exactly_at_the_boundary_is_stale(self):
        assert not response(cache_control="max-age=60").is_fresh(NOW + timedelta(seconds=60))

    def test_stale_seconds_reports_the_overrun(self):
        stored = response(cache_control="max-age=60")
        assert stored.stale_seconds(NOW + timedelta(seconds=90)) == pytest.approx(30.0)

    def test_stale_seconds_is_zero_while_fresh(self):
        stored = response(cache_control="max-age=60")
        assert stored.stale_seconds(NOW) == 0.0


class TestStorability:
    def test_a_cacheable_response_is_storable(self):
        assert response(cache_control="max-age=60").is_storable()

    def test_no_store_is_refused(self):
        assert not response(cache_control="no-store, max-age=60").is_storable()

    def test_vary_star_is_refused(self):
        assert not response(cache_control="max-age=60", vary="*").is_storable()

    def test_an_uncacheable_status_is_refused(self):
        assert not response(status=500, cache_control="max-age=60").is_storable()

    def test_a_404_is_storable(self):
        assert response(status=404, cache_control="max-age=60").is_storable()

    def test_post_responses_are_not_stored(self):
        assert not response(cache_control="max-age=60").is_storable(method="POST")

    def test_no_lifetime_and_no_validator_is_refused(self):
        """Nothing to reuse on, and nothing to revalidate with."""
        assert not response().is_storable()

    def test_a_validator_alone_is_enough(self):
        assert response(etag='"abc"').is_storable()

    def test_last_modified_alone_is_enough(self):
        assert response(last_modified=format_http_date(NOW)).is_storable()


class TestConditionalHeaders:
    def test_prefers_if_none_match(self):
        headers = response(
            etag='"abc"', last_modified=format_http_date(NOW)
        ).conditional_headers()
        assert headers == {"If-None-Match": '"abc"'}

    def test_falls_back_to_if_modified_since(self):
        stamp = format_http_date(NOW)
        assert response(last_modified=stamp).conditional_headers() == {
            "If-Modified-Since": stamp
        }

    def test_nothing_to_send_without_a_validator(self):
        assert response().conditional_headers() == {}

    def test_weak_etags_are_sent_as_weak(self):
        assert response(etag='W/"abc"').conditional_headers()["If-None-Match"] == 'W/"abc"'


class TestUpdateFrom304:
    def test_restarts_the_freshness_clock(self):
        """Without refreshing received_at the entry is stale again at once."""
        stored = response(cache_control="max-age=60", etag='"a"')
        aged = stored.with_updated_headers({"Cache-Control": "max-age=60"})
        assert aged.age() == pytest.approx(0.0, abs=1.0)

    def test_keeps_the_body(self):
        stored = response(body=b"original", etag='"a"')
        assert stored.with_updated_headers({"ETag": '"b"'}).body == b"original"

    def test_applies_new_metadata(self):
        stored = response(etag='"a"', cache_control="max-age=1")
        updated = stored.with_updated_headers({"Cache-Control": "max-age=600"})
        assert updated.freshness_lifetime() == 600.0

    def test_does_not_overwrite_content_headers(self):
        """A 304 carries no body, so its content headers describe nothing."""
        stored = response(etag='"a"', content_length="100", content_type="text/html")
        updated = stored.with_updated_headers({"Content-Length": "0"})
        assert updated.header("content-length") == "100"


class TestEvaluate:
    def test_miss_when_nothing_is_stored(self):
        assert evaluate(Request(url="/x"), None) is Decision.MISS

    def test_fresh_entry_is_served(self):
        stored = response(cache_control="max-age=60")
        assert evaluate(Request(url="/x"), stored, now=NOW) is Decision.FRESH

    def test_stale_entry_with_a_validator_revalidates(self):
        stored = response(cache_control="max-age=60", etag='"a"')
        decision = evaluate(Request(url="/x"), stored, now=NOW + timedelta(seconds=90))
        assert decision is Decision.REVALIDATE

    def test_stale_entry_without_a_validator_misses(self):
        stored = response(cache_control="max-age=60")
        decision = evaluate(Request(url="/x"), stored, now=NOW + timedelta(seconds=90))
        assert decision is Decision.MISS

    def test_unsafe_methods_bypass(self):
        stored = response(cache_control="max-age=60")
        assert evaluate(Request(method="POST", url="/x"), stored) is Decision.BYPASS

    def test_request_no_store_bypasses(self):
        stored = response(cache_control="max-age=60")
        request = Request(url="/x", headers={"Cache-Control": "no-store"})
        assert evaluate(request, stored, now=NOW) is Decision.BYPASS

    def test_request_no_cache_revalidates_rather_than_bypassing(self):
        """The stored validators can still save the body transfer."""
        stored = response(cache_control="max-age=60", etag='"a"')
        request = Request(url="/x", headers={"Cache-Control": "no-cache"})
        assert evaluate(request, stored, now=NOW) is Decision.REVALIDATE

    def test_response_no_cache_always_revalidates(self):
        stored = response(cache_control="no-cache, max-age=600", etag='"a"')
        assert evaluate(Request(url="/x"), stored, now=NOW) is Decision.REVALIDATE

    def test_client_max_age_shortens_the_lifetime(self):
        stored = response(cache_control="max-age=600")
        request = Request(url="/x", headers={"Cache-Control": "max-age=10"})
        later = NOW + timedelta(seconds=30)
        assert evaluate(request, stored, now=later) is Decision.MISS

    def test_client_max_age_cannot_extend_the_lifetime(self):
        stored = response(cache_control="max-age=10", etag='"a"')
        request = Request(url="/x", headers={"Cache-Control": "max-age=600"})
        later = NOW + timedelta(seconds=30)
        assert evaluate(request, stored, now=later) is Decision.REVALIDATE

    def test_min_fresh_demands_remaining_life(self):
        stored = response(cache_control="max-age=60", etag='"a"')
        request = Request(url="/x", headers={"Cache-Control": "min-fresh=30"})
        later = NOW + timedelta(seconds=45)
        assert evaluate(request, stored, now=later) is Decision.REVALIDATE

    def test_max_stale_accepts_a_stale_entry(self):
        stored = response(cache_control="max-age=60", etag='"a"')
        request = Request(url="/x", headers={"Cache-Control": "max-stale=60"})
        later = NOW + timedelta(seconds=90)
        assert evaluate(request, stored, now=later) is Decision.FRESH

    def test_must_revalidate_overrides_max_stale(self):
        """The server's instruction wins over the client's tolerance."""
        stored = response(cache_control="max-age=60, must-revalidate", etag='"a"')
        request = Request(url="/x", headers={"Cache-Control": "max-stale=60"})
        later = NOW + timedelta(seconds=90)
        assert evaluate(request, stored, now=later) is Decision.REVALIDATE

    def test_heuristic_freshness_can_be_switched_off(self):
        headers = {
            "date": format_http_date(NOW),
            "last-modified": format_http_date(NOW - timedelta(days=10)),
            "etag": '"a"',
        }
        stored = Response(200, headers, b"", NOW, NOW)
        assert evaluate(Request(url="/x"), stored, now=NOW) is Decision.FRESH
        assert (
            evaluate(Request(url="/x"), stored, now=NOW, heuristic=False)
            is Decision.REVALIDATE
        )
