"""Unit & PyO3 bridge tests for ``planner.modules.policy`` and ``orch_native.evaluate_host_policy``."""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import sys
import tomllib
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any, cast, override
from uuid import NAMESPACE_URL, UUID, uuid5

import orch_native
import pytest

from planner.adapters.memory import POLICY_REPOSITORIES
from planner.adapters.memory.access import REPOSITORIES as ACCESS_REPOSITORIES
from planner.adapters.memory.core import REPOSITORIES as CORE_REPOSITORIES
from planner.adapters.memory.uow import InMemoryBackend, MemoryRepoFactories
from planner.adapters.memory.workspace import REPOSITORIES as WORKSPACE_REPOSITORIES
from planner.application_bus.context import CommandContext, QueryContext
from planner.kernel.actor import SYSTEM_PRINCIPAL_ID, Actor, PrincipalKind
from planner.kernel.error_codes import ErrorCode
from planner.kernel.errors import CapabilityUnavailable, Conflict, Forbidden, ValidationFailed
from planner.kernel.gateways import GatewayTable
from planner.kernel.ids import PrincipalId, ProjectId, ScopeId, ToolIntentId, WorkspaceId
from planner.kernel.json_types import JsonValue
from planner.kernel.ports_uow import RequestMeta, Surface
from planner.kernel.scopes import ScopeKind, ScopeRef, ScopeRegistry
from planner.modules.access.domain.membership import Membership
from planner.modules.access.domain.principal import Principal, PrincipalState
from planner.modules.access.domain.roles import Role
from planner.modules.access.ports import MembershipRepository, PrincipalRepository
from planner.modules.policy import public as policy_public
from planner.modules.policy.application.commands import (
    approve_intent,
    deny_intent,
    expire_intents,
    propose_intent,
    record_intent_outcome,
    record_tool_decisions,
    start_intent_execution,
)
from planner.modules.policy.application.composition import builtin_profiles, compose_effective
from planner.modules.policy.application.queries import (
    check_tool_call as check_tool_call_query,
)
from planner.modules.policy.application.queries import (
    effective_permissions as effective_permissions_query,
)
from planner.modules.policy.application.queries import (
    explain_permissions as explain_permissions_query,
)
from planner.modules.policy.application.queries import (
    get_intent as get_intent_query,
)
from planner.modules.policy.application.queries import (
    list_intents as list_intents_query,
)
from planner.modules.policy.application.queries import (
    list_profiles as list_profiles_query,
)
from planner.modules.policy.domain.approval import Approval, ApprovalDecision, ApprovalId, ApprovalRequired
from planner.modules.policy.domain.calls import (
    FileDelete,
    FileRead,
    FileWrite,
    RunCommand,
    WebAccess,
)
from planner.modules.policy.domain.network import NetworkLayer, NetworkMode
from planner.modules.policy.domain.operations import (
    AccessCapability,
    OperationName,
    OperationRule,
    PathOrigin,
    StaticPathFacts,
    TaskAuthority,
)
from planner.modules.policy.domain.orch_bridge import evaluate_host_policy_raw
from planner.modules.policy.domain.paths import PathRule, ScopeRoots
from planner.modules.policy.domain.permission_set import PermissionLayer
from planner.modules.policy.domain.tool_call import Allow, Ask, Deny
from planner.modules.policy.domain.tool_intent import (
    DecisionSource,
    EffectKind,
    EnforcementMode,
    IntentState,
    RiskClass,
    ToolDecisionRecord,
    ToolIntent,
    args_digest,
    normalize_args,
)
from planner.modules.policy.generated import commands as policy_cmds
from planner.modules.policy.generated import documents as policy_docs
from planner.modules.policy.generated.commands import (
    ApproveIntent,
    DenyIntent,
    ExpireIntents,
    ProposeIntent,
    RecordIntentOutcome,
    RecordToolDecisions,
    RecordToolDecisionsRecordsItem,
    StartIntentExecution,
)
from planner.modules.policy.generated.queries import (
    CheckToolCall,
    EffectivePermissions,
    ExplainPermissions,
    GetIntent,
    ListIntents,
    ListProfiles,
)
from planner.modules.policy.module import MODULE as POLICY_MODULE
from planner.modules.policy.ports import DecisionAuditRepository
from planner.modules.workspace.domain.project import Project, ProjectState
from planner.modules.workspace.domain.slug import Slug
from planner.modules.workspace.domain.workspace import Workspace, WorkspaceState
from planner.modules.workspace.ports import ProjectRepository, WorkspaceRepository
from planner.platform.logging.logger import StructLogger
from planner.platform.schema.registry import SchemaRegistry
from planner.platform.system_entropy import SystemEntropy

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BASE_TIME = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)


class _FakeClock:
    def __init__(self, current: datetime = _BASE_TIME) -> None:
        self._now = current

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> datetime:
        self._now = self._now + delta
        return self._now


class _DeterministicIdGen:
    def __init__(self, prefix: str = "policy-test") -> None:
        self._prefix = prefix
        self._seq = 0

    def new_id(self) -> UUID:
        self._seq += 1
        return uuid5(NAMESPACE_URL, f"{self._prefix}:{self._seq}")


class _MappingConfig:
    """Minimal config reader matching ``EffectiveConfig.get``."""

    def __init__(self, values: dict[str, Any]) -> None:
        self.values = dict(values)

    def get(self, key: str) -> Any:
        return self.values.get(key)


class _PermissiveSchemas(SchemaRegistry):
    """Schema registry stub accepting policy domain event payloads in unit tests."""

    def __init__(self) -> None:
        super().__init__({})

    @override
    def get(self, urn: str) -> Mapping[str, JsonValue]:
        del urn
        return {"type": "object"}

    @override
    def require_valid(self, urn: str, payload: Any) -> None:
        del urn, payload


def _default_policy_config(**overrides: Any) -> _MappingConfig:
    base: dict[str, Any] = {
        "policy.default_profile": "workspace-contained",
        "policy.interactive.profile": "workspace-contained",
        "policy.ceiling.shell": True,
        "policy.ceiling.commands_denylist": [],
        "policy.ceiling.network": "allowlist",
        "policy.ceiling.network_allowlist": ["pypi.org", "files.pythonhosted.org"],
        "policy.ceiling.external_effects": ["git_commit", "git_push", "pr_create", "fs_write_external"],
        "policy.ceiling.isolation_profiles": ["worktree", "landlock", "container"],
        "policy.approval.required_for": ["git_push", "pr_create", "fs_write_external"],
        "policy.approval.ttl_seconds": 3600,
        "policy.approval.single_use": True,
        "policy.intents.proposal_ttl_seconds": 7200,
        "policy.restrictions": [],
        "policy.profiles": {},
        "policy.effects.risk": {
            "git_commit": "low",
            "git_push": "high",
            "pr_create": "medium",
            "fs_write_external": "high",
        },
        "policy.access_capabilities.allowed": [],
        "policy.access_capabilities.granted": [],
        "policy.task_authority.operations": [],
        "policy.host.allow_unconfined": False,
    }
    base.update(overrides)
    return _MappingConfig(base)


def _git_push_args(*, force: bool = False, refspecs: list[str] | None = None) -> dict[str, Any]:
    sha_before = "a" * 40
    sha_after = "b" * 40
    digest_hex = "sha256:" + ("c" * 64)
    return {
        "repository_id": "01900000-0000-7000-8000-000000000101",
        "remote": "origin",
        "endpoint": {
            "transport": "https",
            "hostname": "github.com",
            "effective_port": 443,
            "repository_path": "academici/planner.git",
        },
        "binding_identity": {
            "binding_id": "01900000-0000-7000-8000-000000000102",
            "host_id": "01900000-0000-7000-8000-000000000103",
            "repository_id": "01900000-0000-7000-8000-000000000101",
            "locator_digest": digest_hex,
        },
        "target_ref": "refs/heads/main",
        "before_sha": sha_before,
        "after_sha": sha_after,
        "refspecs": refspecs or ["refs/heads/main:refs/heads/main"],
        "force": force,
    }


