# CLAUDE.md

**Last updated:** 2026-11-01

## Project Overview

**deep-research** is a FastMCP-based MCP server that acts as a drop-in replacement
for the official Tavily MCP server. It routes requests across multiple Tavily API
keys to multiply free-tier credit allowances (1,000 credits/key/month).
Optional search/extract fallback delegates to the separate
`serp-tavily-fallback` service; fallback is not Tavily and may incur USD charges.

## Architecture

- `deep_research/config.py` — Pydantic settings from env vars
- `deep_research/credits.py` — SQLite credit tracker, audit store and cost estimation
- `deep_research/router.py` — Round-robin key selection with credit-aware skipping
- `deep_research/tavily_client.py` — Async httpx wrapper for Tavily REST API
- `deep_research/audit.py` — MCP and HTTP requester metadata extraction
- `deep_research/auth.py` — FastMCP bearer-token verifier
- `deep_research/serp_fallback.py` — Thin bounded service client; no billable retries
- `deep_research/fallback_mapping.py` — Pure request/response adapters and visible provenance
- `deep_research/fallback_service.py` — Service orchestration, audit metadata and optional enrichment
- `deep_research/server.py` — 5 tools (4 Tavily + credit-status), routing and fallback orchestration

Embedded `fallback.py`, `google_redirects.py` and provider settings were removed;
do not add runtime dependencies on them. Provider credentials, redirect
resolution, fetch concurrency and content budgets belong to the separate service.

## Quick Commands

```bash
# Install
pip install -e ".[dev]"

# Run the complete test suite
pytest

# Run server (stdio mode)
TAVILY_API_KEYS=key1,key2 python -m deep_research

# Run server (HTTP mode)
TAVILY_API_KEYS=key1,key2 AUTH_TOKEN=dev-secret TRANSPORT=http python -m deep_research

# Docker (HTTP on :8087)
docker compose up -d
```

## Deployment

Production runs in Docker on `vps` at `~/apps/deep-research`, exposing
`http://vps:8087/mcp`. Container name: `deep-research-deep-research-1`.

### Code changes — commit/push locally, then pull/deploy on VPS

