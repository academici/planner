# Web Frontend Standards (`web/`)

## Verification Gate

Every change under `web/` (or to OpenAPI/JSON schemas affecting generated TypeScript types) must pass:

```bash
cd web && VITEST_MAX_FORKS=2 npm run check && npm run build && npm run budget
```

This runs `gen:types --check`, `tsc --noEmit` (strict + `noUncheckedIndexedAccess` + `exactOptionalPropertyTypes` + `noImplicitOverride` + `noFallthroughCasesInSwitch`), `eslint .`, `vitest run`, `vite build`, and bundle budget verification.

## Security & Privacy Rules

- **Secret redaction**: always render config values through `safeSettingValue(spec, registry, value)` and fail closed to `<code>•••</code>` when a key spec or registry is unavailable (including scope-level history drawers).
- **Safe links & text**: use `<SafeLink>` for user- or server-provided URLs (blocks control/bidi/backslash characters and uses React Router `Link` for same-origin paths inside a router). Escape untrusted text with `escapeText(...)`.
- **CSP hygiene**: avoid inline `style={{...}}` and DOM `.style.*` mutations; define layout and focus classes in `web/src/styles/components.css`.
- **Auth & session cleanup**:
  - Parse 401/403 problem bodies before triggering `onUnauthorized`/`onForbidden`.
  - Never `.trim()` passwords on submit; never wipe an active session on a failed anonymous candidate sign-in.
  - On sign-out or identity switch, clear `planner.inbox.pending:*` entries and close all active SSE/live streams.
  - Guard all `sessionStorage` access with `try/catch`.

## Streaming, Pagination & UX Consistency

- Route live attempt streams through `transport.live()` with dynamic `getAuth`; validate `text/event-stream` `Content-Type` and cancel unexpected bodies; bound retry/pagination loops (`readWithEvents` max attempts, `readEntries` max pages).
- Prefer `detected_media_type ?? declared_media_type` for file previews and cap preview/transcript reads to 1 MiB.
- Gate destructive actions (e.g., orphan blob pruning, draft abandon, run cancel) behind `<ConfirmDialog destructive>`.
- Use shared helpers: `QueryView` (`web/src/components/feedback/QueryView.tsx`) and `downloadBlob` (`web/src/lib/download.ts`).
- Keep `web/src/api/types.ts` free of empty `export interface Foo {}` declarations (checked by `web/tests/c03-review-regressions.test.ts`).