def _git_commit_args() -> dict[str, Any]:
    return {
        "repository_id": "01900000-0000-7000-8000-000000000101",
        "branch": "refs/heads/feature/policy",
        "parent_commit": "1" * 40,
        "tree_digest": "sha256:" + ("2" * 64),
    }


def _sample_roots() -> ScopeRoots:
    return ScopeRoots(
        worktrees={"repo": "/repo"},
        materials="/materials",
        tmp="/scratch/attempt",
        home="/home/agent",
        safe_dirs=("/safe",),
        protected=("/planner_state",),
        remote_hosts=frozenset({"github.com"}),
    )


def _sample_authority(
    *,
    write_scope: tuple[PathRule, ...] | None = None,
    operations: frozenset[OperationName] = frozenset(),
    capabilities: frozenset[AccessCapability] = frozenset(),
) -> TaskAuthority:
    return TaskAuthority(
        write_scope=write_scope,
        delete_scope=(),
        operations=operations,
        capabilities=capabilities,
    )


# ---------------------------------------------------------------------------
# 1. Zero-duplication structural & manifest verification
# ---------------------------------------------------------------------------


def test_zero_python_parser_duplication_and_manifest_contract() -> None:
    policy_root = _REPO_ROOT / "src" / "planner" / "modules" / "policy"
    forbidden_duplicate_parsers = {
        "shell_scan.py",
        "shell_words.py",
        "git_guard.py",
        "rm_guard.py",
        "allowlist.py",
        "classify.py",
        "glob_overlap.py",
        "build_env.py",
        "command_classes.py",
        "repo_commands.py",
        "managed_guard.py",
        "changelog_gate.py",
        "rule_ladder.py",
    }
    present = {p.name for p in policy_root.rglob("*.py")}
    assert present.isdisjoint(forbidden_duplicate_parsers), (
        f"duplicate Python parser files found: {sorted(present & forbidden_duplicate_parsers)}"
    )

    assert POLICY_MODULE.id == "policy"
    assert POLICY_MODULE.db_schema == "planner_policy"
    assert POLICY_MODULE.depends_on == ("access", "workspace")
    assert len(POLICY_MODULE.commands) == 7
    assert len(POLICY_MODULE.queries) == 6
    assert len(POLICY_MODULE.events) == 5
    assert len(POLICY_MODULE.repository_ports) == 3
    assert len(POLICY_MODULE.gateway_ports) == 2

    pyproject = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = pyproject["project"]["dependencies"]
    assert any(dep.startswith("academici-orch") for dep in deps)


# ---------------------------------------------------------------------------
# 2. PyO3 delegation of check_tool_call to orch_native.evaluate_host_policy
# ---------------------------------------------------------------------------


def test_check_tool_call_delegates_to_orch_native_pyo3_for_shell_git_rm_and_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_eval = orch_native.evaluate_host_policy
    observed_requests: list[dict[str, Any]] = []

    def _spy(request: Mapping[str, Any]) -> dict[str, Any]:
        observed_requests.append(dict(request))
        return real_eval(request)

    monkeypatch.setattr(orch_native, "evaluate_host_policy", _spy)

    ws_perms = builtin_profiles()["workspace-contained"].permissions
    ro_perms = builtin_profiles()["read-only"].permissions
    roots = _sample_roots()
    facts = StaticPathFacts(home=roots.home)
    empty_auth = _sample_authority()

    # 1. File read inside worktree -> Allow
    d_read = policy_public.check_tool_call(
        ws_perms,
        FileRead("/repo/src/app.py"),
        roots=roots,
        facts=facts,
        authority=empty_auth,
        mode=EnforcementMode.AGENT_UNATTENDED,
    )
    assert isinstance(d_read, Allow)

    # 2. .env secret file read -> Deny (secrets capability not granted)
    d_env = policy_public.check_tool_call(
        ws_perms,
        FileRead("/repo/.env"),
        roots=roots,
        facts=facts,
        authority=empty_auth,
        mode=EnforcementMode.AGENT_UNATTENDED,
    )
    assert isinstance(d_env, Deny)
    assert d_env.code == "capability_not_granted"

    # 3. .env.example template -> Allow
    d_env_example = policy_public.check_tool_call(
        ws_perms,
        FileRead("/repo/.env.example"),
        roots=roots,
        facts=facts,
        authority=empty_auth,
        mode=EnforcementMode.AGENT_UNATTENDED,
    )
    assert isinstance(d_env_example, Allow)

    # 4. Outside scope -> Deny(path_outside_scope)
    d_outside = policy_public.check_tool_call(
        ws_perms,
        FileRead("/etc/passwd"),
        roots=roots,
        facts=facts,
        authority=empty_auth,
        mode=EnforcementMode.AGENT_UNATTENDED,
    )
    assert isinstance(d_outside, Deny)
    assert d_outside.code == "path_outside_scope"

    # 5. Protected planner state path -> Deny(path_protected)
    d_protected = policy_public.check_tool_call(
        ws_perms,
        FileWrite("/planner_state/db.sqlite"),
        roots=roots,
        facts=facts,
        authority=empty_auth,
        mode=EnforcementMode.AGENT_UNATTENDED,
    )
    assert isinstance(d_protected, Deny)
    assert d_protected.code == "path_protected"

    # 6. Empty declared write_scope blocks worktree writes
    d_empty_ws = policy_public.check_tool_call(
        ws_perms,
        FileWrite("/repo/src/out.py"),
        roots=roots,
        facts=facts,
        authority=_sample_authority(write_scope=()),
        mode=EnforcementMode.AGENT_UNATTENDED,
    )
    assert isinstance(d_empty_ws, Deny)
    assert d_empty_ws.code == "path_denied"

    # 7. rm guard via orch-policy -> Deny(rm_outside_write_scope)
    d_rm = policy_public.check_tool_call(
        ws_perms,
        RunCommand("rm -rf /etc/passwd", "/repo"),
        roots=roots,
        facts=facts,
        authority=empty_auth,
        mode=EnforcementMode.AGENT_UNATTENDED,
    )
    assert isinstance(d_rm, Deny)
    assert d_rm.code == "rm_outside_write_scope"

    # 8. git force push guard via orch-policy -> Deny(operation_denied)
    d_force = policy_public.check_tool_call(
        ws_perms,
        RunCommand("git push --force origin main", "/repo"),
        roots=roots,
        facts=facts,
        authority=empty_auth,
        mode=EnforcementMode.AGENT_UNATTENDED,
    )
    assert isinstance(d_force, Deny)
    assert d_force.code == "operation_denied"
    assert d_force.rule == "git_force_push"

    # 9. normal git push -> Deny(requires_intent)
    d_push = policy_public.check_tool_call(
        ws_perms,
        RunCommand("git push origin main", "/repo"),
        roots=roots,
        facts=facts,
        authority=empty_auth,
        mode=EnforcementMode.AGENT_UNATTENDED,
    )
    assert isinstance(d_push, Deny)
    assert d_push.code == "requires_intent"

    # 10. denylist command -> Deny(command_denied)
    d_sudo = policy_public.check_tool_call(
        ws_perms,
        RunCommand("sudo ls", "/repo"),
        roots=roots,
        facts=facts,
        authority=empty_auth,
        mode=EnforcementMode.AGENT_UNATTENDED,
    )
    assert isinstance(d_sudo, Deny)
    assert d_sudo.code == "command_denied"

    # 11. git reset --hard requires task authority
    d_reset_no_auth = policy_public.check_tool_call(
        ws_perms,
        RunCommand("git reset --hard HEAD~1", "/repo"),
        roots=roots,
        facts=facts,
        authority=empty_auth,
        mode=EnforcementMode.AGENT_UNATTENDED,
    )
    assert isinstance(d_reset_no_auth, Deny)
    assert d_reset_no_auth.code == "requires_task_authority"

    d_reset_with_auth = policy_public.check_tool_call(
        ws_perms,
        RunCommand("git reset --hard HEAD~1", "/repo"),
        roots=roots,
        facts=facts,
        authority=_sample_authority(operations=frozenset({OperationName.GIT_DISCARD})),
        mode=EnforcementMode.AGENT_UNATTENDED,
    )
    assert isinstance(d_reset_with_auth, Allow)

    # 12. read-only allowlist command -> Allow(allowlisted=True)
    d_ro_ls = policy_public.check_tool_call(
        ro_perms,
        RunCommand("ls -la", "/repo"),
        roots=roots,
        facts=facts,
        authority=empty_auth,
        mode=EnforcementMode.AGENT_UNATTENDED,
    )
    assert isinstance(d_ro_ls, Allow)
    assert d_ro_ls.allowlisted is True

    # 13. Interactive Ask vs Unattended Deny(approval_unavailable_unattended)
    d_ask_interactive = policy_public.check_tool_call(
        ws_perms,
        RunCommand("kill 1234", "/repo"),
        roots=roots,
        facts=facts,
        authority=empty_auth,
        mode=EnforcementMode.INTERACTIVE,
    )
    assert isinstance(d_ask_interactive, Ask)

    d_ask_unattended = policy_public.check_tool_call(
        ws_perms,
        RunCommand("kill 1234", "/repo"),
        roots=roots,
        facts=facts,
        authority=empty_auth,
        mode=EnforcementMode.AGENT_UNATTENDED,
    )
    assert isinstance(d_ask_unattended, Deny)
    assert d_ask_unattended.code == "approval_unavailable_unattended"

    # 14. WebAccess network allowlist
    d_net_ok = policy_public.check_tool_call(
        ws_perms,
        WebAccess("web.fetch", "https://pypi.org/simple/", None),
        roots=roots,
        facts=facts,
        authority=empty_auth,
        mode=EnforcementMode.AGENT_UNATTENDED,
    )
    assert isinstance(d_net_ok, Allow)

    d_net_deny = policy_public.check_tool_call(
        ws_perms,
        WebAccess("web.fetch", "https://evil.example.com/payload", None),
        roots=roots,
        facts=facts,
        authority=empty_auth,
        mode=EnforcementMode.AGENT_UNATTENDED,
    )
    assert isinstance(d_net_deny, Deny)
    assert d_net_deny.code == "network_denied"

    # Verify every single decision delegated through orch_native.evaluate_host_policy
    assert len(observed_requests) == 17
    assert all(req["kind"] == "tool_call" for req in observed_requests)


