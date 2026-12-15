"""Domain events of the execution module."""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar, override
from uuid import UUID

from planner.kernel.events import DomainEvent
from planner.kernel.ids import AttemptId, RunId, TaskId, WorkspaceId
from planner.kernel.json_types import JsonObject

__all__ = [
    "EVENT_TYPES",
    "DecisionAnswered",
    "DecisionRequested",
    "LeaseExpired",
    "PlanAccepted",
    "ResultCarriedForward",
    "RunStarted",
    "RunTimedOut",
    "StageResultRecorded",
    "StageStarted",
    "TaskAdvanced",
    "TaskAssigned",
    "TaskStalled",
]

EVENT_TYPES = (
    "urn:planner:execution:event:run-started:v1",
    "urn:planner:execution:event:task-assigned:v1",
    "urn:planner:execution:event:stage-started:v1",
    "urn:planner:execution:event:stage-result-recorded:v1",
    "urn:planner:execution:event:task-advanced:v1",
    "urn:planner:execution:event:lease-expired:v1",
    "urn:planner:execution:event:task-stalled:v1",
    "urn:planner:execution:event:run-timed-out:v1",
    "urn:planner:execution:event:decision-requested:v1",
    "urn:planner:execution:event:decision-answered:v1",
    "urn:planner:execution:event:plan-accepted:v1",
    "urn:planner:execution:event:result-carried-forward:v1",
)


@dataclass(frozen=True, slots=True)
class RunStarted(DomainEvent):
    event_type: ClassVar[str] = "urn:planner:execution:event:run-started:v1"
    stream_kind: ClassVar[str] = "run"

    run_id: RunId
    workspace_id: WorkspaceId
    kind: str
    spec_digest: str

    @override
    def stream_id(self) -> UUID:
        return self.run_id

    @override
    def scope_workspace_id(self) -> WorkspaceId | None:
        return self.workspace_id

    @override
    def payload(self) -> JsonObject:
        return {
            "run_id": str(self.run_id),
            "kind": self.kind,
            "spec_digest": self.spec_digest,
        }


@dataclass(frozen=True, slots=True)
class TaskAssigned(DomainEvent):
    event_type: ClassVar[str] = "urn:planner:execution:event:task-assigned:v1"
    stream_kind: ClassVar[str] = "run"

    run_id: RunId
    workspace_id: WorkspaceId
    task_id: TaskId
    assignment_id: UUID
    fencing_token: int

    @override
    def stream_id(self) -> UUID:
        return self.run_id

    @override
    def scope_workspace_id(self) -> WorkspaceId | None:
        return self.workspace_id

    @override
    def payload(self) -> JsonObject:
        return {
            "run_id": str(self.run_id),
            "task_id": str(self.task_id),
            "assignment_id": str(self.assignment_id),
            "fencing_token": self.fencing_token,
        }


@dataclass(frozen=True, slots=True)
class StageStarted(DomainEvent):
    event_type: ClassVar[str] = "urn:planner:execution:event:stage-started:v1"
    stream_kind: ClassVar[str] = "run"

    run_id: RunId
    workspace_id: WorkspaceId
    task_id: TaskId
    attempt_id: AttemptId
    stage_id: str
    fencing_token: int

    @override
    def stream_id(self) -> UUID:
        return self.run_id

    @override
    def scope_workspace_id(self) -> WorkspaceId | None:
        return self.workspace_id

    @override
    def payload(self) -> JsonObject:
        return {
            "run_id": str(self.run_id),
            "task_id": str(self.task_id),
            "attempt_id": str(self.attempt_id),
            "stage_id": self.stage_id,
            "fencing_token": self.fencing_token,
        }


@dataclass(frozen=True, slots=True)
class StageResultRecorded(DomainEvent):
    event_type: ClassVar[str] = "urn:planner:execution:event:stage-result-recorded:v1"
    stream_kind: ClassVar[str] = "run"

    run_id: RunId
    workspace_id: WorkspaceId
    task_id: TaskId
    attempt_id: AttemptId
    stage_id: str
    state: str
    fencing_token: int

    @override
    def stream_id(self) -> UUID:
        return self.run_id

    @override
    def scope_workspace_id(self) -> WorkspaceId | None:
        return self.workspace_id

    @override
    def payload(self) -> JsonObject:
        return {
            "run_id": str(self.run_id),
            "task_id": str(self.task_id),
            "attempt_id": str(self.attempt_id),
            "stage_id": self.stage_id,
            "state": self.state,
            "fencing_token": self.fencing_token,
        }


@dataclass(frozen=True, slots=True)
class TaskAdvanced(DomainEvent):
    event_type: ClassVar[str] = "urn:planner:execution:event:task-advanced:v1"
    stream_kind: ClassVar[str] = "run"

    run_id: RunId
    workspace_id: WorkspaceId
    task_id: TaskId
    action: str
    advance_rule: str

    @override
    def stream_id(self) -> UUID:
        return self.run_id

    @override
    def scope_workspace_id(self) -> WorkspaceId | None:
        return self.workspace_id

    @override
    def payload(self) -> JsonObject:
        return {
            "run_id": str(self.run_id),
            "task_id": str(self.task_id),
            "action": self.action,
            "advance_rule": self.advance_rule,
        }


