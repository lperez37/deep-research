# Deploying deep-research on a VPS

**Last updated:** 2026-11-01

Use this initial setup only for a new installation. For an existing production
database, follow the [non-destructive cutover](#service-fallback-cutover-no-data-destruction)
before starting the new image. Never overwrite an existing `.env` with placeholders.

## On the VPS

```bash
ssh user@vps
cd ~/apps
git clone git@github.com:lperez37/deep-research.git
cd deep-research
```

Create `.env` with your Tavily API keys and a strong bearer token:

```bash
umask 077
cat > .env << 'EOF'
TAVILY_API_KEYS=tvly-key1,tvly-key2
AUTH_TOKEN=replace-with-a-long-random-token
AUDIT_RETENTION_DAYS=0
# For remote access, replace with this VPS's Tailnet IP:
BIND_HOST=127.0.0.1
EOF
```

`AUDIT_RETENTION_DAYS=0` is required for production: it disables pruning, **not
auditing**, and retains history. The application default remains 90 days and
would prune old completed rows at startup and daily maintenance.

Start it:

```bash
docker compose up -d
```

Verify:

```bash
docker compose logs -f
# Should show: Uvicorn running on http://0.0.0.0:8087
```

Compose binds to localhost by default. Set `BIND_HOST` to the VPS's Tailnet IP
for `http://vps:8087/mcp` to be reachable remotely. Plain HTTP is for the encrypted
private Tailnet only; use HTTPS before any public exposure. Keep
`ALLOW_UNAUTHENTICATED_HTTP=false`. Keep `TRUST_PROXY_HEADERS=false` unless a
trusted proxy is the only route to the service.

## Service fallback cutover (no data destruction)

Only deep-research is in scope. Do **not** restart, reconfigure or redeploy the
separate SERP service. Keep the existing Compose project, `credit-data` volume,
SQLite path and rows, including the historical `fallback_spend` table. Never run
`docker compose down -v`, remove/prune the volume, reset counters, drop tables,
delete audit history, or restore an older database over the live one.

### 1. Preserve the current image, configuration and online database

On the VPS, before pulling/building or recreating anything:

```bash
# Run this block together; abort on any failed step.
set -eu
cd ~/apps/deep-research
umask 077
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
BACKUP_DIR="$HOME/backups/deep-research/$STAMP"
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
cp .env "$BACKUP_DIR/env.before"
docker inspect --format '{{json .Mounts}}' deep-research-deep-research-1 \
  > "$BACKUP_DIR/mounts.before.json"
ROLLBACK_IMAGE="deep-research:pre-service-$STAMP"
docker image tag "$(docker inspect --format '{{.Image}}' deep-research-deep-research-1)" "$ROLLBACK_IMAGE"
printf '%s\n' "$ROLLBACK_IMAGE" > "$BACKUP_DIR/image.before.txt"

# SQLite's online backup API includes committed WAL data; do not just copy .db.
docker compose exec -T deep-research /app/.venv/bin/python - "$STAMP" <<'PY'
import pathlib
import sqlite3
import sys

source = pathlib.Path('/data/credits.db')
assert source.is_file(), 'Expected live database is missing; stop cutover'
directory = source.parent / 'cutover-backups'
directory.mkdir(mode=0o700, exist_ok=True)
target = directory / f'credits-{sys.argv[1]}.db'
assert not target.exists(), 'Backup already exists; do not overwrite'
with sqlite3.connect(f'file:{source}?mode=ro', uri=True) as live:
    with sqlite3.connect(target) as backup:
        live.backup(backup)
        assert backup.execute('PRAGMA quick_check').fetchone() == ('ok',)
target.chmod(0o600)
print(target)
PY
docker cp "deep-research-deep-research-1:/data/cutover-backups/credits-$STAMP.db" \
  "$BACKUP_DIR/credits.db"
chmod 600 "$BACKUP_DIR/credits.db"
```

Stop if any step fails. Keep the backup outside the container as well as the
tagged image; do not prune that image during the rollback window. The online
backup is a snapshot, not permission to overwrite newer production history.

### 2. Set the cutover configuration

Edit existing `.env` in place, preserving Tavily keys, MCP `AUTH_TOKEN`, database
path, bind address and audit hardening. Set these values before the new image's
first startup:

```dotenv
AUDIT_RETENTION_DAYS=0
FALLBACK_ENABLED=true
SERP_FALLBACK_URL=http://100.119.183.110:8090
SERP_FALLBACK_TIMEOUT_SECONDS=200
RATE_LIMIT_COOLDOWN_SECONDS=60
COOLDOWN_HOURS=24
```

`FALLBACK_ENABLED` defaults to `false`. When enabled, `SERP_FALLBACK_URL` must be
an HTTP(S) origin: no credentials, path, query or fragment (do not append `/v1`
or `/mcp`). The Tailnet IP above is preferred for container reachability; the
container's `localhost` is not the host. The request deadline accepts 1–600
seconds. No fallback bearer token is sent: service access relies on its Tailnet
boundary. MCP HTTP/SSE still requires deep-research's `AUTH_TOKEN`.

Remove obsolete embedded provider settings from deep-research's configuration:
`DATAFORSEO_*`, `JINA_*`, `FALLBACK_CONTENT_MAX_CHARS`,
`FALLBACK_EXTRACT_TOTAL_MAX_CHARS`, `FALLBACK_DAILY_COST_LIMIT_USD`,
`FALLBACK_MAX_CONCURRENCY`, `FALLBACK_MAX_COST_PER_SEARCH_USD` and
`REQUEST_LIMIT_PER_MINUTE`. They are not active caps or safeguards in the new
adapter. Provider credentials, fetch concurrency, content limits and Google
redirect resolution belong to the separate service; do not change that service
as part of this cutover. Its fallback usage has **no monetary caps**.

### 3. Build and recreate only deep-research

After the approved revision is available in the VPS checkout:

```bash
docker compose build deep-research
docker compose up -d --no-deps --force-recreate deep-research
docker compose ps deep-research
docker compose logs --tail 50 deep-research
docker inspect --format '{{json .Mounts}}' deep-research-deep-research-1
```

Compare mounts with `mounts.before.json`: the same volume must still provide
`/data`. Existing-schema migration is additive only: `cooldown.reason`,
`request_log.fallback_reason` and `request_log.fallback_request_id`; historical
`fallback_spend` is left untouched. Auditing stays enabled. Container restart
alone does not reload `.env`; recreation does.

### 4. Verify without causing unnecessary paid work

- Reconnect the MCP client and call `credit-status` first. Check `usable_keys`,
  `fallback_backend: "serp-tavily-fallback"`, and the per-key credit balances.
- `fallback_requests` and reported costs are local deep-research observations,
  not the shared ledger or an invoice. `fallback_service` is a passive shared
  status read with a three-second deadline; failure must not hide Tavily credits.
- Confirm the same audit/usage history is present through controlled read-only
  access. Preserve the backup and old image. Do not simulate exhaustion by
  changing production balances or deleting data.
- If an approved search/extract smoke test actually falls back, confirm the
  first `_fallback_notice` says `FALLBACK USED` and `NOT Tavily`. `_fallback` and
  audit metadata identify provider, trigger, service request ID and nullable
  cost. Disclose the fallback to the user. Keep service warnings, truncation and
  partial redirect information; do not invent omitted URLs.

Fallback occurs only after all keys are unavailable: all-zero local balances
bypass Tavily; quota 432/433 rotates keys with a 24-hour default cooldown;
429/434 uses 60 seconds or `Retry-After` clamped to 1–3600 seconds. Outages,
401s and invalid input do not fall back. Crawl/map have no fallback. All Tavily
requests internally request usage and account valid reported credits, estimating
only when usage is missing or invalid; public tool schemas stay unchanged.

Search has been observed around 40 seconds, not guaranteed. Never retry a
potentially billed fallback after a timeout or ambiguous failure, even if an
error says retryable: unknown cost stays `null`. Search normally returns snippets;
`include_raw_content` adds an optional top-three fetch under a separate 35-second
best-effort deadline and may incur additional cost. Failed enrichment must not
discard the snippets.

### Rollback boundary

The least disruptive rollback is `FALLBACK_ENABLED=false` and recreation of
**only** deep-research, keeping `AUDIT_RETENTION_DAYS=0` and the same volume.
Keep the previous image tag from `image.before.txt` for an approved image
rollback, but first verify that image supports retention disabled without
pruning. A legacy image may reject `0` or apply its old retention policy; do not
start it on the live database until that is resolved. Do not blindly restore
`env.before` (it may re-enable pruning), restore the snapshot over newer history,
or perform destructive schema rollback. Never touch the SERP service.

### Verified production cutover: 1 November 2026

Runtime release `4634978` was deployed to `luis@vps` by recreating only
`deep-research-deep-research-1`. The existing `deep-research_credit-data` volume
and `/data/credits.db` inode were retained. No database restore, reset or volume
removal was performed. The separate SERP container ID and start time did not change.

- Online backup: `/data/backups/pre-serp-20261101T204213Z.sqlite3`, also copied to
  `~/apps/deep-research/backups/` with its manifest and protected configuration backup.
- SQLite integrity passed. All 28 usage rows, 6,277 audit rows and four historical
  fallback-spend rows survived; completed audit contents and usage balances were
  checked against the backup. Production pruning is disabled with retention `0`.
- The pre-existing explicit `ALLOW_UNAUTHENTICATED_HTTP=true`, absent token and
  Tailnet-only bind `100.119.183.110:8087` were preserved. This is an existing
  deployment override, not the secure-by-default configuration for new installs.
- The production HTTP listener exposed all five tools and reached passive SERP
  status. It reported four usable Tavily keys and 3,973 locally tracked credits
  remaining at verification time.
- 573 offline tests passed, including public-schema snapshots and legacy database
  preservation. Live forced-zero-credit tests ran inside the deployed image using
  an isolated in-memory tracker, never changing production balances or audit rows.
  One search returned five results in about 57.5 seconds with reported cost $0.002;
  one extraction returned 4,525 characters with reported cost $0. Both identified
  `FALLBACK USED`, their reason and DataForSEO/Jina provider in the actual MCP output.

Private backups are ignored by Git and must not be committed. The retained image
tag is `deep-research:pre-serp-20261101`; the rollback retention caveat above applies.

## In Claude Code (your local machine)

### Step 1: Remove the official Tavily MCP

If you previously had the official Tavily MCP:

```bash
# Check current servers
claude mcp list

# Remove the old one
claude mcp remove tavily -s user
```

### Step 2: Add deep-research

```bash
claude mcp add tavily -s user -t http \
  -H "Authorization: Bearer replace-with-a-long-random-token" \
  http://vps:8087/mcp
```

**Key flags:**
- `tavily` — the server name (keeps your existing `mcp__tavily__*` permissions working)
- `-s user` — available in all projects
- `-t http` — remote HTTP transport (required for URL-based servers)
- `http://vps:8087/mcp` — the MCP endpoint URL (no trailing slash)

### Step 3: Verify

```bash
claude mcp list
```

Expected output:

```
tavily: http://vps:8087/mcp (HTTP) - Connected
```

Then in a Claude Code session, try:

```
> use tavily-search to look up "FastMCP framework"
> check credit-status
```

### Step 4: Auto-approve tools (optional)

If you previously had `mcp__tavily__tavily-search` in your permissions, it
will keep working since the server is named `tavily`. To approve all tools,
add to `~/.claude/settings.json`:

```json
{
  "permissions": {
    "allow": [
      "mcp__tavily__tavily-search",
      "mcp__tavily__tavily-extract",
      "mcp__tavily__tavily-crawl",
      "mcp__tavily__tavily-map",
      "mcp__tavily__credit-status"
    ]
  }
}
```

## Alternative: `.mcp.json` file

Instead of `claude mcp add`, you can create a `.mcp.json` file. This is
useful for sharing config across machines or checking it into a project.

**User-level** (`~/.claude/.mcp.json` — all projects):

```json
{
  "mcpServers": {
    "tavily": {
      "type": "http",
      "url": "http://vps:8087/mcp",
      "headers": {
        "Authorization": "Bearer replace-with-a-long-random-token"
      }
    }
  }
}
```

**Project-level** (`.mcp.json` in project root — that project only):

```json
{
  "mcpServers": {
    "tavily": {
      "type": "http",
      "url": "http://vps:8087/mcp",
      "headers": {
        "Authorization": "Bearer replace-with-a-long-random-token"
      }
    }
  }
}
```

## Changing the bearer token

On the VPS, update `AUTH_TOKEN` in `.env`:

```
TAVILY_API_KEYS=tvly-key1,tvly-key2
AUTH_TOKEN=some-secret-token
```

Recreate the container so Docker Compose reloads `.env`:

```bash
docker compose up -d --no-deps --force-recreate deep-research
```

Then re-add with the header:

```bash
claude mcp remove tavily -s user
claude mcp add tavily -s user -t http \
  -H "Authorization: Bearer some-secret-token" \
  http://vps:8087/mcp
```

Or in `.mcp.json`:

```json
{
  "mcpServers": {
    "tavily": {
      "type": "http",
      "url": "http://vps:8087/mcp",
      "headers": {
        "Authorization": "Bearer some-secret-token"
      }
    }
  }
}
```

## Available Tools

These credit figures are estimates for Tavily, not fallback USD charges.

| Tool | Credits |
|------|---------|
| `tavily-search` | 1 (basic) / 2 (advanced) |
| `tavily-extract` | 1 per 5 URLs (basic) / 2 (advanced) |
| `tavily-crawl` | 1 per 5 pages (basic) / 2 (advanced) |
| `tavily-map` | 1 per 10 pages; 2 with instructions |
| `credit-status` | 0 |

Tool names, schemas and descriptions remain unchanged; MCP initialize
instructions require agents to disclose fallback use, its reason and provider.

## Troubleshooting

### Fallback unreachable or slow

Check `SERP_FALLBACK_URL` is an origin reachable **from the container**. Prefer
`http://100.119.183.110:8090`; do not substitute container-local `localhost`.
Use `credit-status` for the passive shared status probe. It times out after
three seconds without breaking the credit display. Search/fetch use the
separate 200-second default deadline, not the status deadline. Do not repeatedly
issue billable searches as a connectivity test or restart the SERP service.

### Configuration rejected at startup

Enabled fallback requires `SERP_FALLBACK_URL`; legacy provider credentials are
not a substitute. `AUDIT_RETENTION_DAYS=0` is valid and required for production
history preservation. HTTP/SSE still requires `AUTH_TOKEN`. After `.env` edits,
recreate only deep-research with `--no-deps --force-recreate`.

### "Connection refused" or timeout

Check the container is running and the port is open:

```bash
ssh user@vps "docker compose -f ~/apps/deep-research/docker-compose.yml ps"
ssh user@vps "curl -s http://localhost:8087/mcp -X POST -H 'Authorization: Bearer replace-with-a-long-random-token' -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' -d '{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"initialize\",\"params\":{\"protocolVersion\":\"2025-03-26\",\"capabilities\":{},\"clientInfo\":{\"name\":\"test\",\"version\":\"1.0\"}}}'"
```

### Check container logs

```bash
ssh user@vps "docker compose -f ~/apps/deep-research/docker-compose.yml logs --tail 20"
```

### "unknown option '--url'"

Use `-t http` before the URL:

```bash
# Wrong
claude mcp add tavily --url http://vps:8087/mcp

# Correct
claude mcp add tavily -t http \
  -H "Authorization: Bearer YOUR_AUTH_TOKEN" \
  http://vps:8087/mcp
```