def test_check_tool_call_protected_path_and_custom_facts() -> None:
    ws_perms = builtin_profiles()["workspace-contained"].permissions
    roots = _sample_roots()
    empty_auth = _sample_authority()

    class _CustomFacts:
        def resolve(self, path: str, cwd: str) -> str:
            del cwd
            return "/repo/generated/managed.md" if path == "managed" else path

        def is_null_device(self, path: str) -> bool:
            return path == "/dev/null"

        def origins(self, path: str) -> frozenset[PathOrigin]:
            del path
            return frozenset({PathOrigin.OWN_UNTRACKED})

        def expand(self, pattern: str, cwd: str) -> tuple[str, ...] | None:
            del pattern, cwd
            return ()

        def deletion_entries(self, path: str) -> Iterable[str]:
            del path
            return ()

    d_managed = policy_public.check_tool_call(
        ws_perms,
        FileDelete("managed"),
        roots=roots,
        facts=_CustomFacts(),
        authority=empty_auth,
        mode=EnforcementMode.AGENT_UNATTENDED,
        protected_path=lambda p: p.endswith("/managed.md"),
    )
    assert isinstance(d_managed, Deny)
    assert d_managed.code == "path_protected"


# ---------------------------------------------------------------------------
# 3. NARROW delegation, monotonicity, and Rust-compatible ceiling denylist
# ---------------------------------------------------------------------------


def test_narrow_and_ceiling_denylist_delegate_to_orch_native_and_enforce_monotonicity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_eval = orch_native.evaluate_host_policy
    kinds_seen: list[str] = []

    def _spy(request: Mapping[str, Any]) -> dict[str, Any]:
        kinds_seen.append(str(request.get("kind")))
        return real_eval(request)

    monkeypatch.setattr(orch_native, "evaluate_host_policy", _spy)

    cfg = _default_policy_config(
        **{
            "policy.ceiling.commands_denylist": ["npm publish"],
            "policy.ceiling.external_effects": ["git_commit", "git_push"],
            "policy.approval.required_for": ["git_push"],
            "policy.restrictions": [
                {
                    "fs": {
                        "read": {
                            "deny": [{"scope": "worktree", "pattern": "secrets/**"}],
                        }
                    }
                }
            ],
        }
    )

    role_layer = PermissionLayer(
        source="role:executor",
        external_effects=frozenset({EffectKind.GIT_COMMIT}),
        effects_need_approval=frozenset({EffectKind.GIT_COMMIT}),
        network=NetworkLayer(mode=NetworkMode.NONE),
    )
    # Attempt to widen back via a later task layer — NARROW must be strictly monotonic!
    widen_attempt = PermissionLayer(
        source="task:widen-attempt",
        external_effects=frozenset({EffectKind.GIT_COMMIT, EffectKind.GIT_PUSH, EffectKind.PUBLISH}),
        effects_need_approval=frozenset(),
        network=NetworkLayer(mode=NetworkMode.ANY),
        operations={OperationName.GIT_FORCE_PUSH: OperationRule(deny=False)},
        allowed_isolation=frozenset({"none", "worktree"}),
    )

    effective = compose_effective(
        cfg,
        profile_id="workspace-contained",
        role_layer=role_layer,
        task_layer=widen_attempt,
        allow_unconfined=False,
    )

    assert "narrow" in kinds_seen
    # Monotonicity assertions
    assert effective.external_effects == frozenset({EffectKind.GIT_COMMIT})
    assert EffectKind.GIT_COMMIT in effective.effects_need_approval
    assert EffectKind.GIT_PUSH in effective.effects_need_approval
    assert effective.network.mode is NetworkMode.NONE
    assert effective.operations[OperationName.GIT_FORCE_PUSH].deny is True
    assert "none" not in effective.allowed_isolation
    assert effective.allowed_isolation == frozenset({"worktree"})

    roots = _sample_roots()
    facts = StaticPathFacts(home=roots.home)
    auth = _sample_authority()

    # Restriction layer denies secrets/**
    d_secret = policy_public.check_tool_call(
        effective,
        FileRead("/repo/secrets/token.txt"),
        roots=roots,
        facts=facts,
        authority=auth,
        mode=EnforcementMode.AGENT_UNATTENDED,
    )
    assert isinstance(d_secret, Deny)
    assert d_secret.code == "path_denied"

    # Ceiling commands_denylist pattern compiles in Rust regex & blocks "npm publish"
    d_denylist = policy_public.check_tool_call(
        effective,
        RunCommand("npm publish --access public", "/repo"),
        roots=roots,
        facts=facts,
        authority=auth,
        mode=EnforcementMode.AGENT_UNATTENDED,
    )
    assert isinstance(d_denylist, Deny)
    assert d_denylist.code == "command_denied"

    # Network narrowed to NONE blocks web.fetch & web.search
    d_web = policy_public.check_tool_call(
        effective,
        WebAccess("web.search", None, "planner policy"),
        roots=roots,
        facts=facts,
        authority=auth,
        mode=EnforcementMode.AGENT_UNATTENDED,
    )
    assert isinstance(d_web, Deny)
    assert d_web.code == "network_denied"


