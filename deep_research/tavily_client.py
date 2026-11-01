"""Thin async HTTP wrapper around the Tavily REST API."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx


class TavilyAPIError(Exception):
    """Raised when the Tavily API returns a non-success status."""

    def __init__(
        self, status_code: int, detail: str, retry_after: int | None = None
    ) -> None:
        self.status_code = status_code
        self.detail = detail
        self.retry_after = retry_after
        super().__init__(f"Tavily API {status_code}: {detail}")


def _retry_after(value: str | None) -> int | None:
    """Parse Retry-After seconds or an HTTP date without trusting response text."""
    if value is None:
        return None
    value = value.strip()
    if value.isascii() and value.isdecimal():
        try:
            return int(value)
        except ValueError:
            return None
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return max(0, math.ceil((when - datetime.now(UTC)).total_seconds()))
    except (ValueError, TypeError, OverflowError):
        return None


class TavilyClient:
    """Async client for Tavily REST endpoints."""

    ENDPOINTS = frozenset({"search", "extract", "crawl", "map"})

    def __init__(self, base_url: str = "https://api.tavily.com") -> None:
        self._http = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(120.0, connect=10.0),
        )

    @property
    def is_closed(self) -> bool:
        """Whether the underlying HTTP client has been closed."""
        return self._http.is_closed

    async def request(
        self, endpoint: str, api_key: str, params: dict
    ) -> dict:
        """POST to ``/{endpoint}`` with bearer auth and return JSON."""
        if endpoint not in self.ENDPOINTS:
            raise ValueError(f"Unknown endpoint: {endpoint}")

        response = await self._http.post(
            f"/{endpoint}",
            json={**params, "include_usage": True},
            headers={"Authorization": f"Bearer {api_key}"},
        )

        if not response.is_success:
            # Never echo an upstream body, URL or header: these can contain keys,
            # caller queries or arbitrarily large/hostile provider error text.
            detail = {
                401: "Invalid API key",
                429: "Rate limit or credit quota exceeded",
                432: "API key credit quota exceeded",
                433: "API key unavailable due to quota restrictions",
                434: "API key temporarily unavailable",
            }.get(response.status_code, "Upstream request failed")
            retry_after = (
                _retry_after(response.headers.get("Retry-After"))
                if response.status_code in {429, 434}
                else None
            )
            raise TavilyAPIError(response.status_code, detail, retry_after)
        try:
            result = response.json()
        except ValueError:
            raise TavilyAPIError(502, "Invalid JSON response from upstream") from None
        if not isinstance(result, dict):
            raise TavilyAPIError(502, "Expected a JSON object from upstream")
        return result

    async def close(self) -> None:
        await self._http.aclose()
