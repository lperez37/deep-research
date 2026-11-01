---
name: tavily-router
description: |
  Search the web, extract page content, crawl sites, and map URLs via the
  Tavily MCP gateway (deep-research). Routes requests across multiple API keys
  with credit-aware load balancing. Use when the user needs web search, content
  extraction, site crawling, URL discovery, or says "search for", "look up",
  "find", "extract from", "crawl", "map site", or "check credits".
allowed-tools: mcp__tavily__*(*)
---

# Tavily Router

**Last updated:** 2026-11-01

Multi-key Tavily MCP gateway running at `http://vps:8087/mcp`. Successful
search/extract/crawl/map responses include `_credits_remaining` showing the
current Tavily budget. Optional paid service fallback is **not Tavily**.

## Tools

### tavily-search

Search the web. Returns snippets and source URLs. **Cost: 1 credit (basic) / 2 (advanced).**

Key parameters:
- `query` (required) — search query
- `search_depth` — `basic` | `advanced` | `fast` | `ultra-fast` (default: `basic`)
- `topic` — `general` | `news` | `finance` (default: `general`)
- `max_results` — 5-20 (default: 5)
- `time_range` — `day` | `week` | `month` | `year`
- `include_domains` / `exclude_domains` — filter by site
- `country` — full country name (e.g., "United States"), not ISO codes
- `include_raw_content` — optional page text; in fallback this is a best-effort
  fetch of at most the top three results with a separate 35-second deadline

### tavily-extract

Extract page content from URLs. **Cost: 1 credit per 5 URLs (basic) / 2 (advanced).**

Key parameters:
- `urls` (required) — list of URLs
- `query` — rerank chunks by relevance to this query
- `extract_depth` — `basic` | `advanced` (use advanced for LinkedIn, protected sites)
- `format` — `markdown` | `text` (default: `markdown`)

### tavily-crawl

Crawl a website from a root URL. **Cost: 1 credit per 5 pages (basic) / 2 (advanced).**

Key parameters:
- `url` (required) — root URL
- `max_depth` — how deep to explore (default: 1)
- `limit` — max pages to process (default: 50)
- `instructions` — natural language page filter (doubles cost)
- `select_paths` — regex path patterns (e.g., `/docs/.*`)
- `extract_depth` — `basic` | `advanced`

### tavily-map

Map a site's URL structure without extracting content. **Cost: 1 credit per 10 pages.**

Key parameters:
- `url` (required) — root URL
- `max_depth` — depth of exploration (default: 1)
- `limit` — max pages (default: 50)
- `instructions` — natural language filter (doubles cost)

### credit-status

Check remaining credits. No parameters, no cost. Returns per-key utilization,
total remaining percentage and `usable_keys`. When enabled, `fallback_backend`
is `"serp-tavily-fallback"`. `fallback_requests` counts and reported costs are
local observations, not the shared ledger or provider invoice. `fallback_service`
reads passive shared status with a three-second timeout; status failure never
breaks Tavily credit display. Shared costs cover all service callers.

## Fallback Rules (mandatory)

- Tavily is primary; public tool names, schemas and descriptions are unchanged.
  MCP initialize instructions require disclosure when `_fallback.activated=true`:
  **tell the user fallback was used, why, and which provider supplied the output.**
  Never label fallback output as Tavily results.
- `_fallback_notice` is the first response field and begins `FALLBACK USED: …
  NOT Tavily`. Preserve `_fallback` provenance: provider, trigger reason, request
  ID, reported cost and warnings. Unknown cost is `null`, not zero or free.
- Fallback supports search/extract only, once all keys are exhausted or in
  quota/rate cooldown. All-zero local balances bypass Tavily. Quota 432/433
  rotates keys with a default 24-hour cooldown; 429/434 uses a default 60 seconds
  or `Retry-After` clamped to 1–3600 seconds. No outage/401/invalid-input fallback;
  crawl/map cannot fall back.
- Fallback search returns Google organic snippets, not full page text, a Tavily
  answer or a specialized news/finance index. Check ignored/approximated options
  and service defaults in `_fallback` rather than assuming Tavily equivalence.
  Raw-content enrichment is optional, top-three only, best effort; failed
  enrichment leaves the search snippets usable.
- Preserve service warnings, partial redirect counts and extraction truncation.
  Unresolved Google redirect results are omitted; never invent destination URLs
  or repeat a paid search just to recover them. Fetch selected known URLs for
  page evidence; snippets alone are not page verification.
- The shared service has **no monetary caps**. Never retry potentially billed
  fallback work after a timeout/ambiguous error, even if marked retryable. Search
  has been observed around 40 seconds, not guaranteed; default client deadline
  is 200 seconds. A timeout does not prove zero charge.

## Operator Configuration

`FALLBACK_ENABLED=false` by default. When enabled, set `SERP_FALLBACK_URL` to an
HTTP(S) origin only (preferred container-reachable origin:
`http://100.119.183.110:8090`) and optionally
`SERP_FALLBACK_TIMEOUT_SECONDS=200` (1–600). No bearer token goes to the service;
its Tailnet boundary controls access. MCP HTTP/SSE still requires `AUTH_TOKEN`.
Embedded provider settings are retired; credentials, redirect resolution,
fetch concurrency and content budgets belong to the separate service.

Production requires `AUDIT_RETENTION_DAYS=0`: retain history and keep auditing
enabled (application default: 90 days). Before cutover take an online SQLite
backup and preserve the old image; recreate only deep-research on the same
volume. Keep historical `fallback_spend` untouched. Existing-schema migration
only adds `cooldown.reason`, `request_log.fallback_reason` and
`request_log.fallback_request_id`. Never remove volumes, delete data or touch
the SERP service. See [SETUP.md](SETUP.md) for the full cutover/rollback boundary.

## Credit Conservation Rules

1. Always use `search_depth: "basic"` unless the user specifically needs advanced
2. Keep `max_results` low — 5 is usually enough
3. For crawl/map, start with `limit: 10-20` and increase only if needed
4. Avoid `instructions` on crawl/map unless necessary (doubles cost)
5. Use `tavily-map` + `tavily-extract` instead of `tavily-crawl` when you only
   need specific pages — map is cheaper than crawl
6. Check `credit-status` before large batch operations

## Common Patterns

**Quick web search:**
```
tavily-search(query: "topic", max_results: 5)
```

**Recent news:**
```
tavily-search(query: "topic", topic: "news", time_range: "week")
```

**Extract a specific page:**
```
tavily-extract(urls: ["https://docs.example.com/api"], query: "relevant aspect")
```

**Map then extract (credit-efficient):**
```
# Step 1: Discover pages (cheap)
tavily-map(url: "https://docs.example.com", max_depth: 2, limit: 30)

# Step 2: Extract only the relevant URLs found above
tavily-extract(urls: ["url1", "url2", "url3"])
```

**Domain-scoped search:**
```
tavily-search(query: "error handling", include_domains: ["github.com", "stackoverflow.com"])
```