# ---------------------------------------------------------------------------
# 4. Hook evaluation & fail-closed behavior when orch_native is missing/errors
# ---------------------------------------------------------------------------


def test_evaluate_hook_and_fail_closed_when_orch_native_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook_decision = policy_public.evaluate_hook(
        {"event_kind": "pre_shell", "command": "git push --force origin main", "cwd": "/repo"},
        surface="lifecycle.git_guardrails",
        mode="strict",
        context={
            "git_violation": True,
            "git_reason": "GIT_FORCE_PUSH",
            "git_message": "Force push blocked.",
        },
    )
    assert hook_decision["schema_version"] == "v1"
    assert hook_decision["surface"] == "lifecycle.git_guardrails"
    assert hook_decision["verdict"] == "deny"
    assert hook_decision["reason_code"] == "GIT_FORCE_PUSH"

    # Validation error from orch_native translates to ValidationFailed(SCHEMA_INVALID)
    with pytest.raises(ValidationFailed) as val_exc:
        evaluate_host_policy_raw({"kind": "unsupported_kind"})
    assert val_exc.value.code is ErrorCode.SCHEMA_INVALID

    # Simulate missing orch_native: must fail closed with CapabilityUnavailable (zero Python fallback)
    def _missing_import(name: str, package: str | None = None) -> ModuleType:
        if name == "orch_native":
            raise ModuleNotFoundError("No module named 'orch_native'", name="orch_native")
        return importlib.import_module(name, package)

    from planner.modules.policy.domain import orch_bridge

    monkeypatch.setattr(orch_bridge, "import_module", _missing_import)
    perms = builtin_profiles()["workspace-contained"].permissions
    with pytest.raises(CapabilityUnavailable) as cap_exc:
        policy_public.check_tool_call(
            perms,
            FileRead("/repo/src/app.py"),
            roots=_sample_roots(),
            facts=StaticPathFacts(),
            authority=_sample_authority(),
            mode=EnforcementMode.AGENT_UNATTENDED,
        )
    assert cap_exc.value.code is ErrorCode.CAPABILITY_UNAVAILABLE

    with pytest.raises(CapabilityUnavailable) as narrow_cap_exc:
        policy_public.narrow(perms, PermissionLayer(source="test:fail-closed"))
    assert narrow_cap_exc.value.code is ErrorCode.CAPABILITY_UNAVAILABLE


# ---------------------------------------------------------------------------
# 5. Tool intents, human approvals, NARROW enforcement, revocation & queries
# ---------------------------------------------------------------------------


def _build_env() -> dict[str, Any]:
    clock = _FakeClock()
    ids = _DeterministicIdGen("policy-env")
    factories: MemoryRepoFactories = {
        **CORE_REPOSITORIES,
        **ACCESS_REPOSITORIES,
        **WORKSPACE_REPOSITORIES,
        **POLICY_REPOSITORIES,
    }
    backend = InMemoryBackend(
        factories=factories,
        schemas=_PermissiveSchemas(),
        subscriptions={},
        ids=ids,
        clock=clock,
    )
    uow_factory = backend.uow_factory()

    instance_id = ScopeId(ids.new_id())
    workspace_id = WorkspaceId(ids.new_id())
    project_id = ProjectId(ids.new_id())
    run_scope_id = ScopeId(ids.new_id())

    maintainer_id = PrincipalId(ids.new_id())
    member_id = PrincipalId(ids.new_id())
    worker_id = PrincipalId(ids.new_id())

    meta = RequestMeta(
        request_id=f"req_{ids.new_id().hex[:26]}",
        surface=Surface.API,
        idempotency_key=None,
        received_at=clock.now(),
    )
    with uow_factory(meta) as uow:
        scopes = uow.repo(ScopeRegistry)
        scopes.create(instance_id, ScopeKind.INSTANCE, parent=None, workspace_id=None)
        scopes.create(
            ScopeId(workspace_id),
            ScopeKind.WORKSPACE,
            parent=instance_id,
            workspace_id=workspace_id,
        )
        scopes.create(
            ScopeId(project_id),
            ScopeKind.PROJECT,
            parent=ScopeId(workspace_id),
            workspace_id=workspace_id,
        )
        scopes.create(
            run_scope_id,
            ScopeKind.RUN,
            parent=ScopeId(project_id),
            workspace_id=workspace_id,
        )

        uow.repo(WorkspaceRepository).add(
            Workspace(
                id=workspace_id,
                slug=Slug("acme"),
                title="Acme",
                state=WorkspaceState.ACTIVE,
                row_version=1,
                created_at=clock.now(),
            )
        )
        uow.repo(ProjectRepository).add(
            Project(
                id=project_id,
                workspace_id=workspace_id,
                slug=Slug("planner"),
                title="Planner",
                description="",
                state=ProjectState.ACTIVE,
                row_version=1,
                created_at=clock.now(),
            )
        )

        principals = uow.repo(PrincipalRepository)
        for pid, kind, name in (
            (maintainer_id, PrincipalKind.HUMAN, "Maintainer"),
            (member_id, PrincipalKind.HUMAN, "Member"),
            (worker_id, PrincipalKind.WORKER, "Worker-1"),
            (SYSTEM_PRINCIPAL_ID, PrincipalKind.SERVICE, "System"),
        ):
            principals.add(
                Principal(
                    id=pid,
                    kind=kind,
                    display_name=name,
                    state=PrincipalState.ACTIVE,
                    row_version=1,
                    created_at=clock.now(),
                    created_by=None,
                )
            )

        memberships = uow.repo(MembershipRepository)
        memberships.upsert(
            Membership(
                scope_id=ScopeId(workspace_id),
                principal_id=maintainer_id,
                role=Role.MAINTAINER,
                granted_by=SYSTEM_PRINCIPAL_ID,
                granted_at=clock.now(),
            )
        )
        memberships.upsert(
            Membership(
                scope_id=ScopeId(workspace_id),
                principal_id=member_id,
                role=Role.MEMBER,
                granted_by=SYSTEM_PRINCIPAL_ID,
                granted_at=clock.now(),
            )
        )
        memberships.upsert(
            Membership(
                scope_id=ScopeId(workspace_id),
                principal_id=worker_id,
                role=Role.WORKER,
                granted_by=SYSTEM_PRINCIPAL_ID,
                granted_at=clock.now(),
            )
        )
        uow.commit()

    return {
        "clock": clock,
        "ids": ids,
        "backend": backend,
        "uow_factory": uow_factory,
        "workspace_id": workspace_id,
        "project_id": project_id,
        "run_scope_id": run_scope_id,
        "maintainer": Actor(principal_id=maintainer_id, kind=PrincipalKind.HUMAN, display_name="Maintainer"),
        "member": Actor(principal_id=member_id, kind=PrincipalKind.HUMAN, display_name="Member"),
        "worker": Actor(principal_id=worker_id, kind=PrincipalKind.WORKER, display_name="Worker-1"),
        "system": Actor(principal_id=SYSTEM_PRINCIPAL_ID, kind=PrincipalKind.SERVICE, display_name="System"),
    }


