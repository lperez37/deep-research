# deep-research

**Last updated:** 2026-11-01

![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)
![MCP](https://img.shields.io/badge/protocol-MCP-purple)

Free Tavily for personal use.

## Why

Tavily gives you 1,000 API credits per month on their free tier. That runs out fast when AI agents are making search calls on your behalf. Paid plans start at $30/month.

This project solves that by running a lightweight gateway that spreads requests across multiple free-tier Tavily accounts. Two accounts give you 2,000 credits/month. Five give you 5,000. You get the same Tavily tools with the same parameters and the same response format, but your credits last much longer.

The `tavily-research` endpoint is deliberately excluded. A single research call can burn 15 to 250 credits, which would drain your free budget in a handful of requests. The four remaining tools (search, extract, crawl, map) cover most use cases; costs depend on depth and the number of URLs/pages.

## How it works

deep-research is a [FastMCP](https://github.com/jlowin/fastmcp) server that exposes the same MCP tools as the official Tavily MCP server. It selects keys round-robin, skipping exhausted or cooling-down keys. Tavily HTTP 429/434 triggers a short cooldown (`RATE_LIMIT_COOLDOWN_SECONDS=60`, or `Retry-After` clamped to 1–3600 seconds); quota responses 432/433 trigger `COOLDOWN_HOURS=24`. These responses rotate to another usable key without inflating local credit usage. When all local balances are zero, no Tavily request is made.

Credit usage and attributed request events are tracked in SQLite. All Tavily requests internally set `include_usage=true`; valid reported credits are used for accounting, with estimates when usage is missing or invalid. Successful tool responses include the remaining Tavily credit budget.

Optional fallback delegates **search and extract only** to the separate
`serp-tavily-fallback` service after all Tavily keys are exhausted or unavailable
through quota/rate cooldowns. Tavily outages, authentication failures (401), and
invalid input do **not** trigger fallback. Crawl and map never fall back.

The adapter sends one request to `/v1/search` or `/v1/fetch`, with no retries of
potentially billed work, even after a timeout or an error marked retryable.
The service has **no monetary caps**. Search has been observed around 40 seconds;
this is not a latency guarantee. The default client deadline is 200 seconds.
Fallback is disabled by default; see [SETUP.md](SETUP.md) for safe cutover.

Fallback responses start with `_fallback_notice` (`FALLBACK USED: … NOT Tavily`)
and include structured `_fallback` provenance: provider, trigger reason, service
request ID, reported USD cost, ignored/approximated options, and service warnings.
Unknown costs remain `null`, never a claimed zero. Search content is Google
organic **snippets**, not full page text or a Tavily answer. Service defaults
govern location and extraction budgets; compatible country/date/domain options
are forwarded, and unsupported options are identified in metadata.

The service resolves Google redirect links; unresolved/failed conversions are
omitted with partial-result warnings and redirect counts. Never invent target
URLs or repeat a paid search just to recover omitted redirects. Extraction
preserves service truncation, per-URL failures and warnings. With
`include_raw_content`, search optionally fetches only its top three results under
a separate 35-second best-effort deadline; enrichment failure keeps the snippets
and leaves uncertain total cost `null`. This is an additional fetch, not a retry.

Tool names, schemas and descriptions remain unchanged. MCP initialize instructions
require agents to disclose fallback use, the reason, and the actual provider.

```
Client (Claude Code, etc.)
    |
    v
deep-research gateway (port 8087)
    |
    |-- round-robin key selection
    |-- credit tracking (SQLite)
    |-- quota/rate cooldown with key rotation
    |
    |-- primary: api.tavily.com
    `-- all keys unavailable, search/extract only:
        serp-tavily-fallback (/v1/search, /v1/fetch)
```

## Quick start

### 1. Get Tavily API keys

Create one or more free accounts at [tavily.com](https://tavily.com). Each gives you 1,000 credits/month.

### 2. Deploy with Docker

For a new installation only; an existing production database requires the
[backup and cutover checklist](SETUP.md#service-fallback-cutover-no-data-destruction).
Do not overwrite an existing `.env` with placeholders.

```bash
git clone https://github.com/lperez37/deep-research.git
cd deep-research

# Add your keys and generate a bearer token. Save the printed token for clients.
AUTH_TOKEN="$(openssl rand -hex 32)"
umask 077
printf 'TAVILY_API_KEYS=tvly-key1,tvly-key2\nAUTH_TOKEN=%s\nAUDIT_RETENTION_DAYS=0\n' "$AUTH_TOKEN" > .env
printf 'Bearer token: %s\n' "$AUTH_TOKEN"

# Start the server
docker compose up -d
```

Compose publishes to localhost by default. For remote Tailnet access set
`BIND_HOST` to the host's Tailnet IP in `.env`; the MCP endpoint is then
`http://your-host:8087/mcp`. Production uses `AUDIT_RETENTION_DAYS=0` to preserve
all audit history; the application default remains 90 days.

Use plain HTTP only across an encrypted private network such as Tailscale. Put
the service behind an HTTPS reverse proxy before exposing it to the public
internet; bearer tokens and search contents must not cross an untrusted network
in plaintext.

### 3. Connect from Claude Code

Remove the official Tavily MCP if you have it:

```bash
claude mcp remove tavily -s user
```

Add deep-research (naming it `tavily` keeps your existing permissions working):

```bash
claude mcp add tavily -s user -t http \
  -H "Authorization: Bearer YOUR_SAVED_AUTH_TOKEN" \
  http://your-host:8087/mcp
```

Verify:

```bash
claude mcp list
# tavily: http://your-host:8087/mcp (HTTP) - Connected
```

### Alternative: `.mcp.json`

```json
{
  "mcpServers": {
    "tavily": {
      "type": "http",
      "url": "http://your-host:8087/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_SAVED_AUTH_TOKEN"
      }
    }
  }
}
```

## Tools

| Tool | What it does | Estimated Tavily cost |
|------|-------------|------|
| `tavily-search` | Web search with snippets and source URLs | 1 credit (basic) / 2 (advanced) |
| `tavily-extract` | Extract page content from URLs | 1 per 5 URLs (basic) / 2 (advanced) |
| `tavily-crawl` | Crawl a site with configurable depth | 1 per 5 pages (basic) / 2 (advanced) |
| `tavily-map` | Discover a site's URL structure | 1 per 10 pages; 2 with instructions |
| `credit-status` | Check remaining credits per key | free |

Successful search/extract/crawl/map responses include `_credits_remaining`, e.g.
`"1942/2000 credits remaining (97.1%)"`. Reported Tavily usage takes precedence
over estimates; fallback costs are separate USD charges, not Tavily credits.

## Configuration

All settings are environment variables. `TAVILY_API_KEYS` is always required.
`AUTH_TOKEN` is also required for HTTP and SSE unless the explicit development
override is enabled.

| Variable | Default | Description |
|----------|---------|-------------|
| `TAVILY_API_KEYS` | -- | Comma-separated API keys |
| `CREDITS_PER_KEY` | `1000` | Monthly budget per key |
| `COOLDOWN_HOURS` | `24` | Quota cooldown for Tavily 432/433 |
| `RATE_LIMIT_COOLDOWN_SECONDS` | `60` | Short cooldown for 429/434; `Retry-After` overrides, clamped to 1–3600 seconds |
| `DB_PATH` | `/data/credits.db` | SQLite database path |
| `TRANSPORT` | `stdio` | `stdio`, `http`, or `sse` |
| `HOST` | `0.0.0.0` | Listen address |
| `PORT` | `8000` | Listen port |
| `AUTH_TOKEN` | empty | Required bearer token for HTTP and SSE |
| `ALLOW_UNAUTHENTICATED_HTTP` | `false` | Explicit development-only network auth override |
| `TRUST_PROXY_HEADERS` | `false` | Trust the first `X-Forwarded-For` address for audit attribution. Enable only behind a trusted proxy |
| `AUDIT_MAX_TEXT_CHARS` | `8192` | Maximum persisted query or instruction length |
| `AUDIT_RETENTION_DAYS` | `90` | Automatic completed-row retention; `0` disables pruning, not auditing. Production must use `0` |
| `AUDIT_BUSY_TIMEOUT_SECONDS` | `0.1` | Maximum SQLite lock wait for request audit writes |
| `SESSION_BURST_LIMIT` | `5` | Metered calls allowed per MCP session window (`0` disables) |
| `SESSION_BURST_WINDOW_SECONDS` | `60` | Rolling session burst window in seconds |
| `FALLBACK_ENABLED` | `false` | Enable service fallback for search/extract only |
| `SERP_FALLBACK_URL` | empty | Required when enabled: HTTP(S) origin only, no credentials/path/query/fragment; preferred container-reachable origin `http://100.119.183.110:8090` |
| `SERP_FALLBACK_TIMEOUT_SECONDS` | `200` | Request deadline, allowed range 1–600 seconds; optional raw enrichment has its own 35-second deadline |
| `BIND_HOST` | `127.0.0.1` | Docker-published host address; use a Tailnet IP remotely |

No bearer token is sent to the fallback service: its Tailnet boundary controls
access. This does **not** remove `AUTH_TOKEN` from the deep-research MCP endpoint.
Provider credentials, redirect resolution, fetch concurrency and content budgets
belong to the separate service. Legacy embedded DataForSEO/Jina and local
fallback spending-cap settings are retired, not active safeguards.

## Request audit log

The gateway attempts to write every Tavily tool call to the `request_log` table
in the same SQLite database as credit usage. Logging starts before the upstream
request so failures and server-side cancellations remain visible. The completion
update records status, credits, retry count and duration. Audit writes are deliberately
best-effort: a logging failure is emitted to the server log but does not make web
search unavailable.

The log contains:

- UTC timestamps, MCP request ID, session ID and transport
- endpoint, bounded search/extract query or crawl/map instructions and sanitised URL target
- requester ID, hostname, application and application version
- source IP and user agent for HTTP requests
- success, failure, cancellation or abandoned status, Tavily credits, attempts, duration and a bounded error code
- fallback provider, trigger reason, service request ID, reported USD cost (nullable), returned-item count and failed-item count

An HTTP client disconnect does not necessarily cancel work already accepted by
FastMCP. If Tavily completes after a disconnect, the row records the upstream
outcome rather than claiming that the server coroutine was cancelled.

MCP client name and version are used as the application fallback. HTTP clients
can supply more useful attribution with these headers:

```text
X-Requester-ID: research-team
X-Requester-Hostname: agent-host-3
X-Requester-Application: Hermes
X-Requester-Application-Version: 1.0
```

These headers are self-declared labels, not authenticated identity claims. Raw
headers and credentials are never stored. `X-Forwarded-For` is ignored unless
`TRUST_PROXY_HEADERS=true` because it is otherwise spoofable. For stdio, the
local hostname and MCP client information are recorded automatically.

The server rejects a sixth metered Tavily call from the same MCP session within
60 seconds by default. This circuit breaker prevents accidental agent fan-out
before additional credits are spent. Adjust the two `SESSION_BURST_*` settings
only when another gateway already enforces a research budget.

Stored URL targets retain scheme, host and port plus a non-reversible path
fingerprint. User information, path content, query strings and fragments are
removed. Malformed targets are recorded as `[invalid URL]`. Queries and
instructions are capped at `AUDIT_MAX_TEXT_CHARS` characters. Truncated values
include a SHA-256 fingerprint of the complete input. The SQLite database and
live WAL sidecars are restricted to owner access (`0600`).

`credit-status` includes `usable_keys`, `fallback_backend` (the service name when
enabled), and `fallback_requests` for today/month grouped by tool. These counts
and reported costs are **local observations**, not the shared service ledger or
provider invoice. Success-only figures are explicitly scoped; `all_outcomes`
also includes known costs and unknown outcomes from failed or cancelled calls.
`fallback_service` separately reads the shared service's passive
status with a three-second timeout; failure never prevents Tavily credit display.
Shared service costs cover all callers. No local monetary cap is enforced.

Queries and source IP addresses can contain personal or confidential data. The
audit log is therefore not exposed as an MCP tool. Inspect it only through
controlled database access and apply retention appropriate to your environment:

```bash
# Inspect the named Compose volume through the shipped Python runtime.
docker compose exec deep-research /app/.venv/bin/python -c \
  "import json,sqlite3; c=sqlite3.connect('file:/data/credits.db?mode=ro', uri=True); print(json.dumps(c.execute('SELECT created_at, application, hostname, endpoint, query, status FROM request_log ORDER BY id DESC LIMIT 20').fetchall(), indent=2))"
```

The application default is 90 days: completed rows older than
`AUDIT_RETENTION_DAYS` are pruned at startup and daily maintenance. **Production
must explicitly set `AUDIT_RETENTION_DAYS=0` before the first cutover startup**:
zero retains history and keeps auditing enabled. Rows left `started` for more
than 24 hours can still be classified `abandoned`, without deleting them.

Cutover must not destroy data. Keep the existing SQLite volume and historical
`fallback_spend` table untouched. Existing-schema changes are additive only:
`cooldown.reason`, `request_log.fallback_reason` and
`request_log.fallback_request_id`. Take an online SQLite backup and preserve the
current image before recreating **only** deep-research; never remove its volume
or modify the SERP service. See the [cutover checklist](SETUP.md#service-fallback-cutover-no-data-destruction).

## Authentication

HTTP and SSE transports require `AUTH_TOKEN` by default. Stdio remains
unauthenticated because it is a local process transport. Set the token in `.env`:

```
AUTH_TOKEN=my-secret-token
```

An isolated development deployment can explicitly opt out with
`ALLOW_UNAUTHENTICATED_HTTP=true`. Do not use that override on a published port.

Then connect with:

```bash
claude mcp add tavily -s user -t http \
  -H "Authorization: Bearer my-secret-token" \
  http://your-host:8087/mcp
```

## Development

```bash
pip install -e ".[dev]"
pytest
```

## License

MIT
