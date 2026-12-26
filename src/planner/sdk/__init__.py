"""Public Python SDK for planner control plane, HTTP/embedded clients, and orch compat.

Use ``with connect(profile="hub") as client:``, then ``client.ask(ListPlans(...))`` or
``client.dispatch(CreatePlan(...), idempotency_key=client.new_idempotency_key())``.
Remote HTTP profiles fail closed with ``BackendUnavailable(ErrorCode.BACKEND_UNAVAILABLE)``
when the server is unreachable and never silently fall back to local embedded mode.
"""

from __future__ import annotations

import os
from collections.abc import Generator, Mapping
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from planner.application_bus.client import EmbeddedClient, PlannerClient, QueryMeta, StagedBlobRef

if TYPE_CHECKING:
    from planner.bootstrap.composition import App
from planner.entrypoints.cli._http_client import (
    HttpPlannerClient,
    HttpTransport,
    RawHttpResponse,
    open_http_client,
)
from planner.entrypoints.cli._profiles import verified_config
from planner.kernel.actor import SYSTEM_PRINCIPAL_ID, Actor, PrincipalKind
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import (
    BackendUnavailable,
    CapabilityUnavailable,
    Conflict,
    Forbidden,
    InternalError,
    NotFound,
    OutcomeUnknown,
    PlannerError,
    PreconditionFailed,
    Unauthenticated,
    ValidationFailed,
    error_for,
)
from planner.kernel.ports_uow import Surface
from planner.modules.access.public import (
    CreatePrincipal,
    CreateToken,
    GrantMembership,
    ListPrincipals,
    RevokeToken,
    WhoAmI,
)
from planner.modules.exports.public import RenderRunReport
from planner.modules.knowledge.public import ListLessons, Remember, SearchMemory
from planner.modules.planning.public import (
    ArchivePlan,
    CreatePlan,
    ExportSpecification,
    GetDraft,
    GetPlan,
    GetRevision,
    ListPlans,
    ListRevisions,
    OpenDraft,
    PublishRevision,
    SaveDraft,
)
from planner.modules.settings.public import GetValue, SetValue
from planner.modules.workspace.public import (
    CreateProject,
    CreateWorkspace,
    GetProject,
    GetWorkspace,
    ListProjects,
    ListWorkspaces,
    RegisterHost,
    RegisterWorker,
)
from planner.orch_compat import (
    OrchCompatibilityReport,
    OrchExecResult,
    OrchInstallResult,
    detect_orch_compatibility,
    ensure_orch,
    run_orch_direct,
)
from planner.platform.config.bootstrap import load_bootstrap
from planner.platform.generated.queries import Doctor, MigrationStatus, VerifyStorage

__all__ = [
    "ArchivePlan",
    "BackendUnavailable",
    "CapabilityUnavailable",
    "Conflict",
    "CreatePlan",
    "CreatePrincipal",
    "CreateProject",
    "CreateToken",
    "CreateWorkspace",
    "Doctor",
    "EmbeddedClient",
    "ErrorCode",
    "ExportSpecification",
    "Forbidden",
    "GetDraft",
    "GetPlan",
    "GetProject",
    "GetRevision",
    "GetValue",
    "GetWorkspace",
    "GrantMembership",
    "HttpPlannerClient",
    "HttpTransport",
    "InternalError",
    "ListLessons",
    "ListPlans",
    "ListPrincipals",
    "ListProjects",
    "ListRevisions",
    "ListWorkspaces",
    "MigrationStatus",
    "NotFound",
    "OpenDraft",
    "OrchCompatibilityReport",
    "OrchExecResult",
    "OrchInstallResult",
    "OutcomeUnknown",
    "PlannerClient",
    "PlannerError",
    "PreconditionFailed",
    "PublishRevision",
    "QueryMeta",
    "RawHttpResponse",
    "RegisterHost",
    "RegisterWorker",
    "Remember",
    "RenderRunReport",
    "RevokeToken",
    "SaveDraft",
    "SearchMemory",
    "SetValue",
    "StagedBlobRef",
    "Unauthenticated",
    "ValidationFailed",
    "VerifyStorage",
    "WhoAmI",
    "connect",
    "connect_embedded",
    "detect_orch_compatibility",
    "ensure_orch",
    "run_orch_direct",
]


@contextmanager
def connect(
    *,
    profile: str | None = None,
    config: Path | None = None,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
    as_token: str | None = None,
    transport: HttpTransport | None = None,
    verify_connection: bool = True,
) -> Generator[HttpPlannerClient]:
    """Open an authenticated HTTP ``PlannerClient`` from the selected HTTP profile.

    Never falls back to an embedded/local backend when the remote server is unreachable;
    connection failures raise ``BackendUnavailable(ErrorCode.BACKEND_UNAVAILABLE)``.
    """
    eff_env = os.environ if environ is None else environ
    eff_home = home if home is not None else (Path(eff_env["HOME"]) if "HOME" in eff_env else Path.home())
    settings = load_bootstrap(str(config) if config else None, eff_env, eff_home, instance=profile)
    if settings.access_mode != "http":
        raise error_for(ErrorCode.CONFIG_INVALID, "SDK connection requires an HTTP profile")
    pinned = verified_config(settings, settings.instance_profile or "default", eff_env, lambda _: None)
    with closing(open_http_client(pinned, eff_env, as_token=as_token, transport=transport)) as client:
        if verify_connection:
            client.health_ready()
            client.ask(WhoAmI())
        yield client


@contextmanager
def connect_embedded(
    app: App | None = None,
    *,
    actor: Actor | None = None,
    surface: Surface = Surface.CLI,
) -> Generator[PlannerClient]:
    """Open an explicit in-process embedded ``PlannerClient`` (never used as HTTP fallback)."""
    owns_app = app is None
    from planner.bootstrap.composition import build_memory_app

    composed = build_memory_app() if app is None else app
    effective_actor = actor or Actor(
        principal_id=cast("Any", SYSTEM_PRINCIPAL_ID),
        kind=PrincipalKind.SERVICE,
        display_name="sdk-embedded",
    )
    try:
        yield composed.client(actor=effective_actor, surface=surface)
    finally:
        if owns_app:
            composed.close()
