# Server Mode & PostgreSQL Guide

This guide covers running `planner` in server mode against PostgreSQL 16+.

## PostgreSQL Prerequisites

- **Version**: PostgreSQL 16.4+ (pinned in `deploy/compose.*.yaml`).
- **Database settings**:
  - `timezone = 'UTC'`
  - Extension `pgcrypto` installed (`CREATE EXTENSION IF NOT EXISTS pgcrypto;`)
- **Roles**:
  - `planner_app` (`NOLOGIN`) — least-privilege runtime role for application queries.
  - `planner_migrator` (`NOLOGIN`) — schema migration owner role.

If the database user running migrations lacks `SUPERUSER` or `CREATEROLE`, an operator must pre-create both roles before applying `0001_planner_baseline.sql`:

```sql
CREATE ROLE planner_app NOLOGIN;
CREATE ROLE planner_migrator NOLOGIN;
CREATE DATABASE planner_prod;
\c planner_prod
ALTER DATABASE planner_prod SET timezone = 'UTC';
CREATE EXTENSION IF NOT EXISTS pgcrypto;
```

## Running Migrations

Use the built-in `planner db` commands (serialized via PostgreSQL advisory locks and transactional bookkeeping):

```bash
# Apply packaged migrations
planner db migrate --database-url "$PLANNER_DATABASE_URL"

# Verify live schema version and baseline checksum
planner db verify --database-url "$PLANNER_DATABASE_URL"
```

Never edit `src/planner/adapters/postgres/migrations/sql/0001_planner_baseline.sql`. Its checksum (`0.1.0:d91477c81683`) is verified offline and on startup.

## Starting the Server

```bash
planner serve \
  --backend postgres \
  --database-url "$PLANNER_DATABASE_URL" \
  --token-pepper "$PLANNER_TOKEN_PEPPER" \
  --state-dir /var/lib/planner/state \
  --blobs-root /var/lib/planner/blobs
```

Key operational behaviors:

- **Readiness probe**: `GET /health/ready` checks PostgreSQL connectivity, schema version parity, and background runner status (cached with a short monotonic TTL to prevent probe storms).
- **Instance identity**: every HTTP response emits `Planner-Instance-Id`; clients configured with `expected_instance_id` fail closed on mismatch or absence.
- **Background-only mode**: `--background-only` fails closed if the background runner is disabled or misconfigured.
- **Compose deployments**: see `deploy/compose.yaml` (single-node), `deploy/compose.hub.yaml` (hub mode with `PLANNER_HUB_WEB_AUTH_MODE`), and `deploy/compose.dev.yaml` (local PostgreSQL 16 dev/test instance).

## Isolated PostgreSQL Testing

Run migration drift verification and PostgreSQL integration tests against an isolated database (never `postgres`, `planner_projects`, or `planner_host`):

```bash
make db-up
make test-pg
```
