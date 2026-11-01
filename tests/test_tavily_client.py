"""Unit tests for the TavilyClient async HTTP wrapper."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest
import respx

from deep_research.tavily_client import TavilyAPIError, TavilyClient

BASE_URL = "https://api.tavily.com"
API_KEY = "tvly-test-key-1234"


@pytest.fixture
async def client():
    """Create a TavilyClient scoped to a single test, closed on teardown."""
    c = TavilyClient(base_url=BASE_URL)
    yield c
    await c.close()


# -------------------------------------------------------------------
# 1-5: Successful POST for each supported endpoint
# -------------------------------------------------------------------


@respx.mock
async def test_search_success(client: TavilyClient):
    """POST /search returns parsed JSON on 200."""
    payload = {"results": [{"title": "Example"}], "usage": {"credits": 1}}
    respx.post(f"{BASE_URL}/search").mock(
        return_value=httpx.Response(200, json=payload),
    )

    result = await client.request("search", API_KEY, {"query": "test"})

    assert result == payload
    assert result["results"][0]["title"] == "Example"


@respx.mock
async def test_extract_success(client: TavilyClient):
    """POST /extract returns parsed JSON on 200."""
    payload = {"content": "extracted text", "usage": {"credits": 2}}
    respx.post(f"{BASE_URL}/extract").mock(
        return_value=httpx.Response(200, json=payload),
    )

    result = await client.request("extract", API_KEY, {"urls": ["https://example.com"]})

    assert result == payload
    assert result["content"] == "extracted text"


@respx.mock
async def test_crawl_success(client: TavilyClient):
    """POST /crawl returns parsed JSON on 200."""
    payload = {"pages": [{"url": "https://example.com", "content": "page"}]}
    respx.post(f"{BASE_URL}/crawl").mock(
        return_value=httpx.Response(200, json=payload),
    )

    result = await client.request("crawl", API_KEY, {"url": "https://example.com"})

    assert result == payload
    assert len(result["pages"]) == 1


@respx.mock
async def test_map_success(client: TavilyClient):
    """POST /map returns parsed JSON on 200."""
    payload = {"urls": ["https://example.com/a", "https://example.com/b"]}
    respx.post(f"{BASE_URL}/map").mock(
        return_value=httpx.Response(200, json=payload),
    )

    result = await client.request("map", API_KEY, {"url": "https://example.com"})

    assert result == payload
    assert len(result["urls"]) == 2


# -------------------------------------------------------------------
# 6: 401 raises TavilyAPIError with status 401
# -------------------------------------------------------------------


@respx.mock
async def test_401_raises_tavily_api_error(client: TavilyClient):
    """A 401 response raises TavilyAPIError with status_code 401."""
    respx.post(f"{BASE_URL}/search").mock(
        return_value=httpx.Response(401, json={"error": "Unauthorized"}),
    )

    with pytest.raises(TavilyAPIError) as exc_info:
        await client.request("search", "tvly-bad-key", {"query": "test"})

    assert exc_info.value.status_code == 401
    assert "Invalid API key" in exc_info.value.detail


# -------------------------------------------------------------------
# 7: 429 raises TavilyAPIError with status 429
# -------------------------------------------------------------------


@respx.mock
async def test_429_raises_tavily_api_error(client: TavilyClient):
    """A 429 response raises TavilyAPIError with status_code 429."""
    respx.post(f"{BASE_URL}/search").mock(
        return_value=httpx.Response(429, json={"error": "Too Many Requests"}),
    )

    with pytest.raises(TavilyAPIError) as exc_info:
        await client.request("search", API_KEY, {"query": "test"})

    assert exc_info.value.status_code == 429
    assert "Rate limit" in exc_info.value.detail


# -------------------------------------------------------------------
# 8: Other HTTP errors also raise sanitized TavilyAPIError
# -------------------------------------------------------------------


@respx.mock
async def test_500_raises_tavily_api_error(client: TavilyClient):
    """A 500 response uses the same error contract as other HTTP failures."""
    respx.post(f"{BASE_URL}/search").mock(
        return_value=httpx.Response(500, text="Internal Server Error"),
    )

    with pytest.raises(TavilyAPIError) as exc_info:
        await client.request("search", API_KEY, {"query": "test"})

    assert exc_info.value.status_code == 500


@respx.mock
async def test_502_raises_tavily_api_error(client: TavilyClient):
    """A 502 response also uses TavilyAPIError."""
    respx.post(f"{BASE_URL}/extract").mock(
        return_value=httpx.Response(502, text="Bad Gateway"),
    )

    with pytest.raises(TavilyAPIError) as exc_info:
        await client.request("extract", API_KEY, {"urls": []})

    assert exc_info.value.status_code == 502


# -------------------------------------------------------------------
# 9: Unknown endpoint raises ValueError
# -------------------------------------------------------------------


async def test_unknown_endpoint_raises_value_error(client: TavilyClient):
    """An endpoint not in ENDPOINTS raises ValueError before any HTTP call."""
    with pytest.raises(ValueError, match="Unknown endpoint: foobar"):
        await client.request("foobar", API_KEY, {"query": "test"})


async def test_empty_endpoint_raises_value_error(client: TavilyClient):
    """An empty string endpoint raises ValueError."""
    with pytest.raises(ValueError, match="Unknown endpoint: "):
        await client.request("", API_KEY, {})


# -------------------------------------------------------------------
# 10: Authorization header is sent correctly
# -------------------------------------------------------------------


@respx.mock
async def test_request_sends_correct_authorization_header(client: TavilyClient):
    """The Authorization header is set to 'Bearer {api_key}'."""
    route = respx.post(f"{BASE_URL}/search").mock(
        return_value=httpx.Response(200, json={"results": []}),
    )

    await client.request("search", API_KEY, {"query": "test"})

    assert route.called
    sent_request = route.calls.last.request
    assert sent_request.headers["authorization"] == f"Bearer {API_KEY}"


@respx.mock
async def test_different_api_key_is_reflected_in_header(client: TavilyClient):
    """Each call uses the api_key argument, not a cached value."""
    other_key = "tvly-other-key-5678"
    route = respx.post(f"{BASE_URL}/extract").mock(
        return_value=httpx.Response(200, json={"content": ""}),
    )

    await client.request("extract", other_key, {"urls": []})

    sent_request = route.calls.last.request
    assert sent_request.headers["authorization"] == f"Bearer {other_key}"


# -------------------------------------------------------------------
# 11: Request sends correct JSON body
# -------------------------------------------------------------------


@respx.mock
async def test_request_sends_correct_json_body(client: TavilyClient):
    """The JSON body adds usage reporting without mutating caller parameters."""
    route = respx.post(f"{BASE_URL}/search").mock(
        return_value=httpx.Response(200, json={"results": []}),
    )

    params = {"query": "climate change", "max_results": 5, "include_answer": True}
    await client.request("search", API_KEY, params)

    assert route.called
    sent_body = json.loads(route.calls.last.request.content)
    assert sent_body == {**params, "include_usage": True}
    assert "include_usage" not in params


@respx.mock
async def test_empty_params_still_requests_usage(client: TavilyClient):
    """Usage reporting is enabled even without caller parameters."""
    route = respx.post(f"{BASE_URL}/crawl").mock(
        return_value=httpx.Response(200, json={}),
    )

    await client.request("crawl", API_KEY, {})

    sent_body = json.loads(route.calls.last.request.content)
    assert sent_body == {"include_usage": True}


# -------------------------------------------------------------------
# 12: close() method works
# -------------------------------------------------------------------


async def test_close_method():
    """Calling close() shuts down the underlying httpx.AsyncClient."""
    c = TavilyClient(base_url=BASE_URL)
    assert c.is_closed is False

    await c.close()

    assert c.is_closed is True


async def test_close_is_idempotent():
    """Calling close() twice does not raise."""
    c = TavilyClient(base_url=BASE_URL)
    await c.close()
    # Second close should not raise
    await c.close()
    assert c.is_closed is True


# -------------------------------------------------------------------
# Additional edge cases
# -------------------------------------------------------------------


@respx.mock
async def test_tavily_api_error_string_representation():
    """TavilyAPIError __str__ includes both status code and detail."""
    err = TavilyAPIError(401, "Invalid API key")
    assert "401" in str(err)
    assert "Invalid API key" in str(err)


@respx.mock
async def test_all_endpoints_are_accepted(client: TavilyClient):
    """Every endpoint in ENDPOINTS is accepted without raising ValueError."""
    for endpoint in TavilyClient.ENDPOINTS:
        respx.post(f"{BASE_URL}/{endpoint}").mock(
            return_value=httpx.Response(200, json={}),
        )
        result = await client.request(endpoint, API_KEY, {})
        assert result == {}


@respx.mock
@pytest.mark.parametrize("endpoint", sorted(TavilyClient.ENDPOINTS))
async def test_usage_cannot_be_disabled_and_params_are_not_mutated(client, endpoint):
    route = respx.post(f"{BASE_URL}/{endpoint}").mock(
        return_value=httpx.Response(200, json={})
    )
    params = {"include_usage": False, "nested": {"items": ["original"]}}
    original = json.loads(json.dumps(params))

    await client.request(endpoint, API_KEY, params)

    assert json.loads(route.calls.last.request.content) == {
        **original, "include_usage": True
    }
    assert params == original


@respx.mock
@pytest.mark.parametrize("status", [300, 301, 400, 401, 403, 404, 429, 432, 433, 434, 500, 503])
async def test_non_success_responses_are_sanitized(client, status):
    secret = f"Bearer {API_KEY} password=secret query=private\r\n" * 1000
    route = respx.post(f"{BASE_URL}/search").mock(
        return_value=httpx.Response(status, text=secret)
    )

    with pytest.raises(TavilyAPIError) as error:
        await client.request("search", API_KEY, {"query": "private"})

    assert error.value.status_code == status
    assert error.value.retry_after is None
    assert len(error.value.detail) < 200
    assert API_KEY not in str(error.value)
    assert "secret" not in str(error.value)
    assert "private" not in str(error.value)
    assert "\n" not in str(error.value)
    assert route.call_count == 1  # No retries or fallback policy inside the client.


@respx.mock
@pytest.mark.parametrize("status", [429, 434])
@pytest.mark.parametrize("header, expected", [
    ("60", 60), ("0", 0), (" 12 ", 12), ("-1", None),
    ("1.5", None), ("not-a-date", None), ("", None),
])
async def test_retry_after_seconds(client, status, header, expected):
    respx.post(f"{BASE_URL}/search").mock(
        return_value=httpx.Response(status, headers={"Retry-After": header})
    )
    with pytest.raises(TavilyAPIError) as error:
        await client.request("search", API_KEY, {})
    assert error.value.retry_after == expected


@respx.mock
async def test_retry_after_http_date(client):
    when = datetime.now(UTC) + timedelta(seconds=120)
    respx.post(f"{BASE_URL}/search").mock(
        return_value=httpx.Response(434, headers={"Retry-After": format_datetime(when)})
    )
    with pytest.raises(TavilyAPIError) as error:
        await client.request("search", API_KEY, {})
    assert 118 <= error.value.retry_after <= 120


@respx.mock
async def test_retry_after_on_non_rate_limit_error_is_ignored(client):
    respx.post(f"{BASE_URL}/search").mock(
        return_value=httpx.Response(503, headers={"Retry-After": "60"})
    )
    with pytest.raises(TavilyAPIError) as error:
        await client.request("search", API_KEY, {})
    assert error.value.retry_after is None


@respx.mock
@pytest.mark.parametrize("payload", [None, [], "text", 1, True])
async def test_success_requires_json_object(client, payload):
    respx.post(f"{BASE_URL}/search").mock(
        return_value=httpx.Response(200, content=json.dumps(payload))
    )
    with pytest.raises(TavilyAPIError, match="JSON object") as error:
        await client.request("search", API_KEY, {})
    assert error.value.status_code == 502


@respx.mock
async def test_malformed_json_is_sanitized(client):
    respx.post(f"{BASE_URL}/search").mock(
        return_value=httpx.Response(200, text=f"not-json {API_KEY}")
    )
    with pytest.raises(TavilyAPIError, match="Invalid JSON") as error:
        await client.request("search", API_KEY, {})
    assert API_KEY not in str(error.value)
    assert error.value.status_code == 502


@respx.mock
@pytest.mark.parametrize("usage", [None, [], "unknown", {"credits": None}, {"credits": "1"}])
async def test_usage_is_left_to_accounting_layer(client, usage):
    payload = {"results": [], "usage": usage}
    respx.post(f"{BASE_URL}/search").mock(
        return_value=httpx.Response(200, json=payload)
    )
    assert await client.request("search", API_KEY, {}) == payload


@respx.mock
async def test_transport_failure_is_not_retried_or_reclassified(client):
    route = respx.post(f"{BASE_URL}/search").mock(side_effect=httpx.ReadTimeout("timeout"))
    with pytest.raises(httpx.ReadTimeout):
        await client.request("search", API_KEY, {})
    assert route.call_count == 1
