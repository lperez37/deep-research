"""Contract-fixture coverage for the pure fallback adapters."""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from deep_research import fallback_mapping
from deep_research.fallback_mapping import (
    build_fetch_request,
    build_search_request,
    map_extract_response,
    map_search_response,
)

FIXTURES = Path(__file__).parent / "fixtures" / "serp"
REASON = {"reason": "tavily_unavailable", "reason_detail": "Tavily keys exhausted"}


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"v1.{name}.json").read_text())


def search(payload=None, params=None, **kwargs):
    return map_search_response(
        fixture("search.response") if payload is None else payload,
        fixture("search.request") if params is None else params,
        **REASON, **kwargs,
    )


def extract(payload=None, params=None, **kwargs):
    return map_extract_response(
        fixture("fetch.response") if payload is None else payload,
        fixture("fetch.request") if params is None else params,
        **REASON, **kwargs,
    )


def test_contract_request_builders():
    for name, builder in (("search", build_search_request), ("fetch", build_fetch_request)):
        params = fixture(f"{name}.request")
        assert builder(params) == params
    params = fixture("fetch.all_failed.request")
    assert build_fetch_request(params) == params


def test_search_full_contract_mapping():
    payload = fixture("search.response")
    mapped = search(tavily_status=429, response_time=1.25)
    assert next(iter(mapped)) == "_fallback_notice"
    assert mapped["results"] == [
        {
            "title": "Example research", "url": "https://example.com/research",
            "content": "A public research reference.",
            "published_date": "2026-10-31T09:00:00Z", "score": 1.0,
        },
        {
            "title": "Resolved reference", "url": "https://example.org/reference",
            "content": "A resolved public reference.", "score": 0.95,
        },
    ]
    assert mapped["query"] == payload["query"]
    assert mapped["request_id"] == payload["request_id"]
    assert mapped["follow_up_questions"] is None
    assert mapped["answer"] is None
    assert mapped["images"] == []
    assert mapped["response_time"] == 1.25
    meta = mapped["_fallback"]
    assert meta["activated"] is True
    assert meta["service"] == "serp-tavily-fallback"
    assert meta["provider"] == "dataforseo"
    assert meta["request_id"] == payload["request_id"]
    assert meta["cost_usd"] == 0.002
    assert meta["tavily_status"] == 429
    assert meta["reason"] == REASON["reason"]
    assert meta["reason_detail"] == REASON["reason_detail"]
    for key, value in payload["meta"].items():
        assert meta[key] == value
    notice = mapped["_fallback_notice"]
    for text in ("FALLBACK USED:", "NOT Tavily", "serp-tavily-fallback", "dataforseo", "Paid", REASON["reason_detail"]):
        assert text in notice
    assert "NOT full page text" in notice
    assert "partial_results" in notice
    assert "tavily_status" not in search()["_fallback"]


def test_fetch_full_contract_mapping():
    payload = fixture("fetch.response")
    mapped = extract(response_time=0.5)
    assert next(iter(mapped)) == "_fallback_notice"
    assert mapped["response_time"] == 0.5
    assert mapped["request_id"] == payload["request_id"]
    assert mapped["_fallback"]["provider"] == "jina"
    for source, result in zip(payload["results"], mapped["results"], strict=True):
        assert result["url"] == source["url"]
        assert result["raw_content"] == source["content"]
        for key in ("title", "truncated", "original_chars", "selection", "chunks_total", "chunks_returned", "provider_cached"):
            assert result[key] == source[key]
    assert "resolved_url" not in mapped["results"][0]
    assert mapped["results"][1]["resolved_url"] == "https://example.org/reference"
    assert mapped["failed_results"] == [{
        "url": "http://127.1/", "error": "Host is not a public internet address",
        "code": "blocked_target", "reason": "legacy_ipv4", "retryable": False,
    }]
    assert "content_truncated" in mapped["_fallback"]["warnings"]
    assert "content_truncated" in mapped["_fallback_notice"]
    assert mapped["_fallback"]["max_chars_per_url"] == 5000
    assert mapped["_fallback"]["max_total_chars"] == 30000
    assert mapped["_fallback"]["cost_breakdown"] == payload["meta"]["cost_breakdown"]


