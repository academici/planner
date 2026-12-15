"""Application services and bus handlers of the runtimes module."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import NotFound
from planner.kernel.ids import HostId, ProjectId, WorkspaceId
from planner.kernel.ports_uow import UnitOfWork
from planner.modules.runtimes.domain.capability import (
    Capability,
    CapabilityStatus,
    CapabilityVerificationRecord,
    RuntimeCapabilities,
)
from planner.modules.runtimes.domain.catalog import (
    HostRouting,
    ModelCatalog,
    RouteConfig,
)
from planner.modules.runtimes.domain.events import (
    CapabilityVerificationRecorded,
    HostRuntimesRecorded,
)
from planner.modules.runtimes.domain.host_registry import (
    HostModelAvailability,
    HostRuntimeRecord,
    ProjectRuntimePolicy,
)
from planner.modules.runtimes.domain.orch_bridge import RouteDecision, RouteRequest, route_role
from planner.modules.runtimes.ports import (
    CapabilityVerificationRepository,
    HostRuntimeRepository,
    ModelCatalogRepository,
    ProjectRuntimePolicyRepository,
)

__all__ = [
    "explain_routing",
    "get_host_capabilities",
    "list_host_runtimes",
    "record_capability_verification",
    "record_host_runtimes",
    "set_project_runtime_policy",
]


def record_host_runtimes(
    uow: UnitOfWork,
    *,
    workspace_id: WorkspaceId,
    host_id: HostId,
    records: Sequence[HostRuntimeRecord],
    model_availability: Sequence[HostModelAvailability] = (),
) -> tuple[HostRuntimeRecord, ...]:
    """Persist host runtime installations and optional offered model availability."""
    repo = uow.repo(HostRuntimeRepository)
    repo.upsert_many(records)
    if model_availability:
        repo.set_model_availability(model_availability)
    uow.record(
        HostRuntimesRecorded(
            workspace_id=workspace_id,
            host_id=host_id,
            runtime_ids=tuple(sorted({item.runtime_id for item in records})),
        )
    )
    return repo.for_host(workspace_id, host_id)


def record_capability_verification(  # noqa: PLR0913 - explicit verification record fields
    uow: UnitOfWork,
    *,
    verification_id: UUID,
    workspace_id: WorkspaceId,
    host_id: HostId,
    runtime_id: str,
    adapter_version: str,
    capability: Capability,
    status: CapabilityStatus,
    verified_at: datetime,
    evidence_digest: str | None = None,
    details: Mapping[str, Any] = {},
) -> CapabilityVerificationRecord:
    """Persist one host-reported runtime capability verification."""
    record = CapabilityVerificationRecord(
        id=verification_id,
        workspace_id=workspace_id,
        host_id=host_id,
        runtime_id=runtime_id,
        adapter_version=adapter_version,
        capability=capability,
        status=status,
        verified_at=verified_at,
        evidence_digest=evidence_digest,
        details=details,
    )
    uow.repo(CapabilityVerificationRepository).record(record)
    uow.record(
        CapabilityVerificationRecorded(
            verification_id=record.id,
            workspace_id=workspace_id,
            host_id=host_id,
            runtime_id=runtime_id,
            capability=capability.value,
            status=status.value,
        )
    )
    return record


def set_project_runtime_policy(
    uow: UnitOfWork,
    policy: ProjectRuntimePolicy,
) -> ProjectRuntimePolicy:
    """Store project-scoped allowed runtimes and required capabilities."""
    uow.repo(ProjectRuntimePolicyRepository).save(policy)
    return policy


def list_host_runtimes(
    uow: UnitOfWork,
    *,
    workspace_id: WorkspaceId,
    host_id: HostId | None = None,
) -> tuple[HostRuntimeRecord, ...]:
    repo = uow.repo(HostRuntimeRepository)
    if host_id is not None:
        return repo.for_host(workspace_id, host_id)
    return repo.list_workspace(workspace_id)


def get_host_capabilities(
    uow: UnitOfWork,
    *,
    workspace_id: WorkspaceId,
    host_id: HostId,
) -> dict[str, RuntimeCapabilities]:
    """Assemble verified ``RuntimeCapabilities`` per runtime registered on ``host_id``."""
    host_repo = uow.repo(HostRuntimeRepository)
    ver_repo = uow.repo(CapabilityVerificationRepository)
    runtimes = host_repo.for_host(workspace_id, host_id)
    out: dict[str, RuntimeCapabilities] = {}
    for rt in runtimes:
        verifications = ver_repo.for_host_runtime(
            workspace_id, host_id, rt.runtime_id, adapter_version=rt.adapter_version
        )
        cap_map: dict[Capability, CapabilityStatus] = {}
        for cap_name in rt.capabilities:
            try:
                cap_map[Capability(cap_name)] = CapabilityStatus.NATIVE
            except ValueError:
                continue
        matching_verifications = [ver for ver in verifications if ver.adapter_version == rt.adapter_version]
        matching_verifications.sort(key=lambda ver: (ver.verified_at, str(ver.id)))
        for ver in matching_verifications:
            cap_map[ver.capability] = ver.status
        out[rt.runtime_id] = RuntimeCapabilities(
            runtime_id=rt.runtime_id,
            adapter_version=rt.adapter_version,
            records=cap_map,
        )
    return out


def explain_routing(
    uow: UnitOfWork,
    *,
    workspace_id: WorkspaceId,
    project_id: ProjectId,
    host_id: HostId,
    request: RouteRequest,
    catalog_override: ModelCatalog | None = None,
    config_override: RouteConfig | None = None,
) -> RouteDecision:
    """Resolve role routing strictly via ``orch_native.route_role`` using project + host registry state."""
    catalog = catalog_override or uow.repo(ModelCatalogRepository).get_active(workspace_id)
    if catalog is None:
        raise NotFound(
            ErrorCode.NOT_FOUND,
            "active model catalog not found for workspace",
            details={"kind": "model_catalog", "workspace_id": str(workspace_id)},
        )
    host_runtimes = uow.repo(HostRuntimeRepository).for_host(workspace_id, host_id)
    installations = {rt.runtime_id: rt.to_installation() for rt in host_runtimes}
    capabilities = get_host_capabilities(uow, workspace_id=workspace_id, host_id=host_id)
    registered = tuple(sorted(installations.keys()))

    policy = uow.repo(ProjectRuntimePolicyRepository).get(project_id)
    if config_override is not None:
        config = config_override
    elif policy is not None:
        config = policy.to_route_config()
    else:
        config = RouteConfig(allowed=registered, preference=registered)

    effective_caps = set(request.required_capabilities)
    if policy is not None:
        effective_caps.update(policy.required_capabilities)
    effective_request = RouteRequest(
        role=request.role,
        required_capabilities=frozenset(effective_caps),
        optional_capabilities=request.optional_capabilities,
        model_class=request.model_class,
        effort=request.effort,
        explicit_runtime=request.explicit_runtime,
        explicit_model=request.explicit_model,
        host_id=request.host_id or str(host_id),
        admission=request.admission,
        config_mode=request.config_mode,
        excluded_routes=request.excluded_routes,
        network_read_only=request.network_read_only,
        policy_profile=request.policy_profile,
    )

    avail = uow.repo(HostRuntimeRepository).model_availability_for_host(workspace_id, host_id)
    host_routing: HostRouting | None = None
    if avail:
        offers = tuple(item.to_route_key() for item in avail if item.available)
        host_routing = HostRouting(offers=offers)

    return route_role(
        request=effective_request,
        config=config,
        catalog=catalog,
        capabilities=capabilities,
        installations=installations,
        registered=registered,
        host=host_routing,
    )
