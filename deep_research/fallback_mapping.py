"""Pure adapters for the implemented serp-tavily-fallback v1 contracts.

Only transport-compatible options are forwarded. Search snippets are never
presented as extracted page content, and missing relevance scores stay missing.
"""

# This adapter's public contract deliberately normalizes all validation failures
# to sanitized ValueError messages, including invalid types.
# ruff: noqa: TRY004

from __future__ import annotations

import ipaddress
import math
import re
import unicodedata
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

SERVICE = "serp-tavily-fallback"
_INVALID_REQUEST = "Invalid fallback request"
_INVALID_RESPONSE = "Invalid fallback response"
_SEARCH_FIELDS = (
    "query", "max_results", "include_domains", "exclude_domains",
    "start_date", "end_date", "time_range",
)
_FETCH_FIELDS = ("urls", "format", "query", "include_images")
_SEARCH_UNSUPPORTED = (
    "search_depth", "include_images", "include_image_descriptions",
    "include_favicon", "include_answer", "auto_parameters", "chunks_per_source",
)
_FETCH_UNSUPPORTED = ("extract_depth", "include_favicon")
_META_FIELDS = (
    "duration_ms", "cost_estimate_usd", "pages", "depth", "keyword",
    "operator_multiplier", "location_name", "country", "language_code",
    "date_filter", "attempts", "retries", "provider_status_code", "items",
    "redirects", "cost_breakdown", "urls_requested", "urls_succeeded",
    "urls_failed", "chars_returned", "max_chars_per_url", "max_total_chars",
    "query_used", "defaults", "service_defaults", "budgets", "extract_budgets",
    "max_images_per_url", "resolve_wait_seconds",
)
_PAGE_FIELDS = (
    "title", "format", "chars", "original_chars", "truncated", "selection",
    "chunks_total", "chunks_returned", "images_truncated", "provider_cached",
    "duration_ms", "resolved_from_redirect",
)