def _cmd_ctx(env: dict[str, Any], actor: Actor, config: _MappingConfig) -> CommandContext:
    req_id = f"req_{env['ids'].new_id().hex[:26]}"
    return CommandContext(
        actor=actor,
        meta=RequestMeta(
            request_id=req_id,
            surface=Surface.API,
            idempotency_key=None,
            received_at=env["clock"].now(),
        ),
        scope=ScopeRef(ScopeKind.RUN, env["run_scope_id"]),
        scope_chain=(),
        clock=env["clock"],
        ids=env["ids"],
        entropy=SystemEntropy(),
        config=cast("Any", config),
        log=StructLogger("modules.policy"),
        gateways=GatewayTable(kind="control_plane_gateway", entries={}),
    )


def _qry_ctx(env: dict[str, Any], actor: Actor, config: _MappingConfig) -> QueryContext:
    req_id = f"req_{env['ids'].new_id().hex[:26]}"
    return QueryContext(
        actor=actor,
        meta=RequestMeta(
            request_id=req_id,
            surface=Surface.API,
            idempotency_key=None,
            received_at=env["clock"].now(),
        ),
        scope=ScopeRef(ScopeKind.RUN, env["run_scope_id"]),
        scope_chain=(),
        clock=env["clock"],
        config=cast("Any", config),
        log=StructLogger("modules.policy"),
        gateways=GatewayTable(kind="control_plane_gateway", entries={}),
    )


def test_tool_intents_forbidden_args_narrow_and_auto_approval() -> None:
    env = _build_env()
    uow_factory = env["uow_factory"]
    run_scope: ScopeId = env["run_scope_id"]
    worker: Actor = env["worker"]
    config = _default_policy_config()

    # 1. Forbidden push arguments -> denied(forbidden_args) immediately
    for bad_args in (
        _git_push_args(force=True),
        _git_push_args(refspecs=["+refs/heads/main:refs/heads/main"]),
        _git_push_args(refspecs=[":refs/heads/main"]),
    ):
        ctx = _cmd_ctx(env, worker, config)
        with uow_factory(ctx.meta) as uow:
            res = propose_intent.handle(
                ProposeIntent(
                    scope_id=run_scope,
                    subject_ref="attempt:1",
                    kind=policy_cmds.EffectKind.GIT_PUSH,
                    args=bad_args,
                    reason="try forbidden push",
                ),
                ctx,
                uow,
            )
            uow.commit()
        assert res.state == IntentState.DENIED.value
        assert res.needs_approval is False

    # 2. Task layer narrowing external_effects removes git_push -> denied(not_permitted)
    narrow_task_layer: policy_docs.PermissionLayerDoc = {"effects": {"allow": ["git_commit"]}}
    ctx = _cmd_ctx(env, worker, config)
    with uow_factory(ctx.meta) as uow:
        narrowed_res = propose_intent.handle(
            ProposeIntent(
                scope_id=run_scope,
                subject_ref="attempt:2",
                kind=policy_cmds.EffectKind.GIT_PUSH,
                args=_git_push_args(),
                reason="blocked by task NARROW",
                task_layer=narrow_task_layer,
            ),
            ctx,
            uow,
        )
        uow.commit()
    assert narrowed_res.state == IntentState.DENIED.value

    # 3. Auto-approval for git_commit + live invalidation when approval becomes required
    ctx = _cmd_ctx(env, worker, config)
    with uow_factory(ctx.meta) as uow:
        commit_res = propose_intent.handle(
            ProposeIntent(
                scope_id=run_scope,
                subject_ref="attempt:3",
                kind=policy_cmds.EffectKind.GIT_COMMIT,
                args=_git_commit_args(),
                reason="commit change",
            ),
            ctx,
            uow,
        )
        uow.commit()
    assert commit_res.state == IntentState.APPROVED.value
    assert commit_res.needs_approval is False

    stricter_cfg = _default_policy_config(
        **{"policy.approval.required_for": ["git_commit", "git_push", "pr_create", "fs_write_external"]}
    )
    ctx_strict = _cmd_ctx(env, worker, stricter_cfg)
    with uow_factory(ctx_strict.meta) as uow, pytest.raises(Forbidden) as auto_revoked:
        start_intent_execution.handle(
            StartIntentExecution(intent_id=commit_res.intent_id, args_digest=commit_res.args_digest),
            ctx_strict,
            uow,
        )
    assert auto_revoked.value.code is ErrorCode.APPROVAL_MISMATCH
    assert auto_revoked.value.details is not None
    assert auto_revoked.value.details["reason"] == "auto_approval_not_current"


def test_tool_intents_human_approval_gate_rbac_digest_and_cas() -> None:
    env = _build_env()
    uow_factory = env["uow_factory"]
    run_scope: ScopeId = env["run_scope_id"]
    maintainer: Actor = env["maintainer"]
    member: Actor = env["member"]
    worker: Actor = env["worker"]
    config = _default_policy_config()

    # Propose git_push -> proposed, deduplicated on repeat
    ctx = _cmd_ctx(env, worker, config)
    with uow_factory(ctx.meta) as uow:
        push_res = propose_intent.handle(
            ProposeIntent(
                scope_id=run_scope,
                subject_ref="attempt:4",
                kind=policy_cmds.EffectKind.GIT_PUSH,
                args=_git_push_args(),
                reason="push release branch",
            ),
            ctx,
            uow,
        )
        push_dup = propose_intent.handle(
            ProposeIntent(
                scope_id=run_scope,
                subject_ref="attempt:4",
                kind=policy_cmds.EffectKind.GIT_PUSH,
                args=_git_push_args(),
                reason="push release branch",
            ),
            ctx,
            uow,
        )
        uow.commit()
    assert push_res.state == IntentState.PROPOSED.value
    assert push_res.needs_approval is True
    assert push_dup.intent_id == push_res.intent_id

    # Starting before human approval -> ApprovalRequired
    with uow_factory(ctx.meta) as uow, pytest.raises(ApprovalRequired):
        start_intent_execution.handle(
            StartIntentExecution(intent_id=push_res.intent_id, args_digest=push_res.args_digest),
            ctx,
            uow,
        )

    # Human gate, RBAC, digest binding, and optimistic CAS on approve_intent
    ctx_worker = _cmd_ctx(env, worker, config)
    with uow_factory(ctx_worker.meta) as uow, pytest.raises(Forbidden) as gate_err:
        approve_intent.handle(
            ApproveIntent(
                intent_id=push_res.intent_id, expected_row_version=1, args_digest=push_res.args_digest
            ),
            ctx_worker,
            uow,
        )
    assert gate_err.value.details is not None
    assert gate_err.value.details["reason"] == "human_gate"

    ctx_member = _cmd_ctx(env, member, config)
    with uow_factory(ctx_member.meta) as uow, pytest.raises(Forbidden) as rbac_err:
        approve_intent.handle(
            ApproveIntent(
                intent_id=push_res.intent_id, expected_row_version=1, args_digest=push_res.args_digest
            ),
            ctx_member,
            uow,
        )
    assert rbac_err.value.code is ErrorCode.FORBIDDEN

    ctx_maint = _cmd_ctx(env, maintainer, config)
    with uow_factory(ctx_maint.meta) as uow, pytest.raises(Forbidden) as bad_digest:
        approve_intent.handle(
            ApproveIntent(
                intent_id=push_res.intent_id, expected_row_version=1, args_digest="sha256:" + ("0" * 64)
            ),
            ctx_maint,
            uow,
        )
    assert bad_digest.value.code is ErrorCode.APPROVAL_MISMATCH

    with uow_factory(ctx_maint.meta) as uow, pytest.raises(Conflict) as bad_ver:
        approve_intent.handle(
            ApproveIntent(
                intent_id=push_res.intent_id, expected_row_version=99, args_digest=push_res.args_digest
            ),
            ctx_maint,
            uow,
        )
    assert bad_ver.value.code is ErrorCode.VERSION_CONFLICT

    with uow_factory(ctx_maint.meta) as uow:
        approved_res = approve_intent.handle(
            ApproveIntent(
                intent_id=push_res.intent_id,
                expected_row_version=1,
                args_digest=push_res.args_digest,
                ttl_seconds=999999,
                reason="reviewed diff and target ref",
            ),
            ctx_maint,
            uow,
        )
        uow.commit()
    assert approved_res.state == IntentState.APPROVED.value


