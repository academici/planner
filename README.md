# planner (`academici/planner`)

Provider-neutral planning, agent types, plans, drafts, revisions, approvals, centralized execution queue, and causal history.

## Overview

`planner` provides:

- **Planning & Governance**: structured plans, drafts with optimistic concurrency, published immutable revisions, reviews, and approvals.
- **Execution Engine**: centralized task/unit queue, fenced worker leasing, Stage MCP tooling, live attempt streaming, budgets, and recovery controls.
- **Web UI (`web/`)**: React + TypeScript operator interface with real-time SSE invalidation, draft editor, settings/provenance explorer, and run monitoring.
- **CLI & MCP (`planner`)**: local and remote HTTP profile client, database migration tooling (`planner db`), and Model Context Protocol server.

## Quickstart

### Development Setup

Requires Python 3.12+, `uv`, Node.js 22+ (for `web/`), and sibling checkouts of `academici/ai-core` and `academici/orch` (Rust toolchain required for `orch-py`).

```bash
make sync
make check
```

Start a local PostgreSQL 16 instance for database-backed runs and integration tests:

```bash
make db-up
make test-pg
```

### Planned Runs

With an HTTP profile and a published revision, preview readiness with `--dry-run` before enqueuing work:

```bash
planner --instance team run start "$PLAN_ID" --dry-run
planner --instance team run start "$PLAN_ID"
```

See [docs/planning-guide.ru.md](docs/planning-guide.ru.md) for plan-scoped presets, explicit overrides, recovery procedures, and offline checks. The external skills package is optional.

### Research Prompts

Use the [research guide](src/planner/resources/skills/research/references/DEEP-RESEARCH-PROMPT-GUIDELINE.md) and [template](src/planner/resources/skills/research/assets/prompt.md) to prepare standalone prompts. The built-in `research` skill requires an explicit request. These CLI commands work offline without a profile or database:

```bash
planner research guide
planner research template
planner research check path/to/deep-research
planner research check --report path/to/outputs/01-scope.md --against path/to/deep-research/01-scope.md
```

## Verification & Quality Gates

```bash
make check-touched   # Diff-aware local preflight
make fmt-check       # Ruff formatting check
make lint            # Ruff lint (src, tests, tools, scripts)
make typecheck       # Pyright typecheck
make schema-check    # SQL, JSON Schema, OpenAPI 3.1, error catalog, and codegen drift
make arch            # AST architecture boundary and file hygiene checks
make docs-check      # Offline Markdown relative link and heading anchor checks
make test            # Python unit and integration test suite
make web-check       # Web typecheck, ESLint, Vitest, Vite build, and bundle budgets
make test-pg         # PostgreSQL 16 migration drift + PG integration tests
```

## Documentation

- [Architecture Overview](docs/architecture/overview.md)
- [Codebase Map](docs/architecture/CODEBASE-MAP.md)
- [Server Mode & PostgreSQL Guide](docs/guides/server-mode.md)
- [Continuous Integration Guide](docs/guides/continuous-integration.md)
- [Planning Guide (RU)](docs/planning-guide.ru.md)
- [Agent & Contributor Guidelines](AGENTS.md)

## License

MIT — see [LICENSE](LICENSE).