def test_unknown_fields_not_forwarded_or_reflected():
    unknown = {"future_option": "must-not-appear", "location_name": "Elsewhere", "api_key": "secret"}
    assert build_search_request({"query": "test", **unknown}) == {"query": "test"}
    assert build_fetch_request({"urls": ["https://example.com"], "max_total_chars": 999999, **unknown}) == {"urls": ["https://example.com"]}
    for name, mapper in (("search.response", search), ("fetch.response", extract)):
        payload = fixture(name)
        payload.update(unknown)
        payload["meta"].update(unknown)
        payload["results"][0].update(unknown)
        assert "must-not-appear" not in json.dumps(mapper(payload))
        assert "secret" not in json.dumps(mapper(payload))


def test_mapping_does_not_mutate_or_alias_input():
    for name, mapper in (("search.response", search), ("fetch.response", extract)):
        payload = fixture(name)
        original = deepcopy(payload)
        mapped = mapper(payload)
        mapped["_fallback"]["redirects"]["found"] = 999
        assert mapped["_fallback"]["google_redirects"] == original["meta"]["redirects"]
        mapped["_fallback"]["google_redirects"]["found"] = 888
        mapped["_fallback"]["warnings"].append("changed")
        assert mapped["_fallback"]["service_warnings"] == original["meta"]["warnings"]
        mapped["_fallback"]["service_warnings"].append("changed raw copy")
        assert payload == original
    params = {"query": "test", "include_domains": ["example.com"]}
    build_search_request(params)["include_domains"].append("example.org")
    assert params["include_domains"] == ["example.com"]


@pytest.mark.parametrize("score", [None, True, "0.5", float("nan"), float("inf"), -1, 1.00001, 100])
def test_no_synthetic_relevance(score):
    payload = fixture("search.response")
    payload["results"][0]["score"] = score
    payload["results"][1].pop("score")
    assert all("score" not in row for row in search(payload)["results"])


@pytest.mark.parametrize("score", [0, 0.25, 1])
def test_service_scores_within_unit_interval_are_preserved(score):
    payload = fixture("search.response")
    payload["results"][0]["score"] = score
    assert search(payload)["results"][0]["score"] == score


@pytest.mark.parametrize("url", [
    "", "example.com/reference", "//example.com/reference", "javascript:alert(1)",
    "https://google.com/goto?url=CAES1", "https://www.google.com/goto/token",
    "https://news.google.com/goto/token",
    "https://www.google.co.uk/url?q=https://example.com", "https://example.com\\@evil.com/",
    "https://user:password@example.com/", "http://127.0.0.1", "http://127.1/",
    "http://localhost", "http://server.internal", "https://example.com:bad/", None, 3,
])
def test_search_never_returns_unusable_or_unresolved_urls(url):
    payload = fixture("search.response")
    payload["results"][0]["url"] = url
    payload["results"][0]["host"] = "invented.example.com"
    mapped = search(payload)
    assert [row["url"] for row in mapped["results"]] == ["https://example.org/reference"]
    assert mapped["_fallback"]["mapping_dropped_results"] == 1


@pytest.mark.parametrize("status", ["pending", "failed", "unresolved", None])
def test_search_drops_unusable_status_even_with_plausible_url(status):
    payload = fixture("search.response")
    payload["results"][0]["url_status"] = status
    assert len(search(payload)["results"]) == 1


