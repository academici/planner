# Security & Reliability Standards

## Authentication, Authorization & Fencing

- **Fail-closed RBAC**: every direct-UoW web route handler must authorize the resolved basis via `RbacAuthorizer(app.clock).admit_basis(uow, basis)`.
- **Worker fencing**:
  - Require a valid fenced `claim` whenever `existing.attempt_id is not None`. Never use Python `assert` for authorization or ownership checks — raise explicit domain errors (`Forbidden`, `ValidationFailed`).
  - Enforce `MAX_LEASE_TTL_SECONDS = 3600` (downward-configurable via `execution.lease.max_ttl_seconds`) and verify `worker_view.host_id == host_id` for registered workers.
  - Validate `prompt_file_version_id` workspace/project ownership and digest before binding context.
  - Enforce valid review outcomes (`verdict_green`, `verdict_attention`, `verdict_red`) and matching `ReviewVerdict` on succeeded `agent_review` stages.
- **MCP scoping**: verify `plan.project_id == session.project_id` and redact `error.to_problem()` before returning MCP responses.
- **Stage MCP tools**: derive allowed `stage_tools` server-side from `ExecutionBundle.workflow_definition` and intersect with client headers (never widen).

## HTTP, SSE & Streaming Boundaries

- Reject ASCII control characters (`\x00-\x1f`, `\x7f`) in request paths with `422`.
- Emit `Planner-Instance-Id` from `request.app.state.core.instance_id`; CLI HTTP clients fail closed when `expected_instance_id` is configured and missing/mismatched.
- Reject non-loopback plaintext `http://` in CLI HTTP clients unless explicitly opted in, and cap response bodies (16 MiB).
- Bound in-memory live attempt streams (256 max, 300s ended TTL), enforce per-token stream caps, strip `\r`/`\n` in SSE formatting, and recheck token revocation on live frames.
- Use RFC 5987 `Content-Disposition` and chunked `StreamingResponse` for file version downloads.

## Redaction, Logging & Filesystem Safety

- Register every operational log event name in `platform/logging/envelope.py` (`_EVENT_FIELDS`). This is enforced by unit tests.
- Register all secrets (database DSN, extracted DSN password, token pepper) with `app.redactor` and `platform.logging.setup.register_secret`. Redact user-visible timelines, Stage MCP notes, and live attempt frames.
- Use `platform/fs/atomic_write.py` (`os.fchmod` before close) and `FileLock` (`O_NONBLOCK`); create credential directories with mode `0o700`.
- Scrub secret environment variables before spawning `orch` subprocesses; cap archive entry counts/sizes and reject symlinks when unpacking bundles or wheels.
- Never interpolate untrusted strings into `python -c` or shell commands; pass arguments via `sys.argv` and `importlib.import_module` with strict allowlists.