@dataclass(frozen=True, slots=True)
class LeaseExpired(DomainEvent):
    event_type: ClassVar[str] = "urn:planner:execution:event:lease-expired:v1"
    stream_kind: ClassVar[str] = "run"

    run_id: RunId
    workspace_id: WorkspaceId
    task_id: TaskId
    assignment_id: UUID
    fencing_token: int

    @override
    def stream_id(self) -> UUID:
        return self.run_id

    @override
    def scope_workspace_id(self) -> WorkspaceId | None:
        return self.workspace_id

    @override
    def payload(self) -> JsonObject:
        return {
            "run_id": str(self.run_id),
            "task_id": str(self.task_id),
            "assignment_id": str(self.assignment_id),
            "fencing_token": self.fencing_token,
        }


@dataclass(frozen=True, slots=True)
class TaskStalled(DomainEvent):
    event_type: ClassVar[str] = "urn:planner:execution:event:task-stalled:v1"
    stream_kind: ClassVar[str] = "run"

    run_id: RunId
    workspace_id: WorkspaceId
    task_id: TaskId
    idle_seconds: int

    @override
    def stream_id(self) -> UUID:
        return self.run_id

    @override
    def scope_workspace_id(self) -> WorkspaceId | None:
        return self.workspace_id

    @override
    def payload(self) -> JsonObject:
        return {
            "run_id": str(self.run_id),
            "task_id": str(self.task_id),
            "idle_seconds": self.idle_seconds,
        }


@dataclass(frozen=True, slots=True)
class RunTimedOut(DomainEvent):
    event_type: ClassVar[str] = "urn:planner:execution:event:run-timed-out:v1"
    stream_kind: ClassVar[str] = "run"

    run_id: RunId
    workspace_id: WorkspaceId

    @override
    def stream_id(self) -> UUID:
        return self.run_id

    @override
    def scope_workspace_id(self) -> WorkspaceId | None:
        return self.workspace_id

    @override
    def payload(self) -> JsonObject:
        return {"run_id": str(self.run_id)}


@dataclass(frozen=True, slots=True)
class DecisionRequested(DomainEvent):
    event_type: ClassVar[str] = "urn:planner:execution:event:decision-requested:v1"
    stream_kind: ClassVar[str] = "run"

    run_id: RunId
    workspace_id: WorkspaceId
    task_id: TaskId
    request_id: UUID

    @override
    def stream_id(self) -> UUID:
        return self.run_id

    @override
    def scope_workspace_id(self) -> WorkspaceId | None:
        return self.workspace_id

    @override
    def payload(self) -> JsonObject:
        return {
            "run_id": str(self.run_id),
            "task_id": str(self.task_id),
            "request_id": str(self.request_id),
        }


@dataclass(frozen=True, slots=True)
class DecisionAnswered(DomainEvent):
    event_type: ClassVar[str] = "urn:planner:execution:event:decision-answered:v1"
    stream_kind: ClassVar[str] = "run"

    run_id: RunId
    workspace_id: WorkspaceId
    task_id: TaskId
    request_id: UUID
    chosen_option: str

    @override
    def stream_id(self) -> UUID:
        return self.run_id

    @override
    def scope_workspace_id(self) -> WorkspaceId | None:
        return self.workspace_id

    @override
    def payload(self) -> JsonObject:
        return {
            "run_id": str(self.run_id),
            "task_id": str(self.task_id),
            "request_id": str(self.request_id),
            "chosen_option": self.chosen_option,
        }


@dataclass(frozen=True, slots=True)
class PlanAccepted(DomainEvent):
    event_type: ClassVar[str] = "urn:planner:execution:event:plan-accepted:v1"
    stream_kind: ClassVar[str] = "run"

    run_id: RunId
    workspace_id: WorkspaceId
    accepted: bool

    @override
    def stream_id(self) -> UUID:
        return self.run_id

    @override
    def scope_workspace_id(self) -> WorkspaceId | None:
        return self.workspace_id

    @override
    def payload(self) -> JsonObject:
        return {"run_id": str(self.run_id), "accepted": self.accepted}


@dataclass(frozen=True, slots=True)
class ResultCarriedForward(DomainEvent):
    event_type: ClassVar[str] = "urn:planner:execution:event:result-carried-forward:v1"
    stream_kind: ClassVar[str] = "run"

    run_id: RunId
    workspace_id: WorkspaceId
    target_task_id: TaskId
    source_task_id: TaskId
    output_digest: str

    @override
    def stream_id(self) -> UUID:
        return self.run_id

    @override
    def scope_workspace_id(self) -> WorkspaceId | None:
        return self.workspace_id

    @override
    def payload(self) -> JsonObject:
        return {
            "run_id": str(self.run_id),
            "target_task_id": str(self.target_task_id),
            "source_task_id": str(self.source_task_id),
            "output_digest": self.output_digest,
        }
