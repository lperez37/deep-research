"""Bounded, non-retrying client for the external SERP fallback service."""

from __future__ import annotations

import asyncio
import json
import math
import re
from uuid import UUID, uuid4

import httpx
from fastmcp.exceptions import ToolError

# Never surface upstream message text: even an otherwise valid error envelope
# might contain credentials, request URLs or a provider response body.
_ERROR_MESSAGES = {
    "invalid_request": "rejected the request",
    "unauthorized": "denied access",
    "not_found": "does not expose the requested operation",
    "method_not_allowed": "rejected the request method",
    "busy": "is busy",
    "internal_error": "encountered an internal error",
    "upstream_error": "reported a provider error",
    "upstream_unreachable": "could not reach its provider",
    "upstream_auth_failed": "requires provider credential attention",
    "upstream_rate_limited": "reported a provider rate limit",
    "upstream_funds_exhausted": "requires provider account attention",
    "upstream_timeout": "reported a provider timeout",
    "timeout": "exceeded the client deadline; cost is unknown",
    "unreachable": "could not be reached; cost is unknown",
    "http_error": "returned an HTTP error",
    "invalid_response": "returned an invalid response",
    "response_too_large": "returned a response exceeding the client size limit",
    "service_error": "reported an error",
}
_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")


def _cost(value: object) -> float | None:
    """Missing, invalid and unknown costs must never become a known zero."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        result = float(value)
    except OverflowError:
        return None
    return result if math.isfinite(result) and result >= 0 else None


def _service_request_id(value: object) -> str | None:
    """The service emits UUIDs, not arbitrary response-controlled strings."""
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        return str(UUID(value))
    except ValueError:
        return None


class SerpFallbackError(ToolError):
    """Safe tool failure carrying service correlation and known cost only."""

    def __init__(
        self,
        code: str,
        request_id: str,
        cost_usd: float | None = None,
    ) -> None:
        self.code = code if code in _ERROR_MESSAGES else "service_error"
        self.request_id = request_id
        self.cost_usd = _cost(cost_usd)
        super().__init__(
            f"SERP fallback service {_ERROR_MESSAGES[self.code]} ({self.code})."
        )

    @property
    def audit_code(self) -> str:
        return f"serp_fallback_{self.code}"

    def audit_fields(self) -> dict:
        """Fields compatible with the request audit's fallback mapping."""
        return {
            "provider": "serp-tavily-fallback",
            "request_id": self.request_id,
            "cost_usd": self.cost_usd,
        }


