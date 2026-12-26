# Architecture & Module Boundaries

Architectural boundaries are enforced automatically by `tests/architecture/test_architecture_rules.py` (`make arch`).

## Layer Hierarchy

```text
kernel  <--  platform  <--  modules  <--  application_bus  <--  adapters / background / entrypoints / bootstrap
```

1. **`src/planner/kernel/`**: shared primitives, IDs, errors, clock, redaction protocol, and `orch` ABI bridge (`_orch_abi.py`). Must not import from `platform`, `modules`, `adapters`, `entrypoints`, `background`, `bootstrap`, or `application_bus`.
2. **`src/planner/platform/`**: cross-cutting infrastructure (logging envelope/redaction, atomic FS writes, file locks, schema validation). Must not import from `modules`, `adapters`, `entrypoints`, or `bootstrap`.
3. **`src/planner/modules/<name>/`**: cohesive domain modules (`access`, `artifacts`, `config`, `context`, `execution`, `extensions`, `knowledge`, `learning`, `planning`, `runtimes`, `workspace`, etc.).
   - Cross-module imports MUST go through `planner.modules.<other>.public` only.
   - Internal `domain/`, `application/`, and `ports/` subpackages are private to their owning module.
4. **`src/planner/entrypoints/`** (`api/`, `cli/`, `mcp/`): thin transport/presentation layers.
   - Must not import `planner.modules.*.(domain|application|ports)` directly — use `.public`, `ApplicationBus`, or `App` facades.
   - Route handlers live as module-level functions wired via `functools.partial` (no giant nested closures).
   - Every new HTTP route group must register explicit body-size policies in `entrypoints/api/app.py` and `routes/__init__.py`.
5. **`src/planner/adapters/`**: storage and external integrations (`postgres/`, `memory/`, `blobs/`).
   - Raw database connection access (`uow._conn` / `getattr(..., "_conn", ...)`) is forbidden outside `adapters/postgres/`.
   - All Postgres repository SQL must execute inside `translated_cursor(conn)` from `adapters/postgres/core/errors.py`.

## File Hygiene Rules

- **Line ceiling**: keep Python source files under 900 lines (enforced by `make arch`; only the explicit legacy allowlist is grandfathered).
- **No grab-bag filenames**: do not introduce `utils.py`, `helpers.py`, `misc.py`, or `common.py` under `src/planner/`. Name files after their cohesive responsibility.
- **Lazy package facades**: keep `entrypoints/api/routes/__init__.py` and `sdk/__init__.py` lazy to avoid import cycles and heavy startup costs.
