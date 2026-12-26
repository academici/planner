# Architecture Overview

`planner` is structured as a modular monolith with strict unidirectional layer boundaries enforced at CI time by `tests/architecture/test_architecture_rules.py` (`make arch`).

## Layering Model

```text
kernel  <--  platform  <--  modules/*  <--  application_bus  <--  adapters / background / entrypoints / bootstrap
```

### 1. Kernel (`src/planner/kernel/`)
Pure domain-agnostic primitives shared across the codebase: typed identifiers, error hierarchy (`PlannerError`, `ValidationFailed`, `Forbidden`, `Conflict`, `NotFound`), clock abstractions, redaction protocol, and the `orch_native` ABI bridge (`_orch_abi.py`).

### 2. Platform (`src/planner/platform/`)
Cross-cutting technical utilities with no domain knowledge:
- Structured logging envelope and secret redaction (`platform/logging/`).
- Atomic file writes and non-blocking file locks (`platform/fs/`).
- JSON Schema registry and validation helpers.

### 3. Domain Modules (`src/planner/modules/`)
Bounded contexts covering `access`, `artifacts`, `config`, `context`, `execution`, `exports`, `extensions`, `knowledge`, `learning`, `planning`, `runtimes`, and `workspace`.
- Each module encapsulates its own `domain/`, `application/`, and `ports/` internals.
- Cross-module communication is restricted exclusively to `<module>.public` facades.

### 4. Application Bus (`src/planner/application_bus/`)
Central command/query dispatch pipeline providing request context propagation, idempotency, recovery (`recovery.py`), and middleware orchestration.

### 5. Adapters (`src/planner/adapters/`)
Concrete infrastructure implementations:
- **`adapters/postgres/`**: PostgreSQL 16+ connection pool (`pool.py`), SQL error translation (`translated_cursor`), LISTEN/NOTIFY event listener (`events.py`), immutable baseline + numbered SQL migrations (`migrations/`), and per-module repositories.
- **`adapters/memory/`**: deterministic in-memory repositories and UoW for fast offline tests.
- **`adapters/blobs/`**: local content-addressed blob storage and safe file materialization.

### 6. Entrypoints (`src/planner/entrypoints/`)
Thin delivery layers:
- **`api/`**: ASGI HTTP/SSE server, security/host/body-size middleware, health readiness probe, Stage MCP server, live attempt streaming, and modular route groups (`routes/web/`, `routes/worker/`, etc.).
- **`cli/`**: `planner` CLI (`serve`, `db`, `run`, `adhoc`, `instance`, `research`, etc.) and hardened HTTP client (`_http_client.py`).
- **`mcp/`**: project-scoped Model Context Protocol server.

### 7. Background Services & Bootstrap (`src/planner/background/`, `src/planner/bootstrap/`)
`bootstrap/composition.py` wires the `App` container, registers secrets with the redactor, attaches PostgreSQL schema verification, and starts managed background loops (`ServiceRunner`, `StallDetector`, `Janitor`, `LearningRecompute`, `VaultPush`).

### 8. Web Frontend (`web/`)
React + TypeScript SPA built with Vite, consuming generated OpenAPI types (`web/src/api/types.ts`), TanStack Query with SSE cursor invalidation, and strict bundle budgets.

## Architectural Enforcement

See [.agents/guidelines/architecture.md](../../.agents/guidelines/architecture.md) and `tests/architecture/test_architecture_rules.py` for the full list of AST-verified rules.
