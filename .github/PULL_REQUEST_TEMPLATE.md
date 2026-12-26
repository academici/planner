## Summary
-

## Verification
- [ ] `make fmt-check lint typecheck schema-check arch docs-check`
- [ ] `uv run --frozen pytest -q`
- [ ] `cd web && npm run check && npm run build && npm run budget` (if `web/` touched)
- [ ] `make test-pg` (if migrations or Postgres adapters touched)

## Notes
- Confirm `src/planner/adapters/postgres/migrations/sql/0001_planner_baseline.sql` was not modified.
