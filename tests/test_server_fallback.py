"""Exercise exhaustion-only fallback through real MCP and mocked HTTP transports."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import httpx
import pytest
import respx
from fastmcp import Client

from deep_research.burst import SessionBurstLimiter
from deep_research.credits import CreditTracker
from deep_research.router import KeyRouter
from deep_research.serp_fallback import SerpFallbackClient
from deep_research.tavily_client import TavilyClient

# Import through the audit suite, which bootstraps the module with a memory DB.
from tests.test_server_audit import server

TAVILY_URL = "https://tavily.test"
SERP_URL = "http://serp.test"
KEYS = tuple(f"test-fallback-key-{index:08d}" for index in range(4))
LIMIT = 1000
QUERY = "public web research"
URLS = ["https://example.com/research", "https://example.org/reference"]
TOOL_CASES = [
    ("search", "search", {"query": QUERY}),
    ("extract", "fetch", {"urls": URLS}),
]


def _contract(name: str, *, default: dict | None = None) -> dict:
    """Prefer checked-in fixtures; allow the adjacent service checkout too."""
    root = Path(__file__).resolve().parents[1]
    for directory in (
        root / "tests" / "fixtures" / "serp",
        root.parent / "serp-tavily-fallback" / "contracts",
    ):
        path = directory / f"v1.{name}.json"
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    if default is not None:
        return deepcopy(default)
    pytest.fail(f"Missing SERP contract fixture v1.{name}.json")


def _service_error(code: str = "upstream_error") -> dict:
    return {
        "request_id": "77777777-7777-4777-8777-777777777777",
        "error": {
            "code": code,
            "message": "PRIVATE upstream credential must never be exposed",
            "retryable": True,
            "cost_usd": 0.002,
        },
    }


def _text(result) -> str:
    return "\n".join(
        block.text for block in result.content if getattr(block, "type", None) == "text"
    )


def _assert_visible_fallback(result, reason: str) -> dict:
    assert not result.is_error
    data = result.data
    assert result.structured_content == data
    assert data["_fallback"]["activated"] is True
    assert data["_fallback"]["reason"] == reason
    assert data["_fallback"]["service"] == "serp-tavily-fallback"
    for value in (data["_fallback_notice"], _text(result)):
        assert "FALLBACK USED" in value
        assert "NOT Tavily" in value
        assert "serp-tavily-fallback" in value
        assert reason in value
    assert "_credits_remaining" in data
    return data


@dataclass
class FallbackHarness:
    tracker: CreditTracker
    router: KeyRouter
    http: respx.MockRouter

    def exhaust(self) -> None:
        for key in KEYS:
            self.tracker.add_usage(key, LIMIT)

    def forbid_service(self) -> respx.Route:
        # A registered route makes an accidental paid call observable even if
        # the MCP server catches the resulting error.
        return self.http.route(host="serp.test").respond(502, json=_service_error())

    def latest(self) -> dict:
        rows = self.tracker.get_recent_requests()
        assert len(rows) == 1
        return rows[0]


@pytest.fixture
async def fallback(monkeypatch):
    tracker = CreditTracker(":memory:")
    router = KeyRouter(list(KEYS), LIMIT, tracker, cooldown_hours=24)
    tavily = TavilyClient(base_url=TAVILY_URL)
    serp = SerpFallbackClient(SERP_URL, 200)
    monkeypatch.setattr(server, "tracker", tracker)
    monkeypatch.setattr(server, "audit_tracker", tracker)
    monkeypatch.setattr(server, "router", router)
    monkeypatch.setattr(server, "client", tavily)
    monkeypatch.setattr(server, "serp_client", serp)
    monkeypatch.setattr(server, "burst_limiter", SessionBurstLimiter(100, 60))
    monkeypatch.setattr(server.settings, "fallback_enabled", True)
    monkeypatch.setattr(server.settings, "serp_fallback_url", SERP_URL)
    monkeypatch.setattr(server.settings, "serp_fallback_timeout_seconds", 200)
    monkeypatch.setattr(server.settings, "tavily_base_url", TAVILY_URL)
    monkeypatch.setattr(server.settings, "cooldown_hours", 24)
    monkeypatch.setattr(server.settings, "rate_limit_cooldown_seconds", 60)
    try:
        with respx.mock(assert_all_called=False) as http:
            yield FallbackHarness(tracker, router, http)
    finally:
        # MCP lifespan normally closes these. Also clean up if setup/assertions
        # failed before a session was entered; close() is idempotent.
        await tavily.close()
        await serp.close()
        tracker.close()


@pytest.mark.parametrize(("endpoint", "operation", "arguments"), TOOL_CASES)
async def test_zero_local_credits_uses_service_once_without_tavily_http(
    fallback, endpoint, operation, arguments
) -> None:
    fallback.exhaust()
    tavily = fallback.http.route(host="tavily.test").respond(500)
    payload = _contract(f"{operation}.response")
    service = fallback.http.post(f"{SERP_URL}/v1/{operation}").respond(
        200, json=payload
    )

    async with Client(server.mcp) as client:
        result = await client.call_tool(f"tavily-{endpoint}", arguments)

    data = _assert_visible_fallback(result, "credits_exhausted")
    assert tavily.call_count == 0
    assert service.call_count == 1
    request = service.calls[0].request
    UUID(request.headers["X-Request-Id"])
    sent = json.loads(request.content)
    if endpoint == "search":
        assert sent == {"query": QUERY, "max_results": 5}
        assert data["results"][0]["content"] == payload["results"][0]["snippet"]
        assert data["results"][0].get("raw_content") is None
    else:
        assert sent == {"urls": URLS, "format": "markdown", "include_images": False}
        assert data["results"][0]["raw_content"] == payload["results"][0]["content"]
        assert data["failed_results"]
    assert "api_key" not in sent
    assert "include_usage" not in sent
    assert "authorization" not in request.headers
    assert data["_fallback"]["request_id"] == payload["request_id"]
    row = fallback.latest()
    assert row["status"] == "succeeded"
    assert row["attempts"] == 0
    assert row["credits"] == 0
    assert row["fallback_used"] == 1
    assert row["fallback_reason"] == "credits_exhausted"
    assert row["fallback_request_id"] == payload["request_id"]
    assert row["fallback_provider"] == payload["meta"]["provider"]
    assert row["fallback_cost_microusd"] == round(payload["meta"]["cost_usd"] * 1e6)


@pytest.mark.parametrize("status", [432, 433, 429, 434])
@pytest.mark.parametrize(("endpoint", "operation", "arguments"), TOOL_CASES)
async def test_quota_and_capacity_errors_rotate_every_key_before_fallback(
    fallback, status, endpoint, operation, arguments
) -> None:
    tavily = fallback.http.post(f"{TAVILY_URL}/{endpoint}").respond(
        status, headers={"Retry-After": "17"}, json={"detail": "quota rejected"}
    )
    service = fallback.http.post(f"{SERP_URL}/v1/{operation}").respond(
        200, json=_contract(f"{operation}.response")
    )
    before = int(time.time())

    async with Client(server.mcp) as client:
        result = await client.call_tool(f"tavily-{endpoint}", arguments)

    reason = "tavily_quota_exceeded" if status in {432, 433} else "tavily_rate_limited"
    data = _assert_visible_fallback(result, reason)
    assert data["_fallback"]["tavily_status"] == status
    assert str(status) in data["_fallback_notice"]
    assert tavily.call_count == len(KEYS)  # More than the old three-attempt cap.
    assert service.call_count == 1
    assert [call.request.headers["Authorization"] for call in tavily.calls] == [
        f"Bearer {key}" for key in KEYS
    ]
    for key in KEYS:
        seconds = 86400 if status in {432, 433} else 17
        assert before + seconds <= fallback.tracker.get_cooldown(key) <= int(time.time()) + seconds
        assert fallback.tracker.get_cooldown_reason(key) == f"tavily_{status}"
        assert fallback.tracker.get_usage(key) == 0
    row = fallback.latest()
    assert row["attempts"] == len(KEYS)
    assert row["credits"] == 0
    assert row["fallback_reason"] == reason


@pytest.mark.parametrize("status", [432, 433, 429, 434])
async def test_next_tavily_key_success_does_not_activate_fallback(fallback, status) -> None:
    tavily = fallback.http.post(f"{TAVILY_URL}/search").mock(side_effect=[
        httpx.Response(status, headers={"Retry-After": "9"}),
        httpx.Response(200, json={"results": [], "usage": {"credits": 1}}),
    ])
    service = fallback.forbid_service()

    async with Client(server.mcp) as client:
        result = await client.call_tool("tavily-search", {"query": QUERY})

    assert not result.is_error
    assert "_fallback" not in result.data
    assert "FALLBACK USED" not in _text(result)
    assert tavily.call_count == 2
    assert service.call_count == 0
    assert fallback.tracker.get_usage(KEYS[0]) == 0
    assert fallback.tracker.get_usage(KEYS[1]) == 1
    assert fallback.tracker.get_cooldown_reason(KEYS[0]) == f"tavily_{status}"
    row = fallback.latest()
    assert row["attempts"] == 2
    assert row["credits"] == 1
    assert row["fallback_used"] == 0


@pytest.mark.parametrize(("endpoint", "operation", "arguments"), TOOL_CASES)
async def test_all_preexisting_cooldowns_have_distinct_fallback_reason(
    fallback, endpoint, operation, arguments
) -> None:
    for key in KEYS:
        fallback.tracker.set_cooldown(key, int(time.time()) + 600, "tavily_429")
    tavily = fallback.http.route(host="tavily.test").respond(500)
    service = fallback.http.post(f"{SERP_URL}/v1/{operation}").respond(
        200, json=_contract(f"{operation}.response")
    )

    async with Client(server.mcp) as client:
        result = await client.call_tool(f"tavily-{endpoint}", arguments)

    data = _assert_visible_fallback(result, "keys_in_cooldown")
    assert "tavily_status" not in data["_fallback"]
    assert tavily.call_count == 0
    assert service.call_count == 1
    assert fallback.latest()["fallback_reason"] == "keys_in_cooldown"
    assert all(fallback.tracker.get_usage(key) == 0 for key in KEYS)


@pytest.mark.parametrize("failure", ["service_error", "timeout", "invalid_response"])
@pytest.mark.parametrize("tavily_status", [None, 432, 429])
async def test_fallback_failure_keeps_primary_reason_visible_and_is_audited(
    fallback, failure, tavily_status
) -> None:
    if tavily_status is None:
        fallback.exhaust()
    else:
        fallback.http.post(f"{TAVILY_URL}/search").respond(tavily_status)
    service = fallback.http.post(f"{SERP_URL}/v1/search")
    if failure == "timeout":
        service.mock(side_effect=httpx.ReadTimeout("PRIVATE upstream credential"))
    elif failure == "invalid_response":
        service.respond(200, json={"unexpected": "PRIVATE upstream credential"})
    else:
        service.respond(502, json=_service_error())

    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "tavily-search", {"query": QUERY}, raise_on_error=False
        )

    assert result.is_error
    visible = _text(result)
    assert "Tavily" in visible
    assert "FALLBACK FAILED" in visible
    assert "PRIVATE" not in visible
    primary_detail = "exhausted" if tavily_status is None else str(tavily_status)
    assert primary_detail in visible
    assert service.call_count == 1  # No paid retry, even for retryable envelopes.
    row = fallback.latest()
    assert row["status"] == "failed"
    assert row["fallback_used"] == 1
    expected_reason = {
        None: "credits_exhausted", 432: "tavily_quota_exceeded", 429: "tavily_rate_limited"
    }[tavily_status]
    assert row["fallback_reason"] == expected_reason
    assert row["fallback_request_id"]
    assert row["error_code"].startswith("serp_fallback_")
    assert row["credits"] in (None, 0)
    if failure == "service_error":
        assert row["fallback_request_id"] == _service_error()["request_id"]
        assert row["fallback_request_id"] in visible
        assert row["fallback_cost_microusd"] == 2000
    else:
        assert row["fallback_cost_microusd"] is None
    if tavily_status is not None:
        assert all(fallback.tracker.get_usage(key) == 0 for key in KEYS)


@pytest.mark.parametrize("failure", [400, 401, 403, 422, 500, "timeout"])
@pytest.mark.parametrize(("endpoint", "operation", "arguments"), TOOL_CASES)
async def test_non_exhaustion_failures_never_use_fallback(
    fallback, failure, endpoint, operation, arguments
) -> None:
    tavily = fallback.http.post(f"{TAVILY_URL}/{endpoint}")
    if failure == "timeout":
        tavily.mock(side_effect=httpx.ReadTimeout("upstream stalled"))
    else:
        tavily.respond(failure, json={"detail": "not a quota signal"})
    service = fallback.forbid_service()

    async with Client(server.mcp) as client:
        result = await client.call_tool(
            f"tavily-{endpoint}", arguments, raise_on_error=False
        )

    assert result.is_error
    assert tavily.call_count == 1
    assert service.call_count == 0
    row = fallback.latest()
    assert row["status"] == "failed"
    assert row["attempts"] == 1
    assert row["fallback_used"] == 0
    assert row["credits"] in (None, 0)
    assert all(fallback.tracker.get_usage(key) == 0 for key in KEYS)
    assert all(fallback.tracker.get_cooldown(key) == 0 for key in KEYS)


async def test_burst_limit_cannot_be_bypassed_by_paid_fallback(fallback, monkeypatch) -> None:
    fallback.exhaust()
    monkeypatch.setattr(server, "burst_limiter", SessionBurstLimiter(1, 60))
    service = fallback.http.post(f"{SERP_URL}/v1/search").respond(
        200, json=_contract("search.response")
    )

    async with Client(server.mcp) as client:
        first = await client.call_tool("tavily-search", {"query": QUERY})
        blocked = await client.call_tool(
            "tavily-search", {"query": "blocked"}, raise_on_error=False
        )

    _assert_visible_fallback(first, "credits_exhausted")
    assert blocked.is_error
    assert "burst limit reached" in _text(blocked)
    assert service.call_count == 1
    row = fallback.tracker.get_recent_requests()[0]
    assert row["attempts"] == 0
    assert row["fallback_used"] == 0
    assert row["error_code"] == "BurstLimitExceeded"


@pytest.mark.parametrize("endpoint", ["crawl", "map"])
async def test_crawl_and_map_fail_explicitly_without_fallback(fallback, endpoint) -> None:
    fallback.exhaust()
    service = fallback.forbid_service()

    async with Client(server.mcp) as client:
        result = await client.call_tool(
            f"tavily-{endpoint}", {"url": URLS[0]}, raise_on_error=False
        )

    assert result.is_error
    assert f"tavily-{endpoint}" in _text(result)
    assert "no fallback" in _text(result).lower()
    assert "search" in _text(result).lower()
    assert service.call_count == 0
    assert fallback.latest()["fallback_used"] == 0


@pytest.mark.parametrize(("endpoint", "operation", "arguments"), TOOL_CASES)
async def test_disabled_fallback_does_not_contact_service(
    fallback, monkeypatch, endpoint, operation, arguments
) -> None:
    fallback.exhaust()
    monkeypatch.setattr(server.settings, "fallback_enabled", False)
    service = fallback.forbid_service()

    async with Client(server.mcp) as client:
        result = await client.call_tool(
            f"tavily-{endpoint}", arguments, raise_on_error=False
        )

    assert result.is_error
    assert service.call_count == 0
    assert fallback.latest()["fallback_used"] == 0


@pytest.mark.parametrize("endpoint", ["search", "extract", "crawl", "map"])
async def test_include_usage_is_internal_and_forwarded_to_every_tavily_endpoint(
    fallback, endpoint
) -> None:
    tavily = fallback.http.post(f"{TAVILY_URL}/{endpoint}").respond(
        200, json={"results": [], "usage": {"credits": 0}}
    )
    service = fallback.forbid_service()
    arguments = (
        {"query": QUERY} if endpoint == "search" else
        {"urls": URLS} if endpoint == "extract" else {"url": URLS[0]}
    )

    async with Client(server.mcp) as client:
        result = await client.call_tool(f"tavily-{endpoint}", arguments)

    assert not result.is_error
    assert tavily.call_count == 1
    sent = json.loads(tavily.calls[0].request.content)
    assert sent["include_usage"] is True
    assert "api_key" not in sent
    assert "ctx" not in sent
    assert service.call_count == 0
    assert fallback.latest()["credits"] == 0
    assert fallback.tracker.get_usage(KEYS[0]) == 0


async def test_fallback_preserves_complete_public_tool_schema_snapshot(fallback) -> None:
    async with Client(server.mcp) as client:
        tools = await client.list_tools()

    serialized = sorted(
        [tool.model_dump(mode="json", by_alias=True, exclude_none=False) for tool in tools],
        key=lambda item: item["name"],
    )
    payload = json.dumps(serialized, sort_keys=True, separators=(",", ":")).encode()
    assert hashlib.sha256(payload).hexdigest() == (
        "0b621f5e02900f29106e2a903504ddc5af1f1338a4d0a18643aa0b84bc278f69"
    )
    assert all("include_usage" not in tool["inputSchema"].get("properties", {}) for tool in serialized)


@pytest.mark.parametrize(
    "usage", [None, {}, {"credits": None}, {"credits": -1}, {"credits": True},
              {"credits": 1.5}, {"credits": "2"}]
)
@pytest.mark.parametrize("endpoint", ["search", "extract"])
async def test_invalid_usage_uses_estimate_not_untrusted_credit_values(
    fallback, usage, endpoint
) -> None:
    tavily = fallback.http.post(f"{TAVILY_URL}/{endpoint}").respond(
        200, json={"results": [], "usage": usage}
    )
    service = fallback.forbid_service()
    arguments = (
        {"query": QUERY, "search_depth": "advanced"} if endpoint == "search"
        else {"urls": URLS * 3, "extract_depth": "advanced"}
    )

    async with Client(server.mcp) as client:
        result = await client.call_tool(f"tavily-{endpoint}", arguments)

    assert not result.is_error
    assert tavily.call_count == 1
    assert service.call_count == 0
    expected = 2 if endpoint == "search" else 4
    assert fallback.tracker.get_usage(KEYS[0]) == expected
    assert fallback.latest()["credits"] == expected


@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize(("endpoint", "operation", "arguments"), TOOL_CASES)
async def test_partial_and_empty_service_results_are_not_retried(
    fallback, empty, endpoint, operation, arguments
) -> None:
    fallback.exhaust()
    payload = _contract(f"{operation}.response")
    if empty:
        if endpoint == "extract":
            payload = _contract("fetch.all_failed.response")
        else:
            payload["results"] = []
    service = fallback.http.post(f"{SERP_URL}/v1/{operation}").respond(200, json=payload)

    async with Client(server.mcp) as client:
        result = await client.call_tool(f"tavily-{endpoint}", arguments)

    data = _assert_visible_fallback(result, "credits_exhausted")
    assert len(data["results"]) == len(payload["results"])
    assert service.call_count == 1
    assert len(fallback.http.calls) == 1
    row = fallback.latest()
    assert row["fallback_items_returned"] == len(payload["results"])
    if endpoint == "search":
        redirects = payload["meta"]["redirects"]
        assert data["_fallback"]["redirects"] == redirects
        assert "partial_results" in _text(result)
        assert row["fallback_items_failed"] == redirects["dropped_pending"] + redirects["dropped_failed"]
    else:
        assert len(data["failed_results"]) == len(payload["failed"])
        assert row["fallback_items_failed"] == len(payload["failed"])
        if not empty:
            assert "content_truncated" in _text(result)


async def test_cancellation_during_fallback_persists_attempt_reason_and_request_id(fallback) -> None:
    fallback.exhaust()
    started = asyncio.Event()
    request_ids = []

    async def blocked_service(request):
        request_ids.append(request.headers["X-Request-Id"])
        started.set()
        await asyncio.Future()

    fallback.http.post(f"{SERP_URL}/v1/search").mock(side_effect=blocked_service)

    async with Client(server.mcp) as client:
        call = asyncio.create_task(client.call_tool("tavily-search", {"query": QUERY}))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
        finally:
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call

    async with asyncio.timeout(2):
        while fallback.latest()["status"] != "cancelled":
            await asyncio.sleep(0.01)
    row = fallback.latest()
    assert row["completed_at"] is not None
    assert row["error_code"] == "CancelledError"
    assert row["fallback_used"] == 1
    assert row["fallback_reason"] == "credits_exhausted"
    assert row["fallback_request_id"] == request_ids[0]
    UUID(row["fallback_request_id"])
    assert row["fallback_cost_microusd"] is None


@pytest.mark.parametrize("enrichment_failure", [None, "service_error", "timeout"])
async def test_raw_content_enrichment_is_bounded_and_failure_preserves_snippets(
    fallback, enrichment_failure
) -> None:
    fallback.exhaust()
    search_payload = _contract("search.response")
    search = fallback.http.post(f"{SERP_URL}/v1/search").respond(200, json=search_payload)
    fetch = fallback.http.post(f"{SERP_URL}/v1/fetch")
    fetch_payload = _contract("fetch.response")
    fetch_payload["failed"] = []
    fetch_payload["meta"]["cost_usd"] = 0.001
    for item, source in zip(fetch_payload["results"], search_payload["results"], strict=True):
        item["url"] = source["url"]
        item["final_url"] = source["url"]
    if enrichment_failure == "service_error":
        fetch.respond(502, json=_service_error())
    elif enrichment_failure == "timeout":
        fetch.mock(side_effect=httpx.ReadTimeout("PRIVATE secret"))
    else:
        fetch.respond(200, json=fetch_payload)

    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "tavily-search", {"query": QUERY, "include_raw_content": True}
        )

    data = _assert_visible_fallback(result, "credits_exhausted")
    assert search.call_count == fetch.call_count == 1
    sent = json.loads(fetch.calls[0].request.content)
    assert sent["urls"] == URLS
    assert len(sent["urls"]) <= 3
    assert sent["query"] == QUERY
    assert sent["max_total_chars"] <= 30000
    assert sent["resolve_wait_seconds"] == 0
    assert "PRIVATE" not in _text(result)
    assert [item["content"] for item in data["results"]] == [
        item["snippet"] for item in search_payload["results"]
    ]
    info = data["_fallback"]["raw_content"]
    assert info["requested"] is True
    row = fallback.latest()
    assert row["status"] == "succeeded"
    if enrichment_failure:
        assert all(item["raw_content"] is None for item in data["results"])
        assert info["error"]
        assert "enrichment failed" in _text(result).lower()
        assert data["_fallback"]["cost_usd"] is None
        assert row["fallback_cost_microusd"] is None
    else:
        assert [item["raw_content"] for item in data["results"]] == [
            item["content"] for item in fetch_payload["results"]
        ]
        assert info["fetched"] == len(URLS)
        assert info["failed"] == 0
        assert info["error"] is None
        assert info["provider"] == "jina"
        assert "jina" in data["_fallback_notice"]
        assert data["_fallback"]["cost_usd"] == pytest.approx(0.003)
        assert row["fallback_cost_microusd"] == 3000


async def test_raw_content_enrichment_fetches_at_most_three_result_urls(fallback) -> None:
    fallback.exhaust()
    payload = _contract("search.response")
    source = payload["results"][0]
    payload["results"] = [
        {**source, "url": f"https://example.com/research/{index}"}
        for index in range(5)
    ]
    fallback.http.post(f"{SERP_URL}/v1/search").respond(200, json=payload)
    fetch_payload = _contract("fetch.response")
    page = fetch_payload["results"][0]
    fetch_payload["results"] = [
        {**page, "url": item["url"], "final_url": item["url"]}
        for item in payload["results"][:3]
    ]
    fetch_payload["failed"] = []
    fetch = fallback.http.post(f"{SERP_URL}/v1/fetch").respond(200, json=fetch_payload)

    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "tavily-search", {"query": QUERY, "include_raw_content": True}
        )

    data = _assert_visible_fallback(result, "credits_exhausted")
    assert fetch.call_count == 1
    assert json.loads(fetch.calls[0].request.content)["urls"] == [
        item["url"] for item in payload["results"][:3]
    ]
    assert len(data["results"]) == 5
    assert all(item["raw_content"] for item in data["results"][:3])
    assert all(item["raw_content"] is None for item in data["results"][3:])


async def test_raw_content_enrichment_does_not_bypass_destination_safety(fallback) -> None:
    fallback.exhaust()
    search_payload = _contract("search.response")
    search_payload["results"] = search_payload["results"][:1]
    fallback.http.post(f"{SERP_URL}/v1/search").respond(200, json=search_payload)
    fetch_payload = _contract("fetch.response")
    fetch_payload["results"] = fetch_payload["results"][:1]
    fetch_payload["failed"] = []
    fetch_payload["results"][0].update(
        final_url="http://127.0.0.1/private",
        content="UNSAFE PRIVATE PAGE CONTENT",
    )
    fetch = fallback.http.post(f"{SERP_URL}/v1/fetch").respond(200, json=fetch_payload)

    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "tavily-search", {"query": QUERY, "include_raw_content": True}
        )

    data = _assert_visible_fallback(result, "credits_exhausted")
    assert data["results"][0]["content"] == search_payload["results"][0]["snippet"]
    assert data["results"][0]["raw_content"] is None
    assert "UNSAFE PRIVATE PAGE CONTENT" not in _text(result)
    assert data["_fallback"]["raw_content"]["fetched"] == 0
    assert data["_fallback"]["raw_content"]["failed"] == 1
    assert fetch.call_count == 1


async def test_credit_status_service_failure_still_returns_tavily_keys(fallback) -> None:
    status = fallback.http.get(f"{SERP_URL}/v1/status").mock(
        side_effect=httpx.ReadTimeout("PRIVATE secret")
    )

    async with Client(server.mcp) as client:
        result = await client.call_tool("credit-status", {})

    assert not result.is_error
    data = result.data
    assert len(data["keys"]) == len(KEYS)
    assert data["total_remaining"] == LIMIT * len(KEYS)
    assert data["usable_keys"] == len(KEYS)
    assert data["fallback_enabled"] is True
    assert data["fallback_service"]["reachable"] is False
    assert status.call_count == 1
    assert "PRIVATE" not in _text(result)


async def test_credit_status_separates_local_observations_from_shared_service_cost(fallback) -> None:
    fallback.exhaust()
    search_payload = _contract("search.response")
    fallback.http.post(f"{SERP_URL}/v1/search").respond(200, json=search_payload)
    # Keep this test portable if only the mapping fixtures were copied, rather
    # than requiring the sibling service checkout to exist in CI.
    status_payload = _contract("status.response", default={
        "request_id": "55555555-5555-4555-8555-555555555555",
        "meta": {"duration_ms": 4, "cost_usd": 0.0, "provider": None, "warnings": []},
        "service": {"name": "serp-tavily-fallback", "version": "0.1.0"},
        "time": {"accounting_day": "2026-11-01"},
        "providers": {},
        "costs": {
            "today": {"reported_usd": 0.12},
            "month_to_date": {"reported_usd": 0.12},
            "open_attempts": 2,
            "history": {"month_to_date_complete": False},
            "clients": [{"client": "private-other-caller"}],
        },
    })
    status = fallback.http.get(f"{SERP_URL}/v1/status").respond(200, json=status_payload)

    async with Client(server.mcp) as client:
        await client.call_tool("tavily-search", {"query": QUERY})
        result = await client.call_tool("credit-status", {})

    assert not result.is_error
    data = result.data
    assert len(data["keys"]) == len(KEYS)
    assert data["total_remaining"] == 0
    assert data["fallback_supported_tools"] == ["tavily-search", "tavily-extract"]
    assert data["fallback_monetary_caps"] is False
    local = data["fallback_requests"]["today"]
    assert local["completed"] == 1
    assert local["observed_cost_usd"] == search_payload["meta"]["cost_usd"]
    assert "instance" in data["fallback_cost_scope"].lower()
    shared = data["fallback_service"]
    assert shared["reachable"] is True
    assert "shared" in shared["cost_scope"].lower()
    assert "all callers" in shared["cost_scope"].lower()
    assert shared["costs"]["today"] == status_payload["costs"]["today"]
    assert shared["costs"]["history"] == status_payload["costs"]["history"]
    assert "clients" not in shared["costs"]
    assert shared["costs"]["today"]["reported_usd"] != local["observed_cost_usd"]
    assert status.call_count == 1