def _number(value: Any) -> float | None:
    """Do not coerce booleans, strings, NaN, infinity or negative charges."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) and value >= 0 else None
    except (OverflowError, ValueError):
        return None


def _has_value(value: Any) -> bool:
    return value is not None and value is not False and value != "" and value != []


def _text(value: Any) -> bool:
    return isinstance(value, str) and not any(unicodedata.category(c) == "Cc" for c in value)


def _calendar_date(value: Any) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return False
    try:
        return date.fromisoformat(value).year >= 1900
    except ValueError:
        return False


def _search_options(
    params: dict, *, today: date | None = None,
) -> tuple[dict, list[str], dict[str, str]]:
    if not isinstance(params, dict):
        raise ValueError(_INVALID_REQUEST)
    request = {
        key: deepcopy(params[key])
        for key in _SEARCH_FIELDS if params.get(key) is not None
    }
    topic = params.get("topic", "general")
    ignored = [
        key for key in _SEARCH_UNSUPPORTED
        if _has_value(params.get(key))
        and not (key == "search_depth" and params[key] == "basic")
    ]
    approximated: dict[str, str] = {}
    if topic != "general":
        approximated["topic"] = "General Google organic search, not a specialized topic index."
    if params.get("country") is not None:
        if topic == "general":
            request["country"] = deepcopy(params["country"])
        else:
            ignored.append("country")
    if topic == "news" and not any(
        params.get(key) for key in ("start_date", "time_range")
    ):
        days = params.get("days", 3)
        if isinstance(days, bool) or not isinstance(days, int) or days < 1:
            raise ValueError(_INVALID_REQUEST)
        if today is None:
            today = datetime.now(UTC).date()
        if not isinstance(today, date) or isinstance(today, datetime):
            raise ValueError(_INVALID_REQUEST)
        try:
            request["start_date"] = (today - timedelta(days=min(days, 365))).isoformat()
        except OverflowError:
            raise ValueError(_INVALID_REQUEST) from None
        end_date = request.get("end_date")
        if end_date is not None and (
            not _calendar_date(end_date) or request["start_date"] > end_date
        ):
            raise ValueError(_INVALID_REQUEST)
        if days > 365:
            approximated["days"] = "Requested news window capped to 365 days."
    elif _has_value(params.get("days")) and not (
        topic == "general" and params["days"] == 3
    ):
        ignored.append("days")
    return request, ignored, approximated


def build_search_request(params: dict, *, today: date | None = None) -> dict:
    """Build an allowlisted v1 search request, without auth or local defaults."""
    request, _, _ = _search_options(params, today=today)
    query = request.get("query")
    if not _text(query) or not 1 <= len(query.strip()) <= 500:
        raise ValueError(_INVALID_REQUEST)
    request["query"] = query.strip()
    count = request.get("max_results", 5)
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 20:
        raise ValueError(_INVALID_REQUEST)
    for key in ("include_domains", "exclude_domains"):
        values = request.get(key, [])
        if not isinstance(values, list) or len(values) > 10 or any(
            not _text(value) or not value.strip() for value in values
        ):
            raise ValueError(_INVALID_REQUEST)
    for key in ("start_date", "end_date"):
        if key in request and not _calendar_date(request[key]):
            raise ValueError(_INVALID_REQUEST)
    if (
        request.get("start_date") and request.get("end_date")
        and request["start_date"] > request["end_date"]
    ):
        raise ValueError(_INVALID_REQUEST)
    if "time_range" in request and request["time_range"] not in ("day", "week", "month", "year"):
        raise ValueError(_INVALID_REQUEST)
    if "country" in request and not _text(request["country"]):
        raise ValueError(_INVALID_REQUEST)
    return request


def build_fetch_request(params: dict) -> dict:
    """Forward only fetch options supported by the Tavily-facing API.

    Service-wide character/image/wait budgets deliberately remain service
    defaults. Invalid or blocked target URLs are classified by that service.
    """
    if not isinstance(params, dict):
        raise ValueError(_INVALID_REQUEST)
    request = {
        key: deepcopy(params[key])
        for key in _FETCH_FIELDS if params.get(key) is not None
    }
    urls = request.get("urls")
    if not isinstance(urls, list) or not 1 <= len(urls) <= 20 or any(
        not isinstance(url, str) or len(url) > 4096 for url in urls
    ):
        raise ValueError(_INVALID_REQUEST)
    if request.get("format", "markdown") not in ("markdown", "text"):
        raise ValueError(_INVALID_REQUEST)
    if "query" in request and (
        not isinstance(request["query"], str) or len(request["query"]) > 500
    ):
        raise ValueError(_INVALID_REQUEST)
    if "include_images" in request and not isinstance(request["include_images"], bool):
        raise ValueError(_INVALID_REQUEST)
    return request


def _usable_url(value: Any, *, allow_redirect: bool = False) -> bool:
    """Check output syntax without DNS, resolution or destination guessing."""
    if not _text(value) or len(value) > 4096 or any(c.isspace() for c in value) or "\\" in value:
        return False
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme not in ("http", "https") or not host:
            return False
        if parsed.username is not None or parsed.password is not None or parsed.port not in (None, 80, 443):
            return False
        redirect_path = any(
            parsed.path == path or parsed.path.startswith(path + "/")
            for path in ("/goto", "/url")
        )
        if not allow_redirect and redirect_path and re.fullmatch(r"(?:[a-z0-9-]+\.)*google\.[a-z.]+", host):
            return False
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            labels = host.encode("idna").decode("ascii").split(".")
            if len(host) > 253 or len(labels) < 2 or labels[-1].isdigit() or labels[-1].startswith("0x"):
                return False
            if any(not re.fullmatch(r"(?!-)[a-z0-9-]{1,63}(?<!-)", label) for label in labels):
                return False
            if any(host == suffix or host.endswith("." + suffix) for suffix in (
                "localhost", "local", "internal", "intranet", "lan", "home", "corp", "arpa", "ts.net",
            )):
                return False
        else:
            if not address.is_global:
                return False
    except (ValueError, UnicodeError):
        return False
    return True


def _envelope(payload: Any, *, extract: bool) -> tuple[list[dict], dict, str | None]:
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise ValueError(_INVALID_RESPONSE)
    results = payload["results"]
    meta = payload.get("meta")
    if not isinstance(meta, dict) or any(not isinstance(item, dict) for item in results):
        raise ValueError(_INVALID_RESPONSE)
    if extract and (
        not isinstance(payload.get("failed"), list)
        or any(not isinstance(item, dict) for item in payload["failed"])
    ):
        raise ValueError(_INVALID_RESPONSE)
    request_id = payload.get("request_id")
    if request_id is not None and not isinstance(request_id, str):
        raise ValueError(_INVALID_RESPONSE)
    return results, meta, request_id


def _metadata(
    meta: dict, request_id: str | None, *, reason: str, reason_detail: str,
    tavily_status: int | None, ignored: list[str], approximated: dict[str, str],
) -> dict:
    warnings = meta.get("warnings", [])
    if not isinstance(warnings, list) or any(not isinstance(item, str) for item in warnings):
        raise ValueError(_INVALID_RESPONSE)
    result = {
        "activated": True,
        "service": SERVICE,
        "provider": meta.get("provider") if isinstance(meta.get("provider"), str) else None,
        "reason": reason,
        "reason_detail": reason_detail,
        "request_id": request_id,
        "cost_usd": _number(meta.get("cost_usd")),
        "paid_usage_warning": "Paid fallback usage may be incurred; this is not Tavily credit usage.",
        "ignored_params": ignored,
        "approximated_params": approximated,
        "service_warnings": list(warnings),
        "warnings": list(warnings),
    }
    if tavily_status is not None:
        result["tavily_status"] = tavily_status
    result.update({key: deepcopy(meta[key]) for key in _META_FIELDS if key in meta})
    if "redirects" in meta:
        result["google_redirects"] = deepcopy(meta["redirects"])
    result["warnings"].extend(f"unsupported_param:{key}" for key in ignored)
    result["warnings"].extend(f"approximated_param:{key}" for key in approximated)
    return result


def _notice(metadata: dict, *, extract: bool) -> str:
    kind = "Page extraction" if extract else "Google organic snippets, NOT full page text"
    provider = metadata["provider"] or "unknown provider"
    notice = (
        f"FALLBACK USED: {metadata['service']} ({provider}), NOT Tavily. "
        f"Reason: {metadata['reason']}: {metadata['reason_detail']}. "
        f"{kind}. {metadata['paid_usage_warning']}"
    )
    if metadata["warnings"]:
        notice += " Warnings: " + "; ".join(metadata["warnings"]) + "."
    return notice


def map_search_response(
    payload: dict, params: dict, *, reason: str, reason_detail: str,
    tavily_status: int | None = None, response_time: float = 0,
) -> dict:
    """Map direct/resolved SERP results into a visibly non-Tavily response."""
    rows, meta, request_id = _envelope(payload, extract=False)
    _, ignored, approximated = _search_options(params)
    metadata = _metadata(
        meta, request_id, reason=reason, reason_detail=reason_detail,
        tavily_status=tavily_status, ignored=ignored, approximated=approximated,
    )
    metadata["content_type"] = "snippets"
    metadata["raw_content_requested"] = bool(params.get("include_raw_content"))
    if metadata["raw_content_requested"]:
        metadata["raw_content_enrichment"] = "pending"
    results = []
    for row in rows:
        if row.get("url_status") not in ("direct", "resolved") or not _usable_url(row.get("url")):
            continue
        result = {
            "title": row.get("title") if isinstance(row.get("title"), str) else "",
            "url": row["url"],
            "content": row.get("snippet") if isinstance(row.get("snippet"), str) else "",
        }
        if metadata["raw_content_requested"]:
            result["raw_content"] = None
        score = _number(row.get("score"))
        if score is not None and score <= 1:
            result["score"] = score
        if isinstance(row.get("published_at"), str):
            result["published_date"] = row["published_at"]
        results.append(result)
    metadata["sources_returned"] = len(results)
    if len(results) != len(rows):
        metadata["mapping_dropped_results"] = len(rows) - len(results)
        metadata["warnings"].append("unusable_search_urls_dropped")
    return {
        "_fallback_notice": _notice(metadata, extract=False),
        "request_id": request_id,
        "query": payload.get("query") if isinstance(payload.get("query"), str) else params.get("query", ""),
        "follow_up_questions": None,
        "answer": None,
        "images": [],
        "results": results,
        "response_time": _number(response_time) or 0,
        "_fallback": metadata,
    }


def map_extract_response(
    payload: dict, params: dict, *, reason: str, reason_detail: str,
    tavily_status: int | None = None, response_time: float = 0,
) -> dict:
    """Map bounded fetch content and per-URL failures, preserving truncation."""
    rows, meta, request_id = _envelope(payload, extract=True)
    if not isinstance(params, dict):
        raise ValueError(_INVALID_REQUEST)
    ignored = [
        key for key in _FETCH_UNSUPPORTED
        if _has_value(params.get(key))
        and not (key == "extract_depth" and params[key] == "basic")
    ]
    metadata = _metadata(
        meta, request_id, reason=reason, reason_detail=reason_detail,
        tavily_status=tavily_status, ignored=ignored, approximated={},
    )
    results = []
    failed = []
    for row in payload["failed"]:
        failure = {
            "url": row.get("url") if isinstance(row.get("url"), str) else "",
            "error": row.get("message") if isinstance(row.get("message"), str) else "Fallback extraction failed",
        }
        for key in ("code", "reason", "retryable"):
            if key in row:
                failure[key] = deepcopy(row[key])
        if _usable_url(row.get("final_url")):
            failure["resolved_url"] = row["final_url"]
        failed.append(failure)
    for row in rows:
        original, final = row.get("url"), row.get("final_url")
        if not _usable_url(original, allow_redirect=True) or not _usable_url(final):
            failed.append({
                "url": original if isinstance(original, str) else "",
                "error": "Fallback extraction returned an unusable destination URL",
            })
            continue
        if not isinstance(row.get("content"), str):
            raise ValueError(_INVALID_RESPONSE)
        result = {
            "url": original,
            "raw_content": row["content"],
            "images": [url for url in row.get("images", []) if _usable_url(url)]
            if params.get("include_images") and isinstance(row.get("images"), list) else [],
        }
        if final != original or row.get("resolved_from_redirect"):
            result["resolved_url"] = final
        result.update({key: deepcopy(row[key]) for key in _PAGE_FIELDS if key in row})
        results.append(result)
    if len(results) != len(rows):
        metadata["mapping_dropped_results"] = len(rows) - len(results)
        metadata["warnings"].append("unusable_extract_urls_dropped")
    metadata["urls_returned"] = len(results)
    metadata["failed_results_count"] = len(failed)
    if any(row.get("truncated") for row in results):
        metadata["warnings"].append("content_truncated")
    if any(row.get("images_truncated") for row in results):
        metadata["warnings"].append("images_truncated")
    return {
        "_fallback_notice": _notice(metadata, extract=True),
        "request_id": request_id,
        "results": results,
        "failed_results": failed,
        "response_time": _number(response_time) or 0,
        "_fallback": metadata,
    }