**No data destruction.** Before any cutover startup, follow
[SETUP.md](SETUP.md#service-fallback-cutover-no-data-destruction): online SQLite
backup (not a bare `.db` copy), preserve/tag the running image, record the current
volume and set production `AUDIT_RETENTION_DAYS=0`. Zero disables pruning, not
auditing; the default 90 would otherwise prune history. Retain all usage/audit
rows and the historical `fallback_spend` table untouched. Existing-schema
migrations only add `cooldown.reason`, `request_log.fallback_reason` and
`request_log.fallback_request_id`.

Recreate **only deep-research** with the same Compose project and volume. Never
run `docker compose down -v`, remove/prune volumes, reset balances, delete rows,
restore an older database over live history, or touch the SERP service.

```bash
# 1. Locally: commit and push to origin/main
git add <files> && git commit -m "..." && git push

# 2. On VPS: only AFTER the backup/configuration checks above
ssh luis@vps "cd ~/apps/deep-research && git pull && docker compose build deep-research && docker compose up -d --no-deps --force-recreate deep-research"

# 3. Verify
ssh luis@vps "docker compose -f ~/apps/deep-research/docker-compose.yml ps"
ssh luis@vps "docker logs deep-research-deep-research-1 2>&1 | grep 'Starting deep-research'"
```

### Config changes — edit `.env` directly on VPS

`.env` is gitignored, so secrets (Tavily keys, `AUTH_TOKEN`) are not in git.
Mirror changes by hand:

```bash
# 1. Edit local .env (for stdio/dev use)
# 2. Edit VPS .env and recreate container so env_file is re-read
ssh luis@vps "vi ~/apps/deep-research/.env"
ssh luis@vps "cd ~/apps/deep-research && docker compose up -d --no-deps --force-recreate deep-research"

# 3. Verify the new key count / values were picked up
ssh luis@vps "docker logs deep-research-deep-research-1 2>&1 | grep 'Starting deep-research'"
# Or call credit-status via MCP to see all keys live (see SETUP.md troubleshooting)
```

`docker compose restart` alone does NOT re-read `env_file` — use
`up -d --no-deps --force-recreate deep-research` after editing `.env`.

For feature rollback disable fallback but retain `AUDIT_RETENTION_DAYS=0` and
the same volume. Keep the old image for approved rollback; first verify that it
can retain all history (legacy images may reject retention `0` or prune). Never
blindly restore a pre-cutover `.env` or database. See SETUP.md for details.

## Tech Stack

- **Python 3.11+**
- **FastMCP 3.x** — MCP server framework
- **httpx** — async HTTP client
- **SQLite** (WAL mode) — credit tracking persistence
- **pydantic-settings** — environment variable configuration
- **pytest + respx** — testing with HTTP mocking

## Key Design Decisions

1. **Custom tools, not proxy**: Tools are defined with `@mcp.tool` and make direct
   HTTP calls to the Tavily REST API. This gives full control over key injection
   without running the Tavily MCP as a subprocess.

2. **SQLite over JSON**: Credit tracking uses SQLite with WAL journal mode for
   crash-safe, concurrent-safe persistence. Monthly reset is implicit — queries
   filter by `YYYY-MM` period.

3. **Network auth is fail-closed**: HTTP and SSE require `AUTH_TOKEN` unless the
   explicit development override is set. Stdio remains a local process transport.

4. **Quota/rate rotation**: 432/433 use `COOLDOWN_HOURS=24`; 429/434 use
   `RATE_LIMIT_COOLDOWN_SECONDS=60` or `Retry-After` clamped to 1–3600 seconds.
   Rotate through usable keys before fallback. Cooldowns are separate from
   usage, survive rollover and expire for re-probing; never fabricate credits
   to mark a key unavailable. All-zero local balances bypass Tavily entirely.

5. **Reported usage**: All Tavily requests internally set `include_usage=true`.
   Account valid reported credits; estimate only if usage is missing/invalid.
   Do not expose an additional public tool parameter.

6. **Service fallback only**: Search/extract can fall back when every key is
   exhausted or in quota/rate cooldown; crawl/map cannot. Tavily outages, 401s
   and invalid input must not trigger fallback. The service has no monetary caps;
   never retry potentially billed work, including timeout/ambiguous failures.
   No bearer token is sent to it (Tailnet boundary); MCP auth is unchanged.

7. **Visible provenance**: The first `_fallback_notice` starts `FALLBACK USED`
   and identifies output as NOT Tavily. Structured `_fallback` and audit include
   provider, trigger, service request ID and nullable reported cost. Unknown
   cost stays `null`. Pass through service warnings, truncation and partial
   redirects; unresolved URLs are omitted, never guessed. MCP initialize
   instructions require agents to disclose fallback use, reason and provider.

8. **Bounded optional enrichment/status**: Search normally returns snippets.
   `include_raw_content` optionally fetches its top three results under a separate
   35-second best-effort deadline; failure preserves snippets and unknown cost.
   `credit-status` reports `usable_keys`, service-name `fallback_backend` and
   locally observed `fallback_requests`, distinct from shared `fallback_service`
   status (three-second timeout; failure never breaks Tavily credit display).
   Search observed around 40 seconds is not a guarantee; client default is 200.

## Environment Variables

| Variable | Required | Default |
|----------|----------|---------|
| `TAVILY_API_KEYS` | Yes | — |
| `CREDITS_PER_KEY` | No | `1000` |
| `COOLDOWN_HOURS` | No | `24` |
| `RATE_LIMIT_COOLDOWN_SECONDS` | No | `60` (1–3600) |
| `DB_PATH` | No | `/data/credits.db` |
| `TRANSPORT` | No | `stdio` |
| `HOST` | No | `0.0.0.0` |
| `PORT` | No | `8000` |
| `AUTH_TOKEN` | HTTP/SSE | empty for stdio |
| `ALLOW_UNAUTHENTICATED_HTTP` | No | `false` |
| `TRUST_PROXY_HEADERS` | No | `false` |
| `AUDIT_MAX_TEXT_CHARS` | No | `8192` |
| `AUDIT_RETENTION_DAYS` | No | `90`; production **must set `0`**, retaining history with auditing enabled |
| `AUDIT_BUSY_TIMEOUT_SECONDS` | No | `0.1` |
| `SESSION_BURST_LIMIT` | No | `5` (`0` disables) |
| `SESSION_BURST_WINDOW_SECONDS` | No | `60` |
| `FALLBACK_ENABLED` | No | `false` |
| `SERP_FALLBACK_URL` | When fallback enabled | empty; preferred `http://100.119.183.110:8090` |
| `SERP_FALLBACK_TIMEOUT_SECONDS` | No | `200` (1–600) |

`SERP_FALLBACK_URL` must be an HTTP(S) origin only, with no credentials, path,
query or fragment. Use the Tailnet IP reachable from the container, not its
`localhost`. Legacy embedded provider and local spending-cap settings are
retired; do not document them as active safeguards. See [.env.example](.env.example)
and [README.md](README.md) for configuration and accounting scope.

## Testing

Tests use in-memory SQLite and `respx` for HTTP mocking — no network or Tavily
account needed. Run with `pytest -v` for verbose output.

## File Size Guidelines

- Keep focused functionality in separate modules rather than expanding `server.py`
- Preserve exact public Tavily tool schemas when changing internal routing
- Preserve public tool descriptions too; fallback disclosure belongs in initialize instructions and responses
