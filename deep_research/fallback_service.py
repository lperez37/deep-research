"""External fallback orchestration, provenance, and optional page enrichment."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from uuid import uuid4

from fastmcp.exceptions import ToolError

from deep_research.fallback_mapping import (
    build_fetch_request,
    build_search_request,
    map_extract_response,
    map_search_response,
)
from deep_research.serp_fallback import SerpFallbackClient, SerpFallbackError

logger = logging.getLogger("deep-research")


class RoutedToolError(ToolError):
    """An explicit tool failure retaining a safe audit classification."""

    def __init__(self, message: str, audit_code: str):
        self.audit_code = audit_code
        super().__init__(message)


async def run_fallback(
    client: SerpFallbackClient | None, endpoint: str, params: dict,
    reason: str, detail: str, status_code: int | None, audit: dict,
) -> dict:
    """Call the external service once and visibly retain its provenance."""
    request_id = audit["request_id"]
    logger.warning("FALLBACK USED endpoint=%s reason=%s request_id=%s", endpoint, reason, request_id)
    if client is None:
        raise RoutedToolError(
            f"Tavily unavailable ({detail}); fallback service is not configured.",
            "serp_fallback_not_configured",
        )
    try:
        body = build_search_request(params) if endpoint == "search" else build_fetch_request(params)
    except ValueError as exc:
        raise RoutedToolError(
            f"Tavily unavailable ({detail}); fallback request is invalid or exceeds service limits "
            f"(query up to 500 characters, at most 20 URLs and 10 domains per filter; request_id {request_id}).",
            "serp_fallback_invalid_request",
        ) from exc
    started = time.monotonic()
    try:
        payload = await client.request("search" if endpoint == "search" else "fetch", body, request_id)
        audit["request_id"] = payload["request_id"]
        metadata = payload.get("meta", {})
        audit.update(provider=metadata.get("provider", "serp-tavily-fallback"), cost_usd=metadata.get("cost_usd"))
        mapper = map_search_response if endpoint == "search" else map_extract_response
        result = mapper(
            payload, params, reason=reason, reason_detail=detail,
            tavily_status=status_code, response_time=time.monotonic() - started,
        )
        if endpoint == "search" and params.get("include_raw_content"):
            audit["cost_usd"] = None
            await _enrich_raw_content(client, result, params)
            result["response_time"] = round(time.monotonic() - started, 3)
        logger.info("Fallback completed endpoint=%s request_id=%s", endpoint, audit["request_id"])
        return result
    except SerpFallbackError as exc:
        audit.update(exc.audit_fields())
        audit["request_id"] = exc.request_id
        logger.warning("Fallback failed endpoint=%s code=%s request_id=%s", endpoint, exc.code, exc.request_id)
        raise RoutedToolError(
            f"Tavily unavailable ({detail}); FALLBACK FAILED: {exc} "
            f"(fallback request_id {exc.request_id}).", exc.audit_code
        ) from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise RoutedToolError(
            f"Tavily unavailable ({detail}); FALLBACK FAILED: service returned an invalid response "
            f"(request_id {audit['request_id']}).", "serp_fallback_bad_response"
        ) from exc


def audit_metadata(endpoint: str, result: dict) -> dict:
    """Extract bounded outcome fields, preserving unknown cost as NULL."""
    metadata = result.get("_fallback") or {}
    redirects = metadata.get("google_redirects") or {}
    failed = (
        redirects.get("dropped_pending", 0) + redirects.get("dropped_failed", 0)
        if endpoint == "search" else len(result.get("failed_results", []))
    )
    return {
        "provider": metadata.get("provider", "serp-tavily-fallback"),
        "request_id": metadata.get("request_id"),
        "cost_usd": metadata.get("cost_usd"),
        "items_returned": len(result.get("results", [])),
        "items_failed": failed,
    }


async def _enrich_raw_content(client: SerpFallbackClient, result: dict, params: dict) -> None:
    """Best-effort bounded fetch; enrichment must never turn search into failure."""
    urls = [item["url"] for item in result.get("results", [])[:3]]
    metadata = result["_fallback"]
    info = {"requested": True, "fetched": 0, "failed": len(urls), "error": None}
    metadata["raw_content"] = info
    metadata["raw_content_enrichment"] = "completed"
    if not urls:
        return
    try:
        async with asyncio.timeout(35):
            payload = await client.request("fetch", {
                "urls": urls, "format": "markdown", "include_images": False,
                "query": params["query"], "max_total_chars": 30000,
                "resolve_wait_seconds": 0,
            }, str(uuid4()))
        # Run the normal mapper so enrichment cannot bypass output URL checks.
        mapped = map_extract_response(payload, {"urls": urls}, reason=metadata["reason"], reason_detail=metadata["reason_detail"])
        fetched = {item["url"]: item["raw_content"] for item in mapped["results"] if item["url"] in urls}
        for item in result["results"]:
            item["raw_content"] = fetched.get(item["url"])
        info.update(fetched=len(fetched), failed=len(urls) - len(fetched), request_id=payload["request_id"])
        info["provider"] = mapped["_fallback"].get("provider")
        result["_fallback_notice"] += (
            f" Raw page content was fetched through {metadata['service']} "
            f"({info['provider'] or 'unknown fetch provider'}), NOT Tavily."
        )
        info["warnings"] = mapped["_fallback"].get("warnings", [])
        if info["failed"] or info["warnings"]:
            result["_fallback_notice"] += " Raw page content is partial or shortened; inspect _fallback.raw_content."
        extra_cost = mapped["_fallback"].get("cost_usd")
        cost = metadata.get("cost_usd")
        metadata["cost_usd"] = (
            cost + extra_cost
            if all(type(value) in {int, float} and math.isfinite(value) and value >= 0 for value in (cost, extra_cost))
            else None
        )
    except (SerpFallbackError, TimeoutError, ValueError, KeyError, TypeError) as exc:
        info["error"] = getattr(exc, "code", "enrichment_timeout" if isinstance(exc, TimeoutError) else "bad_response")
        metadata["raw_content_enrichment"] = "failed"
        metadata["cost_usd"] = None
        result["_fallback_notice"] += " Raw-content enrichment failed; search snippets are still available."
        logger.warning("Fallback enrichment failed code=%s", info["error"])
