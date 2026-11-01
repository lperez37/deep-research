"""External fallback client tests: mocked HTTP only, never paid providers."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy

import httpx
import pytest
import respx
from fastmcp.exceptions import ToolError

from deep_research.serp_fallback import SerpFallbackClient, SerpFallbackError

BASE_URL = "http://100.119.183.110:8090"
REQUEST_ID = "11111111-1111-4111-8111-111111111111"
SERVICE_ID = "22222222-2222-4222-8222-222222222222"


def success(endpoint="search"):
    """Minimal realistic v1 contract fixtures, independent of sibling checkout."""
    payload = {
        "request_id": SERVICE_ID,
        "meta": {
            "duration_ms": 5,
            "cost_usd": 0.002 if endpoint == "search" else 0.0,
            "provider": "dataforseo" if endpoint == "search" else "jina",
            "warnings": [],
        },
    }
    if endpoint == "search":
        payload.update({
            "query": "public research",
            "results": [{
                "url": "https://example.com/",
                "title": "Example",
                "snippet": "A public reference",
                "rank": 1,
                "url_status": "direct",
            }],
        })
    elif endpoint == "fetch":
        payload.update({
            "results": [{
                "url": "https://example.com/",
                "final_url": "https://example.com/",
                "content": "Example content",
                "format": "markdown",
            }],
            "failed": [],
        })
    else:
        payload["meta"]["provider"] = None
        payload.update({
            "service": {"name": "serp-tavily-fallback", "draining": False},
            "time": {"now": "2026-11-01T12:00:00Z"},
            "costs": {"today": {"reported_usd": 0.0}},
            "providers": {"dataforseo": {"status": "unknown"}},
        })
    return payload


def error_payload(code="upstream_error", cost=0.002, request_id=SERVICE_ID):
    return {
        "request_id": request_id,
        "error": {
            "code": code,
            "message": "provider returned an error",
            "retryable": True,
            "cost_usd": cost,
        },
    }


@pytest.fixture
async def client():
    instance = SerpFallbackClient(BASE_URL)
    yield instance
    await instance.close()


@pytest.mark.parametrize("endpoint", ["search", "fetch"])
@respx.mock
async def test_success_posts_contract_unchanged(client, endpoint):
    payload = success(endpoint)
    params = {"query": "public research"} if endpoint == "search" else {
        "urls": ["https://example.com/"], "max_total_chars": 30000,
    }
    original_params = deepcopy(params)
    route = respx.post(f"{BASE_URL}/v1/{endpoint}").respond(200, json=payload)

    assert await client.request(endpoint, params, REQUEST_ID) == payload

    assert route.call_count == 1
    request = route.calls.last.request
    assert json.loads(request.content) == params == original_params
    assert request.headers["X-Request-Id"] == REQUEST_ID
    assert request.headers["User-Agent"] == "deep-research/serp-fallback"
    assert request.headers["Accept-Encoding"] == "identity"
    assert "Authorization" not in request.headers


@respx.mock
async def test_fetch_all_failed_is_valid_success(client):
    payload = success("fetch")
    payload["results"] = []
    payload["failed"] = [{
        "url": "https://example.com/", "code": "upstream_error",
        "message": "could not fetch page", "retryable": False,
    }]
    respx.post(f"{BASE_URL}/v1/fetch").respond(200, json=payload)

    assert await client.request("fetch", {}, REQUEST_ID) == payload


@respx.mock
async def test_status_is_passive_get_with_separate_timeout(client):
    payload = success("status")
    route = respx.get(f"{BASE_URL}/v1/status").respond(200, json=payload)
    assert client.STATUS_TIMEOUT_SECONDS == 3.0
    assert client._timeout_seconds == 200.0

    assert await client.status() == payload

    assert route.call_count == 1
    request = route.calls.last.request
    assert request.content == b""
    assert not request.url.query
    assert request.extensions["timeout"] == {
        "connect": 3.0, "read": 3.0, "write": 3.0, "pool": 3.0,
    }
    assert request.headers["X-Request-Id"]
    assert "Authorization" not in request.headers


@pytest.mark.parametrize("status,code", [
    (400, "invalid_request"), (401, "unauthorized"), (404, "not_found"),
    (405, "method_not_allowed"), (429, "busy"), (500, "internal_error"),
    (502, "upstream_error"), (502, "upstream_unreachable"),
    (502, "upstream_auth_failed"), (502, "upstream_rate_limited"),
    (502, "upstream_funds_exhausted"), (504, "upstream_timeout"),
])
@respx.mock
async def test_typed_service_errors_never_retry(client, status, code):
    route = respx.post(f"{BASE_URL}/v1/search").respond(
        status, json=error_payload(code), headers={"Retry-After": "0"},
    )

    with pytest.raises(SerpFallbackError) as caught:
        await client.request("search", {}, REQUEST_ID)

    error = caught.value
    assert isinstance(error, ToolError)
    assert error.code == code
    assert error.audit_code == f"serp_fallback_{code}"
    assert error.request_id == SERVICE_ID
    assert error.cost_usd == 0.002
    assert error.audit_fields() == {
        "provider": "serp-tavily-fallback", "request_id": SERVICE_ID,
        "cost_usd": 0.002,
    }
    assert "SERP fallback service" in str(error)
    assert route.call_count == 1


@pytest.mark.parametrize("cost,expected", [
    (0, 0.0), (0.002, 0.002), (None, None), (-1, None), (True, None),
    ("0.002", None), (float("nan"), None), (float("inf"), None),
    ({"cost": 1}, None), (10 ** 400, None),
])
@respx.mock
async def test_error_cost_is_known_only_for_valid_numbers(client, cost, expected):
    respx.post(f"{BASE_URL}/v1/search").respond(
        502, content=json.dumps(error_payload(cost=cost)).encode(),
    )
    with pytest.raises(SerpFallbackError) as caught:
        await client.request("search", {}, REQUEST_ID)
    assert caught.value.cost_usd == expected
    assert caught.value.audit_fields()["cost_usd"] == expected


@respx.mock
async def test_missing_error_cost_remains_unknown(client):
    payload = error_payload()
    del payload["error"]["cost_usd"]
    respx.post(f"{BASE_URL}/v1/search").respond(502, json=payload)
    with pytest.raises(SerpFallbackError) as caught:
        await client.request("search", {}, REQUEST_ID)
    assert caught.value.cost_usd is None


@pytest.mark.parametrize("echoed", [None, "", "not-a-uuid", "https://private/?token=secret", 123])
@respx.mock
async def test_invalid_service_request_id_falls_back_to_sent(client, echoed):
    respx.post(f"{BASE_URL}/v1/search").respond(
        502, json=error_payload(request_id=echoed),
    )
    with pytest.raises(SerpFallbackError) as caught:
        await client.request("search", {}, REQUEST_ID)
    assert caught.value.request_id == REQUEST_ID


@respx.mock
async def test_response_header_preserves_id_when_body_cannot_be_parsed(client):
    respx.post(f"{BASE_URL}/v1/search").respond(
        502, text="not json", headers={"X-Request-Id": SERVICE_ID},
    )
    with pytest.raises(SerpFallbackError) as caught:
        await client.request("search", {}, REQUEST_ID)
    assert caught.value.request_id == SERVICE_ID


@pytest.mark.parametrize("code", ["upstream_error", "https://secret/key", "tvly_secret", "x" * 10000])
@respx.mock
async def test_error_text_cannot_leak_messages_urls_or_credentials(client, code):
    payload = error_payload(code)
    payload["error"]["message"] = (
        "Authorization: Bearer tvly-private\n"
        "https://admin:password@provider.invalid/private?api_key=secret " * 1000
    )
    respx.post(f"{BASE_URL}/v1/search").respond(502, json=payload)
    with pytest.raises(SerpFallbackError) as caught:
        await client.request("search", {}, REQUEST_ID)
    error = caught.value
    assert len(str(error)) < 256
    for secret in ("Authorization", "tvly", "https://", "password", "api_key", "secret"):
        assert secret not in str(error)
        assert secret not in error.audit_code
    assert error.code == ("upstream_error" if code == "upstream_error" else "service_error")


@pytest.mark.parametrize("payload", [
    {}, [], None, {"error": "secret"},
    {"error": {}}, {"error": {"code": [], "message": "secret", "retryable": False}},
    {"error": {"code": "busy", "message": [], "retryable": False}},
    {"error": {"code": "busy", "message": "secret", "retryable": "true"}},
])
@respx.mock
async def test_malformed_http_error_envelope_is_safe_unknown_cost(client, payload):
    route = respx.post(f"{BASE_URL}/v1/search").respond(500, json=payload)
    with pytest.raises(SerpFallbackError) as caught:
        await client.request("search", {}, REQUEST_ID)
    assert caught.value.code == "http_error"
    assert caught.value.cost_usd is None
    assert route.call_count == 1


@pytest.mark.parametrize("status", [301, 302, 307, 308, 400, 429, 500, 504])
@respx.mock
async def test_non_json_http_errors_and_redirects_are_not_followed(client, status):
    route = respx.post(f"{BASE_URL}/v1/search").respond(
        status, text="https://secret.invalid/?key=secret",
        headers={"Location": "https://secret.invalid/"},
    )
    with pytest.raises(SerpFallbackError) as caught:
        await client.request("search", {}, REQUEST_ID)
    assert caught.value.code == "http_error"
    assert caught.value.cost_usd is None
    assert "secret" not in str(caught.value)
    assert route.call_count == len(respx.calls) == 1


@pytest.mark.parametrize("body", [b"not JSON", b"\xff", b"[]", b"null", b"42", b'"text"', b"[" * 2000])
@respx.mock
async def test_malformed_success_json_never_retries(client, body):
    route = respx.post(f"{BASE_URL}/v1/search").respond(200, content=body)
    with pytest.raises(SerpFallbackError) as caught:
        await client.request("search", {}, REQUEST_ID)
    assert caught.value.code == "invalid_response"
    assert caught.value.cost_usd is None
    assert route.call_count == 1


@pytest.mark.parametrize("field,value", [
    ("request_id", None), ("request_id", "not-a-uuid"), ("results", None),
    ("results", [None]), ("results", [{"title": "missing url"}]),
    ("meta", None), ("meta", []), ("query", None),
])
@respx.mock
async def test_search_success_requires_contract_fields(client, field, value):
    payload = success()
    payload[field] = value
    respx.post(f"{BASE_URL}/v1/search").respond(200, json=payload)
    with pytest.raises(SerpFallbackError, match="invalid_response"):
        await client.request("search", {}, REQUEST_ID)


@pytest.mark.parametrize("field,value", [
    ("duration_ms", True), ("duration_ms", -1), ("duration_ms", "5"),
    ("cost_usd", None), ("cost_usd", True), ("cost_usd", -1),
    ("cost_usd", float("nan")), ("cost_usd", float("inf")),
    ("warnings", "warning"), ("warnings", [123]), ("provider", 12),
])
@respx.mock
async def test_meta_field_validation(client, field, value):
    payload = success()
    payload["meta"][field] = value
    respx.post(f"{BASE_URL}/v1/search").respond(200, content=json.dumps(payload).encode())
    with pytest.raises(SerpFallbackError, match="invalid_response"):
        await client.request("search", {}, REQUEST_ID)


@pytest.mark.parametrize("field", ["request_id", "results", "query", "meta"])
@respx.mock
async def test_missing_search_fields_are_invalid(client, field):
    payload = success()
    del payload[field]
    respx.post(f"{BASE_URL}/v1/search").respond(200, json=payload)
    with pytest.raises(SerpFallbackError, match="invalid_response"):
        await client.request("search", {}, REQUEST_ID)


@pytest.mark.parametrize("field,value", [
    ("failed", None), ("failed", [None]), ("failed", [{}]),
    ("results", [{"url": "https://example.com/", "format": "text"}]),
    ("results", [{"url": "https://example.com/", "format": [], "content": "x"}]),
])
@respx.mock
async def test_fetch_success_requires_contract_fields(client, field, value):
    payload = success("fetch")
    payload[field] = value
    respx.post(f"{BASE_URL}/v1/fetch").respond(200, json=payload)
    with pytest.raises(SerpFallbackError, match="invalid_response"):
        await client.request("fetch", {}, REQUEST_ID)


@respx.mock
async def test_error_envelope_on_http_200_is_still_error(client):
    route = respx.post(f"{BASE_URL}/v1/search").respond(200, json=error_payload("busy", 0))
    with pytest.raises(SerpFallbackError) as caught:
        await client.request("search", {}, REQUEST_ID)
    assert caught.value.code == "busy"
    assert caught.value.cost_usd == 0.0
    assert route.call_count == 1


@pytest.mark.parametrize("exception,code", [
    (httpx.ConnectError, "unreachable"), (httpx.ReadError, "unreachable"),
    (httpx.RemoteProtocolError, "unreachable"),
    (httpx.ConnectTimeout, "timeout"), (httpx.ReadTimeout, "timeout"),
    (httpx.WriteTimeout, "timeout"), (httpx.PoolTimeout, "timeout"),
])
@respx.mock
async def test_transport_errors_are_safe_and_not_retried(client, exception, code):
    route = respx.post(f"{BASE_URL}/v1/search").mock(
        side_effect=exception("https://secret.invalid/?token=tvly-private"),
    )
    with pytest.raises(SerpFallbackError) as caught:
        await client.request("search", {}, REQUEST_ID)
    assert caught.value.code == code
    assert caught.value.cost_usd is None
    assert caught.value.request_id == REQUEST_ID
    assert "secret" not in str(caught.value)
    assert route.call_count == 1


class SlowStream(httpx.AsyncByteStream):
    def __init__(self, delay=0.02, chunks=10):
        self.delay = delay
        self.chunks = chunks
        self.closed = False
        self.started = asyncio.Event()

    async def __aiter__(self):
        self.started.set()
        for _ in range(self.chunks):
            await asyncio.sleep(self.delay)
            yield b" " * 65536

    async def aclose(self):
        self.closed = True


@respx.mock(assert_all_called=False)
async def test_hard_total_timeout_includes_waiting_for_response(respx_mock):
    instance = SerpFallbackClient(BASE_URL, timeout_seconds=0.01)
    attempts = 0

    async def stalled(request):
        nonlocal attempts
        attempts += 1
        await asyncio.sleep(10)
        return httpx.Response(200, json=success())

    respx_mock.post(f"{BASE_URL}/v1/search").mock(side_effect=stalled)
    try:
        with pytest.raises(SerpFallbackError) as caught:
            await asyncio.wait_for(instance.request("search", {}, REQUEST_ID), 1)
        assert caught.value.code == "timeout"
        assert caught.value.cost_usd is None
        assert attempts == 1
    finally:
        await instance.close()


@respx.mock
async def test_hard_total_timeout_includes_streaming_body():
    instance = SerpFallbackClient(BASE_URL, timeout_seconds=0.05)
    stream = SlowStream()
    route = respx.post(f"{BASE_URL}/v1/search").mock(
        return_value=httpx.Response(200, stream=stream),
    )
    try:
        with pytest.raises(SerpFallbackError) as caught:
            await asyncio.wait_for(instance.request("search", {}, REQUEST_ID), 1)
        assert caught.value.code == "timeout"
        assert caught.value.cost_usd is None
        assert stream.closed
        assert route.call_count == 1
    finally:
        await instance.close()


@respx.mock
async def test_caller_cancellation_propagates_and_closes_stream(client):
    stream = SlowStream(delay=10)
    route = respx.post(f"{BASE_URL}/v1/search").mock(
        return_value=httpx.Response(200, stream=stream),
    )
    task = asyncio.create_task(client.request("search", {}, REQUEST_ID))
    await asyncio.wait_for(stream.started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stream.closed
    assert route.call_count == 1


@pytest.mark.parametrize("operation", ["request", "status"])
@respx.mock
async def test_status_and_work_bound_response_size(client, monkeypatch, operation):
    monkeypatch.setattr(client, "MAX_RESPONSE_BYTES", 16)
    monkeypatch.setattr(client, "MAX_STATUS_BYTES", 16)
    endpoint = "search" if operation == "request" else "status"
    method = respx.post if operation == "request" else respx.get
    route = method(f"{BASE_URL}/v1/{endpoint}").respond(200, content=b" " * 17)
    with pytest.raises(SerpFallbackError) as caught:
        if operation == "request":
            await client.request("search", {}, REQUEST_ID)
        else:
            await client.status()
    assert caught.value.code == "response_too_large"
    assert caught.value.cost_usd is None
    assert route.call_count == 1


@respx.mock
async def test_size_limit_also_applies_without_content_length(client, monkeypatch):
    monkeypatch.setattr(client, "MAX_RESPONSE_BYTES", 100000)
    stream = SlowStream(delay=0, chunks=3)
    route = respx.post(f"{BASE_URL}/v1/search").mock(
        return_value=httpx.Response(200, stream=stream),
    )
    with pytest.raises(SerpFallbackError) as caught:
        await client.request("search", {}, REQUEST_ID)
    assert caught.value.code == "response_too_large"
    assert stream.closed
    assert route.call_count == 1


@pytest.mark.parametrize("length", ["-1", "not-a-number", "9" * 5000])
@respx.mock
async def test_malformed_content_length_is_safe_and_not_retried(client, length):
    route = respx.post(f"{BASE_URL}/v1/search").respond(
        200, content=b"", headers={"Content-Length": length},
    )
    with pytest.raises(SerpFallbackError, match="invalid_response"):
        await client.request("search", {}, REQUEST_ID)
    assert route.call_count == 1


@respx.mock
async def test_compressed_response_is_rejected_before_decompression(client):
    respx.post(f"{BASE_URL}/v1/search").respond(
        200, content=b"", headers={"Content-Encoding": "gzip"},
    )
    with pytest.raises(SerpFallbackError, match="invalid_response"):
        await client.request("search", {}, REQUEST_ID)


@pytest.mark.parametrize("payload", [
    {}, success(), {**success("status"), "service": {}},
    {**success("status"), "costs": []}, {**success("status"), "providers": None},
])
@respx.mock
async def test_status_validation_is_distinct_from_search(client, payload):
    route = respx.get(f"{BASE_URL}/v1/status").respond(200, json=payload)
    with pytest.raises(SerpFallbackError, match="invalid_response"):
        await client.status()
    assert route.call_count == 1


@respx.mock
async def test_status_service_error_is_parsed_without_retry(client):
    route = respx.get(f"{BASE_URL}/v1/status").respond(
        503, json=error_payload("busy", 0),
    )
    with pytest.raises(SerpFallbackError) as caught:
        await client.status()
    assert caught.value.code == "busy"
    assert caught.value.request_id == SERVICE_ID
    assert caught.value.cost_usd == 0.0
    assert route.call_count == 1


@respx.mock
async def test_status_hard_timeout_includes_body(client, monkeypatch):
    monkeypatch.setattr(client, "STATUS_TIMEOUT_SECONDS", 0.01)
    stream = SlowStream(delay=10)
    route = respx.get(f"{BASE_URL}/v1/status").mock(
        return_value=httpx.Response(200, stream=stream),
    )
    with pytest.raises(SerpFallbackError, match="timeout"):
        await asyncio.wait_for(client.status(), 1)
    assert stream.closed
    assert route.call_count == 1


@pytest.mark.parametrize("endpoint", ["extract", "crawl", "map", "../status", "", "https://secret.invalid/"])
@respx.mock
async def test_unsupported_endpoint_never_calls_http(client, endpoint):
    with pytest.raises(ValueError, match="Unsupported SERP fallback endpoint"):
        await client.request(endpoint, {}, REQUEST_ID)
    assert not respx.calls


@pytest.mark.parametrize("request_id", [None, "", "x\r\nAuthorization: secret", "x" * 129, "é"])
@respx.mock
async def test_invalid_sent_request_ids_rejected_before_http(client, request_id):
    with pytest.raises(ValueError, match="Invalid SERP fallback request ID"):
        await client.request("search", {}, request_id)
    assert not respx.calls


@pytest.mark.parametrize("base_url", [
    "", "ftp://example.com", "https://user:secret@example.com",
    "https://example.com/?token=secret", "https://example.com/#secret",
    "https://example.com/private", "://invalid",
])
def test_invalid_base_url_raises_without_reflecting_secrets(base_url):
    with pytest.raises(ValueError, match="^Invalid SERP fallback service base URL$"):
        SerpFallbackClient(base_url)


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan"), True, "200"])
def test_timeout_must_be_positive_and_finite(timeout):
    with pytest.raises(ValueError, match="timeout must be finite and positive"):
        SerpFallbackClient(BASE_URL, timeout_seconds=timeout)


async def test_client_has_bounded_shared_pool_ignores_proxies_and_closes(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://secret.invalid/")
    monkeypatch.setenv("HTTPS_PROXY", "http://secret.invalid/")
    instance = SerpFallbackClient(BASE_URL + "/")
    assert not instance.is_closed
    assert not instance._http.follow_redirects
    assert not instance._http.trust_env
    assert instance._http._transport._pool._max_connections == 16
    assert instance._http._transport._pool._max_keepalive_connections == 8
    assert not instance._http._mounts
    await instance.close()
    assert instance.is_closed
    await instance.close()
    with pytest.raises(AttributeError):
        instance.is_closed = False


def test_direct_error_code_is_safe_and_unknown_cost_not_zero():
    error = SerpFallbackError("https://secret.invalid/?token=private", REQUEST_ID)
    assert error.code == "service_error"
    assert error.audit_code == "serp_fallback_service_error"
    assert error.cost_usd is None
    assert "secret" not in str(error)