def test_tool_intents_live_revocation_single_use_and_outcome() -> None:
    env = _build_env()
    uow_factory = env["uow_factory"]
    run_scope: ScopeId = env["run_scope_id"]
    workspace_id: WorkspaceId = env["workspace_id"]
    maintainer: Actor = env["maintainer"]
    worker: Actor = env["worker"]
    config = _default_policy_config()

    ctx_start = _cmd_ctx(env, worker, config)
    ctx_maint = _cmd_ctx(env, maintainer, config)
    with uow_factory(ctx_start.meta) as uow:
        push_res = propose_intent.handle(
            ProposeIntent(
                scope_id=run_scope,
                subject_ref="attempt:4b",
                kind=policy_cmds.EffectKind.GIT_PUSH,
                args=_git_push_args(),
                reason="push release branch",
            ),
            ctx_start,
            uow,
        )
        uow.commit()

    with uow_factory(ctx_maint.meta) as uow:
        approved_res = approve_intent.handle(
            ApproveIntent(
                intent_id=push_res.intent_id,
                expected_row_version=1,
                args_digest=push_res.args_digest,
                ttl_seconds=999999,
                reason="reviewed diff and target ref",
            ),
            ctx_maint,
            uow,
        )
        uow.commit()

    # Live ceiling revocation refuses execution immediately
    revoked_cfg = _default_policy_config(**{"policy.ceiling.external_effects": ["git_commit"]})
    ctx_revoked = _cmd_ctx(env, worker, revoked_cfg)
    with uow_factory(ctx_revoked.meta) as uow, pytest.raises(Forbidden) as ceiling_rev:
        start_intent_execution.handle(
            StartIntentExecution(intent_id=push_res.intent_id, args_digest=push_res.args_digest),
            ctx_revoked,
            uow,
        )
    assert ceiling_rev.value.details is not None
    assert ceiling_rev.value.details["reason"] == "revoked"

    # Live approver revocation refuses execution immediately
    with uow_factory(ctx_maint.meta) as uow:
        uow.repo(MembershipRepository).delete(ScopeId(workspace_id), maintainer.principal_id)
        uow.commit()
    with uow_factory(ctx_start.meta) as uow, pytest.raises(Forbidden) as auth_rev:
        start_intent_execution.handle(
            StartIntentExecution(intent_id=push_res.intent_id, args_digest=push_res.args_digest),
            ctx_start,
            uow,
        )
    assert auth_rev.value.details is not None
    assert auth_rev.value.details["reason"] == "approval_authority_revoked"

    # Restore approver role and start execution -> executing, single-use spent
    with uow_factory(ctx_maint.meta) as uow:
        uow.repo(MembershipRepository).upsert(
            Membership(
                scope_id=ScopeId(workspace_id),
                principal_id=maintainer.principal_id,
                role=Role.MAINTAINER,
                granted_by=SYSTEM_PRINCIPAL_ID,
                granted_at=env["clock"].now(),
            )
        )
        uow.commit()

    with uow_factory(ctx_start.meta) as uow:
        started_res = start_intent_execution.handle(
            StartIntentExecution(intent_id=push_res.intent_id, args_digest=push_res.args_digest),
            ctx_start,
            uow,
        )
        uow.commit()
    assert started_res.state == IntentState.EXECUTING.value
    assert started_res.approval_id == approved_res.approval_id

    # Second start refused (already executing / approval spent)
    with uow_factory(ctx_start.meta) as uow, pytest.raises(Forbidden) as second_start:
        start_intent_execution.handle(
            StartIntentExecution(intent_id=push_res.intent_id, args_digest=push_res.args_digest),
            ctx_start,
            uow,
        )
    assert second_start.value.code is ErrorCode.APPROVAL_MISMATCH

    # Outcome recording: executing -> outcome_unknown -> succeeded + idempotent replay
    with uow_factory(ctx_start.meta) as uow:
        unk_res = record_intent_outcome.handle(
            RecordIntentOutcome(
                intent_id=push_res.intent_id, outcome="outcome_unknown", receipt={"status": "timeout"}
            ),
            ctx_start,
            uow,
        )
        ok_res = record_intent_outcome.handle(
            RecordIntentOutcome(
                intent_id=push_res.intent_id, outcome="succeeded", receipt={"pushed_sha": "b" * 40}
            ),
            ctx_start,
            uow,
        )
        replay_res = record_intent_outcome.handle(
            RecordIntentOutcome(
                intent_id=push_res.intent_id, outcome="succeeded", receipt={"pushed_sha": "b" * 40}
            ),
            ctx_start,
            uow,
        )
        uow.commit()
    assert unk_res.state == IntentState.OUTCOME_UNKNOWN.value
    assert ok_res.state == IntentState.SUCCEEDED.value
    assert replay_res.state == IntentState.SUCCEEDED.value