def test_unsupported_search_options_and_raw_content_pending():
    params = {
        "query": "test", "search_depth": "advanced", "include_images": True,
        "include_image_descriptions": True, "include_favicon": True,
        "include_answer": True, "include_raw_content": True,
    }
    assert build_search_request(params) == {"query": "test"}
    mapped = search(params=params)
    metadata = mapped["_fallback"]
    assert set(metadata["ignored_params"]) == set(params) - {"query", "include_raw_content"}
    assert mapped["images"] == []
    assert metadata["raw_content_requested"] is True
    assert metadata["raw_content_enrichment"] == "pending"
    assert all(row["raw_content"] is None for row in mapped["results"])
    assert "unsupported_param:include_images" in mapped["_fallback_notice"]


@pytest.mark.parametrize("requested", [None, False, True])
def test_search_raw_content_field_only_present_when_requested(requested):
    params = {"query": "test"}
    if requested is not None:
        params["include_raw_content"] = requested
    mapped = search(params=params)
    for row in mapped["results"]:
        assert ("raw_content" in row) is bool(requested)
        if requested:
            assert row["raw_content"] is None
    assert mapped["_fallback"]["raw_content_requested"] is bool(requested)


def test_default_depth_and_general_days_do_not_warn():
    mapped = search(params={"query": "test", "search_depth": "basic", "days": 3})
    assert mapped["_fallback"]["ignored_params"] == []
    assert mapped["_fallback"]["warnings"] == mapped["_fallback"]["service_warnings"]
    mapped = extract(params={**fixture("fetch.request"), "extract_depth": "basic"})
    assert mapped["_fallback"]["ignored_params"] == []
    assert "unsupported_param:extract_depth" not in mapped["_fallback_notice"]


def test_nondefault_general_days_are_honestly_flagged():
    mapped = search(params={"query": "test", "topic": "general", "days": 7})
    assert "days" in mapped["_fallback"]["ignored_params"]


def test_fetch_forwards_supported_options_only_and_flags_unsupported():
    params = {**fixture("fetch.request"), "extract_depth": "advanced", "include_favicon": True}
    assert build_fetch_request(params) == fixture("fetch.request")
    assert extract(params=params)["_fallback"]["ignored_params"] == ["extract_depth", "include_favicon"]


@pytest.mark.parametrize("country", ["NL", "Netherlands", "United States", "unknown-country"])
def test_country_forwarded_only_for_general(country):
    assert build_search_request({"query": "test", "country": country})["country"] == country
    for topic in ("news", "finance"):
        params = {"query": "test", "topic": topic, "country": country}
        assert "country" not in build_search_request(params)
        metadata = search(params=params)["_fallback"]
        assert "country" in metadata["ignored_params"]
        assert "topic" in metadata["approximated_params"]


@pytest.mark.parametrize("days", [1, 3, 7, 8, 30, 31, 365, 500, 10**100])
def test_news_days_map_to_exact_dates_with_one_year_cap(days):
    today = date(2026, 11, 1)
    params = {"query": "test", "topic": "news", "days": days}
    expected = {"query": "test", "start_date": (today - timedelta(days=min(days, 365))).isoformat()}
    assert build_search_request(params, today=today) == expected
    request, ignored, approximated = fallback_mapping._search_options(params, today=today)
    assert request == expected
    assert ignored == []
    assert "topic" in approximated
    assert ("days" in approximated) is (days > 365)