class SerpFallbackClient:
    """Share one connection pool; never repeat potentially billable work."""

    ENDPOINTS = frozenset({"search", "fetch"})
    STATUS_TIMEOUT_SECONDS = 3.0
    MAX_RESPONSE_BYTES = 8 * 1024 * 1024
    MAX_STATUS_BYTES = 1024 * 1024

    def __init__(self, base_url: str, timeout_seconds: float = 200) -> None:
        try:
            url = httpx.URL(base_url)
        except (httpx.InvalidURL, TypeError):
            raise ValueError("Invalid SERP fallback service base URL") from None
        if (
            url.scheme not in {"http", "https"}
            or not url.host
            or url.userinfo
            or url.query
            or url.fragment
            or url.path not in {"", "/"}
        ):
            raise ValueError("Invalid SERP fallback service base URL")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("SERP fallback timeout must be finite and positive")
        self._timeout_seconds = float(timeout_seconds)
        self._http = httpx.AsyncClient(
            base_url=str(url).rstrip("/"),
            timeout=httpx.Timeout(
                self._timeout_seconds,
                connect=min(10.0, self._timeout_seconds),
                pool=min(5.0, self._timeout_seconds),
            ),
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
            follow_redirects=False,
            trust_env=False,
            headers={
                "User-Agent": "deep-research/serp-fallback",
                "Accept": "application/json",
                "Accept-Encoding": "identity",
            },
        )

    async def request(self, endpoint: str, params: dict, request_id: str) -> dict:
        """POST one search/fetch operation, with no retry under any outcome."""
        if endpoint not in self.ENDPOINTS:
            raise ValueError("Unsupported SERP fallback endpoint")
        if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
            raise ValueError("Invalid SERP fallback request ID")
        return await self._request(
            "POST", endpoint, request_id, self._timeout_seconds,
            self.MAX_RESPONSE_BYTES, params,
        )

    async def status(self) -> dict:
        """Read passive status only, under a separate three-second deadline."""
        return await self._request(
            "GET", "status", str(uuid4()), self.STATUS_TIMEOUT_SECONDS,
            self.MAX_STATUS_BYTES,
        )

    async def _request(
        self,
        method: str,
        endpoint: str,
        request_id: str,
        deadline: float,
        max_bytes: int,
        params: dict | None = None,
    ) -> dict:
        echoed_id = request_id
        try:
            # httpx's per-I/O timeout alone does not bound a slow streamed body.
            async with asyncio.timeout(deadline):
                async with self._http.stream(
                    method,
                    f"/v1/{endpoint}",
                    json=params,
                    headers={"X-Request-Id": request_id},
                    timeout=httpx.Timeout(deadline, connect=min(10.0, deadline)),
                ) as response:
                    echoed_id = (
                        _service_request_id(response.headers.get("X-Request-Id"))
                        or request_id
                    )
                    # Identity encoding also avoids decompression bombs before
                    # the decoded size check can run.
                    if response.headers.get("content-encoding", "identity") != "identity":
                        raise SerpFallbackError("invalid_response", echoed_id)
                    length = response.headers.get("content-length", "")
                    if length and not re.fullmatch(r"[0-9]{1,20}", length):
                        raise SerpFallbackError("invalid_response", echoed_id)
                    if length and int(length) > max_bytes:
                        raise SerpFallbackError("response_too_large", echoed_id)
                    body = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                        if len(body) + len(chunk) > max_bytes:
                            raise SerpFallbackError("response_too_large", echoed_id)
                        body.extend(chunk)
                    try:
                        payload = json.loads(body)
                    except (ValueError, UnicodeError, RecursionError):
                        code = "invalid_response" if response.is_success else "http_error"
                        raise SerpFallbackError(code, echoed_id) from None
                    if isinstance(payload, dict):
                        echoed_id = _service_request_id(payload.get("request_id")) or echoed_id
                    if not response.is_success or (
                        isinstance(payload, dict) and "error" in payload
                    ):
                        raise self._service_error(payload, echoed_id, response.is_success)
                    if not self._valid_success(endpoint, payload):
                        raise SerpFallbackError("invalid_response", echoed_id)
                    return payload
        except (TimeoutError, httpx.TimeoutException):
            raise SerpFallbackError("timeout", echoed_id) from None
        except httpx.HTTPError:
            raise SerpFallbackError("unreachable", echoed_id) from None

    @staticmethod
    def _service_error(payload: object, request_id: str, successful_http: bool) -> SerpFallbackError:
        fallback_code = "invalid_response" if successful_http else "http_error"
        if not isinstance(payload, dict) or not isinstance(payload.get("error"), dict):
            return SerpFallbackError(fallback_code, request_id)
        error = payload["error"]
        if (
            not isinstance(error.get("code"), str)
            or not isinstance(error.get("message"), str)
            or not isinstance(error.get("retryable"), bool)
        ):
            return SerpFallbackError(fallback_code, request_id)
        return SerpFallbackError(error["code"], request_id, _cost(error.get("cost_usd")))

    @staticmethod
    def _valid_success(endpoint: str, payload: object) -> bool:
        if not isinstance(payload, dict) or not _service_request_id(payload.get("request_id")):
            return False
        meta = payload.get("meta")
        if not isinstance(meta, dict) or (
            _cost(meta.get("cost_usd")) is None
            or type(meta.get("duration_ms")) is not int
            or meta["duration_ms"] < 0
            or not isinstance(meta.get("warnings"), list)
            or not all(isinstance(warning, str) for warning in meta["warnings"])
            or not isinstance(meta.get("provider"), (str, type(None)))
            or "provider" not in meta
        ):
            return False
        if endpoint == "status":
            return all(
                isinstance(payload.get(field), dict)
                for field in ("service", "time", "costs", "providers")
            ) and payload["service"].get("name") == "serp-tavily-fallback"
        results = payload.get("results")
        if not isinstance(results, list) or not all(isinstance(item, dict) for item in results):
            return False
        if endpoint == "search":
            return isinstance(payload.get("query"), str) and all(
                isinstance(item.get("url"), str)
                and bool(item["url"])
                and isinstance(item.get("title"), str)
                and isinstance(item.get("snippet"), str)
                for item in results
            )
        failed = payload.get("failed")
        return (
            isinstance(failed, list)
            and all(
                isinstance(item, dict)
                and isinstance(item.get("url"), str)
                and isinstance(item.get("code"), str)
                and isinstance(item.get("message"), str)
                and isinstance(item.get("retryable"), bool)
                for item in failed
            )
            and all(
                isinstance(item.get("url"), str)
                and isinstance(item.get("content"), str)
                and item.get("format") in ("text", "markdown")
                for item in results
            )
        )

    @property
    def is_closed(self) -> bool:
        """Whether the shared pool has been closed by the server lifespan."""
        return self._http.is_closed

    async def close(self) -> None:
        """Close the shared connection pool; safe to call more than once."""
        await self._http.aclose()