def test_tool_intents_deny_expire_and_policy_queries() -> None:
    env = _build_env()
    uow_factory = env["uow_factory"]
    run_scope: ScopeId = env["run_scope_id"]
    workspace_id: WorkspaceId = env["workspace_id"]
    maintainer: Actor = env["maintainer"]
    worker: Actor = env["worker"]
    config = _default_policy_config()
    narrow_task_layer: policy_docs.PermissionLayerDoc = {"effects": {"allow": ["git_commit"]}}

    ctx_start = _cmd_ctx(env, worker, config)
    ctx_maint = _cmd_ctx(env, maintainer, config)
    with uow_factory(ctx_start.meta) as uow:
        to_deny = propose_intent.handle(
            ProposeIntent(
                scope_id=run_scope,
                subject_ref="attempt:5",
                kind=policy_cmds.EffectKind.PR_CREATE,
                args={
                    "repository_id": "01900000-0000-7000-8000-000000000101",
                    "endpoint": {
                        "transport": "https",
                        "hostname": "github.com",
                        "effective_port": 443,
                        "repository_path": "academici/planner.git",
                    },
                    "binding_identity": {
                        "binding_id": "01900000-0000-7000-8000-000000000102",
                        "host_id": "01900000-0000-7000-8000-000000000103",
                        "repository_id": "01900000-0000-7000-8000-000000000101",
                        "locator_digest": "sha256:" + ("d" * 64),
                    },
                    "base": "main",
                    "head": "feat/x",
                    "title_digest": "sha256:" + ("e" * 64),
                    "body_digest": "sha256:" + ("f" * 64),
                },
                reason="open PR",
            ),
            ctx_start,
            uow,
        )
        not_allowed = propose_intent.handle(
            ProposeIntent(
                scope_id=run_scope,
                subject_ref="attempt:6",
                kind=policy_cmds.EffectKind.MESSAGE,
                args={"channel": "ops", "body_digest": "sha256:" + ("1" * 64), "recipients": ["alice"]},
                reason="notify",
            ),
            ctx_start,
            uow,
        )
        will_expire = propose_intent.handle(
            ProposeIntent(
                scope_id=run_scope,
                subject_ref="attempt:7",
                kind=policy_cmds.EffectKind.GIT_PUSH,
                args=_git_push_args(),
                reason="delayed push",
            ),
            ctx_start,
            uow,
        )
        uow.commit()
    assert not_allowed.state == IntentState.DENIED.value

    with uow_factory(ctx_maint.meta) as uow:
        denied_res = deny_intent.handle(
            DenyIntent(intent_id=to_deny.intent_id, expected_row_version=1, reason="not ready"),
            ctx_maint,
            uow,
        )
        uow.commit()
    assert denied_res.state == IntentState.DENIED.value

    env["clock"].advance(timedelta(hours=3))
    ctx_sys = _cmd_ctx(env, env["system"], config)
    with uow_factory(ctx_sys.meta) as uow:
        exp_res = expire_intents.handle(ExpireIntents(limit=50), ctx_sys, uow)
        uow.commit()
    assert exp_res.expired == 1

    # Queries: get_intent, list_intents, list_profiles, effective, explain, check_tool_call
    qctx = _qry_ctx(env, maintainer, config)
    with uow_factory(qctx.meta, readonly=True) as uow:
        got = get_intent_query.handle(
            GetIntent(intent_id=to_deny.intent_id, include_approval_binding=True), qctx, uow
        )
        assert got.state == IntentState.DENIED.value
        assert got.effect_id == to_deny.intent_id
        assert len(got.approvals) == 1

        page1 = list_intents_query.handle(ListIntents(workspace_id=workspace_id, limit=2), qctx, uow)
        assert len(page1.items) == 2
        assert page1.next_cursor is not None
        page2 = list_intents_query.handle(
            ListIntents(workspace_id=workspace_id, after=page1.next_cursor, limit=20), qctx, uow
        )
        assert len(page2.items) == 1
        assert {i.intent_id for i in page1.items}.isdisjoint({i.intent_id for i in page2.items})
        assert will_expire.intent_id in {i.intent_id for i in (*page1.items, *page2.items)}

        profiles = list_profiles_query.handle(ListProfiles(), qctx, uow)
        assert {p.id for p in profiles.profiles} == {
            "workspace-contained",
            "read-only",
            "trusted-full-access",
        }

        eff_view = effective_permissions_query.handle(
            EffectivePermissions(scope_id=run_scope, profile_id="workspace-contained"), qctx, uow
        )
        assert eff_view.permissions.digest.startswith("sha256:")

        exp_view = explain_permissions_query.handle(
            ExplainPermissions(
                scope_id=run_scope,
                profile_id="workspace-contained",
                task_layer=narrow_task_layer,
            ),
            qctx,
            uow,
        )
        by_field = {item.field: item for item in exp_view.items}
        assert "task" in by_field["external_effects"].contributed_by

        call_view = check_tool_call_query.handle(
            CheckToolCall(
                scope_id=run_scope,
                profile_id="workspace-contained",
                call=policy_docs.ToolCallVariant5(
                    tool="shell.run", command="rm -rf /etc/passwd", cwd="/repo"
                ),
                roots=policy_docs.ScopeRoots(
                    worktrees={"repo": "/repo"},
                    materials=None,
                    tmp=None,
                    home=None,
                    safe_dirs=(),
                    protected=(),
                    remote_hosts=(),
                ),
                observed_origins={},
                mode="agent_unattended",
            ),
            qctx,
            uow,
        )
        assert call_view.outcome == "deny"
        assert call_view.code == "rm_outside_write_scope"


# ---------------------------------------------------------------------------
# 6. Decision audit validation, worker provenance, and scope/operation filtering
# ---------------------------------------------------------------------------


def test_decision_audit_validation_worker_provenance_and_filtering() -> None:
    env = _build_env()
    uow_factory = env["uow_factory"]
    run_scope: ScopeId = env["run_scope_id"]
    maintainer: Actor = env["maintainer"]
    worker: Actor = env["worker"]
    config = _default_policy_config()

    # Worker records allow + deny decisions
    ctx_w = _cmd_ctx(env, worker, config)
    with uow_factory(ctx_w.meta) as uow:
        res = record_tool_decisions.handle(
            RecordToolDecisions(
                scope_id=run_scope,
                records=(
                    RecordToolDecisionsRecordsItem(
                        source="worker",
                        at=env["clock"].now(),
                        tool="fs.read",
                        call_summary="/repo/src/app.py",
                        outcome="allow",
                        code=None,
                        rule=None,
                        operation=None,
                    ),
                    RecordToolDecisionsRecordsItem(
                        source="worker",
                        at=env["clock"].now() + timedelta(seconds=1),
                        tool="shell.run",
                        call_summary="rm -rf /etc/passwd",
                        outcome="deny",
                        code="rm_outside_write_scope",
                        rule="C4",
                        operation="delete_tracked",
                    ),
                ),
            ),
            ctx_w,
            uow,
        )
        uow.commit()
    assert res.recorded == 2

    # Human cannot spoof source="worker"
    ctx_h = _cmd_ctx(env, maintainer, config)
    with uow_factory(ctx_h.meta) as uow, pytest.raises(Forbidden) as spoof_err:
        record_tool_decisions.handle(
            RecordToolDecisions(
                scope_id=run_scope,
                records=(
                    RecordToolDecisionsRecordsItem(
                        source="worker",
                        at=env["clock"].now(),
                        tool="shell.run",
                        call_summary="ls",
                        outcome="allow",
                        code=None,
                        rule=None,
                        operation=None,
                    ),
                ),
            ),
            ctx_h,
            uow,
        )
    assert spoof_err.value.details is not None
    assert spoof_err.value.details["reason"] == "source_not_worker"

    # Deny without code or allow with code -> SCHEMA_INVALID
    with uow_factory(ctx_h.meta) as uow, pytest.raises(ValidationFailed) as deny_no_code:
        record_tool_decisions.handle(
            RecordToolDecisions(
                scope_id=run_scope,
                records=(
                    RecordToolDecisionsRecordsItem(
                        source="hook",
                        at=env["clock"].now(),
                        tool="shell.run",
                        call_summary="sudo rm",
                        outcome="deny",
                        code=None,
                        rule=None,
                        operation=None,
                    ),
                ),
            ),
            ctx_h,
            uow,
        )
    assert deny_no_code.value.code is ErrorCode.SCHEMA_INVALID

    with uow_factory(ctx_h.meta) as uow, pytest.raises(ValidationFailed) as bad_code:
        record_tool_decisions.handle(
            RecordToolDecisions(
                scope_id=run_scope,
                records=(
                    RecordToolDecisionsRecordsItem(
                        source="hook",
                        at=env["clock"].now(),
                        tool="shell.run",
                        call_summary="sudo rm",
                        outcome="deny",
                        code="not_a_real_code",
                        rule=None,
                        operation=None,
                    ),
                ),
            ),
            ctx_h,
            uow,
        )
    assert bad_code.value.code is ErrorCode.SCHEMA_INVALID

    # Query DecisionAuditRepository by scope and operation
    with uow_factory(ctx_h.meta, readonly=True) as uow:
        audit_repo = uow.repo(DecisionAuditRepository)
        all_rows = audit_repo.for_scope(run_scope)
        assert len(all_rows) == 2
        del_rows = audit_repo.for_scope(run_scope, operation="delete_tracked")
        assert len(del_rows) == 1
        assert del_rows[0].code == "rm_outside_write_scope"
        assert del_rows[0].source is DecisionSource.WORKER


