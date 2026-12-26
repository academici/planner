# Codebase Map

Quick navigation map for `academici/planner`.

## Top-Level Layout

| Path | Purpose |
| --- | --- |
| `src/planner/kernel/` | Core IDs, error types, clock, redactor protocol, `_orch_abi.py` |
| `src/planner/platform/` | Structured logging & redaction, atomic FS writes, file locks, schema validation |
| `src/planner/modules/` | Bounded domain modules (`access`, `artifacts`, `config`, `context`, `execution`, `exports`, `extensions`, `knowledge`, `learning`, `planning`, `runtimes`, `workspace`) |
| `src/planner/application_bus/` | Command/query bus, middleware, recovery orchestration |
| `src/planner/adapters/postgres/` | PostgreSQL 16+ pool, error translation, migrations, repositories |
| `src/planner/adapters/memory/` | In-memory UoW and repositories for fast unit/integration tests |
| `src/planner/adapters/blobs/` | Local blob store and safe file materializer |
| `src/planner/background/` | Background service runner (`stall_detector`, `janitor`, `learning_recompute`, `vault_push`) |
| `src/planner/bootstrap/` | Application composition root (`composition.py`) |
| `src/planner/entrypoints/api/` | ASGI app, middleware, health, Stage MCP, SSE, live attempts, `routes/web/`, `routes/worker/` |
| `src/planner/entrypoints/cli/` | CLI commands (`serve`, `db`, `runs`, `adhoc`, `research`, etc.) and HTTP client |
| `src/planner/entrypoints/mcp/` | Project-scoped MCP server and tools |
| `web/src/` | React + TypeScript frontend (`api/`, `app/`, `components/`, `features/`, `lib/`, `styles/`) |
| `deploy/` | Dockerfiles (`Dockerfile.api`), `.dockerignore`, Compose files (`compose.yaml`, `compose.hub.yaml`, `compose.dev.yaml`, `compose.local.yaml`) |
| `tools/` | Offline contract/SQL/link/diff-preflight tools (`gen.py`, `check_sql.py`, `schema_check.py`, `verify_pg_migrations.py`, `check_links.py`, `check_touched.py`) |
| `scripts/` | Release bundle verification (`verify_release_bundle.py`) and packaging helpers |
| `tests/` | `unit/`, `integration/`, `security/`, `architecture/`, `e2e/` |
| `.github/` | CI workflow (`workflows/ci.yml`), composite Python setup action, `zizmor.yml`, `CODEOWNERS` |
| `.agents/guidelines/` | Focused engineering standards referenced from [AGENTS.md](../../AGENTS.md) |

## Key Operational Files

- **Execution dispatch & leasing**: `src/planner/modules/execution/application/{dispatch,leasing,checks,stages,advance,maintenance}.py`
- **Web API routes**: `src/planner/entrypoints/api/routes/web/{auth_access,workspace_files,settings_extensions,plans,runs,inbox_verdicts}.py`
- **Worker API routes**: `src/planner/entrypoints/api/routes/worker/{claim_heartbeat,context,sealing_proofs,stages,failures}.py`
- **PostgreSQL baseline migration (immutable)**: `src/planner/adapters/postgres/migrations/sql/0001_planner_baseline.sql`
- **Architecture guardrails**: `tests/architecture/test_architecture_rules.py`