def test_news_default_days_use_utc_today(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is UTC
            return cls(2026, 11, 1, 0, 1, tzinfo=tz)

    monkeypatch.setattr(fallback_mapping, "datetime", Clock)
    params = {"query": "test", "topic": "news"}
    assert build_search_request(params) == {"query": "test", "start_date": "2026-10-29"}
    assert set(search(params=params)["_fallback"]["approximated_params"]) == {"topic"}


@pytest.mark.parametrize("explicit", [
    {"start_date": "2026-01-01"},
    {"time_range": "month"}, {"start_date": "2026-01-01", "end_date": "2026-10-31", "time_range": "week"},
])
def test_explicit_dates_or_ranges_override_news_days(explicit):
    params = {"query": "test", "topic": "news", "days": 3, **explicit}
    assert build_search_request(params, today=date(2026, 11, 1)) == {"query": "test", **explicit}
    metadata = search(params=params)["_fallback"]
    assert "days" in metadata["ignored_params"]
    assert "days" not in metadata["approximated_params"]


@pytest.mark.parametrize("end_date", ["2026-10-29", "2026-10-31", "2026-11-02"])
def test_end_date_alone_keeps_exact_news_days_when_valid(end_date):
    params = {"query": "test", "topic": "news", "days": 3, "end_date": end_date}
    assert build_search_request(params, today=date(2026, 11, 1)) == {
        "query": "test", "start_date": "2026-10-29", "end_date": end_date,
    }


@pytest.mark.parametrize("end_date", ["2026-10-28", "2026-02-30", "sensitive-value"])
def test_incompatible_news_end_date_fails_before_service_request(end_date):
    params = {"query": "test", "topic": "news", "days": 3, "end_date": end_date}
    with pytest.raises(ValueError, match="^Invalid fallback request$"):
        build_search_request(params, today=date(2026, 11, 1))


@pytest.mark.parametrize("days", [0, -1, True, "3", 1.5, float("inf"), None])
def test_invalid_news_days_fail_with_sanitized_builder_error(days):
    with pytest.raises(ValueError, match="^Invalid fallback request$"):
        build_search_request({"query": "test", "topic": "news", "days": days}, today=date(2026, 11, 1))


def test_service_defaults_budgets_and_warnings_survive():
    payload = fixture("fetch.response")
    additions = {"service_defaults": {"country": "NL"}, "extract_budgets": {"max_total_chars": 30000}}
    payload["meta"].update(additions)
    payload["meta"]["warnings"] = ["partial_results", "resolve_wait_clamped"]
    mapped = extract(payload)
    for key, value in additions.items():
        assert mapped["_fallback"][key] == value
    assert "resolve_wait_clamped" in mapped["_fallback_notice"]


def test_unknown_country_service_warning_and_actual_defaults_preserved():
    payload = fixture("search.response")
    payload["meta"]["warnings"].append("unknown_country_defaulted")
    mapped = search(payload, {"query": "test", "country": "unknown-country"})
    assert mapped["_fallback"]["location_name"] == "Netherlands"
    assert mapped["_fallback"]["country"] == "NL"
    assert "unknown_country_defaulted" in mapped["_fallback_notice"]


def test_unknown_provider_and_cost_are_not_invented():
    payload = fixture("search.response")
    payload["meta"].pop("provider")
    payload["meta"].pop("cost_usd")
    mapped = search(payload)
    assert mapped["_fallback"]["provider"] is None
    assert mapped["_fallback"]["cost_usd"] is None
    assert "unknown provider" in mapped["_fallback_notice"]


@pytest.mark.parametrize("warnings", ["secret", ["valid", 3], None])
def test_invalid_warnings_are_sanitized(warnings):
    payload = fixture("search.response")
    payload["meta"]["warnings"] = warnings
    with pytest.raises(ValueError, match="^Invalid fallback response$"):
        search(payload)


def test_empty_search_and_all_failed_extract_are_successful_envelopes():
    payload = fixture("search.response")
    payload["results"] = []
    mapped = search(payload)
    assert mapped["results"] == []
    assert mapped["_fallback"]["redirects"]["dropped_pending"] == 1
    assert mapped["_fallback"]["redirects"]["dropped_failed"] == 1
    assert mapped["_fallback"]["google_redirects"] == payload["meta"]["redirects"]
    assert mapped["_fallback"]["service_warnings"] == payload["meta"]["warnings"]
    payload = fixture("fetch.all_failed.response")
    mapped = extract(payload, fixture("fetch.all_failed.request"))
    assert mapped["results"] == []
    assert len(mapped["failed_results"]) == 1
    assert mapped["_fallback"]["urls_failed"] == 1


def test_extract_unresolved_destination_becomes_failure_not_invented_url():
    payload = fixture("fetch.response")
    payload["results"][1]["final_url"] = "https://google.com/goto?url=CAES1"
    mapped = extract(payload)
    assert len(mapped["results"]) == 1
    assert len(mapped["failed_results"]) == 2
    assert mapped["_fallback"]["mapping_dropped_results"] == 1


def test_extract_images_are_usable_and_truncation_is_visible():
    payload = fixture("fetch.response")
    payload["results"][0]["images"] = ["https://example.com/image.jpg", "javascript:bad", "https://google.com/goto?url=x"]
    payload["results"][0]["images_truncated"] = True
    mapped = extract(payload, {**fixture("fetch.request"), "include_images": True})
    assert mapped["results"][0]["images"] == ["https://example.com/image.jpg"]
    assert "images_truncated" in mapped["_fallback_notice"]


@pytest.mark.parametrize("images", [["https://example.com/image.jpg"], "malformed", {"url": "https://example.com/image.jpg"}, None])
def test_extract_images_are_empty_unless_requested(images):
    payload = fixture("fetch.response")
    payload["results"][0]["images"] = images
    mapped = extract(payload)
    assert all(row["images"] == [] for row in mapped["results"])


@pytest.mark.parametrize("value,expected", [
    (0, 0.0), (0.002, 0.002), (3, 3.0), (None, None), (True, None),
    (False, None), ("0.002", None), ({"total": 1}, None), (-0.01, None),
    (float("nan"), None), (float("inf"), None), (-float("inf"), None), (10**500, None),
])
def test_numeric_cost_is_finite_nonnegative_number_or_none(value, expected):
    for name, mapper in (("search.response", search), ("fetch.response", extract)):
        payload = fixture(name)
        payload["meta"]["cost_usd"] = value
        mapped = mapper(payload)
        assert mapped["_fallback"]["cost_usd"] == expected
        json.dumps(mapped, allow_nan=False)


@pytest.mark.parametrize("payload", [None, [], {}, {"results": {}, "meta": {}}, {"results": ["secret"], "meta": {}}, {"results": [], "meta": "secret"}])
def test_invalid_search_envelopes_raise_sanitized_value_error(payload):
    with pytest.raises(ValueError, match="^Invalid fallback response$"):
        map_search_response(payload, {"query": "test"}, **REASON)


def test_invalid_fetch_envelope_or_content_is_sanitized():
    payload = fixture("fetch.response")
    payload["failed"] = "secret"
    with pytest.raises(ValueError, match="^Invalid fallback response$"):
        extract(payload)
    payload = fixture("fetch.response")
    payload["results"][0]["content"] = {"secret": "sensitive"}
    with pytest.raises(ValueError, match="^Invalid fallback response$"):
        extract(payload)


@pytest.mark.parametrize("params", [
    {}, {"query": ""}, {"query": "secret\n"}, {"query": "x" * 501},
    {"query": "test", "max_results": True}, {"query": "test", "max_results": 21},
    {"query": "test", "start_date": "2026-02-30"},
    {"query": "test", "start_date": "2026-10-01", "end_date": "2026-01-01"},
    {"query": "test", "time_range": "invalid"}, {"query": "test", "include_domains": "secret"},
    {"query": "test", "topic": "news", "days": True},
])
def test_invalid_search_requests_raise_sanitized_value_error(params):
    with pytest.raises(ValueError, match="^Invalid fallback request$"):
        build_search_request(params)


@pytest.mark.parametrize("params", [
    {}, {"urls": []}, {"urls": "secret"}, {"urls": [3]},
    {"urls": ["https://example.com"] * 21}, {"urls": ["https://example.com"], "include_images": 1},
    {"urls": ["https://example.com"], "format": "html"},
])
def test_invalid_fetch_requests_raise_sanitized_value_error(params):
    with pytest.raises(ValueError, match="^Invalid fallback request$"):
        build_fetch_request(params)