# ---------------------------------------------------------------------------
# 7. PostgreSQL policy adapters SQL & row-mapping verification (offline)
# ---------------------------------------------------------------------------


def test_postgres_policy_adapters_sql_and_row_mapping_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    if importlib.util.find_spec("psycopg") is None:

        class _StubJsonb:
            def __init__(self, obj: object, dumps: Any = json.dumps) -> None:
                self.obj = obj
                self.dumps = dumps

        psycopg_mod = ModuleType("psycopg")
        psycopg_types = ModuleType("psycopg.types")
        psycopg_types_json = ModuleType("psycopg.types.json")
        psycopg_errors = ModuleType("psycopg.errors")
        psycopg_pool = ModuleType("psycopg_pool")

        cast("Any", psycopg_mod).Connection = object
        cast("Any", psycopg_mod).Cursor = object
        cast("Any", psycopg_mod).Error = Exception
        cast("Any", psycopg_mod).OperationalError = Exception
        cast("Any", psycopg_types_json).Jsonb = _StubJsonb
        cast("Any", psycopg_types).json = psycopg_types_json
        cast("Any", psycopg_errors).Diagnostic = object
        cast("Any", psycopg_mod).types = psycopg_types
        cast("Any", psycopg_mod).errors = psycopg_errors
        cast("Any", psycopg_pool).PoolTimeout = Exception

        for name, mod in (
            ("psycopg", psycopg_mod),
            ("psycopg.types", psycopg_types),
            ("psycopg.types.json", psycopg_types_json),
            ("psycopg.errors", psycopg_errors),
            ("psycopg_pool", psycopg_pool),
        ):
            monkeypatch.setitem(sys.modules, name, mod)
        for stale in list(sys.modules):
            if stale.startswith("planner.adapters.postgres"):
                monkeypatch.delitem(sys.modules, stale, raising=False)

    from planner.adapters.postgres.policy import (
        REPOSITORIES as PG_POLICY_REPOSITORIES,
    )
    from planner.adapters.postgres.policy import (
        PostgresApprovalRepository,
        PostgresDecisionAuditRepository,
        PostgresToolIntentRepository,
    )

    assert len(PG_POLICY_REPOSITORIES) == 3

    ids = _DeterministicIdGen("pg-policy")
    ws_id = WorkspaceId(ids.new_id())
    scope_id = ScopeId(ids.new_id())
    actor_id = PrincipalId(ids.new_id())
    intent_id = ToolIntentId(ids.new_id())
    approval_id = ApprovalId(ids.new_id())
    norm = normalize_args(EffectKind.GIT_COMMIT, _git_commit_args())
    digest = args_digest(EffectKind.GIT_COMMIT, norm)

    intent = ToolIntent(
        id=intent_id,
        workspace_id=ws_id,
        scope_id=scope_id,
        subject_ref="attempt:pg",
        actor_id=actor_id,
        kind=EffectKind.GIT_COMMIT,
        normalized_args=norm,
        args_digest=digest,
        risk=RiskClass.LOW,
        reason="commit",
        state=IntentState.PROPOSED,
        denied_reason=None,
        created_at=_BASE_TIME,
        expires_at=_BASE_TIME + timedelta(hours=1),
        row_version=1,
    )
    approval = Approval(
        id=approval_id,
        intent_id=intent_id,
        approver_id=actor_id,
        decision=ApprovalDecision.APPROVE,
        args_digest=digest,
        single_use=True,
        expires_at=_BASE_TIME + timedelta(hours=1),
        used_at=None,
        reason="ok",
        created_at=_BASE_TIME,
    )
    audit_row = ToolDecisionRecord(
        id=ids.new_id(),
        workspace_id=ws_id,
        scope_id=scope_id,
        principal_id=actor_id,
        source=DecisionSource.HOOK,
        at=_BASE_TIME,
        tool="shell.run",
        call_summary="git status",
        outcome="allow",
        code=None,
        rule=None,
        operation=None,
        recorded_at=_BASE_TIME,
    )

    executed_sql: list[str] = []

    class _Cursor:
        def __init__(self, rows: list[tuple[Any, ...]]) -> None:
            self._rows = rows

        def fetchone(self) -> tuple[Any, ...] | None:
            return self._rows[0] if self._rows else None

        def fetchall(self) -> list[tuple[Any, ...]]:
            return list(self._rows)

        def executemany(self, query: str, rows: list[tuple[Any, ...]]) -> None:
            executed_sql.append(query)
            assert len(rows) == 1

        def __enter__(self) -> _Cursor:
            return self

        def __exit__(self, *args: object) -> None:
            del args

    class _FakeConn:
        def execute(self, query: str, params: Any = None) -> _Cursor:
            del params
            executed_sql.append(query)
            if "INSERT INTO planner_policy.tool_intents" in query:
                return _Cursor([(intent.id,)])
            if "INSERT INTO planner_policy.approvals" in query:
                return _Cursor([(approval.id,)])
            if "UPDATE planner_policy.approvals SET used_at" in query:
                return _Cursor([(approval.id,)])
            if "FROM planner_policy.tool_intents" in query:
                return _Cursor(
                    [
                        (
                            intent.id,
                            intent.workspace_id,
                            intent.scope_id,
                            intent.subject_ref,
                            intent.actor_id,
                            intent.kind.value,
                            dict(intent.normalized_args),
                            intent.args_digest,
                            intent.risk.value,
                            intent.reason,
                            intent.state.value,
                            intent.denied_reason,
                            intent.created_at,
                            intent.expires_at,
                            intent.row_version,
                            intent.receipt,
                        )
                    ]
                )
            if "FROM planner_policy.approvals" in query:
                return _Cursor(
                    [
                        (
                            approval.id,
                            approval.intent_id,
                            approval.approver_id,
                            approval.decision.value,
                            approval.args_digest,
                            approval.single_use,
                            approval.expires_at,
                            approval.used_at,
                            approval.reason,
                            approval.created_at,
                        )
                    ]
                )
            if "FROM planner_policy.decision_audit" in query:
                return _Cursor(
                    [
                        (
                            audit_row.id,
                            audit_row.workspace_id,
                            audit_row.scope_id,
                            audit_row.principal_id,
                            audit_row.source.value,
                            audit_row.at,
                            audit_row.tool,
                            audit_row.call_summary,
                            audit_row.outcome,
                            audit_row.code,
                            audit_row.rule,
                            audit_row.operation,
                            audit_row.recorded_at,
                        )
                    ]
                )
            return _Cursor([])

        def cursor(self) -> _Cursor:
            return _Cursor([])

    conn = cast("Any", _FakeConn())
    intent_repo = PostgresToolIntentRepository(conn, clock=_FakeClock())
    intent_repo.add(intent)
    loaded = intent_repo.get(intent.id)
    assert loaded.args_digest == digest
    assert loaded.kind is EffectKind.GIT_COMMIT

    approval_repo = PostgresApprovalRepository(conn)
    approval_repo.add(approval)
    loaded_approvals = approval_repo.for_intent(intent.id)
    assert len(loaded_approvals) == 1
    assert loaded_approvals[0].id == approval.id
    approval_repo.mark_used(approval.id, _BASE_TIME)

    audit_repo = PostgresDecisionAuditRepository(conn)
    audit_repo.add_many([audit_row])
    loaded_audit = audit_repo.for_scope(scope_id)
    assert len(loaded_audit) == 1
    assert loaded_audit[0].tool == "shell.run"

    assert all("planner_policy." in q for q in executed_sql)
    assert all("skm_policy." not in q for q in executed_sql)
    assert hashlib.sha256(digest.encode()).hexdigest()
